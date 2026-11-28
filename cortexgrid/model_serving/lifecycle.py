from __future__ import annotations

import asyncio
import importlib
import time
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from ray.serve.schema import ApplicationStatus

from cortexgrid.infra import get_ray_serve_uri
from cortexgrid.model_serving.application_spec import (
    app_name,
    build_application_spec,
    bundle_fingerprint_in_spec,
    replica_count_in_spec,
    route_prefix,
)
from cortexgrid.model_serving.deployment_key import (
    DeploymentConfig,
    DeploymentKey,
    deployment_key,
)
from cortexgrid.model_serving.deployment_records import (
    DeploymentRecord,
    delete_deployment_record,
    get_deployment_record,
    key_of_record,
    list_deployment_records,
    patch_deployment_record,
    put_deployment_record,
)
from cortexgrid.model_serving.placement import ModelRequirements, vram_tiers
from cortexgrid.model_serving.registry_tags import load_deploy_metadata
from cortexgrid.model_serving.serve_bundle import BundleMetadata
from cortexgrid.model_serving.status import (
    PHASE_NOT_DEPLOYED,
    PHASE_PAUSED,
    observed,
    replaced_bundle_fingerprint_until_rolled_out,
)
from cortexgrid.ray_util import get_serve_details, put_serve_applications


def _current_application_specs() -> list[dict[str, Any]]:
    details = get_serve_details()
    specs: list[dict[str, Any]] = []
    for app in details.get("applications", {}).values():
        cfg = app.get("deployed_app_config")
        if cfg is not None:
            specs.append(cfg)
    return specs


class ModelDeployFailed(RuntimeError):
    pass


class ModelNotDeployed(LookupError):
    pass


_SERVING_POLL_INTERVAL_S = 2.0


def _deadline(timeout: float | None) -> float | None:
    return None if timeout is None else time.monotonic() + timeout


