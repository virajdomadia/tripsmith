"""App factory. Vercel's FastAPI preset imports the module-level `app` from here."""

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp

from app.config import Settings, get_settings
from app.errors import install_error_handlers
from app.infra.db import dispose_engine
from app.infra.email import build_email_sender
from app.infra.pending import build_pending_store
from app.infra.ratelimit import build_rate_limiter
from app.infra.razorpay import build_razorpay
from app.infra.storage import LOCAL_STORE_DIR, build_store
from app.middleware import (
    BlankQueryParamsMiddleware,
    ChatCorsMiddleware,
    FreshQueryMiddleware,
    HeadAsGetMiddleware,
    RequestIdMiddleware,
    SecurityHeadersMiddleware,
)
from app.routers import auth, oauth
from app.routers.admin import bookings as admin_bookings
from app.routers.admin import calendar as admin_calendar
from app.routers.admin import conversations as admin_conversations
from app.routers.admin import counter as admin_counter
from app.routers.admin import coupons as admin_coupons
from app.routers.admin import dashboard as admin_dashboard
from app.routers.admin import destinations as admin_destinations
from app.routers.admin import enquiries as admin_enquiries
from app.routers.admin import exports as admin_exports
from app.routers.admin import leaders as admin_leaders
from app.routers.admin import mcp_actions as admin_mcp_actions
from app.routers.admin import package_images as admin_package_images
from app.routers.admin import packages as admin_packages
from app.routers.admin import reports as admin_reports
from app.routers.admin import reviews as admin_reviews
from app.routers.site import (
    account,
    bookings,
    calendar,
    catalog,
    chat,
    compare,
    enquiries,
    health,
    meta,
    pdf,
    saved,
    views,
    vouchers,
    waitlist,
    webhooks,
)
from app.routers.site import alerts as site_alerts
from app.routers.site import leaders as site_leaders
from app.services.ai.gemini import models_from_settings
from app.services.mcp import server as mcp_server
from app.services.pdf.service import PdfService

log = logging.getLogger(__name__)


def _check_keyed_hashing(settings: Settings) -> None:
    """`services/enquiries.hash_ip` keys its digest with `SESSION_SECRET` (H4, docs/12).

    Nothing else reads that variable — it is reserved for v2's OTP — so a deployment that never
    set it would look healthy while storing an unkeyed digest of every visitor's address, which
    is enumerable over IPv4. Say so loudly on a deployment; locally there is nothing to protect.
    ERROR rather than WARNING so it stands out in the logs.
    """
    if os.environ.get("VERCEL") and not settings.session_secret:
        log.error(
            "SESSION_SECRET is unset: enquiry IP hashes are unkeyed and can be reversed by "
            "enumeration. Set it on this project (see docs/12-security-performance.md)."
        )


def chat_origins(settings: Settings) -> list[str]:
    """The web origins allowed to call `POST /chat` from the browser."""
    return sorted({u.rstrip("/") for u in (settings.web_url, settings.site_url) if u})


class TripsmithApi(FastAPI):
    """FastAPI with `HeadAsGetMiddleware` around the *finished* stack — outside even Starlette's
    ServerErrorMiddleware, which `add_middleware` cannot reach. Only there does every body a HEAD
    could produce get dropped, the unhandled-500 envelope included (a body on a HEAD response
    is a protocol error in h11)."""

    def build_middleware_stack(self) -> ASGIApp:
        return HeadAsGetMiddleware(super().build_middleware_stack())


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # The engine is created lazily by the first session (infra/db.py); only disposal lives here.
    # v4: /mcp needs the MCP SDK's session manager running, and the SDK's own (sub-app) lifespan
    # never runs inside FastAPI, so it is entered here.
    try:
        async with (
            app.state.mcp_session_manager.run(),
            app.state.mcp_account_session_manager.run(),  # 4.2: /mcp/account
        ):
            yield
    finally:
        await dispose_engine()


def create_app(settings: Settings | None = None) -> FastAPI:
    """`settings` lets tests build an app regardless of the local .env."""
    settings = settings or get_settings()
    app = TripsmithApi(
        title="Tripsmith API",
        version="0.1.0",
        docs_url="/docs",
        redoc_url=None,  # ReDoc off (06 C0)
        lifespan=lifespan,
    )
    app.state.settings = settings  # read by infra.db.get_session
    app.state.rate_limiter = build_rate_limiter(settings)  # swapped by tests; read by routers
    app.state.pending_store = build_pending_store(settings)  # swapped by tests; read by MCP
    app.state.email_sender = build_email_sender(settings)  # swapped by tests; read by routers
    app.state.razorpay = build_razorpay(settings)  # None when unset; swapped by tests
    app.state.store = build_store(settings)  # Vercel Blob or None; read by services/pdf
    app.state.pdf = PdfService(app.state.store, settings)  # swapped by tests; read by routers
    # v3: [AI_MODEL, AI_MODEL_FALLBACK], or None without GEMINI_API_KEY (the SDK itself is only
    # imported on the first chat turn). Swapped for a scripted fake by tests.
    app.state.chat_models = models_from_settings(settings)

    _check_keyed_hashing(settings)
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(BlankQueryParamsMiddleware)
    app.add_middleware(FreshQueryMiddleware)
    app.add_middleware(ChatCorsMiddleware, origins=chat_origins(settings))
    # Last call = outermost (Starlette inserts each at index 0 and wraps the list in reverse), so
    # this one sees every response the stack below can produce — including one from a middleware
    # added here later that answers without delegating. Keep it at the bottom of this block.
    app.add_middleware(SecurityHeadersMiddleware)

    install_error_handlers(app)

    app.include_router(health.router)
    app.include_router(meta.router)
    app.include_router(auth.router)
    app.include_router(oauth.router)
    app.include_router(oauth.apps_router)
    app.include_router(admin_bookings.router)
    app.include_router(admin_dashboard.router)
    app.include_router(admin_destinations.router)
    app.include_router(admin_leaders.router)
    app.include_router(admin_enquiries.router)
    app.include_router(admin_conversations.router)
    app.include_router(admin_packages.router)
    app.include_router(admin_package_images.router)
    app.include_router(admin_reviews.router)
    app.include_router(admin_coupons.router)
    app.include_router(admin_counter.router)
    app.include_router(admin_calendar.router)
    app.include_router(admin_reports.router)
    app.include_router(admin_exports.router)
    app.include_router(admin_mcp_actions.router)
    app.include_router(catalog.router)
    app.include_router(compare.router)
    app.include_router(site_leaders.router)
    app.include_router(pdf.router)
    app.include_router(enquiries.router)
    app.include_router(bookings.router)
    app.include_router(vouchers.router)
    app.include_router(calendar.router)
    app.include_router(account.router)
    app.include_router(saved.router)
    app.include_router(webhooks.router)
    app.include_router(views.router)
    app.include_router(waitlist.router)
    app.include_router(chat.router)
    app.include_router(site_alerts.router)
    # v4: /mcp; 4.2: /mcp/account and its OAuth routes
    managers = mcp_server.mount(app, settings, os.environ)
    app.state.mcp_session_manager, app.state.mcp_account_session_manager = managers

    # Dev only: `scripts/seed.py --local` mirrors photos to api/.seed-photos (gitignored, never
    # deployed) and points image URLs here; on Vercel photos come from Blob. `check_dir=False`
    # so a dev server started before the first local seed serves the folder once it appears.
    if not os.environ.get("VERCEL"):
        app.mount(
            "/seed-photos",
            StaticFiles(directory=LOCAL_STORE_DIR, check_dir=False),
            name="seed-photos",
        )
    return app


app = create_app()
