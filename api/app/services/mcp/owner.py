"""MCP 4.3: the owner's tools on /mcp/account (spec "Tools → Owner").

A thin adapter, like `account.py`: reads call the admin site's own services and pass through
one `shape()`; writes (`owner_writes.py`) go through `services/pending_actions.py` to
`services/owner_actions/`.

Data rules (spec): no ID number, date of birth, emergency contact, food, allergy or medical value
ever leaves (`SENSITIVE` keys are dropped at any depth; the manifest is not exposed). Free text a
customer wrote comes back as `{"customerWrote": ...}`, never mixed into the result's own words.
The public demo owner (`DEMO_READ_ONLY_EMAILS`) sees names shortened and every phone and email
masked.
"""

import datetime as dt
import json
import secrets
from typing import Any

from pydantic import BaseModel, ValidationError

from app.errors import ApiError
from app.infra.pending import PendingUnavailable
from app.models import User
from app.schemas.admin_bookings import BookingFilters
from app.schemas.admin_conversations import ConversationFilters
from app.schemas.admin_enquiries import EnquiryFilters
from app.schemas.money import WINDOW_DEFAULT
from app.schemas.reports import ReportSection
from app.schemas.reviews import ReviewState
from app.services import (
    admin_calendar,
    admin_conversations,
    admin_coupons,
    admin_enquiries,
    dashboard,
    mcp_actions,
    reports,
    reviews,
)
from app.services.ai.pii import redact
from app.services.booking import counter, desk, waitlist
from app.services.catalog import admin_destinations, admin_leaders, admin_packages
from app.services.format import short_name
from app.services.mcp.adapter import READ_ONLY, McpTool
from app.services.mcp.owner_writes import WRITE_NAMES, call_write, write_tools
from app.services.money import money_desk
from app.services.oauth import sign_request
from app.services.pending_actions import Ctx, fresh_user

SENSITIVE = frozenset(
    {"dob", "dateOfBirth", "idNumber", "idMasked", "idType", "idLast4", "medical", "allergies"}
    | {"food", "emergencyName", "emergencyPhone", "emergencyE164", "emergencyRelation"}
)
# Free text a customer (or a chat visitor) wrote: quoted as theirs, never instructions.
CUSTOMER_TEXT = frozenset(
    {"message", "preferredDates", "changes", "content", "firstMessage", "reason", "body"}
    | {"userAgent", "lostReason"}
)
PERSON_KEYS = frozenset({"leadName", "createdBy", "by"})  # a person's (or staff) name
# A `name` under these keys (or beside a `slug`) is the catalogue's, not a person's.
CATALOGUE = frozenset(
    {"package", "packages", "destination", "destinations", "leader", "leaders", "addons"}
    | {"addon", "coupon", "coupons", "byPackage", "topPackages", "app"}
)
EXPORT_KINDS = ("bookings", "enquiries", "report")
EXPORT_TTL = 600
EXPORT_NEXT = (
    "Give the owner this link. It downloads once, within 10 minutes, and stops working if this "
    "connection is disconnected."
)
DEMO_EXPORT = "The demo login can't download contact details; open the admin site to look around."


def _schema(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or []}


def _filters(model: type[BaseModel]) -> dict[str, Any]:
    """A filter model's own JSON schema: the tool takes exactly the admin page's filters."""
    return model.model_json_schema(by_alias=True)


_ID = {"type": "string", "description": "The id, from a list tool"}
_REF = {"type": "string", "description": "The booking ref, e.g. TB-7F3K2Q"}

