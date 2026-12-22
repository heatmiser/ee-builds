# antigravity-ai-helpers

Build directory for the `antigravity-ai-helpers` container image.

## Files

| File | Purpose |
|------|---------|
| `Containerfile` | Image definition — UBI 10 base, tooling layer, Antigravity CLI install |
| `antigravity-entrypoint.sh` | Container entrypoint — passthrough to `agy` |
| `image.yaml` | CLI binary configuration for CI matrix tests |

## Building locally

```bash
podman build \
  --tag antigravity-ai-helpers:dev \
  ee-builds/antigravity-ai-helpers/
```

Override the ai-helpers branch:

```bash
podman build \
  --build-arg AI_HELPERS_REF=main \
  --tag antigravity-ai-helpers:dev \
  ee-builds/antigravity-ai-helpers/
```

## CI/CD

Changes anywhere in this directory select only this image for build, runtime and
supplied-credential checks. PR builds use the `test` environment and never publish.
After merge, **Prod Image Build (antigravity)** — `push-antigravity.yml` — uses
`deploy` and automatically publishes the Antigravity pair if all its build and
inspection checks pass. Unrelated image jobs do not gate its publisher; each
publishable image owns its own push workflow. `k8s-launch-kit` and all ordinary
EE publishers remain held.

Shared build/inspection code changes trigger every per-image workflow for
regression coverage. Release-code changes select every publisher; isolated-store
helper changes select the Antigravity pair and the Codex canary consumer. EE
directories are handled by the separate EE workflows.

A manual release remains available: dispatch **Prod Image Build (antigravity)** in
`heatmiser/ee-builds` on `main`, select `image_name=antigravity-ai-helpers` (or
`antigravity-preso-helpers`), and set `publish_image=true`. Manual runs default
to build-only; `image_name=all` cannot enable publication. Production jobs
serialize per image without
canceling an active publication. Before publishing, a live main-ref check rejects
superseded source commits, including old reruns. Retry from current main if that
check fails. Running publication is not canceled by a subsequent merge.

The job uses the `deploy` environment's Quay username/password and the ephemeral
GitHub job token for supplied-value checks. Red Hat, Automation Hub, private Git
and application-login credentials are not required. The inspected image is pushed
once per destination to:

- `quay.io/s4v0/antigravity-ai-helpers:latest`
- `quay.io/s4v0/antigravity-ai-helpers:<full-source-commit>`

Both tags must resolve to the push-reported manifest digest in a fresh isolated
store. A second fresh store pulls only by digest, compares configuration identity
and layer count, runs `agy --version` and jq/yq/rg/jc checks without networking,
and checks configuration, history, all layers, supported nested payloads and
captured diagnostics against supplied credentials and supported encodings.

On success, the `image-release-antigravity-ai-helpers` artifact contains only
`SUMMARY.json` and `SHA256SUMS`. Use its `reference` field for a digest-pinned pull.
It identifies the source commit, run/attempt, tags, manifest digest, configuration
ID and fixed check results. Raw logs and OCI data stay runner-private.

A failure after pushing may leave one or both tags live. There is no automatic
retry, rollback or registry deletion. Tags are mutable, including the source tag;
verification records their observed digest at release time.

The smoke tests use `AGY_HEADLESS=1` and `AGY_TRUST_WORKSPACE=true`; they do not
qualify interactive authentication, real agent tasks or persistent workspace/config
mounts. Supplied-value checks are not a universal secret scan. Signing, SBOMs and
attestations remain follow-up work. The Antigravity CLI is installed from a
pinned manifest URL with sha512 verification per architecture; the remaining
floating inputs (uv installer, `oc` from the stable stream, unpinned Python
packages) still prevent a claim of fully reproducible builds, and each release
must pass its own checks.
