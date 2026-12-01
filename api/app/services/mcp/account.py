"""MCP 4.2: the customer's tools on /mcp/account (spec "Tools → Customer").

A thin adapter, like `adapter.py`: reads go to the site's own account services, writes through
`services/pending_actions.py` to `services/account_actions.py`. This module shapes results only.

Data rules: results are built from allow-lists, never by passing the site's booking detail
through, so ID numbers, dates of birth, emergency contacts, food, allergies and medical notes
never leave (the traveller details form stays a link to the site). A customer sees only their
own bookings (the services' `owned_by`); another customer's ref reads as "not found".
"""

from dataclasses import dataclass
from typing import Any

from mcp.types import ToolAnnotations

from app.errors import ApiError
from app.infra.ratelimit import RateLimiter
from app.models import User
from app.routers.site.saved import SAVED_LIMIT, SAVED_WINDOW_SECONDS
from app.services import saved
from app.services.account import get_booking, list_bookings, owns_booking
from app.services.account_actions import ACTIONS, NOT_YOURS, day, rs
from app.services.auth.deps import READ_ONLY_MESSAGE, READ_ONLY_REASON
from app.services.booking.changes import change_options
from app.services.booking.voucher import voucher_path
from app.services.mcp.adapter import READ_ONLY, McpTool
from app.services.pending_actions import Ctx, confirm, fresh_user, preview

CONFIRM = "confirmAction"
WRITES = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
# Spec: every write tool is `readOnlyHint: false`. A preview only parks a pending row.
PREVIEWS = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)
CONFIRMS = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
)

_REF = {"type": "string", "description": "The booking ref, e.g. TB-7F3K2Q (from myBookings)"}
_SLUG = {"type": "string", "description": "The package slug (from searchPackages)"}


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required}


# name → (description, input schema, hints)
_TOOLS: dict[str, tuple[str, dict[str, Any], ToolAnnotations]] = {
    "myBookings": (
        "The signed-in customer's Tripsmith bookings, newest first: ref, trip, dates, status, "
        "what is paid and what is due.",
        _schema({}, []),
        READ_ONLY,
    ),
    "getMyBooking": (
        "One of the customer's bookings: status, travellers' names, payments, balance due and "
        "by when, cancellation or review state, what can still be changed, a short-lived "
        "voucher link and a link to manage it on Tripsmith's site. Traveller ID, date of birth "
        "and medical details are never shown here.",
        _schema({"ref": _REF}, ["ref"]),
        READ_ONLY,
    ),
    "mySavedTrips": (
        "The trips the customer saved (the heart on Tripsmith's site), with the next date "
        "that has seats.",
        _schema({}, []),
        READ_ONLY,
    ),
    "saveTrip": (
        "Save a trip to the customer's list (the heart on the site). Harmless and reversible.",
        _schema({"slug": _SLUG}, ["slug"]),
        WRITES,
    ),
    "unsaveTrip": (
        "Remove a trip from the customer's saved list.",
        _schema({"slug": _SLUG}, ["slug"]),
        WRITES,
    ),
    "requestCancellation": (
        "Ask Tripsmith to cancel a booking, step 1 of 2. Changes nothing: returns a summary "
        "with today's refund tier and a confirmCode. Show the summary to the customer and call "
        "confirmAction only after they say yes. Tripsmith decides the request, usually within a "
        "day; the booking stays confirmed until then.",
        _schema(
            {
                "ref": _REF,
                "reason": {
                    "type": "string",
                    "description": "Why, in the customer's words (10 to 500 characters)",
                },
            },
            ["ref", "reason"],
        ),
        PREVIEWS,
    ),
    "changeBookingDate": (
        "Move a booking to another date of the same trip. Without departureId: lists the dates "
        "it can move to, each priced. With departureId: step 1 of 2, changes nothing and returns "
        "a summary and a confirmCode for confirmAction; if the move costs money, it returns a "
        "link to pay on Tripsmith's site instead (payments never happen here).",
        _schema(
            {"ref": _REF, "departureId": {"type": "string", "description": "From the options"}},
            ["ref"],
        ),
        PREVIEWS,
    ),
    "submitReview": (
        "Review a completed trip, step 1 of 2: changes nothing, returns a summary and a "
        "confirmCode for confirmAction. One review per booking, final once sent.",
        _schema(
            {
                "ref": _REF,
                "rating": {"type": "integer", "minimum": 1, "maximum": 5},
                "text": {"type": "string", "description": "20 to 1000 characters"},
            },
            ["ref", "rating", "text"],
        ),
        PREVIEWS,
    ),
    CONFIRM: (
        "Make a change the customer approved: pass the confirmCode and the summary from the "
        "preview (requestCancellation, changeBookingDate, submitReview), the summary unchanged. "
        "Call it only after the customer said yes to that exact summary in this conversation. "
        "A code works once, for 5 minutes.",
        _schema(
            {
                "confirmCode": {"type": "string", "description": "From the preview"},
                "summary": {"type": "string", "description": "The preview's summary, unchanged"},
            },
            ["confirmCode", "summary"],
        ),
        CONFIRMS,
    ),
    "updateTravellerDetails": (
        "Traveller details (ID, date of birth, emergency contact, food, medical) are entered "
        "only on Tripsmith's own form, never here: returns the link to it.",
        _schema({"ref": _REF}, ["ref"]),
        READ_ONLY,
    ),
    "payBalance": (
        "Returns the link to pay a booking's balance on Tripsmith's site. Payments never "
        "happen here.",
        _schema({"ref": _REF}, ["ref"]),
        READ_ONLY,
    ),
    "addExtras": (
        "Returns the link to add extras to a booking on Tripsmith's site, where they are paid.",
        _schema({"ref": _REF}, ["ref"]),
        READ_ONLY,
    ),
}
NAMES = tuple(_TOOLS)
_LINKS = {"updateTravellerDetails": "details", "payBalance": "balance", "addExtras": "extras"}