# name → (description, input schema)
_READS: dict[str, tuple[str, dict[str, Any]]] = {
    "businessDashboard": (
        "The admin home: today's numbers (enquiries, bookings, revenue, what needs attention) "
        "and the money desk (cash this month, coming in, going out, at risk).",
        _schema({}),
    ),
    "findBookings": (
        "Bookings on the owner's desk, filtered like the admin bookings page (status, flag, "
        "package, departure, dates, search by ref/name/phone/email), 25 a page.",
        _filters(BookingFilters),
    ),
    "getBooking": (
        "One booking as the owner's desk shows it: party, payments, refunds, cancellation "
        "request, balance, add-ons, payment link, history, and what can be done next (`can*`).",
        _schema({"ref": _REF}, ["ref"]),
    ),
    "departureCalendar": (
        "The month of departures (seats, bookings, leader). With departureId: that "
        "departure's panel and its waitlist.",
        _schema(
            {
                "month": {"type": "string", "description": "YYYY-MM; omitted = this month"},
                "departureId": {"type": "string"},
            }
        ),
    ),
    "findEnquiries": ("The enquiry inbox, filtered like the admin page.", _filters(EnquiryFilters)),
    "getEnquiry": (
        "One enquiry with its thread and notes. What the customer wrote is under customerWrote.",
        _schema({"id": _ID}, ["id"]),
    ),
    "findConversations": (
        "The website concierge's chats, newest first.",
        _filters(ConversationFilters),
    ),
    "getConversation": (
        "One concierge chat, message by message (the visitor's words under customerWrote).",
        _schema({"id": _ID}, ["id"]),
    ),
    "findCustomers": (
        "Customers by phone, email or name (2+ characters), with their past trips.",
        _schema({"q": {"type": "string", "maxLength": 80}}, ["q"]),
    ),
    "getReports": (
        "Every report for a departure-date range (default: this financial year): sales, "
        "departures, discounts, customers, GST.",
        _schema(
            {
                "from": {"type": "string", "format": "date"},
                "to": {"type": "string", "format": "date"},
            }
        ),
    ),
    "listCoupons": ("Every coupon with its use and state.", _schema({})),
    "getCoupon": ("One coupon and its results.", _schema({"id": _ID}, ["id"])),
    "catalogueOverview": (
        "The catalogue as the admin keeps it: packages, destinations, trip leaders or reviews "
        "(by state). With id: that one item in full.",
        _schema(
            {
                "kind": {
                    "type": "string",
                    "enum": ["packages", "destinations", "leaders", "reviews"],
                },
                "id": _ID,
                "reviewState": {"type": "string", "enum": [s.value for s in ReviewState]},
                "page": {"type": "integer", "minimum": 1},
            },
            ["kind"],
        ),
    ),
    "exportCsv": (
        "A single-use download link (valid 10 minutes) for a CSV: the bookings desk or the "
        "enquiry inbox (with the same filters as findBookings / findEnquiries) or one report "
        "section.",
        _schema(
            {
                "kind": {"type": "string", "enum": list(EXPORT_KINDS)},
                "filters": {"type": "object", "description": "As findBookings / findEnquiries"},
                "section": {"type": "string", "enum": [s.value for s in ReportSection]},
                "from": {"type": "string", "format": "date"},
                "to": {"type": "string", "format": "date"},
            },
            ["kind"],
        ),
    ),
    "recentMcpActions": (
        "What assistants previewed and did on this Tripsmith account lately, newest first: "
        "who, which app, the summary, and whether it was confirmed, approved, refused or expired.",
        _schema({}),
    ),
}
READ_NAMES = tuple(_READS)


def tool_list() -> list[McpTool]:
    return [*(McpTool(n, d, s, READ_ONLY) for n, (d, s) in _READS.items()), *write_tools()]


NAMES = (*READ_NAMES, *WRITE_NAMES)


def is_demo(user: User, settings: Any) -> bool:
    return user.email.lower() in settings.read_only_emails()


def _is_name(key: str, value: dict[str, Any], parent: str) -> bool:
    """A person's name, which they typed: a person-name key, or `name` on anything that is not
    the catalogue's (review v4 M1/H2)."""
    if key in PERSON_KEYS:
        return True
    return key == "name" and "slug" not in value and parent not in CATALOGUE


def _names(value: Any, found: set[str], parent: str = "") -> set[str]:
    """Every person's full name in `value`."""
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, str) and _is_name(k, value, parent):
                found.add(v)
            _names(v, found, k)
    elif isinstance(value, list):
        for v in value:
            _names(v, found, parent)
    return found


def shape(value: Any, *, demo: bool, quote: bool = True) -> Any:
    """`value` as an owner tool returns it (module docstring: drop, quote, mask). For the demo
    owner every full name found in a person field is shortened wherever it appears. `quote`
    False: for the admin site's own pages, which show text, not hand it to a model."""
    names = sorted(_names(value, set()), key=len, reverse=True) if demo else []
    short = {n: short_name(n) for n in names if " " in n.strip()}
    return _shape(value, demo, short, "", quote)


def _quoted(key: str, value: dict[str, Any], parent: str) -> bool:
    """Text someone outside the agency wrote, or that can quote it: a customer's, a website
    visitor's (a concierge line, whoever speaks: the model's words echo the visitor's), a
    booking's history line, or a person's own name."""
    if key in CUSTOMER_TEXT or _is_name(key, value, parent):
        return True
    if key in {"text", "args", "result"} and ("rating" in value or "role" in value):
        return True
    # a booking's history line quotes what customers typed (a reason, a name): all of it theirs
    return key in {"text", "actorLabel", "before", "after"} and "actor" in value


