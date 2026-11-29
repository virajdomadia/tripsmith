"""Enquiries sent from an AI assistant: the masked, plain-text summary the customer approves,
and the preview / confirm flow behind MCP's previewEnquiry and confirmEnquiry. No business logic
lives in app/services/mcp/; the enquiry itself is made only by `submit_enquiry`.

preview validates exactly as `POST /enquiries` does, counts the preview limits and parks the raw
args under a one-time code for five minutes. confirm takes the code (once), checks the summary
is the one the customer saw, counts the send limits and submits. Every outage refuses (fail
closed). Args, contact details and codes are never logged; refusals are logged by kind only.
"""

import hashlib
import json
import logging
import secrets
import unicodedata
from dataclasses import dataclass
from typing import Any

from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.errors import ApiError, field_errors_from
from app.infra.email import EmailSender
from app.infra.pending import PendingStore, PendingUnavailable
from app.infra.ratelimit import RateLimiter
from app.schemas.enquiries import EnquiryCreate, EnquiryCreated
from app.services.enquiries import hash_ip, live_package, mailbox, submit_enquiry
from app.services.format import inr, short_name
from app.services.pdf.service import PdfService

log = logging.getLogger(__name__)

PENDING_TTL = 300
ASSISTANT_UA_PREFIX = "mcp:"
# One refusal for an expired, reused, unknown or changed preview, so it leaks nothing about which;
# it says how to get it right, since a model that rewords the summary is the likely cause.
PREVIEW_GONE = (
    "That preview has expired, was already used, or its summary was changed. Run "
    "previewEnquiry again, show the customer the new summary, and pass it to confirmEnquiry "
    "exactly as returned, character for character."
)
CHAT_HANDOFF_REFUSED = "Choose another enquiry type"
DAY, HOUR = 86400, 3600
PREVIEW_LIMIT = 10  # per phone and per email, per hour
SEND_CONTACT_LIMIT = 3  # per phone and per email, per day
SEND_PACKAGE_LIMIT = 20  # per package, per hour
SEND_ALL_LIMIT = 30  # every assistant enquiry together, per hour
_DROPPED = ("website", "conversationId", "conversation_id")  # honeypot; chat handoff only
# What preview parks: the form's fields by either name, never a caller's extra keys (review
# 2026-11-29 L4: EnquiryCreate ignores them, so they would reach Upstash unchecked).
_FIELDS = {n for name, f in EnquiryCreate.model_fields.items() for n in (name, f.alias)} - {
    None,
    *_DROPPED,
}
# Zero-width joiners shape Indian scripts and emoji; every other invisible format character
# (bidi overrides, zero-width space) could make the approval prompt read unlike what is sent.
_KEEP_FORMAT = {"\u200c", "\u200d"}

_QUOTES = str.maketrans(
    {"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'", "\u2026": "..."}
)
_MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
# type value -> (lead without a package, lead with one)
_LEADS = {
    "custom": ("Custom trip enquiry", "Custom trip enquiry about {}"),
    "contact": ("General enquiry", "General enquiry"),
    "callback": ("Callback request", "Callback request about {}"),
    "group": ("Group enquiry", "Group enquiry about {}"),
}


def mask_phone(phone: str) -> str:
    return f"ending {phone[-4:]}"


def mask_email(email: str) -> str:
    local, _, domain = email.rpartition("@")
    return f"{local[:1] if len(local) > 1 else ''}***@{domain}"


def plain_text(text: str, limit: int = 200) -> str:
    visible = (
        c
        for c in text.translate(_QUOTES)
        if c.isspace() or c in _KEEP_FORMAT or unicodedata.category(c) not in ("Cc", "Cf")
    )
    s = " ".join("".join(visible).split())
    return s[:limit] + "..." if len(s) > limit else s


def enquiry_summary(payload: EnquiryCreate, package_name: str | None) -> str:
    kind = payload.type.value
    none_lead, with_lead = _LEADS.get(kind, ("Enquiry", "Enquiry about {}"))
    parts = [with_lead.format(plain_text(package_name, 120)) if package_name else none_lead]
    if payload.travel_month:
        parts.append(
            f"for {_MONTH_NAMES[payload.travel_month.month - 1]} {payload.travel_month.year}"
        )
    head = " ".join(parts)
    adults = f"{payload.adults} adult{'s' if payload.adults != 1 else ''}"
    pieces = [head, adults]
    if payload.children:
        pieces.append(f"{payload.children} child{'ren' if payload.children != 1 else ''}")
    pieces += [
        f"from {plain_text(short_name(payload.name), 80)}",
        f"phone {mask_phone(payload.phone)}",
        f"email {mask_email(payload.email)}",
    ]
    sentences = [", ".join(pieces) + "."]
    if payload.preferred_dates:
        sentences.append(f'Preferred dates: "{plain_text(payload.preferred_dates)}".')
    if payload.budget_paise:
        sentences.append(f"Budget: Rs {inr(payload.budget_paise // 100)[1:]} per person.")
    if payload.changes:
        sentences.append(f'Changes: "{plain_text(payload.changes)}".')
    if payload.message:
        sentences.append(f'Message: "{plain_text(payload.message)}".')
    return " ".join(sentences)


@dataclass(frozen=True)
class EnquiryPreview:
    summary: str
    confirm_code: str
    expires_in_seconds: int


def enquiry_form_url(settings: Settings) -> str:
    return f"{settings.site_url}/contact#enquire"


