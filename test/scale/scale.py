#!/usr/bin/env python3

# SPDX-FileCopyrightText: The RamenDR authors
# SPDX-License-Identifier: Apache-2.0

"""
Ramen scale test driver for the mock-storage drenv environment.

Creates APPS discovered applications, each with PVCS PVCs split into
consistency groups of CG_SIZE PVCs, then protects, fails over and relocates
them all at once while measuring how long each step takes.

Resources created per app "<prefix>-<i>":
  dr1/dr2: namespace, PSK secret (identical on both clusters)
  dr1:     PVCs labeled appname=<app> and consistency-group=<app>-cg<n>
  hub:     Placement and DRPC in the ramen-ops namespace

Typical ladder (each step on a clean environment, or increase gradually):
  scale.py deploy --apps 1 --pvcs 10        # smoke test
  scale.py protect
  scale.py failover ; scale.py relocate
  scale.py cleanup
  scale.py deploy --apps 10 --pvcs 20       # 200 PVCs, many VRGs
  scale.py deploy --apps 1  --pvcs 1000     # 1000 PVCs, one big VRG
"""

import argparse
import json
import secrets
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

CG_LABEL = "ramendr.openshift.io/consistency-group"
TEST_LABEL = "scale-test"
PSK_SECRET = "volsync-rsync-tls-secret"
VOLSYNC_CREATED_BY = "app.kubernetes.io/created-by"
RAMEN_RESTORE_ANN = "volumereplicationgroups.ramendr.openshift.io/ramen-restore"


def kubectl(args, context, input=None, check=True):
    cmd = ["kubectl", "--context", context, *args]
    res = subprocess.run(cmd, input=input, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {res.stderr.strip()}")
    return res


def apply(objects, context):
    doc = {"apiVersion": "v1", "kind": "List", "items": objects}
    return kubectl(["apply", "--filename=-"], context, input=json.dumps(doc))


def app_names(args):
    return [f"{args.prefix}-{i}" for i in range(args.apps)]


def namespace(name):
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": name,
            "labels": {TEST_LABEL: "true"},
            # VolSync movers need to run privileged on plain Kubernetes.
            "annotations": {"volsync.backube/privileged-movers": "true"},
        },
    }


def psk_secret(ns, psk):
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": PSK_SECRET, "namespace": ns},
        "stringData": {"psk.txt": psk},
    }


def pvc(ns, app, index, cg_size, storage_class, size="1Mi", extra_labels=None):
    cg = f"{app}-cg{index // cg_size}"
    labels = {"appname": app, CG_LABEL: cg}
    if extra_labels:
        labels.update(extra_labels)
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {
            "name": f"pvc-{index}",
            "namespace": ns,
            "labels": labels,
        },
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "storageClassName": storage_class,
            "resources": {"requests": {"storage": size}},
        },
    }


def secondary_vgr(app, vgr_class="vgrc-1m", grid="mock-storage-replication-1"):
    # Ramen relabels PVCs' consistency-group with the VGRClass replication ID and
    # names the VGR "vgr-<grid>-<vrg name>" (one per app). Use the same name so
    # Ramen adopts this VGR instead of creating a second one, and select by
    # appname because the CG label value changes once the app is protected.
    return {
        "apiVersion": "replication.storage.openshift.io/v1alpha1",
        "kind": "VolumeGroupReplication",
        "metadata": {
            "name": f"vgr-{grid}-{app}".lower(),
            "namespace": app,
            "labels": {TEST_LABEL: "true"},
        },
        "spec": {
            "volumeGroupReplicationClassName": vgr_class,
            "replicationState": "secondary",
            "autoResync": False,
            "external": True,
            "source": {
                "selector": {
                    "matchLabels": {"appname": app},
                },
            },
        },
    }


def deploy_app(args, app):
    psk = "volsyncmock:" + secrets.token_hex(64)
    base = [namespace(app), psk_secret(app, psk)]
    apply(base, args.c2)
    pvcs = [
        pvc(app, app, i, args.cg_size, args.storage_class, args.pvc_size)
        for i in range(args.pvcs)
    ]
    apply(base + pvcs, args.c1)


