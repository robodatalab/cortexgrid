[Home](../../README.md) · [Using cortexgrid](../cortexgrid.md) · [Deploying](../deployment.md) · Design: [Overview](overview.md) · [Jobs](jobs.md) · **Model serving** · [Experiment lifecycle](experiment_lifecycle.md) · [CI/CD](ci-cd.md)

# Model registry and serving

cortexgrid has two model surfaces, which own strictly different things:

- **The registry** ([cortexgrid/model_storage.py](../../cortexgrid/model_storage.py)) stores a model's weights as an opaque directory in object storage, and the code of the serve-app that fronts them as a bundle, under a registry entry keyed by `(family, suffix, run_name)`.
- **Serving** ([cortexgrid/model_serving/](../../cortexgrid/model_serving/)) deploys a registered model as a Ray Serve application and hands back a `Deployment`, whose `client()` is the serve-app's own client. A deployment is keyed by a `DeploymentKey`: the triple plus a fingerprint of the deployment's config.

How to use them is in [../cortexgrid.md](../cortexgrid.md#serving-models).

## Responsibilities

cortexgrid stores weights and code, places replicas, and talks to Ray Serve. It does not own how a model handles traffic: the serve-app defines its routes, request and response shapes, streaming and timeouts, and reconstructs the model from its weights however it likes. cortexgrid never imports `transformers` and imposes no `/infer` shape, so a completion model can stream tokens and a diffusion model can take minutes per call.

Weights and serve-app are separate objects: one serve-app (a completion app, say) fronts many weight sets, so they are paired at registration, not baked together.

No caller is a Ray driver. `deploy_model`, `undeploy_model` and the listings speak HTTP to the Ray dashboard's declarative `/api/serve/applications/` at `RAY_JOB_SERVER_URI`, and the Serve controller materialises the apps. There is no `ray.init` in cortexgrid.

## The serve-app

`cortexgrid.serve.ingress` ([cortexgrid/serve.py](../../cortexgrid/serve.py)) does not wrap the class. It builds a FastAPI app from the methods marked `serve.endpoint`, generates a client class, records both on the class, and returns the class as written.

- Each endpoint answers POST `/<method name>`. Arguments travel as the fields of a JSON body and the answer as JSON, converted by pydantic from the method's annotations; a type pydantic cannot convert carries its conversion in an `Annotated` alias. An async generator streams one JSON line per item.
- The client is a `DeploymentClient` (the deployment's `key` and `url`) with one method per endpoint of the same name, parameters and answer, async where the endpoint is. It is a class of its own, not a subclass of the serve-app, so none of the serve-app's code runs where the client is made. `Deployment[MyServeApp]` types it as the serve-app, so endpoint calls are type-checked.
- A `Deployment` imports the serve-app class from its recorded `class_import_path` to make the client, so the serve-app's module must be importable wherever a client is made. Bundling rejects a class without a client.

Ray's own `ray.serve.ingress` is applied only on the cluster, at deploy time (see [On the replica](#on-the-replica)). Applied at class definition, it replaces the class with a wrapper defined in `ray/serve/api.py`, and on older Ray the wrapper's `__module__` stays `ray.serve.api`: everything that locates the serve-app by module (bundling, `class_import_path`) then finds Ray's file instead. Deferring it also means a serve-app imports cortexgrid only, not `ray[serve]`. Registering a class wrapped by `ray.serve.ingress` raises `ValueError`.

## Code delivery

Registration bundles the serve-app with the same bundler as `cortexgrid.remote` ([jobs.md](jobs.md#what-a-bundle-contains)): its local modules as source, its third-party distributions pinned to their installed versions minus what the Ray image provides.

| Stored | Where |
|---|---|
| Weights, as-is | `models/<run_name>/<family>/<suffix>/weights/` |
| Bundle | `serve-bundles/<run_name>/<family>__<suffix>/<fingerprint>.zip` |
| `serve_bundle_url`, `class_import_path`, `serve_pip_requirements`, `serve_bundle_fingerprint` | Tags on the registry entry |

- **The fingerprint is in the URL** because Ray caches a remote `working_dir` by URL: new code at an old URL would never reach a replica. It hashes the bundled files, the import path and the pip requirements, which include cortexgrid's own serve entry and model scheduler.
- **The zip has a single top-level `code/` directory** because Ray strips the top-level directory of a remote `working_dir` zip when there is exactly one, which would otherwise strip the package directory of a single-package bundle.
- **Bundling happens at registration, not at deploy**, so `deploy_model` needs only the triple and can run from any process, repo or machine. The registering process must be able to import the serve-app, which it can by construction.
- **Weights never travel in `runtime_env`.** They stay in storage, and the serve-app's `load_model` call downloads them in `__init__`.

## Registry lifecycle

| Phase | Meaning |
|---|---|
| (none) | Nothing registered under the triple |
| `uploading` | The entry exists; weights and bundle are being fetched or uploaded |
| `ready` | Registered and deployable |
| `upload_failed` | The registering call raised during the upload |
| `broken` | Still `uploading` 3 hours after it started; the writer is presumed dead. Derived on read, never written |

`save_model` is synchronous: it writes the entry as `uploading` (so the dashboard shows the upload at once), uploads, flips it to `ready` and returns. There is one entry per triple, so saving twice in a run replaces the first.

`import_model` and `register_model` use the fixed run name `IMPORTED` (`"imported"`, which no generated run name can be), so a model is registered once and shared by every run:

| Already registered | `import_model` / `register_model` |
|---|---|
| `ready` | Returns it without calling `source`. Rebuilds the bundle locally, and if its fingerprint differs from the stored one, uploads it next to the old one and repoints the tags; the weights stay |
| `uploading` | Raises `RuntimeError`: another process is importing it |
| `upload_failed` / `broken` | Deletes it and registers again |

`source` is called only after the new entry is written as `uploading`, so a concurrent import raises instead of starting a second download. `requirements` and `config` are stored only when the model is uploaded or has none, so edits made since are kept; the required models in `requirements` replace the stored ones regardless. An imported model belongs to no run, so each call records on the calling run which model it used. `register_model` stores no weights: the entry's source reads `NO_WEIGHTS` (`cortexgrid://no-weights`), `size_bytes` is 0 and `load_model` raises.

`delete_model` removes the entry, its weights and its bundles, but not a running deployment. `delete_run` removes every entry the run saved (not imported ones, which belong to no run).

## Deploying

```json
{
  "name": "<family>__<suffix>__<run_name>[__<config_fingerprint>]",
  "route_prefix": "/r/<family>/<suffix>/<run_name>[/<config_fingerprint>]",
  "import_path": "cortexgrid._serve_entry:build",
  "args": {
    "class_import_path": "<module>:<ServeAppClass>",
    "family": "...", "suffix": "...", "run_name": "...", "config_fingerprint": "",
    "num_replicas": 1,
    "required_apps": ["<app name of each required model>"],
    "ray_actor_options": {
      "num_gpus": 1,
      "memory": 8589934592,
      "resources": {"vram_mib": 16384},
      "label_selector": {"vram_mib": "24564"},
      "fallback_strategy": [
        {"label_selector": {"vram_mib": "131072"}},
        {"label_selector": {"vram_mib": "!in(12282)"}}
      ]
    }
  },
  "runtime_env": {
    "working_dir": "s3://<bucket>/serve-bundles/<run_name>/<family>__<suffix>/<fingerprint>.zip",
    "pip": ["tqdm==4.67.3", "..."]
  }
}
```

[`deploy_model`](../../cortexgrid/model_serving/lifecycle.py):

1. Deploys every model in the requirements' `models` first, waiting for each.
2. Computes the `DeploymentKey`. If the deployment's record shows it live with this spec, returns from the record without asking Ray (see [experiment_lifecycle.md](experiment_lifecycle.md#deployments)).
3. Builds the spec from the registry tags, the requirements and the cluster's current GPU tiers.
4. If an earlier app for the key is `DEPLOY_FAILED`, undeploys it and waits until the controller has removed it; an app still `DELETING` is waited out the same way. Ray resets a failed deployment only when a deploy arrives after it was marked for deletion, or when its version changes; an identical spec PUT over the failed app would leave it failed.
5. GETs the applications list, splices this app in and PUTs the whole list back (the endpoint is declarative), unless Ray already has exactly this spec: a redundant PUT restarts an app that is still building.
6. Writes the deployment record (config, spec, tiers, URL, phase) before waiting, so a starting replica can read its config.
7. With `wait=True`, polls until the app is `RUNNING`; `DEPLOY_FAILED` or a vanished app raises `ModelDeployFailed`. `timeout` caps the whole call.

Overlapping deploys can drop each other's app (each PUTs the whole list), so a wait fails fast when its app disappears instead of polling for one that will not come back. `family`, `suffix` and `run_name` may not contain `/` or `__`.

## On the replica

The spec's `import_path` is the generic builder [`cortexgrid._serve_entry:build`](../../cortexgrid/_serve_entry.py), which on the cluster:

1. Imports the serve-app class from `class_import_path`.
2. Subclasses it with `_IngressOnReplica` and wraps the subclass with Ray's `ray.serve.ingress(app)`, using the FastAPI app `serve.ingress` recorded.
3. Wraps that with `serve.deployment(...).options(...)`: the Ray actor options from the spec, `max_ongoing_requests=100` (Ray's default before 2.32 lowered it to 5), and an autoscaling config between zero and `num_replicas` under the [model scheduler](#sharing-gpus-the-model-scheduler). It binds it with the `DeploymentKey` from the spec.

`_IngressOnReplica` applies `ray.serve.ingress` a second time, in the replica's own process, by hooking `__new__`, which Ray calls before the serve-app's `__init__`. Ray's ingress rewrites each route's signature in place so FastAPI injects the replica as `self`, but `build` runs in another process; FastAPI ≥ 0.137 analyses routes in the replica on the first request, and without the rewrite reads `self` as a required query parameter, answering every request with 422.

`build` ships inside the bundle, frozen at registration, while `args` come from whichever cortexgrid deploys it, so the two can differ in version. Each falls back to defaults for keys it does not know, and a bundle pins the cortexgrid it was registered with alongside the serve-app's own library, so a model keeps deploying as it was registered until it is re-registered.

## Placement

`ModelRequirements` belongs to the model, not to the serve-app: the same completion app serves a 0.5B model on a CPU and a 7B one on a GPU. It is stored as registry tags, so the dashboard reads and edits it without importing the serve-app. `deploy_model` turns it into Ray actor options ([placement.py](../../cortexgrid/model_serving/placement.py)):

| Requirement | Ray actor option |
|---|---|
| `num_gpus` | `num_gpus`, whole or fractional |
| `ram_gb` | `memory`, in bytes; left out when 0 |
| `vram_gb` | the custom resource `vram_mib`; left out when 0 |

Ray places a replica only on a node with all of them free, and reserves them there.

**`vram_mib`** is advertised by each GPU worker at startup ([worker_daemonset.yaml](../../k8s/charts/cortexgrid/templates/ray/worker_daemonset.yaml)): the MiB `nvidia-smi` reports for its GPUs, MiB because a card's memory is not a whole number of GiB. A GPU with unified memory (the DGX Spark's GB10) reports `[N/A]`, so its worker advertises the host's `MemTotal`; there `ram_gb` and `vram_gb` draw on the same pool. A worker that cannot size its GPU exits rather than advertise none.

**Sharing a card** is what fractional `num_gpus` is for: `0.25` fits four replicas on one GPU. Ray does not isolate co-located replicas, so the fraction only decides how many sit on a card; `vram_gb` is what keeps their combined memory within it.

**The smallest card that fits.** Resources decide whether a node can host a replica, not which of the feasible ones should; Ray's default would as soon put a 4 GiB model on a 128 GiB card as on a 12 GiB one. So each GPU worker also sets `vram_mib` as a static node **label**: the resource says how much of the card is free, the label how big it is. `vram_tiers()` reduces the labels of the alive nodes to the cluster's distinct sizes, and `deploy_model` gives the replica the smallest size it fits as `label_selector` and the larger ones, in order, as `fallback_strategy`. A fallback fires when a size class is exhausted, not merely absent, which makes this "the smallest card that is free"; Ray Serve accepts these options from 2.55, and `pyproject.toml` floors Ray at 2.58.

- The selectors name a size, not a machine, so a restarted replica is placed against whatever is alive then.
- The last fallback excludes the sizes known to be too small (`!in(12282)`) rather than naming the ones that fit, so a larger card that joins after the deploy is still used. A model no current card fits gets only this catch-all, and waits for a big enough card.
- A model with no `vram_gb` gets no selector at all and stays placeable on CPU-only nodes, which carry no label.

Two cluster-side limits apply. Ray sizes a worker's `memory` from the pod's cgroup limit, so worker pods have no memory limit and Ray sees the host's RAM, of which it keeps about 30% for its object store. A GPU worker gets one GPU, so `num_gpus > 1` has nowhere to go.

A requirement no node can satisfy is not an error: the app stays `deploying` until room frees up or `deploy_model(wait=True)` times out. `model_replica_placements(key)` (in `cortexgrid.model_serving`) reports where each replica landed; its `node_ip` is the Ray worker pod's IP, which the dashboard joins to the Kubernetes node to show the machine.

## Sharing GPUs: the model scheduler

A cluster can have more models deployed than its GPUs hold. Every deployment autoscales between zero and `num_replicas` under cortexgrid's `ModelAutoscalingPolicy` ([cortexgrid/_model_scheduler.py](../../cortexgrid/_model_scheduler.py)) instead of Ray's request-based policy:

- a model with requests asks for all of its replicas;
- a model the scheduler pauses drops to zero and reads `paused`;
- any other model keeps what it has, so a loaded model stays loaded however long it is idle, until something else needs its room.

Ray runs one copy of the policy per deployment inside the Serve controller, pickled by value, so the copies share no state. They share the **model scheduler**, a named, detached Ray actor (`cortexgrid-model-scheduler-v<N>`, namespace `cortexgrid`) that each copy reports its model's activity to on every control-loop tick and takes its answer from without blocking the controller.

Once a second, while a Serve replica waits for room (`PENDING_CREATION` with no node), the scheduler reads the cluster's occupancy from Ray's state API. For each waiting replica, longest-waiting first, it picks the fewest idle models on one node whose replicas, once stopped, leave room for it, least recently used first. Their policies return zero; Ray stops them and places the waiting replica.

- A model with requests is never paused.
- A model that running models require is paused only together with all of them, when they are all idle. Pausing a dependent leaves what it requires serving.
- A waiting replica never pauses a model it requires, directly or transitively (`required_apps` in the spec, reported with the model's activity).
- Nothing is paused while a node already has room, or when stopping every idle model on a node would still not make enough.
- Waiting replicas are found from Ray's actor state rather than from their own policy, because Ray does not call the policy of a model at zero replicas with queued requests: that is its cold-start path, which is exactly a model resuming.

A request to a paused model waits at the Serve proxy while the model reloads. A model reads idle about 1.5 s after its last request: counts are pushed every 0.5 s and averaged over 1 s (Ray's defaults, 10 s and 30 s, would keep it busy-looking for half a minute), and Ray's own scaling delays are zero.

The scheduler runs in the Serve controller, whose environment is the Ray image without cortexgrid, so `_model_scheduler.py` imports only the standard library and Ray; a unit test loads the pickled policy with cortexgrid imports blocked. The actor's name carries a protocol version: bump it when what the policy and the scheduler exchange changes, since the detached actor outlives deploys.

## Serving lifecycle

The Ray Serve controller owns it; the control plane mirrors it into each deployment's record every poll cycle.

| Phase | Meaning |
|---|---|
| `not_deployed` | No app |
| `not_started` | Accepted, not started |
| `deploying` | Replicas starting (after a deploy, or while a paused model resumes): downloading weights and running `__init__` |
| `running` | Serving |
| `paused` | At zero replicas by the model scheduler; the app and route stay, and the next request resumes it |
| `unhealthy` | A replica crashed or failed health checks after starting |
| `failed` | `DEPLOY_FAILED` |
| `deleting` | Being torn down |

`paused` is derived, not reported by Ray, which keeps the app `RUNNING` at zero replicas: the phase reads `paused` when every deployment's target is zero, and `deploying` while a target is above zero with no replica running yet. `deploy_model` and `wait_for_model_serving` return at once for a paused model.

## Config

A model's config (provider model id, secret name, ...) is a `dict[str, str]` stored as one JSON tag, `config`, on the registry entry: one tag rather than one per key, because the keys are the serve-app's to choose and removing one then needs no tag deletion. A deployment's own config is hashed into a 12-character `config_fingerprint`, which names its app, route and record; no config means an empty fingerprint and the model's plain names. It is stored in the deployment record, and `model_config(deployment)` lays it over the model's. Both are strings only, because the model card edits them as text.

## Required models

A model's `ModelRequirements.models` lists `DeploymentConfig`s, stored as a registry tag. Registering the model registers each one that carries a `serve_app` (with `import_model` when it has a `source`), `deploy_model` deploys them first, and the spec names their apps in `required_apps` for the scheduler. Inside the serve-app, `required_models(deployment)` resolves them to `Deployment`s from their records.

## Keeping deployments on the latest code

`serve_bundle_fingerprint` signs a model's code: the serve-app, the pinned versions of its libraries, and cortexgrid's serve entry and scheduler. A deployment runs the bundle its spec points at, whose fingerprint is `Deployment.bundle_fingerprint`. When it differs from the registry's, the dashboard flags the deployment for update. Redeploying (or `redeploy_model(key)`, which reuses the record's config and replica count) changes the spec and so re-PUTs it. While the new code rolls out, `replaced_bundle_fingerprint` holds the old fingerprint; the control plane clears it once the deployment is `running` or `paused`.

## How it fits together

```
caller
  │ save_model / import_model / register_model
  │   entry (uploading) ─▶ upload weights ─▶ bundle serve-app ─▶ tags ─▶ entry (ready)
  ▼
object storage: weights, bundle zip          control plane: registry entry
  │
  │ deploy_model(family, suffix, run_name, config=...)
  │   required models first ─▶ key ─▶ record current? return
  │   ─▶ clear a failed app ─▶ PUT the applications list ─▶ write the record ─▶ wait
  ▼
Ray Serve controller
  places each replica where its GPUs / memory / vram_mib are free, smallest card first
  runs ModelAutoscalingPolicy per deployment; the model scheduler pauses idle models for waiting replicas
  fetches the bundle (working_dir), pip-installs its requirements (cached per node)
  _serve_entry.build: import serve-app, apply ray.serve.ingress, bind with the DeploymentKey
  replica __init__: load_model(...) ─▶ weights directory; model_config(key) ─▶ config
  │
  ▼
client ─▶ http://<head>:30000/r/<family>/<suffix>/<run_name>[/<fingerprint>]/<endpoint>
```

## Limitations

- **A busy model is never paused**, so a replica waiting for room waits as long as the models holding it stay busy; there is no fairness and no maximum wait.
- **No multi-GPU replicas**: a worker pod gets one GPU.
- **Old bundles are not collected**: a re-bundled model keeps its earlier bundles in storage, so running apps can restart on them.

## Alternatives considered

| Topic | Picked | Rejected | Why |
|---|---|---|---|
| Serving runtime | Ray Serve | vLLM | A second serving stack with patchy arm64 support |
| Registry | Entries in the control plane's Postgres, blobs in S3 | MLflow Model Registry | One indexed lookup per read; MLflow cost a search per read |
| Caller → cluster | Serve REST API | `ray.init` + `serve.run` in the caller; a Ray job calling `serve.run` | The first makes every caller a Ray driver; the second ties an app's lifetime to a job's |
| Endpoint discovery | URL composed from `RAY_SERVE_URI` + route prefix | A lookup service | The URL is determined by the key; no extra state |
| Hardware needs | `ModelRequirements` on the registry entry | Class attributes on the serve-app | Hardware depends on the weights, and the dashboard must show and edit it without importing the serve-app |
| Non-weight settings | A `config` mapping read with `model_config` | Bound into `__init__` by `build`; one tag per key | Visible and editable where the dashboard shows it; one write replaces it |
| Deployment identity | `DeploymentKey`: triple + config fingerprint | The triple alone; a caller-chosen name | One deployment per model would let apps overwrite each other's settings; names could load one config twice |
| VRAM accounting | Consumable `vram_mib` resource | cortexgrid picks and pins a node | Pinning re-implements the scheduler, reserves nothing, and strands a replica whose node dies |
| Smallest card first | `vram_mib` label + `label_selector` / `fallback_strategy` | Pinning via `node:<ip>`; ranking on live free VRAM | Keeps Ray the scheduler and the reservation where it was |
| User-facing shape | Bring-your-own `serve.ingress` serve-app | A `cortexgrid.Model` base with a generic `/infer` | A generic wrapper forces one request/response contract on streaming, long-running and custom-schema models |
| Bundle timing | At registration | At deploy, from a passed-in class | Deploy needs only the triple |
| Giving up a GPU | On demand, when a replica waits | Ray's scale-to-zero after an idle timeout | A timeout unloads models nobody needs the room of, and still makes a waiting model wait out the timeout |
| Scheduler state | A named, detached Ray actor | Module state in the policy | Each policy copy is pickled by value, and the controller has no cortexgrid to share a module from |
| Code transport | S3 + `runtime_env.working_dir` | Baking serve-apps into the cluster image | Serve-apps live downstream; baking would invert the dependency |
