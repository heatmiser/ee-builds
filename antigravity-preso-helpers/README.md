# antigravity-preso-helpers

Layered presentation-authoring variant of `antigravity-ai-helpers` (`x86_64`).
Inherits `agy`, `uv`, `node`, `ai-helpers`, `USER gemini`, and the entrypoint
from the digest-pinned `quay.io/s4v0/antigravity-ai-helpers` image and adds a
hybrid `.pptx`/`.docx`/`.xlsx` + HTML/Marp authoring and headless visual QA
toolchain.

## Included Toolchain

- **Python (`/opt/slides-venv`, `SLIDES_VENV`):** `python-pptx`, `python-docx`,
  `openpyxl`, `xlsxwriter`, `Pillow`, `matplotlib`, `cairosvg`, `lxml`,
  `defusedxml` (pinned in `requirements-slides.txt`).
- **Node (`/opt/slides-node`, `NODE_PATH`):** `pptxgenjs`, `@marp-team/marp-cli`,
  `playwright` (pinned in `package-lock.json`) with Chromium in
  `/opt/playwright-browsers` (`PLAYWRIGHT_BROWSERS_PATH`).
- **Diagramming:** `d2` static binary at `/usr/local/bin/d2`.
- **Document conversion:** `pandoc` static binary at `/usr/local/bin/pandoc`
  for Markdown → `.docx` (supply branded templates at runtime via
  `--reference-doc=<template.docx>`).
- **Headless Visual QA:** LibreOffice `26.8.3` (`/usr/local/bin/soffice`) and
  `poppler-utils` (`pdftoppm`, `pdfinfo`) for `.pptx`/`.docx`/`.xlsx` → PDF → PNG
  rendering, plus Playwright Chromium for HTML/Marp 16:9 screenshots.
- **Fonts:** Red Hat Display, Red Hat Text, Red Hat Mono (`5.0.0` static TTFs),
  Ubuntu Mono (`google/fonts`), Google Noto Sans/Serif/Mono, DejaVu, and
  Liberation Mono.

## Runtime Notes

- Run LibreOffice with an ephemeral profile directory under `/tmp`:
  `soffice -env:UserInstallation=file:///tmp/lo-profile --headless --norestore --convert-to pdf --outdir /tmp deck.pptx`
- Launch Playwright Chromium with `--no-sandbox` and `--disable-dev-shm-usage`
  inside rootless containers.
- `MPLCONFIGDIR` defaults to `/tmp/matplotlib`.
- Verify the full toolchain under `USER gemini` with `preso-smoke-check.sh`.

## CI/CD

Changes in this directory select only `antigravity-preso-helpers` in
**Devel Image Build** and **Prod Image Build**. PR builds use the `test`
environment and never publish. After merge to `main`, **Prod Image Build**
uses `deploy` and automatically publishes:

- `quay.io/s4v0/antigravity-preso-helpers:latest`
- `quay.io/s4v0/antigravity-preso-helpers:<full-source-commit>`

Manual publication remains available by dispatching **Prod Image Build** on
`main` with `image_name=antigravity-preso-helpers` and `publish_image=true`.
Publication checks mirror `antigravity-ai-helpers`: live `main`-ref supersession
check, two fresh isolated verification stores, digest-only pull, configuration
and layer-count comparison, network-disabled `agy --version`, toolbox checks,
and `preso-smoke-check.sh` as `USER gemini`, full layer credential inspection,
and guarded `image-release-antigravity-preso-helpers` (`SUMMARY.json` and
`SHA256SUMS`) artifact upload.
