"""PDF names and versions without the renderers: download filenames, Blob pathnames and the
itinerary's `pdf_version`. Kept apart from the render modules so the routes and services that
only name a PDF never import fpdf2, fontTools or Pillow: those load on the first actual render,
not on every cold start (about a second of CPU each on Vercel).

Blob pathnames: `pdf/{slug}/{version}/Tripsmith-{slug}-itinerary.pdf` — the basename is the
download filename, `pdf/{slug}/` scopes a package's versions, `pdf/` scopes the GC. `version`
(`pdf_version`) hashes what the PDF draws, not `packages.updated_at`: that column only moves
when the package row itself is written, never for a day, a departure, a photo, a seat sold or
the destination's name — and a departure that has passed drops out of the upcoming list, so
yesterday's PDF is never served after its first date is gone.
"""

import hashlib
import json
from pathlib import Path

from pydantic.main import IncEx

from app.business import BUSINESS
from app.schemas.catalog import PackageDetail
from app.schemas.meta import BADGE_LABELS

FONTS_DIR = Path(__file__).resolve().parents[3] / "assets" / "fonts"
PDF_PREFIX = "pdf/"
GALLERY_MAX = 4  # the web's grid: one tall cell + four small (cover excluded)


def pdf_prefix(slug: str) -> str:
    return f"{PDF_PREFIX}{slug}/"


def pdf_filename(slug: str) -> str:
    return f"Tripsmith-{slug}-itinerary.pdf"


def voucher_filename(ref: str) -> str:
    return f"Tripsmith-{ref}-voucher.pdf"


def trip_pack_filename(ref: str) -> str:
    return f"Tripsmith-{ref}-trip-pack.pdf"


def gst_filename(ref: str, number: str) -> str:
    return f"Tripsmith-{ref}-{number.replace('/', '-')}.pdf"


# The renderer is part of the version too: its own source, the formatters it prints through
# (`services/format.py`), the badge labels and the bundled fonts. A deploy that changes any of
# them — or the phone number in the footer — re-renders every PDF once instead of serving the
# old drawing until the next catalog edit. Sources are read as text so a CRLF checkout on
# Windows hashes like the LF one on Vercel; the fonts are binary.
_APP = Path(__file__).resolve().parents[2]
_RENDERER_SOURCES = (
    _APP / "services" / "pdf" / "itinerary.py",
    _APP / "services" / "pdf" / "document.py",
    _APP / "services" / "format.py",
)


def _renderer_hash() -> str:
    h = hashlib.sha256()
    for path in _RENDERER_SOURCES:
        h.update(path.read_text(encoding="utf-8").encode())
    for font in sorted(FONTS_DIR.glob("*.ttf")):
        h.update(font.name.encode())
        h.update(font.read_bytes())
    h.update(json.dumps({str(k): v for k, v in BADGE_LABELS.items()}, sort_keys=True).encode())
    return h.hexdigest()


_RENDERER = _renderer_hash()


# P2: `proof` ("Booked N×", "Last booked") moves every IST day — never drawn, never versioned.
NOT_DRAWN = {"related", "updated_at", "deal", "early_bird", "rating", "reviews", "addons", "proof"}


def pdf_version(pkg: PackageDetail, *, site_url: str, whatsapp_number: str) -> str:
    """16 hex chars over everything `render_itinerary` draws: the package page as served today
    (`NOT_DRAWN`: `related`, `updated_at`, the B12 `deal`, the B13 `rating` / `reviews`, the P8
    `addons`), the two settings it prints, the business block and the renderer. Any change → a
    new pathname; nothing else → the same one."""
    # P3: a date's leader is not drawn either; a leader change must not mint a new PDF.
    exclude: dict[str, IncEx | bool] = {k: True for k in NOT_DRAWN | {"leader"}}
    exclude["departures"] = {"__all__": {"leader"}}
    drawn = pkg.model_dump(mode="json", exclude=exclude)
    payload = [drawn, site_url, whatsapp_number, BUSINESS, _RENDERER]
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def pdf_pathname(slug: str, version: str) -> str:
    return f"{pdf_prefix(slug)}{version}/{pdf_filename(slug)}"