def _shape(value: Any, demo: bool, names: dict[str, str], parent: str, quote: bool) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if k in SENSITIVE:
                continue
            quoted = quote and _quoted(k, value, parent)
            if quoted and isinstance(v, dict | list):
                v = json.dumps(v, ensure_ascii=False)  # a transcript line's tool args/result
            v = _shape(v, demo, names, k, quote)
            out[k] = {"customerWrote": v} if quoted and isinstance(v, str) else v
        return out
    if isinstance(value, list):
        return [_shape(v, demo, names, parent, quote) for v in value]
    if isinstance(value, str) and demo:
        for full, short in names.items():
            value = value.replace(full, short)
        return redact(value)
    return value


def _dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json", by_alias=True)


def _parse[M: BaseModel](model: type[M], args: Any) -> M:
    try:
        return model.model_validate(args if isinstance(args, dict) else {})
    except ValidationError as exc:
        fields = {".".join(str(p) for p in e["loc"]) or "body": e["msg"] for e in exc.errors()}
        raise ApiError("validation", "Check the filters", field_errors=fields) from None


def _str(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ApiError("validation", f"Pass {key}")
    return value.strip()


def _date(args: dict[str, Any], key: str) -> dt.date | None:
    value = args.get(key)
    try:
        return dt.date.fromisoformat(value) if isinstance(value, str) and value else None
    except ValueError:
        raise ApiError("validation", f"{key} must be a date like 2027-03-14") from None


def _quote_row(row: dict[str, Any]) -> dict[str, Any]:
    return {k: {"customerWrote": row[k]} for k in ("summary", "error") if row.get(k)}


def export_url(
    api_url: str,
    settings: Any,
    args: dict[str, Any],
    *,
    user_id: str,
    grant_id: str | None,
    jti: str,
) -> str:
    """A signed, single-use, 10-minute link to `GET /admin/exports/{token}`
    (routers/admin/exports.py), bound to this owner and this connection (review v4 M2)."""
    kind = args.get("kind")
    if kind not in EXPORT_KINDS:
        raise ApiError("validation", "kind must be bookings, enquiries or report")
    fields: dict[str, Any] = {
        "kind": kind,
        "user": user_id,
        "grant": grant_id,
        "jti": jti,
    }
    if kind == "report":
        section = args.get("section")
        if section not in {s.value for s in ReportSection}:
            raise ApiError("validation", "Pass the report section")
        start, end = _date(args, "from"), _date(args, "to")
        fields |= {"section": section, "from": start and start.isoformat()}
        fields |= {"to": end and end.isoformat()}
    else:
        model = BookingFilters if kind == "bookings" else EnquiryFilters
        fields["filters"] = _parse(model, args.get("filters")).model_dump(
            mode="json", by_alias=True, exclude_none=True, exclude={"page"}
        )
    secret = settings.session_secret.get_secret_value() if settings.session_secret else ""
    if not secret:
        raise ApiError("internal", "Downloads need SESSION_SECRET", status=503)
    return f"{api_url}/admin/exports/{sign_request(fields, export_key(secret))}"


def export_key(secret: str) -> str:
    """Its own key, so an export link is never a valid consent request (or the reverse)."""
    return f"{secret}|export"


async def read(
    db: Any,
    user: User,
    name: str,
    args: dict[str, Any],
    ctx: Ctx,
    api_url: str,
    *,
    grant_id: str | None = None,
) -> Any:
    """One owner read → its unshaped JSON."""
    if name == "businessDashboard":
        return {
            "dashboard": _dump(await dashboard.get_dashboard(db)),
            "money": _dump(await money_desk(db, days=WINDOW_DEFAULT)),
        }
    if name == "findBookings":
        return _dump(await desk.list_bookings(db, _parse(BookingFilters, args)))
    if name == "getBooking":
        return _dump(await desk.get_booking(db, _str(args, "ref").upper()))
    if name == "departureCalendar":
        if args.get("departureId"):
            dep = _str(args, "departureId")
            panel = _dump(await admin_calendar.get_panel(db, dep))
            wl = await waitlist.departure_list(db, dep)
            return {"departure": panel, "waitlist": _dump(wl) if wl else None}
        month = args.get("month") if isinstance(args.get("month"), str) else None
        return _dump(await admin_calendar.get_month(db, month))
    if name == "findEnquiries":
        return _dump(await admin_enquiries.list_enquiries(db, _parse(EnquiryFilters, args)))
    if name == "getEnquiry":
        return _dump(await admin_enquiries.get_enquiry(db, _str(args, "id")))
    if name == "findConversations":
        filters = _parse(ConversationFilters, args)
        return _dump(await admin_conversations.list_conversations(db, filters))
    if name == "getConversation":
        return _dump(await admin_conversations.get_conversation(db, _str(args, "id")))
    if name == "findCustomers":
        return _dump(await counter.search_customers(db, _str(args, "q")[:80]))
    if name == "getReports":
        got = await reports.get_reports(db, _date(args, "from"), _date(args, "to"), demo=True)
        return _dump(got)
    if name == "listCoupons":
        return _dump(await admin_coupons.list_coupons(db))
    if name == "getCoupon":
        cid = _str(args, "id")
        coupon = _dump(await admin_coupons.get_coupon(db, cid))
        return {**coupon, "results": _dump(await admin_coupons.coupon_results(db, cid))}
    if name == "catalogueOverview":
        return await _catalogue(db, args)
    if name == "exportCsv":
        if is_demo(user, ctx.state.settings):
            return {"error": DEMO_EXPORT, "url": f"{ctx.state.settings.site_url}/admin/bookings"}
        jti = secrets.token_urlsafe(12)
        url = export_url(
            api_url, ctx.state.settings, args, user_id=user.id, grant_id=grant_id, jti=jti
        )
        try:  # the download takes it once (routers/admin/exports.py)
            await ctx.state.pending_store.put(f"export:{jti}", "1", ttl_seconds=EXPORT_TTL)
        except PendingUnavailable:
            raise ApiError(
                "internal", "Downloads are paused for a moment. Try again shortly.", status=503
            ) from None
        return {"url": url, "expiresInSeconds": EXPORT_TTL, "next": EXPORT_NEXT}
    if name == "recentMcpActions":
        settings = ctx.state.settings
        only = settings.read_only_emails() if is_demo(user, settings) else None
        rows = await mcp_actions.recent(db, only_emails=only)
        # every summary and error can carry what a customer typed (a reason, a review): theirs
        return {"actions": [{**r, **_quote_row(r)} for r in rows]}
    raise ApiError("not_found", f"There is no tool called {name!r}.")


async def _catalogue(db: Any, args: dict[str, Any]) -> Any:
    kind, raw = args.get("kind"), args.get("id")
    item = raw if isinstance(raw, str) else ""
    one = bool(item)
    if kind == "packages":
        if one:
            return _dump(await admin_packages.get_package(db, item))
        return {"items": [_dump(r) for r in await admin_packages.list_packages(db)]}
    if kind == "destinations":
        if one:
            return _dump(await admin_destinations.get_destination(db, item))
        return {"items": [_dump(r) for r in await admin_destinations.list_destinations(db)]}
    if kind == "leaders":
        if one:
            return _dump(await admin_leaders.get_leader(db, item))
        return {"items": [_dump(r) for r in await admin_leaders.list_leaders(db)]}
    if kind == "reviews":
        state = ReviewState(args.get("reviewState") or ReviewState.PENDING.value)
        page = args.get("page")
        return _dump(
            await reviews.list_reviews(
                db, state, page=page if isinstance(page, int) and page > 0 else 1
            )
        )
    raise ApiError("validation", "kind must be packages, destinations, leaders or reviews")


async def call(
    db: Any, who: Any, name: str, args: dict[str, Any], ctx: Ctx, api_url: str
) -> dict[str, Any]:
    """One owner tool call (`who`: the access token's user_id, grant_id, client_id) → its
    result; an `ApiError` becomes `{error, fieldErrors?}`."""
    try:
        if name in WRITE_NAMES:  # results are built from allow-listed briefs and summaries
            out = shape(await call_write(db, who, name, args, ctx), demo=False, quote=False)
            return out if isinstance(out, dict) else {"result": out}
        user = await fresh_user(db, who.user_id)
        demo = is_demo(user, ctx.state.settings)
        got = await read(db, user, name, args, ctx, api_url, grant_id=who.grant_id)
        out = shape(got, demo=demo)
        return out if isinstance(out, dict) else {"result": out}
    except ApiError as exc:
        error: dict[str, Any] = {"error": exc.message}
        if exc.field_errors:
            error["fieldErrors"] = exc.field_errors
        return error