def _past(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _time_left(deadline: float | None) -> float | None:
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def wait_for_model_serving(key: DeploymentKey, timeout: float | None = None) -> None:
    """Wait until a deployment's Serve app is running.

    Args:
        timeout: Seconds to wait, or None to wait without a limit.
    """
    _wait_for_application_running(app_name(key), timeout, _deadline(timeout))


def _wait_for_application_running(
    name: str, timeout: float | None, deadline: float | None
) -> None:
    while True:
        app = _application_still_able_to_serve(name)
        status = str(app.get("status", "(missing)"))
        if status == ApplicationStatus.RUNNING.value:
            return
        if _past(deadline):
            message = str(app.get("message", ""))
            raise TimeoutError(
                f"Serve app {name!r} did not reach RUNNING within {timeout}s "
                f"(last status={status!r}, message={message!r})"
            )
        time.sleep(_SERVING_POLL_INTERVAL_S)


def _application_still_able_to_serve(name: str) -> dict[str, Any]:
    serve_details = get_serve_details()
    applications = serve_details.get("applications", {})
    app: dict[str, Any] | None = applications.get(name)
    if app is None:
        raise ModelDeployFailed(f"Serve app {name!r} does not exist")
    status = app.get("status")
    if status == ApplicationStatus.DEPLOY_FAILED.value:
        message = app.get("message", "")
        raise ModelDeployFailed(f"Serve app {name!r} DEPLOY_FAILED: {message}")
    return app


def _model_is_serving(key: DeploymentKey) -> bool:
    name = app_name(key)
    app = _application_still_able_to_serve(name)
    status = app.get("status")
    return status == ApplicationStatus.RUNNING.value


@dataclass
class DeploymentClient:
    key: DeploymentKey
    url: str

    async def is_ready(self) -> bool:
        serving = await asyncio.to_thread(_model_is_serving, self.key)
        return serving


ServeAppT = TypeVar("ServeAppT")


@dataclass
class Deployment(Generic[ServeAppT]):
    key: DeploymentKey
    config: dict[str, str]
    url: str
    phase: str
    bundle_fingerprint: str
    replaced_bundle_fingerprint: str
    experiment_name: str
    class_import_path: str

    def client(self) -> ServeAppT:
        wait_for_model_serving(self.key)
        deployment_client = self.client_async()
        return deployment_client

    def client_async(self) -> ServeAppT:
        module_name, class_name = self.class_import_path.split(":")
        serve_app_module = importlib.import_module(module_name)
        serve_app = getattr(serve_app_module, class_name)
        deployment_client: ServeAppT = serve_app.client(self)
        return deployment_client


def list_deployed_models() -> list[Deployment[Any]]:
    """List the deployments whose apps the control plane last saw on Ray Serve.

    Returns:
        One `Deployment` per deployment.
    """
    return [
        deployment_of_record(record)
        for record in list_deployment_records()
        if record["phase"] != PHASE_NOT_DEPLOYED
    ]


def deployment_of_record(record: DeploymentRecord) -> Deployment[Any]:
    return Deployment(
        key=key_of_record(record),
        config=record["config"],
        url=record["url"],
        phase=record["phase"],
        bundle_fingerprint=bundle_fingerprint_in_spec(record["spec"]),
        replaced_bundle_fingerprint=record["replaced_bundle_fingerprint"],
        experiment_name=record["experiment_name"],
        class_import_path=record["spec"]["args"]["class_import_path"],
    )


def _clear_failed_application(
    key: DeploymentKey, timeout: float | None, deadline: float | None
) -> None:
    name = app_name(key)
    app = get_serve_details().get("applications", {}).get(name)
    if app is None:
        return
    status = app.get("status")
    if status == ApplicationStatus.DEPLOY_FAILED.value:
        undeploy_model(key)
    elif status != ApplicationStatus.DELETING.value:
        return
    while name in get_serve_details().get("applications", {}):
        if _past(deadline):
            raise TimeoutError(
                f"Serve app {name!r} was not removed within {timeout}s"
            )
        time.sleep(_SERVING_POLL_INTERVAL_S)


def _spec_already_deployed(spec: dict[str, Any]) -> bool:
    app = get_serve_details().get("applications", {}).get(spec["name"])
    return app is not None and app.get("deployed_app_config") == spec


# Phases in which a deployment record stands for a live app: one a redeploy
# with the same spec may leave alone. A failed app has to be cleared and
# re-PUT, a deleting one waited out, and a missing one PUT again.
_LIVE_PHASES = ("running", "deploying", "not_started", "unhealthy", PHASE_PAUSED)


def _record_is_current(
    record: DeploymentRecord,
    key: DeploymentKey,
    meta: BundleMetadata,
    requirements: ModelRequirements,
    num_replicas: int,
) -> bool:
    if record["phase"] not in _LIVE_PHASES:
        return False
    spec = build_application_spec(key, meta, requirements, num_replicas, record["tiers"])
    return spec == record["spec"]


def _bundle_fingerprint_replaced_by(
    record: DeploymentRecord | None, meta: BundleMetadata
) -> str:
    if record is None or record["phase"] not in _LIVE_PHASES:
        return ""
    rollout_origin = record["replaced_bundle_fingerprint"] or bundle_fingerprint_in_spec(
        record["spec"]
    )
    return "" if rollout_origin == meta.fingerprint else rollout_origin


def _observation_of_application(
    name: str, replaced_bundle_fingerprint: str
) -> DeploymentRecord:
    observation = observed(get_serve_details().get("applications", {}).get(name, {}))
    observation["replaced_bundle_fingerprint"] = (
        replaced_bundle_fingerprint_until_rolled_out(
            replaced_bundle_fingerprint, observation["phase"]
        )
    )
    return observation


def deploy_model(
    family: str,
    suffix: str,
    run_name: str,
    num_replicas: int = 1,
    wait: bool = False,
    timeout: float | None = 300.0,
    config: dict[str, str] | None = None,
    experiment_name: str = "",
) -> Deployment[Any]:
    """Deploy a registered model on Ray Serve, after the models it requires.

    Args:
        wait: Block until the app serves.
        timeout: Seconds the whole call may take, or None for no limit.
        config: This deployment's own settings; each distinct config is its own
            deployment.
        experiment_name: The experiment the deployment is recorded under.

    Returns:
        A handle on the deployment.
    """
    deadline = _deadline(timeout)
    meta, requirements = load_deploy_metadata(family, suffix, run_name)
    for model in requirements.models:
        deploy_model(
            model.family,
            model.suffix,
            model.run_name,
            num_replicas=model.num_replicas,
            wait=True,
            timeout=_time_left(deadline),
            config=model.config,
            experiment_name=experiment_name,
        )
    deployment_config = config or {}
    key = deployment_key(family, suffix, run_name, deployment_config)
    record = get_deployment_record(key)
    if record is not None and _record_is_current(
        record, key, meta, requirements, num_replicas
    ):
        if wait:
            _wait_for_application_running(record["spec"]["name"], timeout, deadline)
            record = {
                **record,
                "phase": observed(
                    get_serve_details().get("applications", {}).get(record["spec"]["name"])
                )["phase"],
            }
        return deployment_of_record(record)
    # Read afresh on every deploy that reaches Ray: the tiers are what the
    # model is placed against, so a GPU joining or leaving the cluster has to
    # change the spec (and therefore re-PUT it).
    replaced_bundle_fingerprint = _bundle_fingerprint_replaced_by(record, meta)
    tiers = vram_tiers()
    spec = build_application_spec(key, meta, requirements, num_replicas, tiers)
    _clear_failed_application(key, timeout, deadline)
    if not _spec_already_deployed(spec):
        existing = [
            a for a in _current_application_specs() if a["name"] != spec["name"]
        ]
        # The controller registers the app, sets it DEPLOYING and stamps
        # last_deployed_time_s before the PUT returns, so the wait below neither
        # misses the app nor reads a status left by an earlier deploy.
        put_serve_applications([*existing, spec])
    url = f"{get_ray_serve_uri()}{route_prefix(key)}"
    observation = _observation_of_application(spec["name"], replaced_bundle_fingerprint)
    put_deployment_record(
        key,
        {
            "config": deployment_config,
            "spec": spec,
            "tiers": tiers,
            "url": url,
            "experiment_name": experiment_name,
            **observation,
        },
    )
    if wait:
        _wait_for_application_running(spec["name"], timeout, deadline)
        observation = _observation_of_application(
            spec["name"], replaced_bundle_fingerprint
        )
        patch_deployment_record(key, observation)
    return Deployment(
        key=key,
        config=deployment_config,
        url=url,
        phase=observation["phase"],
        bundle_fingerprint=meta.fingerprint,
        replaced_bundle_fingerprint=observation["replaced_bundle_fingerprint"],
        experiment_name=experiment_name,
        class_import_path=meta.class_import_path,
    )


def redeploy_model(key: DeploymentKey) -> Deployment[Any]:
    record = get_deployment_record(key)
    if record is None:
        raise ModelNotDeployed(f"{key} is not deployed")
    return deploy_model(
        key.family,
        key.suffix,
        key.run_name,
        num_replicas=replica_count_in_spec(record["spec"]),
        config=record["config"],
        experiment_name=record["experiment_name"],
    )


def required_models(deployment: DeploymentKey) -> list[Deployment[Any]]:
    _, requirements = load_deploy_metadata(
        deployment.family, deployment.suffix, deployment.run_name
    )
    return [_deployment_of(model) for model in requirements.models]


def _deployment_of(model: DeploymentConfig) -> Deployment[Any]:
    key = deployment_key(model.family, model.suffix, model.run_name, model.config)
    record = get_deployment_record(key)
    if record is None:
        raise ModelNotDeployed(f"{key} is not deployed")
    return deployment_of_record(record)


def undeploy_model(key: DeploymentKey) -> None:
    """Remove a deployment's Serve app and its record."""
    name = app_name(key)
    remaining = [a for a in _current_application_specs() if a["name"] != name]
    put_serve_applications(remaining)
    delete_deployment_record(key)