def sync_secondary_app(args, app):
    """Mirror PV/PVC metadata to secondary with matching volumeName for VolSync & failover restore."""
    out = kubectl(["get", "pvc", "-n", app, "-o", "json"], args.c1).stdout
    items = json.loads(out).get("items", [])
    pvs_to_apply = []
    pvcs_to_apply = []
    for item in items:
        pvc_name = item["metadata"]["name"]
        pv_name = item["spec"].get("volumeName")
        cg = item["metadata"].get("labels", {}).get(CG_LABEL, f"{app}-cg0")
        if pv_name:
            pv_out = kubectl(["get", "pv", pv_name, "-o", "json"], args.c1, check=False).stdout
            if pv_out:
                pv_item = json.loads(pv_out)
                pv_doc = {
                    "apiVersion": "v1",
                    "kind": "PersistentVolume",
                    "metadata": {
                        "name": pv_name,
                        "annotations": {RAMEN_RESTORE_ANN: "True"},
                        "labels": {CG_LABEL: cg},
                    },
                    "spec": pv_item["spec"],
                }
                pv_doc["spec"].pop("claimRef", None)
                pvs_to_apply.append(pv_doc)

        pvc_doc = {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {
                "name": pvc_name,
                "namespace": app,
                "annotations": {RAMEN_RESTORE_ANN: "True"},
                "labels": {
                    "appname": app,
                    CG_LABEL: cg,
                    VOLSYNC_CREATED_BY: "volsync",
                },
            },
            "spec": item["spec"],
        }
        pvcs_to_apply.append(pvc_doc)

    apply(pvs_to_apply + pvcs_to_apply + [secondary_vgr(app, args.vgr_class)], args.c2)


def cmd_deploy(args):
    start = time.monotonic()
    with ThreadPoolExecutor(args.workers) as ex:
        list(ex.map(lambda a: deploy_app(args, a), app_names(args)))
    total = args.apps * args.pvcs
    print(f"Created {args.apps} apps, {total} PVCs on primary in {time.monotonic() - start:.1f}s")
    wait_pvcs_bound(args, total, context=args.c1)

    print("Syncing secondary PVs, PVCs, and VGRs...")
    with ThreadPoolExecutor(args.workers) as ex:
        list(ex.map(lambda a: sync_secondary_app(args, a), app_names(args)))
    wait_pvcs_bound(args, total, context=args.c2)
    print(f"Deployment and secondary replication setup complete in {time.monotonic() - start:.1f}s")


def wait_pvcs_bound(args, expected, context=None, timeout=1800):
    context = context or args.c1
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        out = kubectl(
            ["get", "pvc", "-A", "-l", "appname", "-o", "json"], context
        ).stdout
        items = json.loads(out)["items"]
        bound = sum(1 for p in items if p["status"].get("phase") == "Bound")
        print(f"PVCs bound on {context}: {bound}/{expected}")
        if bound >= expected:
            print(f"All PVCs bound on {context} after {time.monotonic() - start:.1f}s")
            return
        time.sleep(10)
    raise TimeoutError(f"PVCs on {context} did not become Bound")


def placement(args, name):
    return {
        "apiVersion": "cluster.open-cluster-management.io/v1beta1",
        "kind": "Placement",
        "metadata": {
            "name": name,
            "namespace": args.ops_ns,
            "labels": {TEST_LABEL: args.prefix},
            "annotations": {
                "cluster.open-cluster-management.io/experimental-scheduling-disable": "true"
            },
        },
        "spec": {"clusterSets": [args.cluster_set], "numberOfClusters": 1},
    }