def send_limit_message(site_url: str) -> str:
    """The one refusal for every preview and send limit. No wait time: a day-long wait would say a
    per-contact limit was hit, so the phone or email has been used (review 2026-11-29 L1)."""
    return (
        "Tripsmith can't take another enquiry from here right now. Try again later, or use the "
        f"enquiry form: {site_url}/contact#enquire"
    )


def _unavailable(settings: Settings, kind: str) -> ApiError:
    log.warning("Assistant enquiry refused: %s unavailable", kind)
    return ApiError(
        "internal",
        "Tripsmith can't take enquiries from here right now. Use the enquiry form: "
        f"{enquiry_form_url(settings)}",
        reason="unavailable",
        status=503,
    )


def _preview_gone(kind: str) -> ApiError:
    log.info("Assistant enquiry refused: preview %s", kind)
    return ApiError("not_found", PREVIEW_GONE, reason="preview_gone")


def _pending_key(code: str) -> str:
    return "mcp-enq:" + hashlib.sha256(code.encode()).hexdigest()


def _validate(args: dict[str, Any]) -> EnquiryCreate:
    """Field errors exactly as `POST /enquiries` returns them (the route's loc starts at body)."""
    try:
        return EnquiryCreate.model_validate(args)
    except ValidationError as exc:
        errors = [{**err, "loc": ("body", *err["loc"])} for err in exc.errors()]
        raise ApiError(
            "validation",
            "Request validation failed",
            field_errors=field_errors_from(RequestValidationError(errors)),
        ) from None


def _contact_keys(payload: EnquiryCreate, settings: Settings) -> tuple[str, str]:
    """Limiter key parts for the contact: keyed hashes, never the phone or email. The email's
    inbox, so `a+1@` and `a+2@` share one limit (review 2026-11-29 M1)."""
    secret = settings.session_secret.get_secret_value() if settings.session_secret else None
    return (
        "phone:" + hash_ip(f"phone:{payload.phone}", secret=secret),
        "email:" + hash_ip(f"email:{mailbox(payload.email)}", secret=secret),
    )


async def _check_limits(
    limiter: RateLimiter, hits: list[tuple[str, int, int]], settings: Settings, kind: str
) -> None:
    """Hit each limit in turn and stop at the first that refuses. Degraded refuses too."""
    for key, limit, window in hits:
        result = await limiter.hit(key, limit=limit, window_seconds=window)
        if result.degraded:
            raise _unavailable(settings, "limiter")
        if not result.allowed:
            log.info("Assistant enquiry refused: %s limit", kind)
            raise ApiError("rate_limited", send_limit_message(settings.site_url))


async def preview_enquiry(
    db: AsyncSession,
    args: dict[str, Any],
    *,
    limiter: RateLimiter,
    store: PendingStore,
    settings: Settings,
) -> EnquiryPreview:
    cleaned = {k: v for k, v in args.items() if k in _FIELDS}
    if cleaned.get("type") == "chat-handoff":
        raise ApiError(
            "validation", "Request validation failed", field_errors={"type": CHAT_HANDOFF_REFUSED}
        )
    payload = _validate(cleaned)
    package = await live_package(db, payload.package_slug) if payload.package_slug else None
    phone, email = _contact_keys(payload, settings)
    await _check_limits(
        limiter,
        [(f"mcp-prev:{phone}", PREVIEW_LIMIT, HOUR), (f"mcp-prev:{email}", PREVIEW_LIMIT, HOUR)],
        settings,
        "preview",
    )
    summary = enquiry_summary(payload, package.name if package else None)
    code = secrets.token_urlsafe(24)
    value = json.dumps({"args": cleaned, "summary": summary})
    try:
        await store.put(_pending_key(code), value, ttl_seconds=PENDING_TTL)
    except PendingUnavailable:
        raise _unavailable(settings, "pending store") from None
    return EnquiryPreview(summary=summary, confirm_code=code, expires_in_seconds=PENDING_TTL)


async def confirm_enquiry(
    db: AsyncSession,
    confirm_code: str,
    summary: str,
    *,
    limiter: RateLimiter,
    store: PendingStore,
    settings: Settings,
    sender: EmailSender,
    pdf: PdfService,
    ip: str,
    client_name: str | None,
) -> tuple[EnquiryCreated, str]:
    try:
        raw = await store.take(_pending_key(confirm_code))  # once: a wrong summary uses it up
    except PendingUnavailable:
        raise _unavailable(settings, "pending store") from None
    if raw is None:
        raise _preview_gone("missing")
    stored = json.loads(raw)
    if summary != stored["summary"]:
        raise _preview_gone("mismatch")
    payload = _validate(stored["args"])
    phone, email = _contact_keys(payload, settings)
    hits = [
        (f"mcp-enq:{phone}", SEND_CONTACT_LIMIT, DAY),
        (f"mcp-enq:{email}", SEND_CONTACT_LIMIT, DAY),
    ]
    if payload.package_slug:
        hits.append((f"mcp-enq:pkg:{payload.package_slug}", SEND_PACKAGE_LIMIT, HOUR))
    hits.append(("mcp-enq:all", SEND_ALL_LIMIT, HOUR))
    await _check_limits(limiter, hits, settings, "send")
    created = await submit_enquiry(
        db,
        payload,
        ip=ip,
        user_agent=f"{ASSISTANT_UA_PREFIX}{client_name or 'unknown'}"[:300],
        sender=sender,
        settings=settings,
        pdf=pdf,
    )
    return created, stored["summary"]
