"""v4 4.0.2, 4.1 and 4.1b: the twelve MCP tools, a thin adapter over the v3 tool registry
(ai/tools.py) and, for sending an enquiry, over `services/assistant_enquiry.py`.

Every call goes through the chat's own `run_tool`, so validation, catalogue rules and errors are
the chat's. This module only does what a remote client needs and the chat doesn't:

- `startBooking` returns the chat handoff with its link made absolute (the chat opens a relative
  path on the site it is already on).
- `startEnquiry` runs the chat's `createEnquiry` (live-package check, the summary with contact
  details redacted) and turns its form instruction into a link to the site's own enquiry form
  (`/packages/<slug>/enquire`, else `/contact#enquire`) with the trip choices the site already
  pre-fills from a URL (web `formStateFrom`, PUBLIC_FIELDS). The summary goes back to the
  assistant to suggest, never into the link: what a person writes stays out of URLs, the site's
  rule. It creates nothing: the lead is made only when the customer sends that form
  (`POST /enquiries`, with its own limits and emails).

4.1b: `previewEnquiry` and `confirmEnquiry` send an enquiry from inside the assistant. Both pass
straight to `services/assistant_enquiry.py` (validation, limits, the masked summary,
`submit_enquiry`); this module only shapes their results. The public MCP creates nothing except
an enquiry the customer confirms in their assistant. Nothing here pays or holds seats
(03-requirements-v4, the boundary).
"""

import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from mcp.types import ToolAnnotations

from app.business import BUSINESS
from app.config import Settings
from app.errors import ApiError
from app.infra.email import EmailSender
from app.infra.pending import PendingStore
from app.infra.ratelimit import RateLimiter
from app.schemas.enquiries import EnquiryCreate
from app.services.ai.tools import TOOLS, ToolContext, run_tool
from app.services.assistant_enquiry import confirm_enquiry, preview_enquiry
from app.services.pdf.service import PdfService

log = logging.getLogger(__name__)

SEARCH, AVAILABILITY, BOOKING, ENQUIRY, NOTIFY = (
    "searchPackages",
    "checkAvailability",
    "startBooking",
    "startEnquiry",
    "notifyMe",
)
PREVIEW, CONFIRM = "previewEnquiry", "confirmEnquiry"

# The tools that only read: their result goes straight back (URLs made absolute where they link).
_READ_ONLY_RESULTS = (
    "listDestinations",
    SEARCH,
    "getPackageDetails",
    "getReviews",
    "comparePackages",
    AVAILABILITY,
    "quotePrice",
)
MCP_TOOL_NAMES: tuple[str, ...] = (  # listing order
    *_READ_ONLY_RESULTS,
    BOOKING,
    ENQUIRY,
    PREVIEW,
    CONFIRM,
    NOTIFY,
)

# Ten only read the catalogue or hand over a link; previewEnquiry only checks and parks the
# enquiry for five minutes, where nobody sees it. confirmEnquiry is the one write: it emails.
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
SENDS = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)

BOOKING_NEXT = (
    "Give the customer this link: Tripsmith's booking sheet opens with the date and party "
    "filled in, and they pay there. Nothing is booked or held until they do."
)
ENQUIRY_NEXT = (
    "Give the customer this link: Tripsmith's enquiry form opens with the month and party filled "
    "in, and they add their name, phone and a message there (suggest `summary` as the message). "
    "Nothing has been sent yet."
)
PREVIEW_NEXT = (
    "Show the customer this summary word for word, and tell them it sends their full name, "
    "phone and email to Tripsmith. Call confirmEnquiry with the same summary only after they "
    "say yes in this conversation. The code expires in 5 minutes."
)
_GETS_BACK = f"Tripsmith gets back to them during working hours ({BUSINESS['hours']})."
CONFIRM_NEXT_EMAILED = (
    "Tell the customer their enquiry is sent, with this ref: we've emailed them a copy at the "
    f"address in the summary, and {_GETS_BACK}"
)
# Review 2026-11-29 M2: no copy went (email off, a failed send, or the 60-s duplicate).
CONFIRM_NEXT = f"Tell the customer their enquiry is sent, with this ref: {_GETS_BACK}"
SEND_FAILED = (
    "Tripsmith couldn't send this enquiry just now. Try again shortly, or use the enquiry form: "
    "{site_url}/contact#enquire"
)
NOTIFY_NEXT = (
    "Give the customer this link; they leave their email on Tripsmith's site. "
    "Nothing is sent by this tool."
)
# Query fields the site's enquiry form already pre-fills (web enquiry-form-state PUBLIC_FIELDS),
# from the chat handoff's keys. Choices only: nothing a person typed.
_PREFILL = (("month", "travelMonth"), ("adults", "adults"), ("children", "children"))