def drpc(args, name):
    return {
        "apiVersion": "ramendr.openshift.io/v1alpha1",
        "kind": "DRPlacementControl",
        "metadata": {
            "name": name,
            "namespace": args.ops_ns,
            "labels": {TEST_LABEL: args.prefix},
        },
        "spec": {
            "preferredCluster": args.c1,
            "drPolicyRef": {
                "apiVersion": "ramendr.openshift.io/v1alpha1",
                "kind": "DRPolicy",
                "name": args.policy,
            },
            "placementRef": {
                "apiVersion": "cluster.open-cluster-management.io/v1beta1",
                "kind": "Placement",
                "name": name,
                "namespace": args.ops_ns,
            },
            "pvcSelector": {"matchLabels": {"appname": name}},
            "protectedNamespaces": [name],
            "kubeObjectProtection": {
                "kubeObjectSelector": {
                    "matchExpressions": [
                        {"key": "appname", "operator": "In", "values": [name]}
                    ]
                }
            },
        },
    }


def get_drpcs(args):
    out = kubectl(
        [
            "get",
            "drpc",
            "-n",
            args.ops_ns,
            "-l",
            f"{TEST_LABEL}={args.prefix}",
            "-o",
            "json",
        ],
        args.hub,
    ).stdout
    return json.loads(out)["items"]


def condition(item, ctype):
    for c in item.get("status", {}).get("conditions", []):
        if c["type"] == ctype:
            return c["status"]
    return None


def is_protected(item):
    st = item.get("status", {})
    return (
        st.get("phase") == "Deployed"
        and st.get("progression") == "Completed"
        and condition(item, "Protected") == "True"
    )


def is_phase(phase):
    def check(item):
        st = item.get("status", {})
        return st.get("phase") == phase and st.get("progression") == "Completed"

    return check


def delete_app_workload(cluster, app):
    """Delete the discovered app's PVCs on cluster (what the user does on WaitOnUserToCleanUp)."""
    kubectl(
        ["delete", "pvc", "-n", app, "-l", f"appname={app}", "--wait=false"],
        cluster,
        check=False,
    )


def cleanup_source_apps(args, source, names):
    """Delete the app on the source cluster for DRPCs waiting on user cleanup."""
    with ThreadPoolExecutor(args.workers) as ex:
        list(ex.map(lambda n: delete_app_workload(source, n), names))
    print(f"Deleted app workload on {source} for {len(names)} DRPCs")


def wait_all(args, label, done, start, source=None):
    """Poll DRPCs until all satisfy done(). Return per-DRPC completion times.

    If source is set, the app is deleted on that cluster once its DRPC reports
    progression WaitOnUserToCleanUp.
    """
    finished = {}
    last = {}
    cleaned = set()
    while time.monotonic() - start < args.timeout:
        now = time.monotonic() - start
        items = get_drpcs(args)
        waiting = []
        for item in items:
            name = item["metadata"]["name"]
            st = item.get("status", {})
            last[name] = (st.get("phase"), st.get("progression"))
            if name not in finished and done(item):
                finished[name] = now
            elif (
                source
                and name not in cleaned
                and st.get("progression") == "WaitOnUserToCleanUp"
            ):
                waiting.append(name)
        if waiting:
            cleanup_source_apps(args, source, waiting)
            cleaned.update(waiting)
        print(f"[{now:7.1f}s] {label}: {len(finished)}/{args.apps} complete")
        if len(finished) >= args.apps and len(items) >= args.apps:
            break
        time.sleep(args.interval)

    report(label, finished, last, args.apps)
    return finished


def report(label, finished, last, expected):
    print(f"\n=== {label} ===")
    if finished:
        times = sorted(finished.values())
        p95 = times[min(len(times) - 1, int(len(times) * 0.95))]
        print(
            f"completed {len(times)}/{expected}  first={times[0]:.1f}s "
            f"median={statistics.median(times):.1f}s p95={p95:.1f}s last={times[-1]:.1f}s"
        )
    if len(finished) < expected:
        stuck = {}
        for name, state in last.items():
            if name not in finished:
                stuck[state] = stuck.get(state, 0) + 1
        print(
            f"NOT completed: {expected - len(finished)}; stuck at (phase, progression):"
        )
        for state, count in sorted(stuck.items(), key=lambda x: -x[1]):
            print(f"  {state}: {count}")


