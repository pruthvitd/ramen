# SPDX-FileCopyrightText: The RamenDR authors
# SPDX-License-Identifier: Apache-2.0

import os
from pathlib import Path

PACKAGE_DIR = Path(__file__).parent

# Root of the ramen repository: test/drenv/addons/mock_storage -> ramen.
RAMEN_DIR = PACKAGE_DIR.parents[3]

# Ramen VolumeReplicationGroup CRD. The mock-storage-operator watches VRGs, so
# the CRD must exist before the operator starts.
VRG_CRD = RAMEN_DIR / "config" / "crd" / "bases"
VRG_CRD = VRG_CRD / "ramendr.openshift.io_volumereplicationgroups.yaml"

# Kustomization deploying the operator. Override with a local checkout, e.g.
# MOCK_STORAGE_OPERATOR_KUSTOMIZE=/path/to/mock-storage-operator/config/default
OPERATOR_KUSTOMIZE = os.environ.get(
    "MOCK_STORAGE_OPERATOR_KUSTOMIZE",
    "https://github.com/BenamarMk/mock-storage-operator/config/default?ref=main",
)

NAMESPACE = "mock-storage-operator-system"
DEPLOYMENT = "mock-storage-operator-controller-manager"

# Must match spec.provisioner of the VolumeGroupReplicationClass, the operator
# PROVISIONER_NAME and the StorageClass provisioner. minikube's default
# "standard" storage class uses this provisioner.
PROVISIONER = "k8s.io/minikube-hostpath"

STORAGE_CLASS = "mock-storage"
GROUP_REPLICATION_ID = "mock-storage-replication-1"
PSK_SECRET = "volsync-rsync-tls-secret"

# Schedules for VolumeGroupReplicationClass. Must match DRPolicy
# schedulingInterval.
INTERVALS = ["1m", "5m"]

# The upstream manifest limits the operator to 500m CPU and 128Mi memory, which
# is too low for thousands of PVCs.
OPERATOR_RESOURCES = {
    "requests": {"cpu": "100m", "memory": "256Mi"},
    "limits": {"cpu": "2", "memory": "2Gi"},
}

