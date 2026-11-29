[Home](../README.md) · [Using cortexgrid](cortexgrid.md) · **Deploying** · Design: [Overview](design/overview.md) · [Jobs](design/jobs.md) · [Model serving](design/model-serving.md) · [Experiment lifecycle](design/experiment_lifecycle.md) · [CI/CD](design/ci-cd.md)

# Deploying cortexgrid

A cortexgrid cluster is one k3s **head** plus any number of **workers** (GPU or CPU-only), all joined over Tailscale. The head runs the control plane and every platform service; workers run Ray. Once the head is up, Argo CD deploys everything else from `k8s/` on `main` and keeps it in sync.

You manage the cluster with `./cg` at the repo root ([k8s/seed/cli.py](../k8s/seed/cli.py)); `./cg --help` lists the commands.

## What gets deployed

| Component | What it does | Where you reach it (over the tailnet) |
|---|---|---|
| Head secrets server | Holds every secret and service URL; the only thing clients are configured with | `http://robolab-head:7700` |
| Jobs control plane | Keeps cortexgrid's records (experiments, runs, jobs, models, deployments) in Postgres and submits jobs to Ray | `:30700` on the head |
| Ray | Head (CPU, on the head node) plus one worker pod per worker node; runs jobs and Ray Serve apps | https://ray.robodatalab.com, Serve at `:30000` |
| MLflow | Metrics and params of each run | https://mlflow.robodatalab.com |
| cortexgrid-ui | The dashboard | https://cortexgrid.robodatalab.com |
| Postgres | `cortexgrid`, `mlflow` and `notes` databases | RDS on AWS, in-cluster (`:30432`) on your own machines |
| Object storage | Files, checkpoints, model weights, MLflow artifacts | S3 on AWS, in-cluster SeaweedFS (`:30900`) on your own machines |
| Monitoring | Prometheus, Grafana, Loki, Vector | https://grafana.robodatalab.com, https://prometheus.robodatalab.com |
| Argo CD | Syncs the cluster from `main` | https://argo.robodatalab.com |
| Platform add-ons | cert-manager (HTTPS certificates), Tailscale operator (also CI's way into the cluster), NVIDIA device plugin, External Secrets + Reflector | — |

The `*.robodatalab.com` names are public DNS records pointing at the head's tailnet name, so they only work from inside the tailnet. The bare ports are NodePorts on the head's Tailscale IP.

### Profiles

The same manifests deploy two profiles. The head's setup detects which one it is on from the machine's vendor (`Amazon EC2` means `aws`, anything else `onprem`), and Argo CD syncs [k8s/argo_deployments/aws/](../k8s/argo_deployments/aws/) or [k8s/argo_deployments/onprem/](../k8s/argo_deployments/onprem/) accordingly.

| | `onprem` (your own machines) | `aws` |
|---|---|---|
| Head | An existing machine you name | An EC2 instance Terraform creates |
| Postgres | In-cluster, password generated at setup | RDS |
| Object storage | In-cluster SeaweedFS, access key generated at setup | S3 bucket `robolab-data` |
| Persistent volumes | On the disk you pass as `--storage` | On an EBS volume mounted at `/storage` |

Workloads read the same secret names in both profiles; only their values differ.

## Prerequisites

- **Tailscale** on your laptop and on every machine that joins the cluster, all in one tailnet.
- **SSH access with sudo** to every machine you add (`--ssh-user` if it is not your local user name).
- **On your laptop:** [uv](https://docs.astral.sh/uv/) and `kubectl`; for AWS also `terraform` (≥ 1.5), `psql`, AWS credentials that can apply the `terraform/platform` stack, and `~/.ssh/id_rsa.pub`.
- **`.env.head`** at the repo root, copied from [.env.head.template](../.env.head.template) and filled in:

| Key | What it is |
|---|---|
| `GH_TOKEN` | GitHub token with `read:packages`; pulls the private images and is Argo CD's repo credential |
| `TAILSCALE_OPERATOR_CLIENT_ID` / `_SECRET` | Tailscale OAuth client for the in-cluster Tailscale operator |
| `ROUTE53_ACCESS_KEY_ID` / `_SECRET_ACCESS_KEY` | IAM user with Route 53 access to the `robodatalab.com` zone; cert-manager issues HTTPS certificates with it |
| `TAILSCALE_AUTH_KEY` | AWS only: reusable, non-ephemeral auth key the EC2 machines join the tailnet with |

Head setup generates or looks up everything else.

### One-time DNS setup

The `*.robodatalab.com` names are Route 53 CNAMEs to `robolab-head.<tailnet>.ts.net`, managed by [terraform/tailnet-dns](../terraform/tailnet-dns/). Create them once (and again after editing `hostnames` in its `terraform.tfvars`):

```bash
make tailnet-dns-apply
```

## Deploying on your own machines

**1. Add the head**, giving it the disk to keep persistent volumes on:

```bash
./cg add head --onprem --storage=/mnt/hdd/storage 100.110.47.88
```

**2. Add workers**, each under a name of your choice:

```bash
./cg add worker --alias=dgx 100.80.27.32
```

A worker with a GPU (`nvidia-smi -L` lists one) gets a GPU Ray worker; any other gets a CPU-only one. To run Ray workers on the head as well, add a worker on the head's own IP (`./cg add worker --alias=p5 <head-ip>`); this only labels the head for Ray and leaves it otherwise unchanged.

A worker can be added before the head exists: it installs its prerequisites and a systemd timer that joins the cluster as soon as the head's secrets server appears, and `./cg` returns at once.

## Deploying on AWS

**1. Configure Tailscale once.** Add this to your tailnet policy file, so the VPC subnet router's routes are approved without a click:

```jsonc
"autoApprovers": {
  "routes": {
    "10.0.0.0/16": ["autogroup:admin"]
  }
}
```

**2. Add the head:**

```bash
./cg add head --aws
```

This applies [terraform/platform](../terraform/platform/) (`eu-west-2`, state in `s3://robolab-terraform-state`) in one pass: a VPC with private subnets, the head EC2 instances with their EBS volumes, a Tailscale subnet router advertising the VPC, the S3 bucket and its IAM user, and RDS. No machine has a public IP (only the NAT gateway does, for outbound traffic); everything is reached over Tailscale. Once the head joins the tailnet as `robolab-head`, `./cg` adds `Host robolab-aws` to `~/.ssh/config` and sets it up like an on-prem head, with `/storage` as its disk.

The stack also creates a second EC2 instance, `robolab-head-loki`, meant for Loki; `./cg add head --aws` sets up only `robolab-head`.

**3. Add workers** exactly as on your own machines: GPU EC2 instances, or your own GPU machines over Tailscale.

## What head setup does

`./cg add head` runs these steps in order ([k8s/seed/head.py](../k8s/seed/head.py)), each one recorded under the head in [infra-config.yaml](../infra-config.yaml) once it completes:

1. Checks the tailnet for devices a previous cluster left behind (offline machines tagged `tag:k8s`) and, if there are any, pauses until you have deleted them in the [Tailscale admin panel](https://login.tailscale.com/admin/machines). Otherwise the new cluster's devices register as `ray-1`, `tailscale-operator-1`, ….
2. Installs prerequisites and names the machine `robolab-head` on the tailnet.
3. Starts the head secrets server (systemd unit `cortexgrid-head`, values in `/etc/cortexgrid/.env`) and publishes `.env.head` to it; on AWS, also the Terraform outputs (RDS URIs, S3 bucket and keys).
4. Installs k3s (version pinned as `K3S_VERSION` in [k8s/seed/util.py](../k8s/seed/util.py)), bound to Tailscale, and stages the Argo CD bootstrap ([k8s/argocd.yaml](../k8s/argocd.yaml)) for the detected profile.
5. Merges the kubeconfig into `~/.kube/config` as context `robolab`, and points persistent volumes at the storage disk.
6. On-prem: generates the Postgres password and the object storage access key, and publishes their URIs and credentials.
7. Seeds Argo CD's own credentials, publishes the service URLs (`MLFLOW_TRACKING_URI`, `RAY_JOB_SERVER_URI`, `RAY_SERVE_URI`, `JOBS_CONTROL_PLANE_URI`), labels the nodes and waits for Argo CD.

A failed `./cg add` shows in `infra-config.yaml` which step it stopped at. Every step is safe to repeat, so fix the cause and run the same command again.

## After the install

Point your laptop at the head, then use the library as in [cortexgrid.md](cortexgrid.md):

```bash
export CORTEXGRID_HEAD_URL=http://robolab-head:7700
```

Check that everything is synced and healthy:

```bash
kubectl --context robolab -n argocd get applications
```

or open https://argo.robodatalab.com. The first sync takes several minutes while images are pulled.

## Updating

Argo CD syncs the cluster from `main` automatically. Merging a change to `k8s/` deploys it; merging a change to an image's code deploys it once CI has built the image and committed its new tag to `main`. See [design/ci-cd.md](design/ci-cd.md).

Changing the k3s version (`K3S_VERSION`) only takes effect on machines that are torn down and set up again.

### Adding a secret a deployment needs

Secrets reach pods through the External Secrets Operator, which reads the head secrets server:

1. Store the value: add it to `.env.head` before setting up the head, or call `cortexgrid.set_secret("<NAME>", value)` (or use the dashboard's Secrets page) on a running cluster.
2. Add an `ExternalSecret` referencing `key: <NAME>` in the `cortexgrid-head` ClusterSecretStore, under [k8s/argo_deployments/base/secrets/](../k8s/argo_deployments/base/secrets/).
3. Merge it; Argo CD creates the Kubernetes Secret.

## Teardown

```bash
./cg del worker dgx    # one worker
./cg del head          # the head, once it has no workers; on AWS, then terraform destroy
./cg del --all         # every worker, then the head
./cg restart           # tear every role down and add it back (keeps the AWS stack)
```

Head teardown ends by listing the cluster's devices still on the tailnet (`ray`, `tailscale-operator`, …) and pausing until you have deleted them in the [Tailscale admin panel](https://login.tailscale.com/admin/machines), so the next setup can register them under the same names.

Teardown keeps the head's `/etc/cortexgrid/.env`, so its secrets survive a restart. It deletes the cluster's data on the storage disk.

## Troubleshooting

**An Argo CD app is stuck OutOfSync after a push.** The sync hit its retry limit and keeps replaying the old payload. Clear it:

```bash
kubectl -n argocd patch app <app> --type merge -p '{"operation": null}'
kubectl -n argocd annotate app <app> argocd.argoproj.io/refresh=hard --overwrite
```

**Is Argo CD looking at my commit?** `kubectl -n argocd get app <app> -o jsonpath='{.status.sync.revision}'` shows the commit it synced; if it is stale, refresh it as above.

**A sync fails because a CRD isn't installed yet.** A resource whose CRD comes from another app fails validation before that app syncs. Annotate the resource with `argocd.argoproj.io/sync-options: SkipDryRunOnMissingResource=true`.

**A sync fails with `spec.strategy.rollingUpdate: Forbidden` after switching a Deployment to `Recreate`.** The live object keeps a field no manifest owns. Delete the Deployment (`kubectl -n <namespace> delete deployment <name>`) and let Argo CD recreate it.

**A machine with several GPUs uses only one.** Each GPU worker pod requests one GPU.
