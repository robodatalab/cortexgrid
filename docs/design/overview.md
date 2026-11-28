[Home](../../README.md) · [Using cortexgrid](../cortexgrid.md) · [Deploying](../deployment.md) · Design: **Overview** · [Jobs](jobs.md) · [Model serving](model-serving.md) · [Experiment lifecycle](experiment_lifecycle.md) · [CI/CD](ci-cd.md)

# Design overview

How the cortexgrid library and the cluster it talks to work. For using the library see [Using cortexgrid](../cortexgrid.md); for installing the cluster see [Deploying](../deployment.md).

| Document | Covers |
|---|---|
| [jobs.md](jobs.md) | `cortexgrid.remote`: code bundling, the control plane's poll loop, Ray submission, retries, stopping, results, checkpoints |
| [model-serving.md](model-serving.md) | The model registry and Ray Serve deployments: bundles, placement, the model scheduler, lifecycles |
| [experiment_lifecycle.md](experiment_lifecycle.md) | cortexgrid's records in Postgres behind the jobs control plane, and what lives in MLflow and S3 |
| [ci-cd.md](ci-cd.md) | Pull-request builds, image-tag commits, Argo CD rollout and the integration tests |

## Components

```
 laptop / CI                 head node (k3s server, role=head)                    worker nodes (role=worker)
┌──────────────┐  tailnet  ┌─────────────────────────────────────────────┐     ┌────────────────────────┐
│ your script  │──────────▶│ head secrets server :7700 (host, systemd)   │     │ ray-worker pod         │
│  cortexgrid  │           │ jobs control plane :30700 ──▶ Postgres      │     │  (GPU or CPU-only)     │
└──────────────┘           │ ray-head: dashboard :30265, Serve :30000    │◀───▶│  runs jobs and         │
                           │ MLflow :30500        cortexgrid-ui :30088   │     │  Serve replicas        │
                           │ MinIO :30900 (onprem) │ S3 + RDS (aws)      │     └────────────────────────┘
                           │ Argo CD, monitoring, cert-manager, ESO, ... │
                           └─────────────────────────────────────────────┘
```

| Component | Code | Role |
|---|---|---|
| cortexgrid library | [cortexgrid/](../../cortexgrid/) | Everything a user calls. Also runs inside every job, Serve replica, the control plane and the UI backend |
| Head secrets server | [k8s/seed/scripts/cortexgrid_head.py](../../k8s/seed/scripts/cortexgrid_head.py) | Single source of configuration: service URLs, credentials, user secrets |
| Jobs control plane | [jobs_control_plane/](../../jobs_control_plane/) | Owns the `cortexgrid` database behind an HTTP API, submits jobs to Ray, mirrors Serve app status into deployment records |
| Ray | [k8s/charts/cortexgrid/templates/ray/](../../k8s/charts/cortexgrid/templates/ray/) | Executes jobs (Ray Jobs) and serves models (Ray Serve) |
| MLflow | [k8s/charts/cortexgrid/templates/mlflow/](../../k8s/charts/cortexgrid/templates/mlflow/) | Displays each run's metrics, params and artifacts; nothing else |
| Object storage | S3 or MinIO | Blobs: job code and payloads, checkpoint attributes, model weights, serve bundles, MLflow artifacts, user files |
| Dashboard | [cortexgrid_ui/](../../cortexgrid_ui/) | FastAPI backend (built on the library and the Kubernetes API) plus a React frontend |
| GitOps | [k8s/](../../k8s/) | Argo CD syncs the cluster from `main` |

## How the pieces talk

| From | To | How |
|---|---|---|
| Library | Secrets server | `GET /secrets/<id>` at `$CORTEXGRID_HEAD_URL`, for every URL and credential |
| Library | Jobs control plane | `cortexgrid/state.py`, one keep-alive HTTP session to `JOBS_CONTROL_PLANE_URI` |
| Library | Ray | The dashboard's REST API at `RAY_JOB_SERVER_URI`: job status and logs, and Serve's declarative `/api/serve/applications/` |
| Library | MLflow | `MLFLOW_TRACKING_URI`, for metrics, params and artifacts |
| Library | Storage | boto3 with the `S3_*` values |
| Control plane | Ray | Ray Jobs submission, and one read of the Serve controller per poll cycle |
| Clients | Serve apps | HTTP to `RAY_SERVE_URI` plus the deployment's route prefix |

Three rules follow from this:

- **Nothing is a Ray driver.** No caller runs `ray.init`; everything goes over HTTP. Code reaches the cluster as a job or a Serve app, never as a client connection.
- **Ray owns execution state, cortexgrid owns records.** Whether a job runs, failed or finished is read from Ray; what a job, run, model or deployment *is* lives in the control plane's database.
- **One place for configuration.** A client is configured with `CORTEXGRID_HEAD_URL` alone. Pods get it the same way, plus Kubernetes Secrets only where a third-party server needs credentials in its environment.

## Profiles

The same charts deploy two profiles, chosen at head setup from the machine's DMI vendor (`Amazon EC2` → `aws`, else `onprem`). [k8s/argocd.yaml](../../k8s/argocd.yaml) declares one bootstrap Application per profile and head setup keeps the matching one. Each profile is a kustomize overlay ([k8s/argo_deployments/aws/](../../k8s/argo_deployments/aws/), [onprem/](../../k8s/argo_deployments/onprem/)) over the shared [base/](../../k8s/argo_deployments/base/) Applications, adding its own `loki.yaml` and pointing the `secrets` and `cortexgrid` Applications at their profile's folders. For `cortexgrid` those are [k8s/workloads/cortexgrid/onprem/](../../k8s/workloads/cortexgrid/onprem/) and [aws/](../../k8s/workloads/cortexgrid/aws/), which render the same chart with the same image tags ([images.yaml](../../k8s/workloads/cortexgrid/images.yaml)); `aws` turns off the in-cluster MinIO and Postgres (`minio.enabled`, `postgres.enabled`), since it uses S3 and RDS.

