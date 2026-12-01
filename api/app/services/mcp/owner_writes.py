"""MCP 4.3: the owner's write tools — one `manage*` tool per resource with an `action` field.

Every action is a preview first (`services/pending_actions.preview`): nothing changes until the
owner approves the exact summary. Most are approved in the assistant with `confirmAction`;
anything that moves money (`mcp_actions.MONEY`) returns an `approvalUrl` instead and is approved
only on Tripsmith's admin site. File uploads and traveller names/ages return the admin page.

A tool's schema is one flat object: `action` plus the union of its actions' fields, each field
saying which actions use it (clients handle this better than a top-level `oneOf`). Create and
update payloads go in `input`, with the site's own input model as its schema; an update sends
only the fields to change.
"""

from typing import Any

from mcp.types import ToolAnnotations
from pydantic import BaseModel

from app.errors import ApiError
from app.schemas.admin_calendar import NewDepartureInput
from app.schemas.catalog import DestinationInput, PackageInput
from app.schemas.counter import CounterQuoteRequest
from app.schemas.coupons import CouponInput
from app.schemas.enquiries import visible
from app.schemas.leaders import LeaderInput
from app.services import owner_actions
from app.services.booking import counter
from app.services.mcp.adapter import McpTool
from app.services.mcp_actions import MONEY
from app.services.owner_actions.common import dump, parse
from app.services.pending_actions import Ctx, confirm, preview

CONFIRM = "confirmAction"
# Spec: every write tool is `readOnlyHint: false`; a preview only parks a pending row, so it is
# not destructive (as 4.2's customer previews).
PREVIEWS = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)
CONFIRMS = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
)
STEP = (
    " Every action is step 1 of 2 and changes nothing: it returns a summary. Show it to the "
    "owner word for word. Then call confirmAction with its confirmCode and summary only after "
    "they say yes; or, for an action that moves money, give them the approvalUrl: those are "
    "approved only on Tripsmith's admin site."
)


def _str(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


def _input(model: type[BaseModel], description: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The site's input model as the `input` property (its `$defs` lifted to the root)."""
    schema = model.model_json_schema(by_alias=True)
    defs = schema.pop("$defs", {})
    schema.pop("required", None)  # an update sends only what changes
    schema.pop("title", None)
    return {**schema, "description": description}, defs


def _tool(
    actions: dict[str, str], props: dict[str, Any], model: type[BaseModel] | None = None
) -> dict[str, Any]:
    """`actions`: name → what it does and which fields it needs (into `action`'s description)."""
    defs: dict[str, Any] = {}
    if model is not None:
        props = dict(props)
        props["input"], defs = _input(
            model, "create: every required field; update: only the fields to change"
        )
    lines = "; ".join(f"{name}: {what}" for name, what in actions.items())
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(actions), "description": lines},
            **props,
        },
        "required": ["action"],
    }
    if defs:
        schema["$defs"] = defs
    return schema


_REF = _str("The booking ref, e.g. TB-7F3K2Q")
_ID = _str("The id, from a read tool")
_NOTE = _str("Optional short note (80 characters)")

