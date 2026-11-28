[Home](../../README.md) · [Using cortexgrid](../cortexgrid.md) · [Deploying](../deployment.md) · Design: [Overview](overview.md) · **Jobs** · [Model serving](model-serving.md) · [Experiment lifecycle](experiment_lifecycle.md) · [CI/CD](ci-cd.md)

# Remote jobs

`cortexgrid.remote(fn, *args, ...)` runs `fn(*args)` on the cluster. The caller only records a job request; the jobs control plane turns it into a Ray job, and Ray runs it. The caller never connects to Ray.

```
caller                         jobs control plane                     Ray worker
──────                         ──────────────────                     ──────────
remote(fn, *args)
 ├ bundle fn's code + deps
 ├ upload code + pickled call ─▶ S3 job/<job_id>/project_code_root.tar.gz
 ├ PUT manifest, lifecycle ────▶ Postgres
 └ return JobFuture
                               poll loop, every 5 s:
                                ├ open jobs ⨝ Ray submissions
                                ├ record any state change
                                └ submit / retry / stop ──────────────▶ python -m cortexgrid._ray_job_driver
                                                                         ├ Experiment.from_experiment(...)
                                                                         ├ fn(*args)
                                                         Postgres ◀──────└ record JobResult
future.result()
 └ poll status until terminal, read JobResult, return or raise
```

## Submission

[`schedule_remote_job`](../../cortexgrid/jobs.py) in the caller's process:

1. Names the job with a generated id (`word-word-NN`).
2. Bundles the code `fn` needs: [`bundle`](../../cortexgrid/_bundle.py) of `fn`'s source file, merged with the bundle of the driver (`_ray_job_driver.py`).
3. Stages the bundle's local files into a temporary `project_code_root`, and writes a `Payload` (the function, its arguments, the run it belongs to and its resources, cloudpickled) next to them as `payload.pkl`. The whole directory is uploaded as one tarball to `job/<job_id>/project_code_root.tar.gz`, and its URI is recorded as the job's manifest.
4. Records the job's `JobLifecycle`: identity, `retry`, `num_gpus`, `num_cpus`, the pinned pip requirements, the `stop_requested` latch and an empty history.

It returns a `JobFuture` holding the job's identity. Nothing has reached Ray yet.

### What a bundle contains

`bundle(entry)` walks the import graph from the entry file, resolving each import the way the interpreter does (via `sys.path`):

| Import | Shipped as |
|---|---|
| The standard library | Nothing: it ships with the interpreter |
| Your own modules (anything outside site-packages / dist-packages) | Source, staged at its import path |
| Third-party packages | The installed distribution that owns the file, pinned to its installed version (`tqdm==4.67.3`), for Ray to pip-install |
| A file in site-packages no installed distribution owns | `UnownedDependencyError` |

Distributions the worker image already has are left out of the pip list: `worker_provides()` is the dependency closure of `_WORKER_BAKED`, the packages baked into the Ray image (torch and its CUDA stack, ray, mlflow, ...). `_WORKER_BAKED` in `_bundle.py` and [k8s/docker/ray/Dockerfile](../../k8s/docker/ray/Dockerfile) must list the same packages. Ray installs the rest into a virtualenv layered on the image and cached per node, so a job with the same requirements installs nothing the second time.

