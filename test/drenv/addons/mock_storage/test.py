# SPDX-FileCopyrightText: The RamenDR authors
# SPDX-License-Identifier: Apache-2.0

from drenv import kubectl

from .config import DEPLOYMENT, INTERVALS, NAMESPACE, STORAGE_CLASS


def test(cluster1, cluster2):
    for cluster in (cluster1, cluster2):
        check_operator(cluster)
        check_classes(cluster)


def check_operator(cluster):
    print(f"Waiting until deployment {DEPLOYMENT} is available in cluster '{cluster}'")
    kubectl.wait(
        f"deploy/{DEPLOYMENT}",
        "--for=condition=Available",
        f"--namespace={NAMESPACE}",
        timeout=120,
        context=cluster,
    )


def check_classes(cluster):
    print(f"Checking storage classes in cluster '{cluster}'")
    kubectl.get(f"storageclass/{STORAGE_CLASS}", context=cluster)
    for interval in INTERVALS:
        kubectl.get(f"volumegroupreplicationclass/vgrc-{interval}", context=cluster)

