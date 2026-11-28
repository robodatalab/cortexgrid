# RoboLab Infrastructure

Cloud infrastructure and deployment orchestration for RoboLab.

## Structure

- `terraform/` — Cloud infrastructure provisioning
- `k8s/` — Argo CD GitOps platform. `argocd.yaml` declares both `argo-bootstrap-aws` and `argo-bootstrap-onprem`; K3sServer keeps the one matching the detected profile at install time. `argo_deployments/base/` holds the shared Application YAMLs; `argo_deployments/{aws,onprem}/` are kustomize overlays that pull in `base/` plus profile-local resources (`loki.yaml`, the `secrets/` ExternalSecret folder) and patches (the `path:` of the secrets and cortexgrid Applications; `workloads/cortexgrid/{aws,onprem}/` render the chart with the shared `images.yaml`, and `aws` disables the in-cluster MinIO and Postgres). `workloads/` holds the manifests Apps point at. `seed/` holds the one-shot setup scripts.
- `cortexgrid/` — Python library for connecting ML code to the RoboLab compute cluster (Ray, MLflow, S3)
- `lambda/auth/` — Auth Lambda source code

## Related repos

- `model-gateway` — LLM provider abstraction layer
- `model-training` — Training facilities (SFT, LoRA), depends on `cortexgrid`

## Important conversation rules

WORK in small increments, always consulting everything with the user.

Respond succintly, and always to the specifically asked question. Do not add unnecessary details unless asked.

Never use local/inline imports (imports inside functions, methods, or conditional blocks). All imports must be unconditional and at the top of the file. If this creates a circular dependency, restructure the code (e.g. move a function to a different module) rather than working around it with a lazy import.