# SPDX-FileCopyrightText: The RamenDR authors
# SPDX-License-Identifier: Apache-2.0

import json
import string

from drenv import kubectl

from .config import (
    DEPLOYMENT,
    GROUP_REPLICATION_ID,
    INTERVALS,
    NAMESPACE,
    OPERATOR_KUSTOMIZE,
    OPERATOR_RESOURCES,
    PACKAGE_DIR,
    PROVISIONER,
    PSK_SECRET,
    STORAGE_CLASS,
    VRG_CRD,
)

_DATA_DIR = PACKAGE_DIR / "start-data"


def start(cluster1, cluster2):
    """
    Deploy mock-storage-operator in both clusters, and create the storage
    class and volume group replication classes Ramen needs to treat the
    storage as offloaded.
    """
    for cluster in (cluster1, cluster2):
        install_crd(cluster)
        install_operator(cluster)
        configure_operator(cluster)

    for cluster in (cluster1, cluster2):
        wait_for_deployment(cluster)

    for cluster in (cluster1, cluster2):
        create_classes(cluster)

    print("Mock storage was setup successfully")


def install_crd(cluster):
    # The operator watches VRGs. The CRD is large, use server side apply to
    # avoid the last-applied-configuration annotation size limit.
    print(f"Applying VolumeReplicationGroup CRD in cluster '{cluster}'")
    kubectl.apply(f"--filename={VRG_CRD}", server_side=True, context=cluster)


def install_operator(cluster):
    print(f"Installing mock-storage-operator in cluster '{cluster}'")
    kubectl.apply(f"--kustomize={OPERATOR_KUSTOMIZE}", context=cluster)


def configure_operator(cluster):
    print(f"Configuring mock-storage-operator in cluster '{cluster}'")
    patch = {
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "manager",
                            "env": [{"name": "PROVISIONER_NAME", "value": PROVISIONER}],
                            "resources": OPERATOR_RESOURCES,
                        }
                    ]
                }
            }
        }
    }
    kubectl.patch(
        f"deployment/{DEPLOYMENT}",
        "--type=strategic",
        f"--patch={json.dumps(patch)}",
        f"--namespace={NAMESPACE}",
        context=cluster,
    )


def wait_for_deployment(cluster):
    print(f"Waiting until deployment {DEPLOYMENT} is rolled out in cluster '{cluster}'")
    kubectl.rollout(
        "status",
        f"deploy/{DEPLOYMENT}",
        f"--namespace={NAMESPACE}",
        context=cluster,
    )


def create_classes(cluster):
    print(f"Creating StorageClass {STORAGE_CLASS} in cluster '{cluster}'")
    template = _template("storage-class.yaml")
    yaml_str = template.substitute(
        name=STORAGE_CLASS,
        cluster=cluster,
        grid=GROUP_REPLICATION_ID,
        provisioner=PROVISIONER,
    )
    kubectl.apply("--filename=-", input=yaml_str, context=cluster)

    template = _template("vgrc.yaml")
    for interval in INTERVALS:
        print(f"Creating VolumeGroupReplicationClass vgrc-{interval}")
        yaml_str = template.substitute(
            interval=interval,
            scname=STORAGE_CLASS,
            cluster=cluster,
            grid=GROUP_REPLICATION_ID,
            provisioner=PROVISIONER,
            psk_secret=PSK_SECRET,
        )
        kubectl.apply("--filename=-", input=yaml_str, context=cluster)


def _template(name):
    path = _DATA_DIR / name
    with open(path) as f:
        return string.Template(f.read())