# MCP names whose registry tool is named differently: `startEnquiry` wraps `createEnquiry`.
_WRAPPED = {ENQUIRY: "createEnquiry"}
# Descriptions written for a remote client (a link, not a panel), replacing the chat's.
_MCP_DESCRIPTIONS = {
    BOOKING: (
        "When the customer wants to book a specific date: checks it can be booked for the "
        "party and returns a link to Tripsmith's booking sheet with the date and party filled "
        "in. Payment happens on the site, never here, and nothing is held until they pay. Ask "
        "how many adults and children first if you do not know. Use a departureId from "
        "checkAvailability."
    ),
    ENQUIRY: (
        "Hand the customer to a person: returns a link to Tripsmith's enquiry form with the "
        "month and party filled in, where the customer adds their name, phone and a message "
        "and sends it; your summary comes back for them to use as the message. Nothing is "
        "sent by this tool. Use when they want to talk to someone, want something that "
        "cannot be booked online, or you cannot help. Never put names, "
        "phone numbers or emails in the summary. If the customer would rather send it from "
        "here, with their name, phone and email, use previewEnquiry instead."
    ),
}
# The two enquiry tools are not chat tools: their own descriptions, schemas and hints.
_SEND_TOOLS = {
    PREVIEW: (
        "Send an enquiry to Tripsmith from here, step 1 of 2. Use it when the customer wants "
        "Tripsmith to contact them and is happy to give their name, phone and email in this "
        "conversation: ask them for each, never guess or reuse one. If they would rather use the "
        "website form, use startEnquiry. Takes the website enquiry form's fields (type, optional "
        "packageSlug, name, phone, email, travelMonth, adults, children, and per type message, "
        "preferredDates, budget, changes) and checks them as the site does. Sends nothing: it "
        "returns a plain summary, with the phone and email masked, and a confirmCode valid for 5 "
        "minutes. Show the customer the summary word for word and wait for an explicit yes "
        "before confirmEnquiry.",
        READ_ONLY,
    ),
    CONFIRM: (
        "Send an enquiry to Tripsmith, step 2 of 2: sends the enquiry previewEnquiry checked and "
        "emails Tripsmith and the customer. Call it only after the customer has agreed to the "
        "exact summary in this conversation, and pass that summary unchanged with its "
        "confirmCode. A code works once.",
        SENDS,
    ),
}
CONFIRM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "confirmCode": {"type": "string", "description": "From previewEnquiry"},
        "summary": {"type": "string", "description": "previewEnquiry's summary, unchanged"},
    },
    "required": ["confirmCode", "summary"],
}


# Field help for a model (review 2026-11-29, UI/UX M3); the site form's rules are unchanged.
_FIELD_HELP = {
    "type": "standard: about one package; custom: a trip made for them (budget, preferredDates, "
    "changes); contact: a general question",
    "name": "The customer's name as they give it, without an email or web address",
    "phone": "The customer's 10-digit Indian mobile number; +91 or a leading 0 is fine",
    "email": "The customer's email; Tripsmith sends them a copy of the enquiry",
    "travelMonth": "Month of travel as YYYY-MM, e.g. 2027-03",
    "budget": "Budget in rupees per person, e.g. 40000",
}


def preview_schema() -> dict[str, Any]:
    """The site form's own schema without the honeypot, the chat's conversation id and the
    chat-handoff type: only the site's concierge sends those."""
    schema = EnquiryCreate.model_json_schema(by_alias=True)
    for hidden in ("website", "conversationId"):
        schema["properties"].pop(hidden, None)
    for field, help_text in _FIELD_HELP.items():
        schema["properties"][field]["description"] = help_text
    kinds = schema["$defs"]["EnquiryType"]
    kinds["enum"] = [k for k in kinds["enum"] if k != "chat-handoff"]
    return schema


@dataclass(frozen=True)
class WriteDeps:
    """What the two enquiry tools need beyond the catalogue session."""

    limiter: RateLimiter
    store: PendingStore
    settings: Settings
    sender: EmailSender
    pdf: PdfService
    ip: str
    client_name: str | None


@dataclass(frozen=True)
class McpTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    annotations: ToolAnnotations


def tool_list() -> list[McpTool]:
    """The MCP tools in `MCP_TOOL_NAMES` order, with the registry's input schemas. A registry tool
    is listed only if it carries the "mcp" surface; a wrapped one (`startEnquiry`) is listed
    because the adapter itself wraps its chat-only tool."""
    listed: list[McpTool] = []
    for name in MCP_TOOL_NAMES:
        if name in _SEND_TOOLS:
            description, hints = _SEND_TOOLS[name]
            schema = preview_schema() if name == PREVIEW else CONFIRM_SCHEMA
            listed.append(McpTool(name, description, schema, hints))
            continue
        tool = TOOLS[_WRAPPED.get(name, name)]
        if name not in _WRAPPED and "mcp" not in tool.surfaces:
            continue
        description = _MCP_DESCRIPTIONS.get(name, tool.spec.description)
        listed.append(McpTool(name, description, tool.spec.parameters, READ_ONLY))
    return listed


