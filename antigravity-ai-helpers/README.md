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

Changes to this directory trigger build, runtime and supplied-credential checks.
PR builds and main pushes do not publish images. The other plain-image and EE
ordinary publishers remain held.

To release Antigravity, manually dispatch **Prod Image Build** in
`heatmiser/ee-builds` on `main`, select `image_name=antigravity-ai-helpers`, and set
`publish_image=true`. The boolean defaults to false; selecting `all`, another
image, another branch or another repository cannot enable publication.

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
attestations remain follow-up work. Floating installers/packages prevent a claim
of reproducible builds; each release must pass its own checks.