_WRITES: dict[str, tuple[str, dict[str, Any]]] = {
    "manageBooking": (
        "Act on one booking, as the owner's bookings desk does. Read getBooking first: its "
        "`can*` flags say what is possible." + STEP,
        _tool(
            {
                "markPaid": "money; ref, reference? (offline payment of a pending booking)",
                "markBalancePaid": "money; ref, reference? (deposit balance paid offline)",
                "extendBalanceDue": "ref, dueOn",
                "move": "money; ref, departureId, travellers?, feePaise?, feeReason?, settle?, "
                "method?, reference?",
                "checkPaymentLink": "ref",
                "cancelPaymentLink": "ref",
                "emailPaymentLink": "ref",
                "editTravellers": "ref; returns the admin page (names and ages are edited there)",
                "emailDetailsLink": "ref",
                "releaseHold": "ref",
                "refund": "money; ref, note? (send what is owed through Razorpay)",
                "recordRefund": "money; ref, note? (an offline refund was handed back)",
                "removeAddon": "money; ref, addonId, note?",
                "resolveCancellation": "money; ref, decision, note, refundPaise (approve only)",
            },
            {
                "ref": _REF,
                "reference": _str("markPaid/markBalancePaid/move: bank UTR, 'cash at office'"),
                "dueOn": {"type": "string", "format": "date", "description": "extendBalanceDue"},
                "departureId": _str("move: the new date (from departureCalendar)"),
                "travellers": {
                    "type": "array",
                    "description": "move: the new party; omit = same travellers",
                    "items": {"type": "object"},
                },
                "feePaise": {"type": "integer", "description": "move: omit = suggested fee"},
                "feeReason": _str("move: required when the fee differs from the suggested one"),
                "settle": _str("move: when the price rises, 'now' (paid offline) or 'balance'"),
                "method": _str("move: cash, upi or bank"),
                "note": _NOTE,
                "addonId": _str("removeAddon: from getBooking's addons"),
                "decision": {"type": "string", "enum": ["approve", "reject"]},
                "refundPaise": {"type": "integer", "description": "resolveCancellation approve"},
            },
        ),
    ),
    "manageWaitlist": (
        "A departure's waitlist (see departureCalendar with departureId)." + STEP,
        _tool(
            {"removeEntry": "entryId", "offerSeats": "entryId (offer seats out of turn)"},
            {"entryId": _str("The waitlist place's id")},
        ),
    ),
    "counterBooking": (
        "Book at the counter for an enquiry (its contact details come from the enquiry, never "
        "through here). quote: the price, changes nothing. create: money, approved on the "
        "admin site." + STEP,
        _tool(
            {
                "quote": "departureId, travellers, couponCode?, addons?, manual?",
                "create": "money; enquiryId, departureId, travellers, channel, settle, method?, "
                "reference?, couponCode?, addons?, manual?, linkPay?",
            },
            {
                "enquiryId": _str("The enquiry this books (from findEnquiries)"),
                "departureId": _str("From departureCalendar"),
                "travellers": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "age": {"type": "integer"},
                            "occupancy": {
                                "type": "string",
                                "enum": ["single", "double", "triple", "child"],
                            },
                        },
                        "required": ["occupancy"],
                    },
                },
                "channel": {"type": "string", "enum": ["phone", "walk_in", "whatsapp", "enquiry"]},
                "settle": {"type": "string", "enum": ["paid", "deposit", "link"]},
                "method": {"type": "string", "enum": ["cash", "upi", "bank"]},
                "reference": _str("UPI or bank reference"),
                "couponCode": _str("Optional"),
                "addons": {"type": "array", "items": {"type": "object"}},
                "manual": {"type": "object", "description": "{mode: inr|percent, value, reason}"},
                "linkPay": {"type": "string", "enum": ["full", "deposit"]},
            },
        ),
    ),
    "manageEnquiry": (
        "Work the enquiry inbox." + STEP,
        _tool(
            {
                "setStatus": "id, status, lostReason?",
                "setFollowUp": "id, followUpOn (null clears)",
                "addNote": "id, body (private)",
                "reply": "id, subject, body, packageSlug? (emails the enquirer)",
                "resendReply": "id, messageId (a failed reply, as written)",
            },
            {
                "id": _ID,
                "status": {"type": "string", "enum": ["new", "contacted", "converted", "closed"]},
                "lostReason": _str("setStatus closed: why it was lost"),
                "followUpOn": {"type": ["string", "null"], "format": "date"},
                "body": _str("addNote / reply"),
                "subject": _str("reply"),
                "packageSlug": _str("reply: attach this live package's itinerary PDF"),
                "messageId": _str("resendReply: from getEnquiry's messages"),
            },
        ),
    ),
    "manageCoupon": (
        "Coupons." + STEP,
        _tool(
            {"create": "input", "update": "id, input", "setActive": "id, active", "delete": "id"},
            {"id": _ID, "active": {"type": "boolean"}},
            CouponInput,
        ),
    ),
    "managePackage": (
        "Packages (a new one is a draft until setStatus live). Images are uploaded on the site "
        "(imagesLink)." + STEP,
        _tool(
            {
                "create": "input",
                "update": "id, input",
                "setStatus": "id, status",
                "duplicate": "id",
                "addDeparture": "id, departure",
                "delete": "id",
                "imagesLink": "id; returns the admin page to upload images",
            },
            {
                "id": _ID,
                "status": {"type": "string", "enum": ["draft", "live"]},
                "departure": _input(NewDepartureInput, "addDeparture: the new date")[0],
            },
            PackageInput,
        ),
    ),
    "manageDestination": (
        "Destinations. The cover image is uploaded on the site (coverLink)." + STEP,
        _tool(
            {
                "create": "input",
                "update": "id, input",
                "delete": "id",
                "coverLink": "id; returns the admin page to upload a cover",
            },
            {"id": _ID},
            DestinationInput,
        ),
    ),
    "manageLeader": (
        "Trip leaders. The photo is uploaded on the site (photoLink)." + STEP,
        _tool(
            {
                "create": "input",
                "update": "id, input",
                "setActive": "id, active",
                "delete": "id",
                "photoLink": "id; returns the admin page to upload a photo",
            },
            {"id": _ID, "active": {"type": "boolean"}},
            LeaderInput,
        ),
    ),
    "manageReview": (
        "Moderate a customer's review (catalogueOverview kind reviews)." + STEP,
        _tool({"publish": "id", "hide": "id"}, {"id": _ID}),
    ),
    CONFIRM: (
        "Make a change the owner approved: pass the confirmCode and the summary from a manage* "
        "preview, the summary unchanged. Call it only after the owner said yes to that exact "
        "summary in this conversation. Money actions are refused here: they are approved on "
        "the admin site with the approvalUrl. A code works once, for 5 minutes.",
        {
            "type": "object",
            "properties": {
                "confirmCode": _str("From the preview"),
                "summary": _str("The preview's summary, unchanged"),
            },
            "required": ["confirmCode", "summary"],
        },
    ),
}
WRITE_NAMES = tuple(_WRITES)