Workloads read the same secret names in both profiles; the infrastructure layer decides their values:

| Secret | `aws` | `onprem` |
|---|---|---|
| `S3_ENDPOINT_URL`, `S3_REGION`, `S3_BUCKET_NAME`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | `TerraformOutputs`: regional S3, bucket `robolab-data`, the `robolab-dgx` IAM user | `MinioCredentials`: MinIO on the head's NodePort, bucket `mlflow-artifacts`, a generated admin password |
| `CORTEXGRID_DB_URI`, `MLFLOW_BACKEND_STORE_URI`, `NOTES_DB_URI` | `TerraformOutputs`: RDS | `PostgresCredentials`: in-cluster Postgres, generated password |
| `MLFLOW_TRACKING_URI`, `RAY_JOB_SERVER_URI`, `RAY_SERVE_URI`, `JOBS_CONTROL_PLANE_URI` | `ControlPlaneDetails`: the head's Tailscale IP plus each NodePort | same |
| `ROUTE53_*`, `GH_*`, `TAILSCALE_*` | `EnvSecrets`, from `.env.head` | same |

Every URL is the head's Tailscale IP plus a NodePort, so the same value works from a pod and from a laptop.

## Secrets

The head secrets server keeps every value in `/etc/cortexgrid/.env` and serves `GET /secrets`, and `GET`/`PUT`/`DELETE /secrets/<id>`. It runs on the head host under systemd, not in Kubernetes, so it is up before the cluster; teardown removes the service but keeps the file, so the values survive a restart. Laptops reach it at `http://robolab-head:7700`; pods at `http://cortexgrid-head.default.svc.cluster.local:7700`, a selector-less Service the seed points at the host.

Writers are head setup (the operators in the table above) and anyone calling `cortexgrid.set_secret`, including the dashboard's Secrets page. Readers are the library, and the External Secrets Operator, whose `cortexgrid-head` ClusterSecretStore turns selected values into Kubernetes Secrets ([k8s/argo_deployments/base/secrets/](../../k8s/argo_deployments/base/secrets/)): the GHCR pull secret, Argo CD's repo credential, `route53-creds` for cert-manager, and `s3-creds` (the `S3_*` values, for the pods that reach storage: Ray, the control plane, MLflow, Loki, the dashboard backend). Reflector copies the shared ones into every namespace. Argo CD's repo credential, `argo-github-repo`, is a chicken-and-egg case: Argo CD needs it to read the repo before it can deploy the External Secrets Operator, so head setup (`BootstrapSecrets`) applies it directly with `kubectl`, and the ExternalSecret takes it over once the operator runs. If it is lost, rerunning `./cg add head` seeds it again.

## Security posture

The tailnet is the boundary. No machine has a public IP: on AWS the head is in a private subnet with egress-only security groups, and a Tailscale subnet router advertises the VPC. The secrets server, the control plane API and every NodePort have no authentication of their own. The `*.robodatalab.com` names are public CNAMEs to the head's `*.ts.net` name, so they resolve anywhere but connect only from the tailnet; Traefik terminates TLS with a wildcard certificate cert-manager obtains over Route 53 DNS-01. CI joins the tailnet as `tag:ci` through workload identity federation and is limited by RBAC (see [ci-cd.md](ci-cd.md)).

## Node roles

| Label | Set by | What lands there |
|---|---|---|
| `role=head` | head setup | Argo CD, the control plane, MLflow, ray-head (CPU only), the dashboard, monitoring, and (on-prem) MinIO and Postgres |
| `role=worker` | worker setup | — |
| `worker=true` | worker setup (also on the head, when it is added as a worker) | a Ray worker pod |
| `gpu=true` | worker setup, when `nvidia-smi -L` lists a GPU | the GPU flavour of the Ray worker, the NVIDIA device plugin |

The Ray workers are DaemonSets: `ray-worker` (one GPU, `runtimeClassName: nvidia`) on `gpu=true` nodes and `ray-worker-cpu` on the rest. All register with ray-head's GCS, so Ray pools every worker's resources. Each GPU worker also advertises its GPU memory as the `vram_mib` resource and node label that model placement uses (see [model-serving.md](model-serving.md#placement)). Persistent volumes use k3s's local-path provisioner, pointed at the head's storage disk.

## Repository layout

| Path | What |
|---|---|
| `cortexgrid/` | The library |
| `jobs_control_plane/` | The control plane: state API (`api.py`), database (`db.py`), poll loop (`server.py`) |
| `cortexgrid_ui/` | The dashboard (backend and frontend) |
| `cortexgrid_examples/` | Runnable examples of each feature |
| `k8s/argocd.yaml`, `k8s/argo_deployments/` | Argo CD bootstrap and Applications |
| `k8s/charts/` | Helm charts for the cortexgrid stack and the dashboard |
| `k8s/workloads/` | Kustomize overlays the Applications point at; CI writes image tags here |
| `k8s/docker/` | Dockerfiles of every image |
| `k8s/seed/` | `./cg`: cluster setup and teardown |
| `terraform/platform/`, `terraform/tailnet-dns/` | AWS stack, and the `*.robodatalab.com` DNS records |
| `tests/` | Unit tests, and integration tests that run in the cluster |
