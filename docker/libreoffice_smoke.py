"""Image build check for Word uploads (docs/ops/libreoffice.md).

Run by the Dockerfile after LibreOffice is copied in: builds a one-line
.docx with the standard library, converts it the way AutoGrader/word_files.py
does (headless, Word filter forced) and fails the build unless a PDF comes
out. Uses no app code and no settings, so it needs no secrets.

Usage: python docker/libreoffice_smoke.py /opt/libreoffice26.8/program/soffice
"""

import os
import subprocess  # nosec B404 - runs the image's own soffice at build time
import sys
import tempfile
import zipfile
from pathlib import Path

CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/'
    'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    "</Types>"
)
RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
    'relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats'
    '.org/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/></Relationships>'
)
DOCUMENT = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/'
    '2006/main"><w:body><w:p><w:r><w:t>Image build check</w:t></w:r></w:p>'
    "</w:body></w:document>"
)


def main(soffice: str) -> int:
    with tempfile.TemporaryDirectory() as work:
        source = Path(work) / "check.docx"
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("[Content_Types].xml", CONTENT_TYPES)
            archive.writestr("_rels/.rels", RELS)
            archive.writestr("word/document.xml", DOCUMENT)
        out = Path(work) / "out"
        result = subprocess.run(  # nosec B603 - fixed argv, no shell
            [
                soffice,
                "--headless",
                "--norestore",
                "--nolockcheck",
                f"-env:UserInstallation=file://{work}/profile",
                "--infilter=MS Word 2007 XML",
                "--convert-to",
                "pdf:writer_pdf_Export",
                "--outdir",
                str(out),
                str(source),
            ],
            env={"PATH": "/usr/bin:/bin", "HOME": work, "TMPDIR": work},
            capture_output=True,
            timeout=120,
            check=False,
        )
        pdf = out / "check.pdf"
        if result.returncode != 0 or not pdf.exists():
            sys.stderr.write(result.stderr.decode(errors="replace"))
            print(f"LibreOffice build check FAILED (exit {result.returncode})")
            return 1
        if not pdf.read_bytes().startswith(b"%PDF-"):
            print("LibreOffice build check FAILED (output is not a PDF)")
            return 1
    print("LibreOffice build check OK: a .docx converted to PDF")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else os.environ["SOFFICE"]))
