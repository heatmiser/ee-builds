# gemini-ai-helpers

Build directory for the `gemini-ai-helpers` container image.

**User-facing documentation** — usage, tool inventory, and authentication options —
lives in the
[ai-helpers repository](https://github.com/heatmiser/ai-helpers/tree/main/images/gemini/).

## Files

| File | Purpose |
|------|---------|
| `Containerfile` | Image definition — UBI 10 base, tooling layer, gemini-cli install |
| `gemini-entrypoint.sh` | Container entrypoint — passthrough to `gemini` |

## Building locally

```bash
podman build \
  --tag gemini-ai-helpers:dev \
  ee-builds/gemini-ai-helpers/
```

Override the gemini-cli version or ai-helpers branch:

```bash
podman build \
  --build-arg GEMINI_CLI_VERSION=0.74.1 \
  --build-arg AI_HELPERS_REF=main \
  --tag gemini-ai-helpers:dev \
  ee-builds/gemini-ai-helpers/
```

## CI/CD

Changes to this directory trigger the image build workflows automatically:

- **PR** → `pr-image-build.yml` builds, verifies and scans; devel publication is held
- **Merge to main** → `push-gemini-ai-helpers.yml` builds, qualifies and publishes to `quay.io/s4v0/gemini-ai-helpers` (`:latest` + `:<full-source-commit>`) when all checks pass

A manual release is available: dispatch **Prod Image Build (gemini-ai-helpers)** on `main` with `publish_image=true`.

See `.github/workflows/` for details.
