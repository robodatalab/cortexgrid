from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from cortexgrid import state
from cortexgrid.checkpoint import checkpoint, resume
from cortexgrid.experiment import (
    Experiment,
    active_experiment,
    delete_experiment,
    delete_run,
    list_experiments,
)
from cortexgrid.infra import get_ray_job_server_uri
from cortexgrid.jobs import (
    schedule_remote_job,
    list_experiment_run_jobs,
    stop_experiment_run_jobs,
    wait_for_job_result,
    JobFailed,
    JobFuture,
    JobLifecycle,
    JobResult,
    JobResultUnavailable,
    LifecycleEvent,
    Payload,
)
from cortexgrid.secrets import (
    delete_secret,
    get_secret,
    list_secrets,
    set_secret,
)
from cortexgrid.mlflow_util import (
    log_metric,
    log_metrics,
    log_params,
    log_artifact,
    get_mlflow_client,
    list_run_metrics,
    get_metric_history,
    list_run_params,
    list_run_artifacts,
)
from cortexgrid.ray_util import (
    get_ray_status,
    get_ray_logs,
    get_ray_job_url,
    stop_ray_job,
    submit_ray_job,
    list_ray_jobs_with_submission_id,
    get_ray_job_status,
    get_ray_job_id_for_cortexgrid_job,
    ray_submission_id,
    get_ray_job_attempt,
    JobStatus,
)
from cortexgrid.s3_util import delete_prefix, download, get_s3_client, upload, upload_dir
from cortexgrid.model_storage import (
    IMPORTED,
    NO_WEIGHTS,
    SavedModel,
    delete_model,
    list_models,
    load_model,
    model_config,
    model_registry_status,
    set_model_config,
    set_model_requirements,
)
from cortexgrid.model_storage import import_model as _import_model_storage
from cortexgrid.model_storage import register_model as _register_model_storage
from cortexgrid.model_storage import save_model as _save_model_storage
from cortexgrid.model_serving import (
    Deployment,
    DeploymentClient,
    DeploymentConfig,
    DeploymentKey,
    ModelDeployFailed,
    ModelNotDeployed,
    ModelRequirements,
    ServingStatus,
    list_deployed_models,
    model_serving_status,
    redeploy_model,
    required_models,
    undeploy_model,
    wait_for_model_serving,
)
from cortexgrid.model_serving import deploy_model as _deploy_model_serving


def remote(
    fn: Callable[..., Any],
    *args: Any,
    num_gpus: int = 0,
    num_cpus: int = 1,
    retry: bool = False,
    **kwargs: Any,
) -> JobFuture:
    """Submit `fn(*args, **kwargs)` to run on the cluster, without waiting for it.

    Args:
        retry: Resubmit the job every time it fails, until it is stopped.

    Returns:
        A handle on the job.
    """
    experiment = Experiment.get_instance()
    return schedule_remote_job(
        experiment.experiment_name,
        experiment.run_id,
        fn,
        *args,
        num_gpus=num_gpus,
        num_cpus=num_cpus,
        retry=retry,
        **kwargs,
    )


def get_job_result(job_id: str, timeout: float | None = None) -> Any:
    """Wait for a job of the active run and return what its function returned.

    Args:
        timeout: Seconds to wait, or None to wait without a limit.

    Returns:
        The function's return value.
    """
    experiment = Experiment.get_instance()
    return wait_for_job_result(experiment.run_id, job_id, timeout)


def save_model(
    weights_dir: str | Path,
    serve_app: type,
    family: str,
    suffix: str,
    requirements: ModelRequirements | None = None,
    config: dict[str, str] | None = None,
) -> SavedModel:
    """Save weights the active run produced, with the serve-app that fronts them.

    Args:
        weights_dir: Directory of weights, stored as-is.
        serve_app: The `serve.ingress` class that serves the model.
        requirements: What one replica needs; None stores no requirement.
        config: Settings the serve-app reads with `model_config`; None stores none.

    Returns:
        The registered model, under the active run's name.
    """
    experiment = Experiment.get_instance()
    _register_required_models(requirements)
    return _save_model_storage(
        weights_dir,
        serve_app,
        suffix,
        family,
        run_id=experiment.run_id,
        run_name=experiment.run_name(),
        requirements=requirements,
        config=config,
    )


