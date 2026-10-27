"""Fail when GUIDE.pdf was not rebuilt after GUIDE.md changed (#40).

tools/build_guide_pdf.py stamps the SHA-256 of GUIDE.md into the PDF metadata; this compares it.
"""
import hashlib
import os
import sys

from pypdf import PdfReader

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

with open(os.path.join(ROOT, "GUIDE.md"), "rb") as f:
    want = hashlib.sha256(f.read()).hexdigest()
got = (PdfReader(os.path.join(ROOT, "GUIDE.pdf")).metadata or {}).get("/DartGuideSha256")
if got != want:
    sys.exit(f"GUIDE.pdf is stale (built from GUIDE.md {str(got)[:12]}, GUIDE.md is now {want[:12]}); "
             "rebuild it with: python tools/build_guide_pdf.py")
print(f"GUIDE.pdf matches GUIDE.md ({want[:12]})")
