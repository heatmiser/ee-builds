# antigravity-preso-helpers

Layered presentation-authoring variant of `antigravity-ai-helpers` (`x86_64`).
Inherits `agy`, `uv`, `node`, `ai-helpers`, `USER gemini`, and the entrypoint
from the digest-pinned `quay.io/s4v0/antigravity-ai-helpers` image and adds a
hybrid `.pptx` + HTML/Marp authoring and headless visual QA toolchain.

## Included Toolchain

- **Python (`/opt/slides-venv`, `SLIDES_VENV`):** `python-pptx`, `Pillow`,
  `matplotlib`, `cairosvg`, `lxml`, `defusedxml` (pinned in `requirements-slides.txt`).
- **Node (`/opt/slides-node`, `NODE_PATH`):** `pptxgenjs`, `@marp-team/marp-cli`,
  `playwright` (pinned in `package-lock.json`) with Chromium in
  `/opt/playwright-browsers` (`PLAYWRIGHT_BROWSERS_PATH`).
- **Diagramming:** `d2` static binary at `/usr/local/bin/d2`.
- **Headless Visual QA:** LibreOffice `26.8.3` (`/usr/local/bin/soffice`) and
  `poppler-utils` (`pdftoppm`, `pdfinfo`) for `.pptx` → PDF → PNG rendering, plus
  Playwright Chromium for HTML/Marp 16:9 screenshots.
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
**Devel Image Build** and **Prod Image Build**. CI runs network-disabled
`agy --version`, toolbox checks, and `preso-smoke-check.sh` as `USER gemini`.
Production publication remains held pending qualification.
