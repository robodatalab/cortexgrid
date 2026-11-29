"""Operators for node setup/teardown pipelines."""

from k8s.seed.operators.argo_ready import ArgoReady
from k8s.seed.operators.bootstrap_secrets import BootstrapSecrets
from k8s.seed.operators.compute_labels import ComputeLabels
from k8s.seed.operators.control_plane_details import ControlPlaneDetails
from k8s.seed.operators.env_secrets import EnvSecrets
from k8s.seed.operators.head_server import HeadServer
from k8s.seed.operators.join_cluster import JoinCluster
from k8s.seed.operators.k3s_server import K3sServer
from k8s.seed.operators.kubeconfig import Kubeconfig
from k8s.seed.operators.local_path import LocalPath
from k8s.seed.operators.node_label import NodeLabel
from k8s.seed.operators.object_storage_credentials import ObjectStorageCredentials
from k8s.seed.operators.postgres_credentials import PostgresCredentials
from k8s.seed.operators.prereqs import InstallPrereqs
from k8s.seed.operators.stale_tailnet_devices import StaleTailnetDevices
from k8s.seed.operators.tailscale_hostname import TailscaleHostname
from k8s.seed.operators.terraform_outputs import TerraformOutputs
from k8s.seed.operators.worker_labels import WorkerLabels


__all__ = [
    "ArgoReady",
    "BootstrapSecrets",
    "ComputeLabels",
    "ControlPlaneDetails",
    "EnvSecrets",
    "HeadServer",
    "InstallPrereqs",
    "JoinCluster",
    "K3sServer",
    "Kubeconfig",
    "LocalPath",
    "NodeLabel",
    "ObjectStorageCredentials",
    "PostgresCredentials",
    "StaleTailnetDevices",
    "TailscaleHostname",
    "TerraformOutputs",
    "WorkerLabels",
]