def cmd_protect(args):
    names = app_names(args)
    kubectl(["create", "namespace", args.ops_ns], args.hub, check=False)
    apply(
        [
            {
                "apiVersion": "cluster.open-cluster-management.io/v1beta2",
                "kind": "ManagedClusterSetBinding",
                "metadata": {"name": args.cluster_set, "namespace": args.ops_ns},
                "spec": {"clusterSet": args.cluster_set},
            }
        ],
        args.hub,
    )

    start = time.monotonic()
    apply([placement(args, n) for n in names], args.hub)
    apply([drpc(args, n) for n in names], args.hub)
    print(f"Created {len(names)} DRPCs in {time.monotonic() - start:.1f}s")
    wait_all(args, "protect", is_protected, start)


def patch_all(args, patch):
    def one(name):
        kubectl(
            [
                "patch",
                "drpc",
                name,
                "-n",
                args.ops_ns,
                "--type=merge",
                f"--patch={json.dumps(patch)}",
            ],
            args.hub,
        )

    with ThreadPoolExecutor(args.workers) as ex:
        list(ex.map(one, app_names(args)))


def cmd_failover(args):
    start = time.monotonic()
    patch_all(args, {"spec": {"action": "Failover", "failoverCluster": args.target}})
    # The failing cluster is the one we are not failing over to.
    source = args.c2 if args.target == args.c1 else args.c1
    wait_all(args, "failover", is_phase("FailedOver"), start, source=source)


def cmd_relocate(args):
    start = time.monotonic()
    patch_all(args, {"spec": {"action": "Relocate", "preferredCluster": args.target}})
    source = args.c2 if args.target == args.c1 else args.c1
    wait_all(args, "relocate", is_phase("Relocated"), start, source=source)


def cmd_stats(args):
    """Snapshot of object counts, VRG object sizes and operator resource use."""
    for cluster in (args.c1, args.c2):
        print(f"\n=== cluster {cluster} ===")
        for kind in (
            "pvc",
            "vrg",
            "volumegroupreplication",
            "replicationsource",
            "replicationdestination",
            "serviceexports",
        ):
            res = kubectl(
                ["get", kind, "-A", "--no-headers", "-o", "name"], cluster, check=False
            )
            count = len(res.stdout.split()) if res.returncode == 0 else "n/a"
            print(f"{kind:28} {count}")

        res = kubectl(["get", "vrg", "-A", "-o", "json"], cluster, check=False)
        if res.returncode == 0:
            sizes = []
            for item in json.loads(res.stdout)["items"]:
                protected = len(item.get("status", {}).get("protectedPVCs", []))
                sizes.append(
                    (len(json.dumps(item)), protected, item["metadata"]["name"])
                )
            sizes.sort(reverse=True)
            for size, protected, name in sizes[:5]:
                print(f"VRG {name}: {size / 1024:.0f} KiB, {protected} protectedPVCs")

        top = kubectl(["top", "pod", "-A", "--no-headers"], cluster, check=False)
        if top.returncode == 0:
            for line in top.stdout.splitlines():
                if "ramen" in line or "mock-storage" in line:
                    print(line)
        else:
            print("kubectl top unavailable (metrics-server not installed)")


def clean_cluster_namespace(cluster, ns):
    """Delete VGRs, PVCs, and remove stuck finalizers on PVCs/VGRs."""
    kubectl(
        ["delete", "volumegroupreplication,pvc", "--all", "-n", ns, "--timeout=10s", "--wait=false"],
        cluster,
        check=False,
    )
    for kind in ("pvc", "volumegroupreplication"):
        out = kubectl(["get", kind, "-n", ns, "-o", "json"], cluster, check=False).stdout
        if out:
            try:
                for item in json.loads(out).get("items", []):
                    name = item["metadata"]["name"]
                    kubectl(
                        [
                            "patch",
                            kind,
                            name,
                            "-n",
                            ns,
                            "--type=merge",
                            "-p",
                            '{"metadata":{"finalizers":null}}',
                        ],
                        cluster,
                        check=False,
                    )
            except Exception:
                pass
    kubectl(
        ["delete", "pvc", "--all", "-n", ns, "--grace-period=0", "--force", "--wait=false"],
        cluster,
        check=False,
    )
    kubectl(
        ["delete", "pv", "-l", CG_LABEL, "--timeout=10s", "--wait=false"],
        cluster,
        check=False,
    )


