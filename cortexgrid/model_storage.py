from __future__ import annotations

import fcntl
import json
import os
import shutil
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from typing import Any, Callable

from cortexgrid import s3_util, state
from cortexgrid.infra import get_s3_bucket
from cortexgrid.model_serving import (
    DeploymentKey,
    ModelRequirements,
    build_bundle,
    bundle_class,
    bundle_fingerprint_from_tags,
    deployment_config,
    has_requirement_tags,
    metadata_from_tags,
    metadata_to_tags,
    required_models_to_tags,
    requirements_from_tags,
    requirements_to_tags,
    upload_bundle,
)


# Registry tag holding the registry lifecycle phase, and its values. This is a separate lifecycle from serving (Ray Serve); see
# cortexgrid.model_serving for that vocabulary.
_LIFECYCLE_TAG = "lifecycle"
_PHASE_UPLOADING = "uploading"
_PHASE_READY = "ready"
_PHASE_UPLOAD_FAILED = "upload_failed"
_PHASE_BROKEN = "broken"

# Registry tag holding the model's config: whatever settings its
# serve-app needs that are not the weights (a provider's model id, an endpoint,
# the name of a secret to read). cortexgrid never interprets it - it is the
# serve-app's own vocabulary, stored next to the model so the app reads it at
# construction instead of being redeployed to change a setting.
#
# One JSON object in one tag, not a tag per key: the keys are the serve-app's
# to choose, and the whole mapping is replaced in a single write, so removing
# a key needs no tag deletion.
_CONFIG_TAG = "config"


# An upload still marked "uploading" this long after the version was created is
# treated as broken: the version is created before the weights are resolved
# (for `import_model`, before its download), so creation_timestamp is the
# start of the whole upload, and a process that dies mid-way never flips the
# tag to "ready"/"upload_failed". Expiry is
# derived lazily on read (see `_phase_for`); nothing is written back.
_UPLOAD_DEADLINE = timedelta(hours=3)

# run_name under which `import_model` registers a model: imported weights belong
# to no run, so they share one fixed key and outlive the run that imported
# them. Run names are haikunator "word-word-NN", so no run can take this name.
IMPORTED = "imported"

# Registry source of a model registered with no weights of its own: nothing
# was staged, so there is no blob to point at. Spelled as a URI rather than left
# blank so every reader - `load_model`, the dashboard's storage field - sees
# why there is no path instead of an empty one.
NO_WEIGHTS = "cortexgrid://no-weights"

_MODEL_CACHE_DIR_ENV = "CORTEXGRID_MODEL_CACHE_DIR"
_DEFAULT_MODEL_CACHE_DIR = Path.home() / ".cache" / "cortexgrid" / "models"


@dataclass
class SavedModel:
    family: str
    suffix: str
    run_name: str
    created_at: str
    # Where the weights live, or NO_WEIGHTS for a model registered without any.
    data_blob_path: str
    # Size of the weights; 0 for a model registered without any.
    size_bytes: int
    # Registry lifecycle phase: "uploading" while save_model streams the weights
    # and serve bundle to storage, "ready" once that finishes, "upload_failed"
    # if it errored, "broken" if an upload has stayed in progress past
    # _UPLOAD_DEADLINE (writer presumed dead). Versions written before this tag
    # existed report "ready".
    phase: str
    # Hardware one replica needs; defaults for versions stored without it.
    requirements: ModelRequirements
    bundle_fingerprint: str
    # Free-form settings the serve-app reads at construction; empty for
    # versions stored without any.
    config: dict[str, str] = field(default_factory=dict)

    @property
    def has_weights(self) -> bool:
        """Check whether the model has weights of its own.

        Returns:
            False for a model registered with `register_model`.
        """
        return self.data_blob_path != NO_WEIGHTS


def _phase_for(version: Any) -> str:
    phase = version.tags.get(_LIFECYCLE_TAG, _PHASE_READY)
    if phase != _PHASE_UPLOADING:
        return phase
    started = datetime.fromtimestamp(
        version.creation_timestamp / 1000, tz=timezone.utc
    )
    if datetime.now(timezone.utc) - started > _UPLOAD_DEADLINE:
        return _PHASE_BROKEN
    return phase


