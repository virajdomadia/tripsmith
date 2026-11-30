"""Settings: every api/ env var from docs/04-technical-design.md §12.

Secrets are `SecretStr | None` so the app imports and constructs with no environment at
all (CI has no secrets, 04 §10) and never reprs a secret. Non-secret keys carry the local
dev defaults from api/.env.example.
"""

import os
from functools import lru_cache
from typing import Any

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The owner login printed on /admin/login (web NEXT_PUBLIC_DEMO_EMAIL, seeded from OWNER_EMAIL).
DEMO_OWNER_EMAIL = "owner@tripsmith.demo"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env.local", env_file_encoding="utf-8", extra="ignore"
    )

    # --- Database (Supabase in production; asyncpg URL). TEST_DATABASE_URL is dev/CI only. ---
    database_url: SecretStr | None = None
    test_database_url: SecretStr | None = None

    # --- Auth ---
    session_secret: SecretStr | None = None
    # V6 (OP-8): the old SESSION_SECRET while one is being rotated. Accepted when a signed link
    # or sign-in code is checked, never used to sign. Remove it once old links have expired.
    session_secret_previous: SecretStr | None = None
    owner_email: str | None = None
    owner_password: SecretStr | None = None
    # P19: the owner login is printed on the site (it's a portfolio demo). True = what an owner
    # does can't reach a real inbox or a real customer's full ID number: customer emails on
    # counter bookings and inbox replies go to OWNER_NOTIFY_EMAIL, and the manifest masks the
    # IDs of anyone but the seeded demo addresses. V2 (SA-1): every customer email the owner
    # (or a waitlist walk) sends goes there too — only the sign-in code and a customer's own receipt
    # reach a real inbox. V2 (SA-3): unset on production (VERCEL_ENV=production) means on; only
    # an explicit 'false' turns it off there, and while on, a live Razorpay key is refused.
    public_demo_owner: bool = False
    # QA 2026-11-19: owner logins that may look but not touch — comma-separated emails. Every
    # POST/PUT/PATCH/DELETE under /admin/* from one of them answers 403 (services/auth/deps.py),
    # GETs still work. Production lists the published demo login, so nobody holding it can change
    # live data; a real owner (scripts/create_owner.py) is not listed. Review 2026-11-27 (C1):
    # unset or blank on production while PUBLIC_DEMO_OWNER is on means DEMO_OWNER_EMAIL, so a
    # lost variable fails safe; elsewhere blank = no read-only owner.
    demo_read_only_emails: str = ""

    # --- Email: SMTP when host, user and password are all set (v2.5 P0: Gmail), else Resend ---
    smtp_host: str | None = None
    smtp_port: int = 587  # STARTTLS
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    resend_api_key: SecretStr | None = None
    email_from: str = "Tripsmith <onboarding@resend.dev>"
    owner_notify_email: str | None = None
    whatsapp_number: str = "919845012345"  # E.164 digits, no "+"; printed in the visitor email

    # --- Storage (Vercel Blob) ---
    blob_read_write_token: SecretStr | None = None

    # --- Rate limiting (Upstash Redis REST) ---
    upstash_redis_rest_url: str | None = None
    upstash_redis_rest_token: SecretStr | None = None

    # --- Payments (Razorpay, test mode; unset = online booking answers 503) ---
    # The key id is public — Checkout.js is opened with it — so only the secret is a SecretStr.
    razorpay_key_id: str | None = None
    razorpay_key_secret: SecretStr | None = None
    # Signs `POST /webhooks/razorpay` (B6); set only where the webhook is registered (production).
    razorpay_webhook_secret: SecretStr | None = None

    # --- Traveller ID numbers (P9, R49) ---
    # Fernet keys, comma-separated, newest first: the first encrypts, any of them decrypts (so a
    # key can be rotated). Unset = ID numbers can't be saved (the rest of the details can).
    id_number_key: SecretStr | None = None

    # --- PDFs ---
    # V7 (Q-2): seconds an emailed PDF (tax invoice, voucher; the itinerary gets this plus its
    # upload margin) may take before the email goes without it (logged). Tests use 30: a loaded
    # runner rendered past 5 s and dropped the attachment.
    # Positive only: 0 would read as "no bound" and a negative value would drop every invoice.
    pdf_render_timeout: float = Field(default=5.0, gt=0)

    # --- AI concierge (v3 C1): Gemini free tier, billing off. No key = POST /chat answers 503 ---
    gemini_api_key: SecretStr | None = None
    ai_model: str = "gemini-3.5-flash-lite"
    # Used when the first model answers 429 (its 15 RPM burst) or 5xx; it has its own 500 RPD.
    ai_model_fallback: str = "gemini-3.1-flash-lite"
    # Site-wide turns, held in Postgres (chat_budget) so they hold if Upstash fails open.
    chat_daily_limit: int = Field(default=100, ge=0)  # per IST day
    chat_monthly_limit: int = Field(default=1500, ge=0)  # per IST calendar month

    # --- Cross-service URLs ---
    web_url: str = "http://localhost:3000"
    revalidate_secret: SecretStr | None = None
    site_url: str = "http://localhost:3000"

    # --- v4 MCP server ---
    # Extra Host values /mcp accepts, comma-separated, on top of Vercel's own deployment hosts
    # (services/mcp/server.allowed_hosts). Unset is fine on Vercel; tests set it.
    mcp_hosts: str = ""
    # 4.2: the api's public origin (OAuth issuer; `<it>/mcp/account` is the token resource),
    # e.g. https://tripsmith-api.virajdomadia.com. Unset on Vercel = the production domain.
    api_public_url: str = ""

    @model_validator(mode="before")
    @classmethod
    def _demo_owner_on_in_production(cls, data: Any) -> Any:
        """SA-3: a lost PUBLIC_DEMO_OWNER must fail safe, not open. VERCEL_ENV is Vercel's own
        system variable (not one of ours), so it is read from the process env."""
        if isinstance(data, dict) and data.get("public_demo_owner") in (None, ""):
            data = {**data, "public_demo_owner": os.environ.get("VERCEL_ENV") == "production"}
        return data

    @model_validator(mode="after")
    def _demo_login_read_only_in_production(self) -> "Settings":
        """Review 2026-11-27 (C1): the same for the read-only list — while the published login
        is on in production, a lost DEMO_READ_ONLY_EMAILS still leaves it read-only."""
        production = os.environ.get("VERCEL_ENV") == "production"
        if production and self.public_demo_owner and not self.demo_read_only_emails.strip():
            self.demo_read_only_emails = DEMO_OWNER_EMAIL
        return self

    def read_only_emails(self) -> frozenset[str]:
        """`DEMO_READ_ONLY_EMAILS`, trimmed and lower-cased (emails are stored lower-cased)."""
        return frozenset(
            e.strip().lower() for e in self.demo_read_only_emails.split(",") if e.strip()
        )

    def verify_secrets(self) -> tuple[str, ...]:
        """What a signed link or sign-in code is checked against: SESSION_SECRET, then
        SESSION_SECRET_PREVIOUS. Empty without a SESSION_SECRET (local dev)."""
        if not self.session_secret or not self.session_secret.get_secret_value():
            return ()
        found = (self.session_secret, self.session_secret_previous)
        return tuple(s.get_secret_value() for s in found if s and s.get_secret_value())


@lru_cache
def get_settings() -> Settings:
    """FastAPI dependency; cached so the env file is read once per process."""
    return Settings()
