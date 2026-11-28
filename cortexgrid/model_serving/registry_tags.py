from __future__ import annotations

import json

from cortexgrid import state
from cortexgrid.model_serving.deployment_key import DeploymentConfig
from cortexgrid.model_serving.placement import ModelRequirements
from cortexgrid.model_serving.serve_bundle import BundleMetadata


# Registry tag keys for the bundle metadata `save_model` writes and
# `deploy_model` reads back.
_CLASS_IMPORT_PATH_TAG = "class_import_path"
_BUNDLE_URL_TAG = "serve_bundle_url"
_PIP_REQUIREMENTS_TAG = "serve_pip_requirements"
_BUNDLE_FINGERPRINT_TAG = "serve_bundle_fingerprint"


def metadata_to_tags(meta: BundleMetadata) -> dict[str, str]:
    """Serialise bundle metadata to registry tags.

    Returns:
        The tags.
    """
    return {
        _CLASS_IMPORT_PATH_TAG: meta.class_import_path,
        _BUNDLE_URL_TAG: meta.bundle_url,
        _PIP_REQUIREMENTS_TAG: json.dumps(meta.pip_requirements),
        _BUNDLE_FINGERPRINT_TAG: meta.fingerprint,
    }


def metadata_from_tags(tags: dict[str, str]) -> BundleMetadata:
    """Read bundle metadata from a registry entry's tags.

    Returns:
        The metadata.
    """
    return BundleMetadata(
        bundle_url=tags[_BUNDLE_URL_TAG],
        class_import_path=tags[_CLASS_IMPORT_PATH_TAG],
        # Absent on models saved before dependencies were pip-installed.
        pip_requirements=json.loads(tags.get(_PIP_REQUIREMENTS_TAG, "[]")),
        # Absent on models saved before bundles were fingerprinted.
        fingerprint=bundle_fingerprint_from_tags(tags),
    )


def bundle_fingerprint_from_tags(tags: dict[str, str]) -> str:
    return tags.get(_BUNDLE_FINGERPRINT_TAG, "")


# Registry tag keys for the ModelRequirements.
_NUM_GPUS_TAG = "num_gpus"
_RAM_GB_TAG = "ram_gb"
_VRAM_GB_TAG = "vram_gb"
_MODELS_TAG = "models"


def has_requirement_tags(tags: dict[str, str]) -> bool:
    """Check whether requirements were ever stored on a registry entry.

    Returns:
        True if any requirement tag is present.
    """
    return any(key in tags for key in (_NUM_GPUS_TAG, _RAM_GB_TAG, _VRAM_GB_TAG))


def requirements_to_tags(requirements: ModelRequirements) -> dict[str, str]:
    """Serialise requirements to registry tags.

    Returns:
        The tags.
    """
    return {
        _NUM_GPUS_TAG: str(requirements.num_gpus),
        _RAM_GB_TAG: str(requirements.ram_gb),
        _VRAM_GB_TAG: str(requirements.vram_gb),
        **required_models_to_tags(requirements.models),
    }


def required_models_to_tags(models: list[DeploymentConfig]) -> dict[str, str]:
    return {
        _MODELS_TAG: json.dumps(
            [
                {
                    "family": model.family,
                    "suffix": model.suffix,
                    "run_name": model.run_name,
                    "num_replicas": model.num_replicas,
                    "config": model.config,
                }
                for model in models
            ]
        )
    }


def requirements_from_tags(tags: dict[str, str]) -> ModelRequirements:
    """Read requirements from a registry entry's tags.

    Returns:
        The requirements; a missing tag reads as no requirement.
    """
    return ModelRequirements(
        # float, not int: models saved before GPUs could be shared stored a
        # whole number, which parses as one.
        num_gpus=float(tags.get(_NUM_GPUS_TAG, "0")),
        ram_gb=float(tags.get(_RAM_GB_TAG, "0")),
        vram_gb=float(tags.get(_VRAM_GB_TAG, "0")),
        models=[
            DeploymentConfig(**model) for model in json.loads(tags.get(_MODELS_TAG, "[]"))
        ],
    )


def load_deploy_metadata(
    family: str, suffix: str, run_name: str
) -> tuple[BundleMetadata, ModelRequirements]:
    """Read what deploying a model needs from its registry entry.

    Returns:
        Its bundle metadata and requirements.
    """
    record = state.get("models", family, suffix, run_name)
    if record is None:
        raise ValueError(
            f"No saved model for {family}/{suffix}/{run_name}; cannot deploy."
        )
    tags = record["tags"]
    try:
        return metadata_from_tags(tags), requirements_from_tags(tags)
    except KeyError as exc:
        raise ValueError(
            f"Saved model {family}/{suffix}/{run_name} is missing the deployment "
            f"bundle tag {exc.args[0]!r}; re-save with `cortexgrid.save_model`."
        ) from exc