def write_tools() -> list[McpTool]:
    return [
        McpTool(n, d, s, CONFIRMS if n == CONFIRM else PREVIEWS) for n, (d, s) in _WRITES.items()
    ]


def _visible(value: Any) -> Any:
    if isinstance(value, str):
        return visible(value)
    if isinstance(value, dict):
        return {k: _visible(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_visible(v) for v in value]
    return value


async def call_write(db: Any, who: Any, name: str, args: dict[str, Any], ctx: Ctx) -> Any:
    """A manage* preview, a counter quote, an admin link, or confirmAction → its result."""
    if name == CONFIRM:
        code, summary = args.get("confirmCode"), args.get("summary")
        if not isinstance(code, str) or not isinstance(summary, str):
            raise ApiError("validation", "Pass confirmCode and summary from the preview.")
        actions = owner_actions.CONFIRMABLE
        done = await confirm(db, actions, who.user_id, who.client_id, code, summary, ctx)
        return {"done": True, **done}
    action = args.get("action")
    key = f"{name}.{action}"
    # Review v4 M1: no invisible format character reaches a summary, the pending row or a run.
    rest = _visible({k: v for k, v in args.items() if k != "action"})
    if key in owner_actions.LINKS:
        site = ctx.state.settings.site_url.rstrip("/")
        path = owner_actions.LINKS[key]({k: str(v) for k, v in rest.items()})
        return {"url": f"{site}{path}", "next": "Give the owner this link; it is done there."}
    if key == "counterBooking.quote":
        req = parse(CounterQuoteRequest, rest, "the quote")
        return dump(await counter.counter_quote(db, req))
    if key not in owner_actions.ACTIONS:
        known = sorted(k.split(".")[1] for k in owner_actions.ACTIONS if k.startswith(name + "."))
        raise ApiError("validation", f"action must be one of: {', '.join(known)}")
    if name == "managePackage" and action == "addDeparture":
        rest["input"] = rest.pop("departure", None)
    return await preview(
        db,
        key,
        owner_actions.ACTIONS[key],
        who.user_id,
        rest,
        ctx,
        grant_id=who.grant_id,
        client_id=who.client_id,
        approval=key in MONEY,
    )
