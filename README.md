# cortexgrid

**Status**

component | unit test | docker image | integration test |
| --- | --- | --- | --- |
| cortexgrid integration | - | <!--s:build_cortexgrid_integration-->🟢 passing<!--/s--> | <!--s:test_cortexgrid_integration-->🟢 passing<!--/s--> |
| ui integration | - | <!--s:build_cortexgrid_ui_integration-->🟢 passing<!--/s--> | <!--s:test_cortexgrid_ui_integration-->🟢 passing<!--/s--> |
| cortexgrid | <!--s:test_cortexgrid-->🟢 passing<!--/s--> | - | - |
| jobs control plane | <!--s:test_jobs_control_plane-->🟢 passing<!--/s--> | <!--s:build_jobs_control_plane-->🟢 passing<!--/s--> | - |
| mlflow | - | <!--s:build_mlflow-->⚪ unknown<!--/s--> | - |
| ray | - | <!--s:build_ray-->🔴 failing<!--/s--> | - |
| arc runner | - | <!--s:build_arc_runner-->🔴 failing<!--/s--> | - |
| ui backend | <!--s:test_cortexgrid_ui_backend-->🟢 passing<!--/s--> | <!--s:build_cortexgrid_ui_backend-->🟢 passing<!--/s--> | - |
| ui frontend | <!--s:test_cortexgrid_ui_frontend-->🟢 passing<!--/s--> | <!--s:build_cortexgrid_ui_frontend-->🟢 passing<!--/s--> | - |
| k8s seed | <!--s:test_k8s_seed-->🟢 passing<!--/s--> | - | - |


> **Run any Python function on your own GPUs — no Dockerfile, no decorator, no commit.**

cortexgrid is a Python library, and the cluster it talks to, for running ML work on your own GPUs. You track experiments, run plain Python functions on the cluster, checkpoint and retry them, store files, and register and serve models, all from your script, with no Dockerfile, decorator or commit in between. The cluster runs on k3s, deployed from this repository either on your own machines or on AWS (`eu-west-2`, provisioned with Terraform); GPU workers such as a DGX Spark join it over Tailscale.

## Features

- **Async job submission** — `cortexgrid.remote(fn, *args, num_gpus=, num_cpus=, retry=)` ships a Python callable, and the code and packages it needs, to the cluster and returns a `JobFuture` immediately.
- **Blocking results** — `future.result()` (or `cortexgrid.get_job_result(job_id)`) waits for the job and hands back what the function returned, raising what it raised.
- **Experiment tracking** — `Experiment.init(name)` starts a run in an experiment; `log_metric`, `log_params`, `log_artifact` log to it in MLflow.
- **Checkpoint / resume** — `cortexgrid.checkpoint()` / `resume()` persist training state to S3/MinIO so a retried job picks up where the failed attempt left off.
- **Retries** — `retry=True` on `remote()` resubmits a job every time it fails, until you stop it.
- **Model registry and serving** — `save_model` / `import_model` / `register_model` store a model with the serve-app that fronts it; `deploy_model` serves it on Ray Serve, on the smallest GPU it fits, pausing idle models when there are more models than GPUs.
- **Storage** — `upload`, `upload_dir`, `download` against S3 (AWS) or MinIO (on-prem).
- **Secrets** — `get_secret`, `set_secret` against the head's secrets server at `$CORTEXGRID_HEAD_URL`.
- **Two deployment profiles** — the same manifests target either AWS (managed Postgres + S3) or your own machines (in-cluster Postgres + MinIO).
- **GitOps cluster bootstrap** — `./cg add head` / `./cg add worker` install k3s and seed Argo CD; the rest syncs from `k8s/`.
- **Dashboard** — `cortexgrid-ui` browses experiments, runs, jobs and their logs, models and deployments.

## Comparison to other platforms

Where cortexgrid's surface overlaps with hosted/open-source alternatives. The "Submission" column is the dimension that actually distinguishes them — callable-level (submit a function) vs script-level (lift-and-shift the whole script) vs DAG/class-based.

| Platform | Compute | Submission | Retries | Checkpoint | Tracking | Exp. UI | On-prem | OSS |
|---|---|---|---|---|---|---|---|---|
| **Cortexgrid** | Ray + jobs-control-plane | callable | `retry=` flag | `checkpoint()` / `resume()` | MLflow | `cortexgrid-ui` | yes | yes |
| **ClearML** | agents + queues | script (`execute_remotely`) | yes | manual (artifacts) | yes | yes | yes (self-host) | yes |
| **Determined AI** | yes | `Trial` class | auto | first-class | yes | yes | yes (Helm) | yes |
| **Metaflow / Outerbounds** | yes | `@step` DAG | yes | first-class | yes | yes | yes | yes (Metaflow) |
| **Anyscale** | managed Ray | callable (Ray-native) | Ray-native | via Ray Train | MLflow / W&B | lineage UI | no (cloud) | no |
| **dstack** | yes | task config | yes | manual | no | partial | yes | yes |
| **Modal** | yes | callable (`spawn`) | yes | manual (`modal.Volume`) | no | jobs only | no | no |

