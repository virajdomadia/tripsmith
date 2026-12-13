"""What a Vercel cold start imports. Every request to a cold function pays `import app.main` in
Active CPU (the Hobby limit that paused the account on 2026-12-09), so the heavy libraries only
a few routes need load on first use: fpdf2 (with fontTools) on the first PDF render, Pillow on
the first image upload or render."""

import subprocess
import sys
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]
LAZY = ("fpdf", "fontTools", "PIL")


def test_importing_the_app_loads_no_pdf_or_image_library() -> None:
    probe = f"import sys, app.main; print(sorted(m for m in {LAZY!r} if m in sys.modules))"
    proc = subprocess.run(  # noqa: S603 — our own module under this interpreter
        [sys.executable, "-c", probe],
        cwd=API_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "[]", f"loaded at import, make them lazy: {proc.stdout}"