def tool_list() -> list[McpTool]:
    return [McpTool(n, d, s, h) for n, (d, s, h) in _TOOLS.items()]


@dataclass(frozen=True)
class Who:
    user_id: str
    grant_id: str
    client_id: str


def booking_url(site_url: str, ref: str) -> str:
    return f"{site_url.rstrip('/')}/account/bookings/{ref}"


def _ref(args: dict[str, Any]) -> str:
    ref = args.get("ref")
    if not isinstance(ref, str) or not ref.strip():
        raise ApiError("validation", "Pass the booking ref, e.g. TB-7F3K2Q")
    return ref.strip().upper()


async def _detail(user: User, ctx: Ctx, ref: str, db: Any, api_url: str) -> dict[str, Any]:
    """The allow-listed view of one booking (Data rules: no traveller detail values)."""
    settings = ctx.state.settings
    b = await get_booking(db, user, ref, today=ctx.today, settings=settings)
    if b is None:
        raise ApiError("not_found", NOT_YOURS)
    secret = settings.session_secret.get_secret_value() if settings.session_secret else None
    voucher = voucher_path(b.ref, secret) if b.has_voucher else None
    return {
        "ref": b.ref,
        "status": b.status.value,
        "package": {"name": b.package_name, "slug": b.package_slug},
        "destination": b.destination,
        "departureCity": b.departure_city,
        "departs": b.departs.isoformat(),
        "returns": b.returns.isoformat(),
        "nights": b.nights,
        "travellers": [{"name": t.name, "occupancy": t.occupancy.value} for t in b.travellers],
        "leadContact": {"name": b.lead_name, "phone": b.lead_phone, "email": b.lead_email},
        "totalPaise": b.total_paise,
        "paidPaise": b.paid_paise,
        "payments": [
            {"amountPaise": p.amount_paise, "paidAt": p.paid_at.isoformat()} for p in b.payments
        ],
        "balance": None
        if b.balance is None
        else {
            "duePaise": b.balance.balance_paise,
            "dueOn": b.balance.due_on.isoformat(),
            "canPayOnline": b.balance.open,
        },
        "cancellation": None
        if b.cancellation is None
        else {
            "status": b.cancellation.status.value,
            "requestedAt": b.cancellation.requested_at.isoformat(),
            "refundPaise": b.cancellation.refund_paise,
        },
        "canRequestCancellation": b.can_request_cancellation,
        "changeDate": {"open": b.change.open, "reason": b.change.reason},
        "extras": {"open": b.extras.open, "reason": b.extras.reason},
        "review": None
        if b.review is None
        else {"rating": b.review.rating, "state": b.review.state.value},
        "canReview": b.can_review,
        "travellerDetails": {
            "complete": b.details.complete,
            "of": len(b.details.travellers),
            "editOnSite": b.details.state == "open",
        },
        "checklist": [{"label": c.label, "done": c.done} for c in b.checklist],
        "readinessPercent": b.readiness.percent if b.readiness else None,
        "tripLeader": b.leader_name,
        "documents": [d.title for d in b.documents],
        "voucherUrl": f"{api_url}{voucher}" if voucher else None,
        "voucherUrlNote": "Valid for 30 minutes" if voucher else None,
        "manageUrl": booking_url(settings.site_url, b.ref),
    }


