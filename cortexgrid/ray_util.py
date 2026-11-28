from __future__ import annotations

from enum import Enum
from typing import Any

import requests  # type: ignore

from cortexgrid.infra import (
    get_ray_job_server_uri,
    get_ray_nodes_uri,
    get_ray_serve_applications_uri,
)
from ray.job_submission import JobSubmissionClient


class JobStatus(str, Enum):
    PENDING = "pending"  # not handed to Ray yet
    RUNNING = "running"
    FINISHED = "finished"
    FAILED = "failed"
    STOPPED = "stopped"


_ray_job_submission_client: JobSubmissionClient | None = None


def get_ray_job_submission_client() -> JobSubmissionClient:
    """Get the process's shared Ray job submission client.

    Returns:
        The client.
    """
    global _ray_job_submission_client
    if _ray_job_submission_client is None:
        _ray_job_submission_client = JobSubmissionClient(get_ray_job_server_uri())
    return _ray_job_submission_client


def get_ray_job_id_for_cortexgrid_job(
    run_id: str, job_id: str, all_ray_submission_ids: list[str] | None = None
) -> str | None:
    if all_ray_submission_ids is None:
        all_ray_submission_ids = list_ray_jobs_with_submission_id()
    prefix = ray_submission_id(run_id, job_id, None) + "-"
    attempts = [sid for sid in all_ray_submission_ids if sid.startswith(prefix)]
    return max(attempts, key=get_ray_job_attempt) if attempts else None


def get_ray_status(ray_job_id: str | None) -> str | None:
    """Read a submission's status from Ray.

    Returns:
        Ray's status name, or None when `ray_job_id` is None.
    """
    if ray_job_id is None:
        return None

    client = get_ray_job_submission_client()
    return client.get_job_status(ray_job_id).value


def get_ray_job_status(ray_job_id: str | None) -> JobStatus:
    """Read a job's status from Ray.

    Args:
        ray_job_id: The job's Ray submission id, or None if it was not submitted yet.

    Returns:
        ``PENDING`` when ``ray_job_id`` is None; otherwise ``FINISHED``, ``FAILED``
        or ``STOPPED`` as Ray reports, and ``RUNNING`` for anything else,
        including a submission Ray has not started.
    """
    ray_status = get_ray_status(ray_job_id)
    if ray_job_id is None:
        return JobStatus.PENDING
    if ray_status == "SUCCEEDED":
        return JobStatus.FINISHED
    if ray_status == "FAILED":
        return JobStatus.FAILED
    if ray_status == "STOPPED":
        return JobStatus.STOPPED
    return JobStatus.RUNNING


def get_ray_logs(ray_job_id: str | None) -> str | None:
    """Read a submission's output from Ray.

    Returns:
        Its stdout and stderr, or None when `ray_job_id` is None.
    """
    if ray_job_id is None:
        return None

    client = get_ray_job_submission_client()
    return client.get_job_logs(ray_job_id)


def get_ray_job_url(ray_job_id: str | None) -> str | None:
    """Build the Ray dashboard URL of a submission.

    Returns:
        The URL, or None when `ray_job_id` is None.
    """
    if ray_job_id is None:
        return None

    base = get_ray_job_server_uri()
    return f"{base}/#/jobs/{ray_job_id}"


def stop_ray_job(ray_job_id: str) -> None:
    """Stop a Ray submission."""
    client = get_ray_job_submission_client()
    client.stop_job(ray_job_id)


def list_ray_jobs_with_submission_id() -> list[str]:
    """List Ray's submissions.

    Returns:
        The ids of those that have one.
    """
    client = get_ray_job_submission_client()
    return [
        job.submission_id for job in client.list_jobs() if job.submission_id is not None
    ]


def ray_submission_id(run_id: str, job_id: str, attempt: int | None) -> str:
    """Build a job's Ray submission id.

    Args:
        attempt: The attempt number, or None for the prefix all attempts share.

    Returns:
        `{run_id}-{job_id}-{attempt}`, or `{run_id}-{job_id}` without an attempt.
    """
    return (
        f"{run_id}-{job_id}-{attempt}" if attempt is not None else f"{run_id}-{job_id}"
    )


def get_ray_job_attempt(ray_job_id: str | None) -> int:
    if ray_job_id is None:
        return 0
    _, sep, suffix = ray_job_id.rpartition("-")
    if not sep or not suffix.isdigit():
        raise ValueError(f"Ray submission_id has no attempt suffix: {ray_job_id!r}")
    return int(suffix)


def submit_ray_job(
    submission_id: str,
    entrypoint: str,
    runtime_env: dict,
    num_gpus: int = 0,
    num_cpus: int = 1,
) -> None:
    """Submit a job to Ray under the given submission id."""
    client = get_ray_job_submission_client()
    client.submit_job(
        submission_id=submission_id,
        entrypoint=entrypoint,
        runtime_env=runtime_env,
        entrypoint_num_gpus=num_gpus,
        entrypoint_num_cpus=num_cpus,
    )


def get_serve_details() -> dict[str, Any]:
    """Read the Serve controller's view of its applications.

    Returns:
        Ray's `ServeInstanceDetails` JSON.
    """
    response = requests.get(get_ray_serve_applications_uri(), timeout=30)
    response.raise_for_status()
    return response.json()


def get_ray_nodes() -> list[dict[str, Any]]:
    """Read the cluster's nodes from Ray's state API.

    Returns:
        One dict per node, with at least `node_id`, `node_ip`, `state`, `labels` and
            `resources_total`.
    """
    response = requests.get(get_ray_nodes_uri(), timeout=30)
    response.raise_for_status()
    return response.json()["data"]["result"]["result"]


def put_serve_applications(applications: list[dict[str, Any]]) -> None:
    """Replace the whole set of Serve applications.

    Args:
        applications: Every app that should exist; any app left out is deleted.
    """
    response = requests.put(
        get_ray_serve_applications_uri(),
        json={"applications": applications},
        timeout=60,
    )
    response.raise_for_status()
