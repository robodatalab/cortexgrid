from __future__ import annotations

from typing import Any

from cortexgrid.model_serving.deployment_key import DeploymentKey, deployment_key
from cortexgrid.model_serving.placement import ModelRequirements, ray_actor_options
from cortexgrid.model_serving.serve_bundle import (
    BundleMetadata,
    bundle_fingerprint_from_url,
)


def app_name(key: DeploymentKey) -> str:
    return "__".join(_name_segments(key))


def route_prefix(key: DeploymentKey) -> str:
    return "/r/" + "/".join(_name_segments(key))


def _name_segments(key: DeploymentKey) -> list[str]:
    model_segments = [key.family, key.suffix, key.run_name]
    if not key.config_fingerprint:
        return model_segments
    return [*model_segments, key.config_fingerprint]


def build_application_spec(
    key: DeploymentKey,
    meta: BundleMetadata,
    requirements: ModelRequirements,
    num_replicas: int,
    tiers: list[int],
) -> dict[str, Any]:
    """Build the Ray Serve application spec that deploys a model.

    Args:
        meta: The model's bundle metadata.
        tiers: The cluster's GPU sizes in MiB, smallest first.

    Returns:
        The spec, as Ray's applications API takes it.
    """
    # working_dir carries the serve-app's own source; Ray pip-installs the
    # third-party distributions the image lacks into a per-node cached
    # virtualenv layered on the image. No pip key when there are none, so Ray
    # builds no virtualenv.
    runtime_env: dict[str, Any] = {"working_dir": meta.bundle_url}
    if meta.pip_requirements:
        runtime_env["pip"] = meta.pip_requirements
    args: dict[str, Any] = {
        "class_import_path": meta.class_import_path,
        "family": key.family,
        "suffix": key.suffix,
        "run_name": key.run_name,
        "config_fingerprint": key.config_fingerprint,
        "num_replicas": num_replicas,
        "ray_actor_options": ray_actor_options(requirements, tiers),
    }
    if requirements.models:
        args["required_apps"] = [
            app_name(
                deployment_key(model.family, model.suffix, model.run_name, model.config)
            )
            for model in requirements.models
        ]
    return {
        "name": app_name(key),
        "route_prefix": route_prefix(key),
        # Ray Serve REST requires import_path to point at an Application builder
        # (callable returning a bound node) or an already-bound node. A bare
        # Deployment class is rejected, so cortexgrid.deploy_model goes through
        # a generic builder that re-imports the user's class and binds it.
        "import_path": "cortexgrid._serve_entry:build",
        "args": args,
        "runtime_env": runtime_env,
    }


def bundle_fingerprint_in_spec(spec: dict[str, Any]) -> str:
    return bundle_fingerprint_from_url(spec["runtime_env"]["working_dir"])


def replica_count_in_spec(spec: dict[str, Any]) -> int:
    return spec["args"]["num_replicas"]