**Bottom line:** no platform is a 1:1 drop-in. **ClearML** has the broadest *infrastructure* overlap (queues + agents + tracking + UI + on-prem) but submits scripts, not callables — you'd restructure how work is dispatched. **Anyscale** is the closest *API* match (cortexgrid's callable submission is just Ray) but kills on-prem and isn't OSS. **Modal** has the slickest DX but covers only the compute half.

### Code differences

The same toy job — log a metric locally, submit a remote callable that logs another metric to the same experiment — looks different on each platform. The cortexgrid version is [`cortexgrid_examples/jobs/main.py`](cortexgrid_examples/jobs/main.py); below, each step side by side.

**1. Defining the remote callable.** Cortexgrid and ClearML need no decoration; Modal binds the function to an `App` + `Image`; Anyscale uses Ray's `@ray.remote`.

```python
# Cortexgrid
def job_fn():
    cortexgrid.log_metric("job_metric", 42.0)

# Modal
@app.function(secrets=[modal.Secret.from_name("mlflow")])
def job_fn(run_id: str): ...

# Anyscale (Ray)
@ray.remote(num_gpus=0)
def job_fn(tracking_uri: str, run_id: str): ...

# ClearML — no decorator; the script is the unit.
# Task.running_locally() splits the local half from the agent half.
```

**2. Submitting the job.**

| Platform | Submit | Returns |
|---|---|---|
| Cortexgrid | `cortexgrid.remote(job_fn)` | `JobFuture` |
| Modal | `job_fn.spawn(run_id)` | `FunctionCall` |
| Anyscale | `job_fn.remote(uri, run_id)` | `ObjectRef` |
| ClearML | `task.execute_remotely(queue_name="dgx")` | (enqueues, then exits the local process) |

**3. Waiting for completion.** Cortexgrid, Modal and Anyscale all block on the handle; under the hood cortexgrid polls the job's status, then reads the return value the driver recorded with the control plane. ClearML is implicit — the agent runs to completion after the local process has already exited.

```python
# Cortexgrid — block on the handle
result = job.result()             # or: cortexgrid.get_job_result(job_id)

# Modal
call.get(timeout=600)

# Anyscale
ray.get(future)

# ClearML — nothing; local side has already exited at execute_remotely()
```

**4. Experiment tracking.** Cortexgrid and ClearML have it built in: both halves of the job log to the same run/task automatically. Modal and Anyscale don't — you bring your own MLflow server and explicitly pass `run_id` (and `tracking_uri`) into the remote callable.

**5. What it actually costs to use.** The mechanism by which each platform ships your code (tarball / image / runtime env / git diff) maps to four user-visible costs:

| | Money | BYO hardware | Time from submit to running | Steps for the very first job |
|---|---|---|---|---|
| **Cortexgrid** | $0 software; you pay your own hardware | default | ~10s warm (5s control-plane poll + Ray container start) | write fn → `cortexgrid.remote(fn)`. No Dockerfile, no decorator, no commit. |
| **Modal** | per-second metered for compute + GPU; no way to use your own hardware for a discount | not supported (Modal's fleet only) | 1-2s with memory snapshots, 5-30s cold; first image build can take minutes | decorate `@app.function(image=...)`, declare the image inline (pip deps in Python), `modal run` |
| **Anyscale** | AWS/GCP bill + Anyscale management margin | cloud accounts only; true on-prem limited | sub-second on a warm cluster; minutes if a cluster must spin up | configure compute cluster + runtime env, `@ray.remote`, `ray.init("anyscale://...")` |
| **ClearML** | $0 software; you pay your own hardware | default | agent poll (~5-10s) + env recreation from pip freeze (seconds to minutes) | `Task.init()` + `task.execute_remotely()`; *commit and push* so the agent can clone the repo; install `clearml-agent` on the worker |

The asymmetry: Modal asks you to *describe* the environment (in Python). ClearML asks you to *commit* it (to git). Cortexgrid uses whatever's in your working directory at submit time — no description, no commit.

## Documentation

- [Using cortexgrid](docs/cortexgrid.md) — every library feature, with examples and an API reference
- [Deploying the cluster](docs/deployment.md) — on your own machines or on AWS
- [Design](docs/design/overview.md) — how the library and the cluster work
  - [Overview](docs/design/overview.md) — components, how they talk, profiles, secrets, security
  - [Jobs](docs/design/jobs.md) — `cortexgrid.remote`, the control plane's poll loop, retries, results, checkpoints
  - [Model serving](docs/design/model-serving.md) — the registry, deployments, placement, the model scheduler
  - [Experiment lifecycle](docs/design/experiment_lifecycle.md) — cortexgrid's records in Postgres, and what lives in MLflow and S3
  - [CI/CD](docs/design/ci-cd.md) — pull-request builds, rollout, integration tests
