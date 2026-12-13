"""Guard against layouts Vercel's Python builder silently drops from the function bundle."""

from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"


def test_no_package_is_named_public() -> None:
    # Vercel treats any directory named `public` as CDN static assets and leaves it out of the
    # Python function bundle — at any depth. `app/routers/public/` built green, then every
    # request 500'd with `ModuleNotFoundError: app.routers.public` (found 2026-09-15, S4b).
    offenders = sorted(p.relative_to(APP_DIR) for p in APP_DIR.rglob("public") if p.is_dir())
    assert offenders == [], f"rename these packages, Vercel will not bundle them: {offenders}"


def test_the_api_tells_every_crawler_to_stay_out() -> None:
    # 2026-12-13: api/public/ is the one folder Vercel *should* serve from the CDN: robots.txt is
    # answered there, before the Python function, so a bot reading it costs no Active CPU.
    robots = APP_DIR.parent / "public" / "robots.txt"
    assert robots.read_text(encoding="utf-8").splitlines() == ["User-agent: *", "Disallow: /"]
