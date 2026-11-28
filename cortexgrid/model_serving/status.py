from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

from ray.serve.schema import ApplicationStatus, ReplicaState

from cortexgrid.model_serving.application_spec import app_name
from cortexgrid.model_serving.deployment_key import DeploymentKey
from cortexgrid.model_serving.deployment_records import (
    get_deployment_record,
    key_of_record,
    list_deployment_records,
    patch_deployment_record,
)
from cortexgrid.ray_util import get_serve_details


PHASE_NOT_DEPLOYED = "not_deployed"
PHASE_PAUSED = "paused"
_ROLLED_OUT_PHASES = ("running", PHASE_PAUSED)

# Ray Serve ApplicationStatus -> normalized serving phase. The single source of
# the serving vocabulary, shared by Deployment, list_deployed_models, and
# model_serving_status.
_PHASE_BY_SERVE_STATUS = {
    ApplicationStatus.RUNNING.value: "running",
    ApplicationStatus.DEPLOYING.value: "deploying",
    ApplicationStatus.NOT_STARTED.value: "not_started",
    ApplicationStatus.UNHEALTHY.value: "unhealthy",
    ApplicationStatus.DEPLOY_FAILED.value: "failed",
    ApplicationStatus.DELETING.value: "deleting",
}


def _serve_phase(raw_status: str) -> str:
    return _PHASE_BY_SERVE_STATUS.get(raw_status, "deploying")


def replaced_bundle_fingerprint_until_rolled_out(
    replaced_bundle_fingerprint: str, phase: str
) -> str:
    return "" if phase in _ROLLED_OUT_PHASES else replaced_bundle_fingerprint


def deployment_config(key: DeploymentKey) -> dict[str, str]:
    record = get_deployment_record(key)
    if record is None:
        raise ValueError(f"No deployment {key}")
    return record["config"]


@dataclass
class ServingStatus:
    key: DeploymentKey
    phase: str
    message: str
    url: str | None


def model_serving_status(key: DeploymentKey) -> ServingStatus:
    """Read a deployment's serving phase, as the control plane last observed it.

    Returns:
        Its `ServingStatus`; `not_deployed` when no app exists.
    """
    record = get_deployment_record(key)
    if record is None or record["phase"] == PHASE_NOT_DEPLOYED:
        return ServingStatus(key, PHASE_NOT_DEPLOYED, "", None)
    return ServingStatus(
        key=key,
        phase=record["phase"],
        message=record["message"],
        url=record["url"],
    )


@dataclass
class ReplicaPlacement:
    replica_id: str
    state: str
    node_id: str | None
    node_ip: str | None


def model_replica_placements(key: DeploymentKey) -> list[ReplicaPlacement]:
    """Read where a deployment's replicas run, as the control plane last observed it.

    Returns:
        One `ReplicaPlacement` per replica; empty when no app exists.
    """
    record = get_deployment_record(key)
    if record is None:
        return []
    return [ReplicaPlacement(**replica) for replica in record["replicas"]]


def _placements(app: dict[str, Any]) -> list[ReplicaPlacement]:
    return [
        ReplicaPlacement(
            replica_id=str(replica.get("replica_id", "")),
            state=str(replica.get("state", "")),
            node_id=replica.get("node_id"),
            node_ip=replica.get("node_ip"),
        )
        for deployment in app.get("deployments", {}).values()
        for replica in deployment.get("replicas", [])
    ]


def observed(app: dict[str, Any] | None) -> dict[str, Any]:
    """Project what the Serve controller reports for an app onto a deployment record.

    Args:
        app: The app's entry in the Serve details, or None if it does not exist.

    Returns:
        Its phase, message and replicas; `not_deployed` for a missing app.
    """
    if app is None:
        return {"phase": PHASE_NOT_DEPLOYED, "message": "", "replicas": []}
    raw = str(app.get("status", ""))
    return {
        "phase": _phase(app),
        "message": str(app.get("message", "")) or raw,
        "replicas": [asdict(placement) for placement in _placements(app)],
    }


def _phase(app: dict[str, Any]) -> str:
    serve_phase = _serve_phase(str(app.get("status", "")))
    if serve_phase != "running":
        return serve_phase
    deployments = list(app.get("deployments", {}).values())
    target_replica_counts = [
        deployment.get("target_num_replicas") for deployment in deployments
    ]
    if target_replica_counts and all(count == 0 for count in target_replica_counts):
        return PHASE_PAUSED
    if any(target_replica_counts) and not _has_running_replica(deployments):
        return "deploying"
    return serve_phase


def _has_running_replica(deployments: list[dict[str, Any]]) -> bool:
    return any(
        replica.get("state") == ReplicaState.RUNNING.value
        for deployment in deployments
        for replica in deployment.get("replicas", [])
    )


def observe_deployments() -> None:
    """Update every deployment record from one read of the Serve controller."""
    applications = get_serve_details().get("applications", {})
    for record in list_deployment_records():
        key = key_of_record(record)
        observation = observed(applications.get(app_name(key)))
        observation["replaced_bundle_fingerprint"] = (
            replaced_bundle_fingerprint_until_rolled_out(
                record["replaced_bundle_fingerprint"], observation["phase"]
            )
        )
        if any(record[field] != value for field, value in observation.items()):
            patch_deployment_record(key, observation)


@dataclass
class ServingMessage:
    source: str
    status: str
    message: str


# Ray colors parts of its messages (e.g. the serialization checker's "!!! FAIL")
# with ANSI escapes, which are noise outside a terminal.
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")


def model_serving_messages(key: DeploymentKey) -> list[ServingMessage]:
    """Read the Serve controller's messages for a deployment's app, live.

    Returns:
        The app's message, then each Ray deployment's; empty when no app exists.
    """
    app = get_serve_details().get("applications", {}).get(app_name(key))
    if app is None:
        return []
    sources = [("application", app)] + list(app.get("deployments", {}).items())
    return [
        ServingMessage(
            source=source,
            status=str(details.get("status", "")),
            message=_ANSI_ESCAPE.sub("", str(details["message"])),
        )
        for source, details in sources
        if details.get("message")
    ]