def _config_to_tag(config: dict[str, str]) -> str:
    for key, value in config.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError(
                f"Model config must map strings to strings: {key!r}: {value!r}"
            )
        if not key.strip():
            raise ValueError("Model config keys cannot be blank")
    return json.dumps(config)


def _config_from_tags(tags: dict[str, str]) -> dict[str, str]:
    return json.loads(tags.get(_CONFIG_TAG, "{}"))


def _to_saved_model(version: Any) -> SavedModel:
    return SavedModel(
        family=version.tags["family"],
        suffix=version.tags["suffix"],
        run_name=version.tags["run_name"],
        created_at=datetime.fromtimestamp(
            version.creation_timestamp / 1000, tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ"),
        data_blob_path=version.source,
        size_bytes=int(version.tags.get("size_bytes", "0")),
        phase=_phase_for(version),
        requirements=requirements_from_tags(version.tags),
        bundle_fingerprint=bundle_fingerprint_from_tags(version.tags),
        config=_config_from_tags(version.tags),
    )


def _dir_size_bytes(local_dir: str | Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(local_dir):
        for filename in files:
            total += os.path.getsize(os.path.join(root, filename))
    return total


@dataclass
class _ModelVersion:
    tags: dict[str, str]
    source: str
    run_id: str | None
    creation_timestamp: int  # ms since the epoch


def _get_version(family: str, suffix: str, run_name: str) -> _ModelVersion | None:
    record = state.get("models", family, suffix, run_name)
    return None if record is None else _ModelVersion(**record)


def _set_tags(family: str, suffix: str, run_name: str, tags: dict[str, str]) -> bool:
    return state.patch("models", family, suffix, run_name, "tags", body=tags)


def _download_s3_uri(uri: str, dest_dir: str | Path | None) -> Path:
    bucket, _, key_prefix = uri.removeprefix("s3://").partition("/")
    dest = Path(dest_dir) if dest_dir else Path(tempfile.mkdtemp())
    client = s3_util.get_s3_client()
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=key_prefix):
        for obj in page.get("Contents", []):
            rel = obj["Key"][len(key_prefix) :]
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            client.download_file(bucket, obj["Key"], str(target))
    return dest


def _model_cache_dir() -> Path:
    return Path(os.environ.get(_MODEL_CACHE_DIR_ENV, _DEFAULT_MODEL_CACHE_DIR))


def _load_imported_weights(uri: str, family: str, suffix: str) -> Path:
    cached = _model_cache_dir() / family / suffix
    cached.parent.mkdir(parents=True, exist_ok=True)
    with open(cached.with_name(f"{suffix}.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not cached.is_dir():
            partial = cached.with_name(f"{suffix}.partial")
            shutil.rmtree(partial, ignore_errors=True)
            _download_s3_uri(uri, partial)
            partial.rename(cached)
    return cached


def save_model(
    weights_dir: str | Path,
    serve_app: type,
    suffix: str,
    family: str,
    run_id: str,
    run_name: str,
    requirements: ModelRequirements | None = None,
    config: dict[str, str] | None = None,
) -> SavedModel:
    """Upload a weights directory and register it with the serve-app that fronts it.

    Args:
        weights_dir: Directory of weights, stored as-is.
        serve_app: The `serve.ingress` class that serves the model.
        run_id: The run the model is saved under.
        run_name: That run's name, which keys the model.
        requirements: What one replica needs; None stores no requirement.
        config: Settings the serve-app reads with `model_config`; None stores none.

    Returns:
        The registered model.
    """
    return _upload_model(
        weights_dir,
        serve_app,
        suffix,
        family,
        run_id,
        run_name,
        requirements,
        config,
    )


def import_model(
    source: str | Path | Callable[[], str | Path],
    serve_app: type,
    family: str,
    suffix: str,
    requirements: ModelRequirements | None = None,
    config: dict[str, str] | None = None,
) -> SavedModel:
    """Register weights produced elsewhere under `(family, suffix, IMPORTED)`, once.

    Args:
        source: The weights directory, or a function returning it, called only when the
            weights still have to be uploaded.
        serve_app: The `serve.ingress` class that serves the model.
        requirements: What one replica needs; stored only if the model has none yet.
        config: Settings for `model_config`; stored only if the model has none yet.

    Returns:
        The registered model, re-bundled if `serve_app`'s code changed.
    """
    return _register_imported(
        source, serve_app, family, suffix, requirements, config
    )


def register_model(
    serve_app: type,
    family: str,
    suffix: str,
    requirements: ModelRequirements | None = None,
    config: dict[str, str] | None = None,
) -> SavedModel:
    """Register a model with no weights under `(family, suffix, IMPORTED)`, once.

    Args:
        serve_app: The `serve.ingress` class that serves the model.
        requirements: What one replica needs; stored only if the model has none yet.
        config: Settings for `model_config`; stored only if the model has none yet.

    Returns:
        The registered model, re-bundled if `serve_app`'s code changed.
    """
    return _register_imported(
        None, serve_app, family, suffix, requirements, config
    )


def _register_imported(
    weights: str | Path | Callable[[], str | Path] | None,
    serve_app: type,
    family: str,
    suffix: str,
    requirements: ModelRequirements | None,
    config: dict[str, str] | None,
) -> SavedModel:
    existing = model_registry_status(family, suffix, IMPORTED)
    if existing is not None:
        if existing.phase == _PHASE_READY:
            _refresh_bundle(serve_app, family, suffix)
            if requirements is not None:
                existing.requirements = _set_missing_requirements(
                    family, suffix, requirements
                )
            if config is not None:
                existing.config = _set_missing_config(family, suffix, config)
            return existing
        if existing.phase == _PHASE_UPLOADING:
            raise RuntimeError(
                f"Model {family}/{suffix}/{IMPORTED} is being imported by "
                "another process"
            )
        delete_model(family, suffix, IMPORTED)
    return _upload_model(
        weights, serve_app, suffix, family, None, IMPORTED, requirements, config
    )


def _refresh_bundle(serve_app: type, family: str, suffix: str) -> None:
    version = _get_version(family, suffix, IMPORTED)
    serve_bundle = build_bundle(serve_app)
    if metadata_from_tags(version.tags).fingerprint == serve_bundle.fingerprint:
        return
    meta = upload_bundle(serve_bundle, family, suffix, IMPORTED)
    _set_tags(family, suffix, IMPORTED, metadata_to_tags(meta))


def _set_missing_requirements(
    family: str, suffix: str, requirements: ModelRequirements
) -> ModelRequirements:
    version = _get_version(family, suffix, IMPORTED)
    if has_requirement_tags(version.tags):
        _set_tags(family, suffix, IMPORTED, required_models_to_tags(requirements.models))
        return replace(requirements_from_tags(version.tags), models=requirements.models)
    _set_tags(family, suffix, IMPORTED, requirements_to_tags(requirements))
    return requirements


def _set_missing_config(
    family: str, suffix: str, config: dict[str, str]
) -> dict[str, str]:
    version = _get_version(family, suffix, IMPORTED)
    if _CONFIG_TAG in version.tags:
        return _config_from_tags(version.tags)
    _set_tags(family, suffix, IMPORTED, {_CONFIG_TAG: _config_to_tag(config)})
    return config


def _upload_model(
    weights: str | Path | Callable[[], str | Path] | None,
    serve_app: type,
    suffix: str,
    family: str,
    run_id: str | None,
    run_name: str,
    requirements: ModelRequirements | None,
    config: dict[str, str] | None,
) -> SavedModel:
    prefix = f"models/{run_name}/{family}/{suffix}"
    source = (
        NO_WEIGHTS
        if weights is None
        else f"s3://{get_s3_bucket()}/{prefix}/weights/"
    )
    # Register the entry up front in the "uploading" phase, before `weights`
    # is resolved: the dashboard surfaces the model while it is still being
    # fetched and uploaded, and a concurrent `import_model` sees the import in
    # flight for the whole download instead of starting one of its own. The
    # size is stamped once the directory exists; the bundle tags and the flip
    # to "ready" happen only after the upload lands. A weights-less
    # registration has only its bundle to upload, and passes through the same
    # phases. No requirements and no
    # config leave their tags unset, so a later `import_model` can still store
    # them. An entry already under the key is replaced: saving twice in one
    # run leaves the second save.
    state.put(
        "models",
        family,
        suffix,
        run_name,
        body={
            "run_id": run_id,
            "source": source,
            "tags": {
                "family": family,
                "suffix": suffix,
                "run_name": run_name,
                _LIFECYCLE_TAG: _PHASE_UPLOADING,
                **(requirements_to_tags(requirements) if requirements is not None else {}),
                **({_CONFIG_TAG: _config_to_tag(config)} if config is not None else {}),
            },
        },
    )
    try:
        if weights is not None:
            weights_dir = weights() if callable(weights) else weights
            _set_tags(
                family, suffix, run_name, {"size_bytes": str(_dir_size_bytes(weights_dir))}
            )
            s3_util.upload_dir(str(weights_dir), dest_path=f"{prefix}/weights")
        bundle_meta = bundle_class(serve_app, family, suffix, run_name)
        # One write, so the entry reads "ready" only with its bundle tags in place.
        _set_tags(
            family,
            suffix,
            run_name,
            {**metadata_to_tags(bundle_meta), _LIFECYCLE_TAG: _PHASE_READY},
        )
    except Exception:
        _set_tags(family, suffix, run_name, {_LIFECYCLE_TAG: _PHASE_UPLOAD_FAILED})
        raise
    return _to_saved_model(_get_version(family, suffix, run_name))


def load_model(family: str, suffix: str, run_name: str) -> Path:
    """Download a model's weights.

    Returns:
        A local directory holding them, which the caller owns.
    """
    version = _get_version(family, suffix, run_name)
    if version is None or not version.source:
        raise ValueError(f"No model {family}/{suffix}/{run_name}")
    if version.source == NO_WEIGHTS:
        raise ValueError(
            f"Model {family}/{suffix}/{run_name} was registered without "
            "weights; there is nothing to load"
        )
    if run_name == IMPORTED:
        return _load_imported_weights(version.source, family, suffix)
    return _download_s3_uri(version.source, None)


def list_models() -> list[SavedModel]:
    """List every registry entry, whatever its phase.

    Returns:
        One `SavedModel` per entry.
    """
    return [_to_saved_model(_ModelVersion(**record)) for record in state.get("models")]


def model_registry_status(
    family: str, suffix: str, run_name: str
) -> SavedModel | None:
    """Read a model's registry entry.

    Returns:
        Its `SavedModel`, whose `phase` is `uploading`, `ready`, `upload_failed` or
            `broken`; None if it was never registered.
    """
    version = _get_version(family, suffix, run_name)
    return _to_saved_model(version) if version is not None else None


def set_model_requirements(
    family: str, suffix: str, run_name: str, requirements: ModelRequirements
) -> None:
    """Replace a model's hardware requirements, from its next deploy on."""
    if not _set_tags(family, suffix, run_name, requirements_to_tags(requirements)):
        raise ValueError(f"No model {family}/{suffix}/{run_name}")


def model_config(deployment: DeploymentKey) -> dict[str, str]:
    """Read the config a deployment's replicas run with.

    Returns:
        The model's config, with the deployment's own laid over it.
    """
    family, suffix, run_name = deployment.family, deployment.suffix, deployment.run_name
    version = _get_version(family, suffix, run_name)
    if version is None:
        raise ValueError(f"No model {family}/{suffix}/{run_name}")
    return {**_config_from_tags(version.tags), **deployment_config(deployment)}


def set_model_config(
    family: str, suffix: str, run_name: str, config: dict[str, str]
) -> None:
    """Replace a model's whole config, from its next deploy on."""
    if not _set_tags(family, suffix, run_name, {_CONFIG_TAG: _config_to_tag(config)}):
        raise ValueError(f"No model {family}/{suffix}/{run_name}")


def delete_model(family: str, suffix: str, run_name: str) -> None:
    """Delete a model's registry entry, weights and serve bundles."""
    state.delete("models", family, suffix, run_name)
    s3_util.delete_prefix(f"models/{run_name}/{family}/{suffix}/")
    s3_util.delete_prefix(f"serve-bundles/{run_name}/{family}__{suffix}")


def delete_models_for_run(run_id: str) -> None:
    """Delete every model a run saved, with its weights and serve bundles."""
    run_name = state.get("runs", run_id)["run_name"]
    state.delete("models", params={"run_id": run_id})
    s3_util.delete_prefix(f"models/{run_name}/")
    s3_util.delete_prefix(f"serve-bundles/{run_name}/")
