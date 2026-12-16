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
/opt/slides-venv/bin/python -c "import pptx, docx, openpyxl, PIL, matplotlib, cairosvg, lxml, defusedxml; print('slides-venv OK')"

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

# 6. Path C end-to-end: pandoc Markdown -> .docx, python-docx build, openpyxl round-trip,
#    and LibreOffice PDF -> pdftoppm PNG visual QA for Docs and Sheets
pandoc --version
cat > "$workdir/smoke-doc.md" <<'EOF'
---
title: Antigravity Docs Smoke Test
---

Smoke paragraph with **bold** and *italic* text.
EOF
pandoc "$workdir/smoke-doc.md" -o "$workdir/smoke-pandoc.docx"
test -s "$workdir/smoke-pandoc.docx"

/opt/slides-venv/bin/python - \
  "$workdir/smoke-pandoc.docx" "$workdir/smoke-native.docx" "$workdir/smoke-sheet.xlsx" <<'PY'
import sys
import zipfile

from docx import Document
from lxml import etree
from openpyxl import Workbook, load_workbook

# Assert OOXML content of the pandoc-generated .docx (pandoc wraps the body
# in w:sdt, so descend the full tree rather than Document.paragraphs)
with zipfile.ZipFile(sys.argv[1]) as zf:
    root = etree.fromstring(zf.read("word/document.xml"))
ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
paras = [
    "".join(t.text or "" for t in p.findall(".//w:t", ns))
    for p in root.findall(".//w:p", ns)
]
assert any("Antigravity Docs Smoke Test" in p for p in paras), "pandoc title paragraph missing"
assert any("Smoke paragraph" in p for p in paras), "pandoc body paragraph missing"

# Build a native .docx via python-docx and re-read it
doc = Document()
doc.add_heading("Antigravity Native Docx Smoke", 0)
doc.add_paragraph("Native python-docx + LibreOffice + Poppler QA")
doc.save(sys.argv[2])
native = Document(sys.argv[2])
assert native.paragraphs[0].text == "Antigravity Native Docx Smoke", (
    f"Unexpected native docx heading: {native.paragraphs[0].text!r}"
)

# Write then re-read an .xlsx workbook via openpyxl
wb = Workbook()
ws = wb.active
ws["A1"] = "Antigravity Sheets Smoke"
ws["B2"] = 42
wb.save(sys.argv[3])
wb = load_workbook(sys.argv[3])
ws = wb.active
assert ws["A1"].value == "Antigravity Sheets Smoke", f"Unexpected A1 value: {ws['A1'].value!r}"
assert ws["B2"].value == 42, f"Unexpected B2 value: {ws['B2'].value!r}"
PY

for src in smoke-native.docx smoke-sheet.xlsx; do
  soffice \
    "-env:UserInstallation=file://${workdir}/lo-profile" \
    --headless \
    --norestore \
    --convert-to pdf \
    --outdir "$workdir" \
    "$workdir/$src"

  pdftoppm -png -r 150 "$workdir/${src%.*}.pdf" "$workdir/${src%.*}-page"
  /opt/slides-venv/bin/python - "$workdir/${src%.*}-page-1.png" <<'PY'
import sys
from PIL import Image

with Image.open(sys.argv[1]) as img:
    assert img.size[0] > 0 and img.size[1] > 0, f"Unexpected document PNG size: {img.size}"
PY
done

echo "preso-smoke-check PASS"