async def _bookings(db: Any, user: User, ctx: Ctx) -> dict[str, Any]:
    name, email = user.name, user.email
    rows = await list_bookings(db, user)
    return {
        "name": name,
        "email": email,
        "today": ctx.today.isoformat(),
        "bookings": [
            {
                "ref": b.ref,
                "status": b.status.value,
                "package": b.package_name,
                "destination": b.destination,
                "departs": b.departs.isoformat(),
                "travellers": b.travellers,
                "totalPaise": b.total_paise,
                "paidPaise": b.paid_paise,
                "balanceDueOn": b.balance_due_on.isoformat() if b.balance_due_on else None,
                "cancellation": b.cancellation.value if b.cancellation else None,
                "canReview": b.can_review,
            }
            for b in rows
        ],
    }


async def _options(db: Any, user: User, ref: str, ctx: Ctx) -> dict[str, Any]:
    o = await change_options(db, user, ref, now=ctx.now)
    return {
        "currentDate": o.current_date.isoformat(),
        "changeFeePaise": o.fee_paise,
        "options": [
            {
                "departureId": x.departure_id,
                "date": x.date.isoformat(),
                "label": day(x.date),
                "bookable": x.bookable,
                "newTotal": rs(x.total_paise),
                "payNow": rs(x.pay_now_paise),
                "refund": rs(x.refund_paise),
            }
            for x in o.options
        ],
        "next": "Ask the customer which date, then call changeBookingDate with its departureId.",
    }


async def _save(db: Any, user: User, name: str, args: dict[str, Any], ctx: Ctx) -> dict[str, Any]:
    if user.email.lower() in ctx.state.settings.read_only_emails():
        raise ApiError("forbidden", READ_ONLY_MESSAGE, reason=READ_ONLY_REASON)
    slug = args.get("slug")
    if not isinstance(slug, str) or not slug:
        raise ApiError("validation", "Pass the package slug")
    limiter: RateLimiter = ctx.state.rate_limiter
    hit = await limiter.hit(
        f"saved:{user.id}", limit=SAVED_LIMIT, window_seconds=SAVED_WINDOW_SECONDS
    )
    if hit.degraded or not hit.allowed:
        raise ApiError("rate_limited", "Too many saves. Try again in a few minutes.")
    user_id = user.id
    if name == "saveTrip":
        out = await saved.save(db, user_id, slug, now=ctx.now)
    else:
        out = await saved.unsave(db, user_id, slug)
    return {"saved": out.slugs}


async def call(
    db: Any, who: Who, name: str, args: dict[str, Any], ctx: Ctx, api_url: str
) -> dict[str, Any]:
    """One customer tool call → its result; an `ApiError` becomes `{error, fieldErrors?}`."""
    try:
        user = await fresh_user(db, who.user_id)
        site = ctx.state.settings.site_url
        if name == "myBookings":
            return await _bookings(db, user, ctx)
        if name == "getMyBooking":
            return await _detail(user, ctx, _ref(args), db, api_url)
        if name == "mySavedTrips":
            trips = await saved.trips(db, user.id, today=ctx.today, now=ctx.now)
            return {"items": [i.model_dump(mode="json", by_alias=True) for i in trips.items]}
        if name in ("saveTrip", "unsaveTrip"):
            return await _save(db, user, name, args, ctx)
        if name in _LINKS:
            ref = _ref(args)
            if not await owns_booking(db, user, ref):
                raise ApiError("not_found", NOT_YOURS)
            return {
                "url": f"{booking_url(site, ref)}#{_LINKS[name]}",
                "next": "Give the customer this link; they do this on Tripsmith's site.",
            }
        if name == "changeBookingDate" and not args.get("departureId"):
            return await _options(db, user, _ref(args), ctx)
        if name in ACTIONS:
            return await preview(
                db,
                name,
                ACTIONS[name],
                who.user_id,
                {**args, "ref": _ref(args)},
                ctx,
                grant_id=who.grant_id,
                client_id=who.client_id,
            )
        if name == CONFIRM:
            code, summary = args.get("confirmCode"), args.get("summary")
            if not isinstance(code, str) or not isinstance(summary, str):
                return {"error": "Pass confirmCode and summary from the preview."}
            done = await confirm(db, ACTIONS, who.user_id, who.client_id, code, summary, ctx)
            return {"done": True, **done}
        return {"error": f"There is no tool called {name!r}."}
    except ApiError as exc:
        error: dict[str, Any] = {"error": exc.message}
        if exc.field_errors:
            error["fieldErrors"] = exc.field_errors
        return error