def clean_clusters(args, names):
    for cluster in (args.c1, args.c2):
        with ThreadPoolExecutor(args.workers) as ex:
            list(ex.map(lambda ns: clean_cluster_namespace(cluster, ns), names))


def cmd_cleanup(args):
    names = app_names(args)
    # Do not wait for the DRPCs: deletion needs the VRGs gone, which needs the
    # app workload (PVCs/VGRs) removed from the clusters. Clean the clusters
    # while the DRPCs are deleting.
    kubectl(
        [
            "delete",
            "drpc,placement",
            "-n",
            args.ops_ns,
            "-l",
            f"{TEST_LABEL}={args.prefix}",
            "--wait=false",
        ],
        args.hub,
        check=False,
    )
    start = time.monotonic()
    while True:
        clean_clusters(args, names)
        remaining = len(get_drpcs(args))
        print(f"[{time.monotonic() - start:7.1f}s] cleanup: {remaining} DRPCs remaining")
        if remaining == 0:
            break
        if time.monotonic() - start > args.timeout:
            print("ERROR: timed out waiting for DRPC deletion", file=sys.stderr)
            break
        time.sleep(args.interval)
    for cluster in (args.c1, args.c2):
        kubectl(
            ["delete", "namespace", *names, "--ignore-not-found", "--wait=false"],
            cluster,
            check=False,
        )
    print(f"Deleted DRPCs and requested namespace deletion for {len(names)} apps")


def parse_args():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--hub", default="hub")
    p.add_argument("--c1", default="dr1", help="primary cluster")
    p.add_argument("--c2", default="dr2", help="secondary cluster")
    p.add_argument("--ops-ns", default="ramen-ops")
    p.add_argument("--policy", default="dr-policy-1m")
    p.add_argument("--cluster-set", default="default")
    p.add_argument("--prefix", default="scale")
    p.add_argument("--apps", type=int, default=1)
    p.add_argument("--storage-class", default="mock-storage")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--timeout", type=int, default=3600, help="seconds per phase")
    p.add_argument("--interval", type=int, default=10, help="poll interval")
    sub = p.add_subparsers(dest="command", required=True)

    d = sub.add_parser("deploy", help="create namespaces, secrets and PVCs")
    d.add_argument("--pvcs", type=int, default=10, help="PVCs per app")
    d.add_argument("--cg-size", type=int, default=10, help="PVCs per consistency group")
    d.add_argument("--pvc-size", default="1Mi", help="PVC storage request")
    d.add_argument(
        "--vgr-class",
        default="vgrc-1m",
        help="VolumeGroupReplicationClass for secondary cluster VGRs",
    )
    d.set_defaults(func=cmd_deploy)

    sub.add_parser(
        "protect", help="create Placement+DRPC, wait until protected"
    ).set_defaults(func=cmd_protect)

    f = sub.add_parser("failover", help="fail all DRPCs over")
    f.add_argument("--target", default="dr2")
    f.set_defaults(func=cmd_failover)

    r = sub.add_parser("relocate", help="relocate all DRPCs")
    r.add_argument("--target", default="dr1")
    r.set_defaults(func=cmd_relocate)

    sub.add_parser(
        "stats", help="object counts, VRG size, operator CPU/memory"
    ).set_defaults(func=cmd_stats)
    sub.add_parser("cleanup", help="delete DRPCs and namespaces").set_defaults(
        func=cmd_cleanup
    )
    return p.parse_args()


def main():
    args = parse_args()
    try:
        args.func(args)
    except (RuntimeError, TimeoutError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

