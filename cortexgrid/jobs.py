from __future__ import annotations

import cloudpickle  # type: ignore
from dataclasses import asdict, dataclass, field
import inspect
import io
import json
import logging
from pathlib import Path
import sys
import tarfile
import tempfile
import time
import traceback
from typing import Any, Callable

from cortexgrid import s3_util, state
from cortexgrid._bundle import bundle, stage, worker_provides
from cortexgrid.ray_util import (
    JobStatus,
    get_ray_job_id_for_cortexgrid_job,
    get_ray_job_status,
)
from haikunator import Haikunator  # type: ignore
from pydantic import BaseModel, ConfigDict

log = logging.getLogger(__name__)

_JOB_POLL_INTERVAL_S = 5.0
TERMINAL_JOB_STATES = (JobStatus.FINISHED, JobStatus.FAILED, JobStatus.STOPPED)


class JobFailed(RuntimeError):
    pass


class JobResultUnavailable(RuntimeError):
    pass


@dataclass
class LifecycleEvent:
    attempt: int
    state: str
    start: str
    end: str | None = None
    ray_job_id: str | None = None
    error: str | None = None


@dataclass
class JobLifecycle:
    experiment_name: str
    run_id: str
    job_id: str
    stop_requested: bool = False  # latch: False -> True, never cleared
    retry: bool = False  # static flag set at job creation
    num_gpus: int = 0
    num_cpus: int = 1
    # static: pinned third-party requirements the worker pip-installs (the
    # bundle's distributions the Ray image does not already provide)
    pip_requirements: list[str] = field(default_factory=list)
    history: list[LifecycleEvent] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, text: str) -> "JobLifecycle":
        return cls.from_dict(json.loads(text))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "JobLifecycle":
        data = dict(data)
        data.pop("error", None)
        data["history"] = [LifecycleEvent(**e) for e in data.get("history", [])]
        return cls(**data)

    def get_ray_job_id(
        self, all_ray_submission_ids: list[str] | None = None
    ) -> str | None:
        return get_ray_job_id_for_cortexgrid_job(
            self.run_id, self.job_id, all_ray_submission_ids
        )

    def download_project_code_root(self) -> str:
        manifest = state.get("runs", self.run_id, "jobs", self.job_id, "manifest")
        if manifest is None:
            raise FileNotFoundError(
                f"manifest of job {self.job_id} not found in run {self.run_id}"
            )
        _, _, src_path = (
            manifest["code_tarball_uri"].removeprefix("s3://").partition("/")
        )
        extract_dir = Path(tempfile.mkdtemp())
        tarball_local = s3_util.download(
            src_path, local_path=str(extract_dir / "project_code_root.tar.gz")
        )
        with tarfile.open(tarball_local, "r:gz") as tar:
            tar.extractall(extract_dir)
        return str(extract_dir / "project_code_root")

    def save_to_mlflow(self) -> None:
        """Record the lifecycle with the jobs control plane."""
        log.info(
            "Saving lifecycle for job %s (stop_requested=%s)",
            self.job_id,
            self.stop_requested,
        )
        state.put("runs", self.run_id, "jobs", self.job_id, body=asdict(self))

    @classmethod
    def load_from_mlflow(cls, run_id: str, job_id: str) -> "JobLifecycle":
        record = state.get("runs", run_id, "jobs", job_id)
        if record is None:
            raise FileNotFoundError(
                f"lifecycle of job {job_id} not found in run {run_id}"
            )
        return cls.from_dict(record)