def absolute_url(site_url: str, path: str) -> str:
    return site_url.rstrip("/") + path


def _absolutise(site_url: str, node: Any) -> Any:
    """A read-only result with every `...Url` field that is a site path made absolute: the chat
    opens relative paths on the site it is on, a remote client has no such site."""
    if isinstance(node, dict):
        return {
            k: absolute_url(site_url, v)
            if k.endswith("Url") and isinstance(v, str) and v.startswith("/")
            else _absolutise(site_url, v)
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_absolutise(site_url, v) for v in node]
    return node


def enquiry_url(site_url: str, handoff: dict[str, Any]) -> str:
    """The site's enquiry form for the chat's `createEnquiry` result: the package's own enquiry
    page when a live package was named, else the contact page's form. Trip choices only (R34a)."""
    package = handoff.get("package")
    params = {field: str(handoff[key]) for key, field in _PREFILL if handoff.get(key) is not None}
    query = f"?{urlencode(params)}" if params else ""
    if package:
        return absolute_url(site_url, f"/packages/{package['slug']}/enquire{query}")
    return absolute_url(site_url, f"/contact{query}#enquire")


async def _send(ctx: ToolContext, name: str, args: dict[str, Any], deps: WriteDeps) -> dict:
    """previewEnquiry / confirmEnquiry → their result; every refusal is the service's own words."""
    try:
        if name == PREVIEW:
            preview = await preview_enquiry(
                ctx.db, args, limiter=deps.limiter, store=deps.store, settings=deps.settings
            )
            return {
                "summary": preview.summary,
                "confirmCode": preview.confirm_code,
                "expiresInSeconds": preview.expires_in_seconds,
                "next": PREVIEW_NEXT,
            }
        code, summary = args.get("confirmCode"), args.get("summary")
        if not isinstance(code, str) or not isinstance(summary, str):
            return {"error": "Pass confirmCode and summary from previewEnquiry."}
        created, sent = await confirm_enquiry(
            ctx.db,
            code,
            summary,
            limiter=deps.limiter,
            store=deps.store,
            settings=deps.settings,
            sender=deps.sender,
            pdf=deps.pdf,
            ip=deps.ip,
            client_name=deps.client_name,
        )
        return {
            "ref": created.ref,
            "summary": sent,
            "emailed": created.emailed,
            "next": CONFIRM_NEXT_EMAILED if created.emailed else CONFIRM_NEXT,
        }
    except ApiError as exc:
        error: dict[str, Any] = {"error": exc.message}
        if exc.field_errors:
            error["fieldErrors"] = exc.field_errors
        return error
    except Exception as exc:  # review 2026-11-29 H1: a DB error's text can carry the contact
        log.error("MCP %s failed: %s", name, type(exc).__name__)  # the kind only, never the text
        return {"error": SEND_FAILED.format(site_url=deps.settings.site_url)}


async def call(
    ctx: ToolContext,
    site_url: str,
    name: str,
    args: dict[str, Any],
    deps: WriteDeps | None = None,
) -> dict[str, Any]:
    """One MCP tool call → its result. A result with `error` is reported as an MCP tool error."""
    if name in _SEND_TOOLS:
        if deps is None:  # only the server can send; nothing else wires the email and the store
            return {"error": f"{name} is not available here."}
        return await _send(ctx, name, args, deps)
    if name in _READ_ONLY_RESULTS:
        result, _ = await run_tool(ctx, name, args)
        return _absolutise(site_url, result)
    if name == BOOKING:
        result, _ = await run_tool(ctx, BOOKING, args)
        if "error" in result:
            return result
        return {**result, "url": absolute_url(site_url, result["url"]), "next": BOOKING_NEXT}
    if name == ENQUIRY:
        handoff, _ = await run_tool(ctx, "createEnquiry", args)
        if "error" in handoff:
            return handoff
        return {
            "url": enquiry_url(site_url, handoff),
            "package": handoff.get("package"),
            "summary": handoff.get("summary"),
            # The agency's public contact (not a customer's), for a customer who prefers a call.
            "contact": {
                "phone": BUSINESS["phone_display"],
                "email": BUSINESS["email"],
                "hours": BUSINESS["hours"],
            },
            "next": ENQUIRY_NEXT,
        }
    if name == NOTIFY:
        result, _ = await run_tool(ctx, NOTIFY, args)
        if "error" in result:
            return result
        return {**result, "url": absolute_url(site_url, result["url"]), "next": NOTIFY_NEXT}
    return {"error": f"There is no tool called {name!r}."}
