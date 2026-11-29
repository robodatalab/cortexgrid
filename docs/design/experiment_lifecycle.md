[Home](../../README.md) · [Using cortexgrid](../cortexgrid.md) · [Deploying](../deployment.md) · Design: [Overview](overview.md) · [Jobs](jobs.md) · [Model serving](model-serving.md) · **Experiment lifecycle** · [CI/CD](ci-cd.md)

# Experiment lifecycle

Everything cortexgrid is responsible for (experiments, runs, jobs, checkpoints, the model registry, deployments) is a record in the `cortexgrid` Postgres database. Only the jobs control plane touches the database; everyone else reads and writes the records through its HTTP API. Blobs live in object storage, and MLflow only displays metrics.

```
laptop / Ray driver / Serve replica / UI backend
        │  cortexgrid, via cortexgrid/state.py: one keep-alive HTTP session
        ▼
jobs-control-plane pod, one process ───────────────────────────┐
  uvicorn: jobs_control_plane/api.py   (state API, :8000)      │
  thread:  poll loop (server.py), a client of the API like any │
  jobs_control_plane/db.py: psycopg connection pool            │
        ▼                                                      │
Postgres (in-cluster on-prem, RDS on AWS): database cortexgrid ◀┘
```

- Only the control plane holds `CORTEXGRID_DB_URI`. Clients use `JOBS_CONTROL_PLANE_URI` (NodePort 30700 on the head's Tailscale IP), which the library caches per process.
- Postgres runs next to the control plane on the head, so each record lookup is one indexed query a few milliseconds away. A no-op `import_model`, `register_model` or `deploy_model` is a few such round trips: no MLflow, no Ray and no secrets-server call.

## Where things live

| Data | Where |
|---|---|
| Experiments, runs, job lifecycles, job manifests, job results, checkpoint manifests, registry entries, run → imported model links, deployments | `cortexgrid` database |
| Job code and payload tarballs, checkpoint attributes, model weights, serve bundles, user files | Object storage (S3 or SeaweedFS) |
| Metrics, params, logged artifacts of each run | MLflow (its own `mlflow` database and the `mlflow-artifacts` storage) |

Each experiment and run maps onto an MLflow experiment and run, which exist only so MLflow can show the metrics. The run id is MLflow's.

| Table | Keyed by | Holds |
|---|---|---|
| `experiments` | name | The MLflow experiment id it maps to |
| `runs` | MLflow run id | Run name, experiment |
| `jobs` | run, job id | `JobLifecycle`: resources, pip requirements, `retry`, `stop_requested`, history; a generated `done` column |
| `job_manifests` | run, job id | URI of the job's code tarball |
| `job_results` | run, job id | The pickled `JobResult` |
| `checkpoints` | run, prefix | URIs of the checkpoint's attributes |
| `models` | family, suffix, run name | Registry entry: weights location, phase, size, and tags (requirements, config, bundle URL, import path, pip requirements, bundle fingerprint, required models) as one JSON object |
| `run_imported_models` | run, family, suffix | Which imported model a run used |
| `deployments` | family, suffix, run name, config fingerprint | The config, the Serve spec PUT, the URL, the GPU tiers it was placed against, and the phase, message and replica placements last observed |

Deleting a run cascades to everything under it.

## Where it is implemented

| Piece | File |
|---|---|
| Schema | [k8s/charts/cortexgrid/files/postgres/cortexgrid_schema.sql](../../k8s/charts/cortexgrid/files/postgres/cortexgrid_schema.sql) |
| SQL | [jobs_control_plane/db.py](../../jobs_control_plane/db.py) |
| State API | [jobs_control_plane/api.py](../../jobs_control_plane/api.py) |
| Poll loop and server | [jobs_control_plane/server.py](../../jobs_control_plane/server.py) |
| Client | [cortexgrid/state.py](../../cortexgrid/state.py) |
| Database creation | On-prem: the chart's `notes_init.yaml` Job creates the `notes` and `cortexgrid` databases and applies their schemas; AWS: `terraform/platform/rds/cortexgrid.tf` |
| Test fake | `FakeState` in [tests/fakes.py](../../tests/fakes.py): the API's semantics in memory, installed over `cortexgrid.state` |

The names `JobLifecycle.save_to_mlflow` / `load_from_mlflow` (and the same on `Payload` and `JobResult`) are historical: they write and read the control plane's records.

## State API

Internal: `cortexgrid/state.py` is its only client. JSON bodies unless noted. A missing record is a 404, and so is a write under a run cortexgrid has no record of.

| Method | Path | |
|---|---|---|
| PUT / GET / DELETE | `/experiments/{name}` | PUT inserts if absent and returns the stored record, so concurrent inits agree |
| GET | `/experiments` | |
| PUT / GET / DELETE | `/runs/{run_id}` | DELETE cascades |
| GET | `/runs?experiment_name=&run_name=` | |
| POST | `/runs/{run_id}/stop` | Sets `stop_requested` on every job of the run |
| PUT | `/runs/{run_id}/imported-models/{family}/{suffix}` | |
| GET | `/runs/{run_id}/jobs` | |
| PUT / GET | `/runs/{run_id}/jobs/{job_id}` | The lifecycle |
| GET | `/jobs/open` | Every job not done for good, across runs |
| PUT / GET | `/runs/{run_id}/jobs/{job_id}/manifest` | |
| PUT / GET (octet-stream) | `/runs/{run_id}/jobs/{job_id}/result` | |
| PUT / GET | `/runs/{run_id}/checkpoints/{prefix:path}` | |
| GET / DELETE | `/models?run_id=` | |
| PUT / GET / DELETE | `/models/{family}/{suffix}/{run_name}` | |
| PATCH | `/models/{family}/{suffix}/{run_name}/tags` | Several tags at once |
| GET | `/deployments` | |
| PUT / GET / PATCH / DELETE | `/deployments/{family}/{suffix}/{run_name}?config_fingerprint=` | PATCH records an observation; no `config_fingerprint` means the deployment without config |
| GET | `/health` | |

## Experiments

`Experiment.init(name)` looks up the experiment's record. Only when there is none does it create an MLflow experiment, under the plain name if MLflow allows it and otherwise under `<name>__<8 hex>`, because MLflow never frees a deleted experiment's name. The mapping is recorded insert-if-absent, so a concurrent init of the same name uses the winner's MLflow experiment. `delete_experiment` soft-deletes the MLflow experiment and drops cortexgrid's record.

## Deployments

A deployment is keyed by a `DeploymentKey`: the model's `(family, suffix, run_name)` plus a fingerprint of the config it was deployed with, empty for none, so one model can have a deployment per config.

- `deploy_model` reads the deployment's record first. When it shows the app live (running, deploying, not started or unhealthy) and the spec rebuilt against the GPU tiers stored with the record equals the stored spec, it returns from the record without calling Ray. Otherwise it reads fresh GPU tiers, clears a failed app, PUTs the spec unless Ray already has it, and writes the record before waiting for the app, so a replica starting up can read its config from it.
- `undeploy_model` PUTs the remaining apps and deletes the record.
- `list_deployed_models`, `model_serving_status` and `model_replica_placements` read the records, so they are at most one poll cycle (5 s) old. `wait_for_model_serving` and `model_serving_messages` ask Ray live.
- `observe_deployments` runs on every poll cycle: it reads the Serve controller once and patches each record whose phase, message or placements changed. A vanished app reads as `not_deployed`, which listings leave out.

Consequences: Serve apps not created by `deploy_model` are not listed, and a GPU tier added to or removed from the cluster reaches a deployment's spec only on its next deploy that changes something else.