def import_model(
    source: str | Path | Callable[[], str | Path],
    serve_app: type,
    family: str,
    suffix: str,
    requirements: ModelRequirements | None = None,
    config: dict[str, str] | None = None,
) -> SavedModel:
    """Register weights produced elsewhere once, and record the active run uses them.

    Args:
        source: The weights directory, or a function returning it, called only when the
            weights still have to be uploaded.
        serve_app: The `serve.ingress` class that serves the model.
        requirements: What one replica needs; None stores no requirement.
        config: Settings the serve-app reads with `model_config`; None stores none.

    Returns:
        The registered model, under the run name `IMPORTED`.
    """
    experiment = Experiment.get_instance()
    _register_required_models(requirements)
    model = _import_model_storage(
        source, serve_app, family, suffix, requirements, config
    )
    _record_imported_model(experiment.run_id, family, suffix, model)
    return model


def register_model(
    serve_app: type,
    family: str,
    suffix: str,
    requirements: ModelRequirements | None = None,
    config: dict[str, str] | None = None,
) -> SavedModel:
    """Register a model with no weights once, and record that the active run uses it.

    Args:
        serve_app: The `serve.ingress` class that serves the model.
        requirements: What one replica needs; None stores no requirement.
        config: Settings the serve-app reads with `model_config`; None stores none.

    Returns:
        The registered model, under the run name `IMPORTED`.
    """
    experiment = Experiment.get_instance()
    _register_required_models(requirements)
    model = _register_model_storage(
        serve_app, family, suffix, requirements, config
    )
    _record_imported_model(experiment.run_id, family, suffix, model)
    return model


def deploy_model(
    family: str,
    suffix: str,
    run_name: str,
    num_replicas: int = 1,
    wait: bool = False,
    timeout: float | None = 300.0,
    config: dict[str, str] | None = None,
) -> Deployment[Any]:
    experiment = active_experiment()
    return _deploy_model_serving(
        family,
        suffix,
        run_name,
        num_replicas=num_replicas,
        wait=wait,
        timeout=timeout,
        config=config,
        experiment_name="" if experiment is None else experiment.experiment_name,
    )


def _register_required_models(requirements: ModelRequirements | None) -> None:
    for model in [] if requirements is None else requirements.models:
        if model.serve_app is None:
            continue
        if model.source is None:
            register_model(model.serve_app, model.family, model.suffix)
        else:
            import_model(model.source, model.serve_app, model.family, model.suffix)


def _record_imported_model(
    run_id: str, family: str, suffix: str, model: SavedModel
) -> None:
    state.put(
        "runs",
        run_id,
        "imported-models",
        family,
        suffix,
        body={"created_at": model.created_at},
    )


__all__ = [
    "Experiment",
    "delete_experiment",
    "delete_run",
    # Ray / jobs
    "remote",
    "get_job_result",
    "wait_for_job_result",
    "get_ray_job_status",
    "get_ray_job_id_for_cortexgrid_job",
    "list_experiment_run_jobs",
    "stop_experiment_run_jobs",
    "JobStatus",
    "JobFailed",
    "JobFuture",
    "JobLifecycle",
    "JobResult",
    "JobResultUnavailable",
    "LifecycleEvent",
    "Payload",
    "get_ray_status",
    "get_ray_logs",
    "get_ray_job_url",
    "stop_ray_job",
    "submit_ray_job",
    "get_ray_job_server_uri",
    "list_ray_jobs_with_submission_id",
    "ray_submission_id",
    "get_ray_job_attempt",
    # MLflow
    "log_metric",
    "log_metrics",
    "log_params",
    "log_artifact",
    "get_mlflow_client",
    "list_run_metrics",
    "get_metric_history",
    "list_run_params",
    "list_run_artifacts",
    "list_experiments",
    # Checkpointing
    "checkpoint",
    "resume",
    # S3
    "upload",
    "upload_dir",
    "download",
    "get_s3_client",
    "delete_prefix",
    # Secrets
    "get_secret",
    "set_secret",
    "list_secrets",
    "delete_secret",
    # Model registry
    "IMPORTED",
    "NO_WEIGHTS",
    "SavedModel",
    "save_model",
    "import_model",
    "register_model",
    "load_model",
    "list_models",
    "model_registry_status",
    "ModelRequirements",
    "set_model_requirements",
    "model_config",
    "set_model_config",
    "delete_model",
    # Model serving
    "Deployment",
    "DeploymentClient",
    "DeploymentConfig",
    "DeploymentKey",
    "ModelDeployFailed",
    "ModelNotDeployed",
    "ServingStatus",
    "deploy_model",
    "redeploy_model",
    "required_models",
    "wait_for_model_serving",
    "model_serving_status",
    "undeploy_model",
    "list_deployed_models",
]

# trigger: 315-trigger-tests-2026-05-16