The same bundler ships serve-apps (see [model-serving.md](model-serving.md#code-delivery)).

## The control plane's poll loop

The control plane ([jobs_control_plane/server.py](../../jobs_control_plane/server.py)) is one process: the state API served by uvicorn, and the poll loop in a thread, which reaches the API through the library like any other client. Every `CORTEXGRID_POLL_INTERVAL` seconds (5 by default) it:

1. Reads the **open** jobs: those not yet done for good, which the database keeps as a generated `done` column with a partial index, so a cycle costs what the live jobs cost.
2. Lists Ray's submissions once, and pairs each job with its latest attempt. Submission ids are `{run_id}-{job_id}-{attempt}`, so each retry gets a fresh id.
3. Appends an event to the job's history when its observed (attempt, state) changed.
4. Acts on each job:

| Observed | Action |
|---|---|
| `stop_requested`, with a Ray attempt | Stop the attempt |
| No Ray attempt yet (`PENDING`) | Submit attempt 0 |
| `FAILED` and `retry` | Submit the next attempt |
| Anything else | Nothing |

5. Refreshes the deployment records from one read of the Ray Serve controller (see [experiment_lifecycle.md](experiment_lifecycle.md#deployments)); a controller that cannot be read does not hold up the jobs.
6. Touches a heartbeat file, which the pod's liveness probe watches.

Execution state is never stored as the truth: Ray is. The history is an observation log for the dashboard. When Ray's job store is lost (a Ray head restart), the last state Ray reported stands, and a job that was pending or running when it was lost counts as failed, so a `retry` job is resubmitted.

### Submitting to Ray

Submission runs in a process pool (`CORTEXGRID_STARTER_WORKERS`, 4 by default), so a large download cannot stall the loop. A worker:

1. Reloads the lifecycle and skips the job if a stop was requested meanwhile.
2. Downloads and unpacks the job's tarball.
3. Submits it through the Ray dashboard with `working_dir` set to the unpacked code, `pip` set to the job's requirements (left out when there are none), the job's `num_gpus` / `num_cpus`, and the entrypoint `python -m cortexgrid._ray_job_driver payload.pkl`.

If submission fails, the worker submits `exit 1` under the same submission id, so Ray reports the attempt `FAILED` (and a `retry` job is retried), and the error is recorded on the job's history.

## On the worker

[`_ray_job_driver`](../../cortexgrid/_ray_job_driver.py) loads the payload, sets the current job id (which scopes checkpoints), attaches to the submitting run with `Experiment.from_experiment`, and calls the function. Everything the function logs therefore lands in the submitting script's run.

The driver records the outcome as a `JobResult` with the control plane: the return value and the exception are cloudpickled separately from the envelope, so a value that cannot be pickled costs only itself, and a formatted traceback is kept either way. Recording is best effort: a job that ran is never failed because its result could not be stored. An exception is re-raised after recording, so Ray marks the attempt `FAILED`.

## Waiting for a result

`JobFuture.result()` and `get_job_result()` call `wait_for_job_result`, which polls the job's Ray status until it is terminal and then reads its `JobResult`:

| Found | Raised or returned |
|---|---|
| A value | The value |
| An exception | The exception, with a `JobFailed` carrying the remote traceback as its cause |
| An exception that could not be pickled or unpickled | `JobFailed`, carrying the remote traceback |
| A value that could not be pickled or unpickled | `JobResultUnavailable` |
| No result, and Ray reports the job failed or stopped | `JobFailed`, with the submission error from the history if there is one |
| No result, and Ray reports the job finished (recording failed) | `JobResultUnavailable` |

A `retry=True` job raises `ValueError` at once: retries are unbounded, so the wait would have no end. `JobFuture.status()` derives a `JobStatus` from Ray on every call. `PENDING` means the control plane has not handed the job to Ray yet; a job Ray has accepted but not started yet reads `RUNNING`.

## Stopping

`stop_experiment_run_jobs(run_id)` is one `POST /runs/{run_id}/stop`, which sets the `stop_requested` latch on every job of the run. It never touches Ray. The next poll cycle stops any attempt that reached Ray, and a submission worker that has not handed the job to Ray yet sees the latch and skips it. The latch only ever sets, so a poll cycle racing with the stop cannot undo it.

## Checkpoints

A checkpoint is keyed by the job id, which stays the same across retries; outside a job it is the run's `global` checkpoint. On exit, `checkpoint()` cloudpickles each attribute to `checkpoint/<job_id>/<name>.pkl` in storage, then records a manifest of their URIs under the run. `resume()` reads the manifest and downloads the attributes, returning `None` when there is no manifest or an attribute fails to load. An unreachable control plane raises rather than reading as "no checkpoint", which would restart a retried job from scratch.

## Deleting a run

`delete_run` sets the stop latch first, so the control plane stops starting new attempts of `retry` jobs, then stops every Ray attempt of the run's jobs, deletes their `job/<job_id>/` storage and the run's models, soft-deletes the MLflow run, and deletes the run's record, which takes its jobs, results and checkpoint manifests with it. `delete_experiment` does that for every run, then deletes the experiment.
