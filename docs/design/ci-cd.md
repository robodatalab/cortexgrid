[Home](../../README.md) · [Using cortexgrid](../cortexgrid.md) · [Deploying](../deployment.md) · Design: [Overview](overview.md) · [Jobs](jobs.md) · [Model serving](model-serving.md) · [Experiment lifecycle](experiment_lifecycle.md) · **CI/CD**

# CI/CD

Everything that decides what `main` deploys happens on the pull request: tests, image builds, and one bot commit that writes the new image tags and library version into the PR. Merging puts that state on `main`, Argo CD rolls it out, and the integration tests run once the cluster runs it.

```
PR push ──▶ on_pull_request: detect ─▶ tests ─▶ image builds ─▶ update_image_tags (bot commit on the PR)
                                                                            │
squash-merge ──▶ main ──▶ Argo CD syncs ──▶ pods roll                       │
                   │                                                        ▼
                   ├──▶ on_post_merge_cortexgrid / _ui: wait for Argo at-or-past the commit ─▶ run test Job in the cluster
                   ├──▶ on_post_merge_badges: README status badges
                   └──▶ pypi_publish: publish cortexgrid when its version changed
```

## On every pull request

[on_pull_request.yaml](../../.github/workflows/on_pull_request.yaml) runs on every push to a PR; a newer push cancels the running one.

1. **`detect`** decides what changed with path filters, one per component (`cortexgrid`, `jobs_control_plane`, the dashboard's backend and frontend, `k8s_seed` (seed scripts and charts), the `mlflow`, `ray` and `arc_runner` images, and the two integration-test images). A change to `cortexgrid/` also marks everything built on it: the dashboard backend, the control plane, and both integration-test images.
2. **Tests** run for each changed component.
3. **Images** build for each changed component, after its tests, tagged `ghcr.io/<owner>/<image>:<PR head SHA>`. A build is skipped when that tag already exists, so re-running a PR rebuilds nothing. Images are `linux/amd64`, except `ray-head`, which is also `linux/arm64` for the DGX Spark.
4. **`update_image_tags`** makes one commit, `bump versions`, on the PR branch:
   - bumps the `cortexgrid` patch version if the PR has not already changed it from `main`'s, and refreshes `uv.lock`;
   - writes each new image tag into the manifest that deploys it: [k8s/workloads/cortexgrid/kustomization.yaml](../../k8s/workloads/cortexgrid/kustomization.yaml) (MLflow, Ray, control plane), [k8s/workloads/cortexgrid_ui/kustomization.yaml](../../k8s/workloads/cortexgrid_ui/kustomization.yaml), the integration-test Jobs, and the runner scale set.
5. **`all_checks_passed`** gathers every job's result into one check, failing if any job failed or was cancelled.

The bot commit becomes the PR's head. Its own `on_pull_request` run builds nothing (`detect` marks everything unchanged for `github-actions[bot]`) and reports the verdict the pushing run posted on the commit, so the head shows the pipeline's result. `[skip ci]` is not used because a squash merge copies every commit message into the merge commit, which would skip the post-merge workflows.

**Merge only once the bot commit is on the PR.** Merging earlier lands code on `main` without its new image tags: Argo CD has nothing to roll out, and nothing reports it.

## On `main`

The squash merge is the only new commit a PR adds to `main`, and it carries every image tag the PR built, so Argo CD being synced and healthy at that commit means the whole PR is rolled out.

Argo CD syncs every Application from `main` automatically, with pruning and self-healing ([k8s/argocd.yaml](../../k8s/argocd.yaml), [k8s/argo_deployments/](../../k8s/argo_deployments/)).

| Workflow | Runs when `main` changes | Does |
|---|---|---|
| [on_post_merge_cortexgrid.yaml](../../.github/workflows/on_post_merge_cortexgrid.yaml) | the `cortexgrid` kustomization, its integration-test Job, the runner set, the cluster-access action | Waits for the `cortexgrid` app, runs `tests/integration/cortexgrid` |
| [on_post_merge_cortexgrid_ui.yaml](../../.github/workflows/on_post_merge_cortexgrid_ui.yaml) | the same, plus the `cortexgrid_ui` kustomization and its test Job | Waits for the `cortexgrid` and `cortexgrid-ui` apps, runs `tests/integration/cortexgrid_ui` |
| [on_post_merge_badges.yaml](../../.github/workflows/on_post_merge_badges.yaml) | anything but `README.md` | Copies the merged PR's job results into the README's status badges |
| [pypi_publish.yml](../../.github/workflows/pypi_publish.yml) | `pyproject.toml` | Builds and publishes `cortexgrid` if its version is not on PyPI yet |

The integration workflows queue rather than cancel (`cancel-in-progress: false`), and each reports its result into the README badges. There is no manual trigger; re-run a past run from the Actions UI.

## Integration tests

Tests live in `tests/integration/<target>/` and run inside the cluster as a Kubernetes Job (`k8s/workloads/<target>_integration_tests/job.yaml`), from an image built from them on the PR. The workflow, on a GitHub-hosted runner:

1. **Joins the cluster** with [.github/actions/cluster_access](../../.github/actions/cluster_access/action.yml): the Tailscale action joins the tailnet as `tag:ci` through workload identity federation (GitHub's OIDC token, no long-lived secret), and `tailscale configure kubeconfig tailscale-operator` points `kubectl` at the Tailscale operator's API-server proxy. The proxy impersonates the `cortexgrid-ci` group, which [ci_rbac.yaml](../../k8s/workloads/cortexgrid/ci_rbac.yaml) limits to reading and refreshing the `cortexgrid` and `cortexgrid-ui` apps and running the test Jobs in the `cortexgrid` namespace.
2. **Waits for the deployment:** annotates the app for a refresh, then polls until `git merge-base --is-ancestor $GITHUB_SHA <Argo's synced revision>` holds, then until the app is Synced and Healthy (10 minutes each).
3. **Runs the tests:** deletes any previous Job, applies the Job, streams its logs, and waits up to 15 minutes for it to complete.

The wait checks ancestry, not equality, because Argo CD collapses pending changes: if another commit lands on `main` (the badge bot's, say) before Argo syncs, Argo deploys that later commit and never shows ours, though the later one contains our change.

### Setup outside the repo

- **Tailscale:** HTTPS certificates enabled; `tag:ci` in `tagOwners`; a federated identity trusting GitHub OIDC for the subject `repo:robodatalab@283442170/cortexgrid@1193122421:ref:refs/heads/main` (GitHub's immutable subject claims, embedding the owner and repo ids), with the `auth_keys` scope and `tag:ci`; a grant from `tag:ci` to `tag:k8s` on `tcp:443` with `tailscale.com/cap/kubernetes` impersonating the group `cortexgrid-ci`.
- **GitHub repository secrets:** `TS_OAUTH_CLIENT_ID` and `TS_AUDIENCE`, from that federated identity.

### Adding a test target

1. Add the tests under `tests/integration/<target>/`, and a Dockerfile under `k8s/docker/integration_tests/<target>/`.
2. Add the Job at `k8s/workloads/<target>_integration_tests/job.yaml`.
3. In `on_pull_request.yaml`, add a path filter, a build job, and the tag update in `update_image_tags`.
4. Copy an `on_post_merge_*` workflow and change its `paths:`, the app it waits for, the Job it applies and waits on, and the badge it reports.