class Payload(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    experiment_name: str
    run_id: str
    job_id: str
    fn: Callable[..., Any]
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    project_code_root: str
    num_gpus: int = 0
    num_cpus: int = 1

    def save_to_mlflow(self) -> None:
        artifact_path = f"job/{self.job_id}"
        log.info(
            "Uploading payload for job %s from %s", self.job_id, self.project_code_root
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            tarball_path = Path(tmp_dir, "project_code_root.tar.gz")
            payload_bytes = cloudpickle.dumps(self)
            with tarfile.open(tarball_path, "w:gz") as tar:
                tar.add(self.project_code_root, arcname="project_code_root")
                info = tarfile.TarInfo("project_code_root/payload.pkl")
                info.size = len(payload_bytes)
                tar.addfile(info, io.BytesIO(payload_bytes))
            tarball_uri = s3_util.upload(
                str(tarball_path),
                dest_path=f"{artifact_path}/project_code_root.tar.gz",
            )
            state.put(
                "runs",
                self.run_id,
                "jobs",
                self.job_id,
                "manifest",
                body={"code_tarball_uri": tarball_uri},
            )
            log.info("Payload upload complete for job %s", self.job_id)

    @classmethod
    def load_from_mlflow(cls, run_id: str, job_id: str) -> "Payload":
        log.info("Downloading payload for job %s", job_id)
        manifest = state.get("runs", run_id, "jobs", job_id, "manifest")
        if manifest is None:
            raise FileNotFoundError(
                f"manifest of job {job_id} not found in run {run_id}"
            )
        _, _, src_path = (
            manifest["code_tarball_uri"].removeprefix("s3://").partition("/")
        )
        extract_dir = Path(tempfile.mkdtemp())
        tarball_local = s3_util.download(
            src_path, local_path=str(extract_dir / "project_code_root.tar.gz")
        )
        with tarfile.open(tarball_local, "r:gz") as tar:
            tar.extractall(extract_dir)
        project_code_root = str(extract_dir / "project_code_root")
        sys.path.insert(0, project_code_root)
        try:
            payload = cloudpickle.loads(
                Path(project_code_root, "payload.pkl").read_bytes()
            )
        finally:
            sys.path.remove(project_code_root)
        payload.project_code_root = project_code_root
        log.info(
            "Payload downloaded for job %s, project_code_root=%s",
            job_id,
            payload.project_code_root,
        )

        return payload


def _try_dumps(obj: Any) -> tuple[bytes | None, str | None]:
    try:
        return cloudpickle.dumps(obj), None
    except Exception as exc:
        return None, f"{type(obj).__name__} did not survive cloudpickle: {exc!r}"


@dataclass
class JobResult:
    experiment_name: str
    run_id: str
    job_id: str
    ok: bool
    value_pickle: bytes | None = None  # cloudpickled return value
    value_error: str | None = None  # why value_pickle is None
    exception_pickle: bytes | None = None  # cloudpickled exception, when picklable
    traceback: str | None = None  # formatted remote traceback

    @classmethod
    def from_value(cls, payload: "Payload", value: Any) -> "JobResult":
        blob, error = _try_dumps(value)
        return cls(
            experiment_name=payload.experiment_name,
            run_id=payload.run_id,
            job_id=payload.job_id,
            ok=True,
            value_pickle=blob,
            value_error=error,
        )

    @classmethod
    def from_exception(cls, payload: "Payload", exc: BaseException) -> "JobResult":
        blob, _ = _try_dumps(exc)
        return cls(
            experiment_name=payload.experiment_name,
            run_id=payload.run_id,
            job_id=payload.job_id,
            ok=False,
            exception_pickle=blob,
            traceback="".join(traceback.format_exception(exc)),
        )

    def save_to_mlflow(self) -> None:
        log.info("Recording result for job %s (ok=%s)", self.job_id, self.ok)
        state.put_bytes(
            "runs", self.run_id, "jobs", self.job_id, "result",
            body=cloudpickle.dumps(self),
        )

    @classmethod
    def load_from_mlflow(cls, run_id: str, job_id: str) -> "JobResult":
        blob = state.get_bytes("runs", run_id, "jobs", job_id, "result")
        if blob is None:
            raise FileNotFoundError(f"result of job {job_id} not found in run {run_id}")
        result = cloudpickle.loads(blob)
        if not isinstance(result, cls):
            raise TypeError(f"result of job {job_id} in run {run_id} is not a JobResult")
        return result

    def unwrap(self) -> Any:
        """Return what the job's function returned, or raise what it raised.

        Returns:
            The function's return value.
        """
        if not self.ok:
            failure = JobFailed(f"job {self.job_id} failed:\n{self.traceback}")
            remote_exc = self._unpickled_exception()
            if remote_exc is None:
                raise failure
            raise remote_exc from failure
        if self.value_pickle is None:
            raise JobResultUnavailable(
                f"job {self.job_id} finished, but its return value was not "
                f"recorded: {self.value_error}"
            )
        try:
            return cloudpickle.loads(self.value_pickle)
        except Exception as exc:
            raise JobResultUnavailable(
                f"job {self.job_id} finished, but its return value could not be "
                f"unpickled here: {exc!r}"
            ) from exc

    def _unpickled_exception(self) -> BaseException | None:
        if self.exception_pickle is None:
            return None
        try:
            exc = cloudpickle.loads(self.exception_pickle)
        except Exception:
            log.warning("Job %s: remote exception could not be unpickled", self.job_id)
            return None
        return exc if isinstance(exc, BaseException) else None


def _missing_result(
    lifecycle: JobLifecycle, ray_job_id: str | None, status: JobStatus
) -> Exception:
    error = next((e.error for e in reversed(lifecycle.history) if e.error), None)
    detail = f": {error}" if error else f" (ray job {ray_job_id}; check its logs)"
    if status == JobStatus.FINISHED:
        return JobResultUnavailable(
            f"job {lifecycle.job_id} finished but recorded no result{detail}"
        )
    return JobFailed(
        f"job {lifecycle.job_id} ended in {status.value} before its function "
        f"returned{detail}"
    )


def wait_for_job_result(run_id: str, job_id: str, timeout: float | None = None) -> Any:
    """Wait for a job to finish and return what its function returned.

    Args:
        timeout: Seconds to wait, or None to wait without a limit.

    Returns:
        The function's return value.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        lifecycle = JobLifecycle.load_from_mlflow(run_id, job_id)
        if lifecycle.retry:
            raise ValueError(
                f"job {job_id} was submitted with retry=True, which resubmits "
                "without bound; waiting on its result is not supported. Poll "
                "list_experiment_run_jobs instead."
            )
        ray_job_id = lifecycle.get_ray_job_id()
        status = get_ray_job_status(ray_job_id)
        if status in TERMINAL_JOB_STATES:
            try:
                result = JobResult.load_from_mlflow(run_id, job_id)
            except FileNotFoundError:
                raise _missing_result(lifecycle, ray_job_id, status) from None
            return result.unwrap()
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError(
                f"job {job_id} did not finish within {timeout}s "
                f"(last status={status.value})"
            )
        time.sleep(_JOB_POLL_INTERVAL_S)


@dataclass(frozen=True)
class JobFuture:
    experiment_name: str
    run_id: str
    job_id: str

    def status(self) -> JobStatus:
        """Read the job's status from Ray.

        Returns:
            ``PENDING`` until the control plane hands the job to Ray, then
            ``RUNNING`` until it finishes, fails or is stopped.
        """
        lifecycle = JobLifecycle.load_from_mlflow(self.run_id, self.job_id)
        return get_ray_job_status(lifecycle.get_ray_job_id())

    def done(self) -> bool:
        """Check whether the job is over.

        Returns:
            True once Ray reports it finished, failed or stopped.
        """
        return self.status() in TERMINAL_JOB_STATES

    def result(self, timeout: float | None = None) -> Any:
        """Wait for the job to finish and return what its function returned.

        Args:
            timeout: Seconds to wait, or None to wait without a limit.

        Returns:
            The function's return value.
        """
        return wait_for_job_result(self.run_id, self.job_id, timeout)


def schedule_remote_job(
    experiment_name: str,
    run_id: str,
    fn: Callable[..., Any],
    *args: Any,
    num_gpus: int = 0,
    num_cpus: int = 1,
    retry: bool = False,
    **kwargs: Any,
) -> JobFuture:
    """Record a job request for the control plane to run on Ray.

    Args:
        retry: Resubmit the job every time it fails, until it is stopped.

    Returns:
        A handle on the job.
    """
    job_id = Haikunator().haikunate(token_length=2, token_chars="0123456789")
    entry_file = Path(inspect.getfile(fn)).resolve()
    driver_file = Path(__file__).with_name("_ray_job_driver.py")
    desc = bundle(entry_file).merge(bundle(driver_file))
    pip_requirements = desc.pip_requirements(worker_provides())
    with tempfile.TemporaryDirectory() as tmp:
        code_root = Path(tmp, "project_code_root")
        stage(desc.local_files, code_root)
        log.info(
            "Submitting job %s (%d files, pip: %s)",
            job_id,
            len(desc.local_files),
            pip_requirements,
        )
        Payload(
            experiment_name=experiment_name,
            run_id=run_id,
            job_id=job_id,
            fn=fn,
            args=args,
            kwargs=kwargs,
            project_code_root=str(code_root),
            num_gpus=num_gpus,
            num_cpus=num_cpus,
        ).save_to_mlflow()
        JobLifecycle(
            experiment_name=experiment_name,
            run_id=run_id,
            job_id=job_id,
            retry=retry,
            num_gpus=num_gpus,
            num_cpus=num_cpus,
            pip_requirements=pip_requirements,
        ).save_to_mlflow()
    return JobFuture(experiment_name=experiment_name, run_id=run_id, job_id=job_id)


def list_experiment_run_jobs(run_id: str) -> list[JobLifecycle]:
    """List a run's jobs.

    Returns:
        Their lifecycles.
    """
    return [
        JobLifecycle.from_dict(record)
        for record in state.get("runs", run_id, "jobs") or []
    ]


def list_open_jobs() -> list[JobLifecycle]:
    """List the jobs, across all runs, that the control plane still has to act on.

    Returns:
        Their lifecycles: every job but those terminal with no retry to follow.
    """
    return [JobLifecycle.from_dict(record) for record in state.get("jobs", "open")]


def stop_experiment_run_jobs(run_id: str) -> None:
    """Request every job of a run to stop."""
    state.post("runs", run_id, "stop")
