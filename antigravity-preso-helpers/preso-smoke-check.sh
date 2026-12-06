#!/usr/bin/env bash
set -euo pipefail

workdir="$(mktemp -d /tmp/preso-smoke.XXXXXX)"
cleanup() {
  rm -rf "$workdir"
}
trap cleanup EXIT

# 1. Verify required font families via fontconfig
fonts="$(fc-list : family | sort -u)"
for family in "Red Hat Display" "Red Hat Text" "Red Hat Mono" "Ubuntu Mono" "Noto Sans" "Liberation Mono"; do
  if ! printf '%s\n' "$fonts" | grep -Fxq "$family"; then
    echo "Missing required font family: $family" >&2
    exit 1
  fi
done

# 2. Verify Python presentation venv imports
/opt/slides-venv/bin/python -c "import pptx, PIL, matplotlib, cairosvg, lxml, defusedxml; print('slides-venv OK')"

# 3. Verify d2 diagram rendering and cairosvg rasterization
d2 --version
printf 'client -> api -> db\n' | d2 - "$workdir/diagram.svg"
/opt/slides-venv/bin/python - "$workdir/diagram.svg" "$workdir/diagram.png" <<'PY'
import sys
import cairosvg
from PIL import Image

cairosvg.svg2png(url=sys.argv[1], write_to=sys.argv[2], output_width=800)
with Image.open(sys.argv[2]) as img:
    assert img.size[0] >= 800 and img.size[1] > 0, f"Unexpected diagram size: {img.size}"
PY

# 4. Path A end-to-end: python-pptx -> LibreOffice PDF -> pdftoppm PNG
/opt/slides-venv/bin/python - "$workdir/diagram.png" "$workdir/smoke.pptx" <<'PY'
import sys
from pptx import Presentation
from pptx.util import Inches

prs = Presentation()
slide = prs.slides.add_slide(prs.slide_layouts[1])
slide.shapes.title.text = "Antigravity Presentation Smoke Test"
slide.placeholders[1].text = "Native PPTX + LibreOffice + Poppler QA"
slide.shapes.add_picture(sys.argv[1], Inches(1.0), Inches(3.0), width=Inches(5.0))
prs.save(sys.argv[2])
PY

soffice \
  "-env:UserInstallation=file://${workdir}/lo-profile" \
  --headless \
  --norestore \
  --convert-to pdf \
  --outdir "$workdir" \
  "$workdir/smoke.pptx"

pdftoppm -png -r 150 "$workdir/smoke.pdf" "$workdir/smoke-slide"
/opt/slides-venv/bin/python - "$workdir/smoke-slide-1.png" <<'PY'
import sys
from PIL import Image

with Image.open(sys.argv[1]) as img:
    assert img.size[0] > 0 and img.size[1] > 0, f"Unexpected slide PNG size: {img.size}"
PY

# 5. Path B end-to-end: pptxgenjs, marp-cli, and Playwright headless Chromium screenshot
/opt/slides-node/node_modules/.bin/marp --version
node - "$workdir/smoke-html.png" <<'JS'
const fs = require("fs");
const PptxGenJS = require("pptxgenjs");
const { chromium } = require("playwright");

(async () => {
  const pptx = new PptxGenJS();
  pptx.addSlide().addText("OK", { x: 1, y: 1 });

  const browser = await chromium.launch({
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage"],
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1920, height: 1080 } });
    await page.setContent(
      "<html><body style=\"font-family:'Red Hat Display',sans-serif;margin:48px\">" +
      "<h1>Slide QA</h1><pre style=\"font-family:'Ubuntu Mono',monospace\">oc get pods</pre>" +
      "</body></html>"
    );
    await page.screenshot({ path: process.argv[2] });
  } finally {
    await browser.close();
  }

  const stat = fs.statSync(process.argv[2]);
  if (stat.size <= 0) {
    throw new Error("Empty Playwright screenshot");
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
JS

/opt/slides-venv/bin/python - "$workdir/smoke-html.png" <<'PY'
import sys
from PIL import Image

with Image.open(sys.argv[1]) as img:
    assert img.size == (1920, 1080), f"Unexpected Playwright PNG size: {img.size}"
PY

echo "preso-smoke-check PASS"
