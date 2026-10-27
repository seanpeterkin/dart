"""Render GUIDE.md to GUIDE.pdf, the way the published PDF is made.

    pip install -r tools/requirements-docs.txt
    python tools/build_guide_pdf.py            # writes GUIDE.pdf next to GUIDE.md

Markdown -> HTML (python-markdown) -> PDF (headless Chrome or Chromium; set CHROME to its path if it is
not found). The SHA-256 of GUIDE.md is stamped into the PDF metadata (/DartGuideSha256), and CI fails
when GUIDE.md changes without a rebuilt GUIDE.pdf (tests/tools/check_guide_pdf.py).
"""
import hashlib
import os
import shutil
import subprocess  # nosec B404 - runs the local browser
import sys
import tempfile

import markdown
from pypdf import PdfReader, PdfWriter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MD, PDF = os.path.join(ROOT, "GUIDE.md"), os.path.join(ROOT, "GUIDE.pdf")
META_KEY = "/DartGuideSha256"
CHROMES = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
           "/Applications/Chromium.app/Contents/MacOS/Chromium",
           "google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
CSS = """
@page { size: A4; margin: 18mm 16mm 18mm 16mm; }
body { font-family: -apple-system, "Helvetica Neue", Arial, sans-serif; font-size: 10pt; line-height: 1.5; color: #1d1d1f; }
h1 { font-size: 21pt; line-height: 1.2; margin: 0 0 4pt; color: #111; }
h2 { font-size: 14pt; margin: 22pt 0 6pt; padding-bottom: 3pt; border-bottom: 1px solid #ddd; page-break-after: avoid; }
p, li { orphans: 3; widows: 3; }
code { font-family: "SF Mono", Menlo, Consolas, monospace; font-size: 8.6pt; background: #f2f2f4; padding: 0 3px; border-radius: 3px; }
pre { background: #f6f6f8; border: 1px solid #e3e3e8; border-radius: 6px; padding: 8pt 10pt; overflow: hidden; white-space: pre-wrap; page-break-inside: avoid; }
pre code { background: none; padding: 0; font-size: 8.4pt; }
table { border-collapse: collapse; width: 100%; margin: 8pt 0 10pt; font-size: 8.8pt; page-break-inside: auto; }
tr { page-break-inside: avoid; }
th { background: #f2f2f4; text-align: left; font-weight: 600; }
th, td { border: 1px solid #ddd; padding: 4pt 6pt; vertical-align: top; }
td code, th code { font-size: 8pt; word-break: break-word; }
"""


def source_hash(path=MD):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def html(md_text):
    # `\|` inside table cells is a literal pipe; python-markdown would split the cell on it
    body = markdown.markdown(md_text.replace("\\|", "PIPEPLACEHOLDER"),
                             extensions=["tables", "fenced_code", "sane_lists"]).replace("PIPEPLACEHOLDER", "|")
    return f'<!doctype html><html><head><meta charset="utf-8"><title>DART guide</title><style>{CSS}</style></head><body>{body}</body></html>'


def chrome():
    for c in [os.environ.get("CHROME")] + list(CHROMES):
        if c and (os.path.exists(c) or shutil.which(c)):
            return shutil.which(c) or c
    sys.exit("no Chrome or Chromium found; set CHROME to its path")


def main():
    with open(MD) as f:
        page = html(f.read())
    with tempfile.TemporaryDirectory() as tmp:
        src, raw = os.path.join(tmp, "GUIDE.html"), os.path.join(tmp, "raw.pdf")
        with open(src, "w") as f:
            f.write(page)
        subprocess.run([chrome(), "--headless=new", "--disable-gpu", "--no-pdf-header-footer",  # nosec B603
                        f"--print-to-pdf={raw}", f"file://{src}"], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        writer = PdfWriter(clone_from=PdfReader(raw))
        writer.add_metadata({"/Title": "DART guide", META_KEY: source_hash()})
        with open(PDF, "wb") as f:
            writer.write(f)
    print(f"wrote {os.path.relpath(PDF, ROOT)} ({len(PdfReader(PDF).pages)} pages)")


if __name__ == "__main__":
    main()
