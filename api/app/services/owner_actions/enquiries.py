"""MCP 4.3: the owner's enquiry actions (the inbox's status, follow-up, note, reply, resend).

Plans read the enquiry with the inbox's own `get_enquiry` and validate with the site's input
models; runs call the services the admin routes call. Summaries name the enquiry by its ref and
the enquirer's short name, never their phone or email.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError
from app.models import User
from app.models.enums import EnquiryStatus
from app.schemas.admin_enquiries import (
    EnquiryNoteInput,
    EnquiryReplyInput,
    EnquiryStatusInput,
    FollowUpInput,
)
from app.services import admin_enquiries, enquiry_reply
from app.services.assistant_enquiry import plain_text
from app.services.format import short_name
from app.services.owner_actions.common import day, dump, need, parse
from app.services.pending_actions import Action, Ctx, Plan


async def _enquiry(
    db: AsyncSession, args: dict[str, Any]
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """(the inbox's view, its label for a summary, the facts a confirm re-checks)."""
    e = dump(await admin_enquiries.get_enquiry(db, need(args, "id", "the enquiry id")))
    label = f"enquiry {e['ref']} ({short_name(e['name'])})"
    facts = {k: e[k] for k in ("status", "followUpOn", "updatedAt")}
    facts["messages"] = [(m["id"], m["sent"]) for m in e["messages"]]
    return e, label, facts


def _brief(out: Any) -> dict[str, Any]:
    return {"id": out.id, "ref": out.ref, "status": out.status.value}


async def plan_status(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    e, label, facts = await _enquiry(db, args)
    payload = parse(
        EnquiryStatusInput,
        {"status": args.get("status"), "lostReason": args.get("lostReason")},
        "the status",
    )
    old = EnquiryStatus(e["status"])
    if old != payload.status and payload.status not in admin_enquiries.ALLOWED_MOVES[old]:
        labels = admin_enquiries.STATUS_LABELS
        msg = f"An enquiry can't move from {labels[old]} to {labels[payload.status]}"
        raise ApiError("conflict", msg)
    lost = f' (lost: "{plain_text(payload.lost_reason, 200)}")' if payload.lost_reason else ""
    summary = f"Mark {label} as {payload.status.value}{lost}; it is {old.value} now."
    stored = {"id": e["id"], "status": payload.status.value, "lostReason": payload.lost_reason}
    return Plan(summary, facts, stored)


async def run_status(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    p = EnquiryStatusInput.model_validate(args)
    return _brief(
        await admin_enquiries.set_status(db, args["id"], p.status, lost_reason=p.lost_reason)
    )


async def plan_follow_up(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    e, label, facts = await _enquiry(db, args)
    payload = parse(FollowUpInput, {"followUpOn": args.get("followUpOn")}, "the follow-up day")
    if EnquiryStatus(e["status"]) not in admin_enquiries.OPEN:
        raise ApiError("conflict", admin_enquiries.CLOSED_FOLLOW_UP, reason="not_open")
    when = payload.follow_up_on
    if when is not None and when < ctx.today:
        raise ApiError("validation", admin_enquiries.PAST_FOLLOW_UP)
    summary = f"Follow up {label} on {day(when)}." if when else f"Clear the follow-up on {label}."
    stored = {"id": e["id"], "followUpOn": when.isoformat() if when else None}
    return Plan(summary, facts, stored)


async def run_follow_up(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    p = FollowUpInput.model_validate(args)
    return _brief(await admin_enquiries.set_follow_up(db, args["id"], p.follow_up_on))


async def plan_note(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    e, label, facts = await _enquiry(db, args)
    payload = parse(EnquiryNoteInput, {"body": args.get("body")}, "the note")
    summary = f'Add a private note to {label}: "{plain_text(payload.body, 500)}".'
    return Plan(summary, facts, {"id": e["id"], "body": payload.body})


async def run_note(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> dict[str, Any]:
    return _brief(await admin_enquiries.add_note(db, args["id"], args["body"]))


async def plan_reply(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    e, label, facts = await _enquiry(db, args)
    payload = parse(
        EnquiryReplyInput,
        {k: args.get(k) for k in ("subject", "body", "packageSlug")},
        "the reply",
    )
    pdf = f" with the {payload.package_slug} itinerary PDF attached" if payload.package_slug else ""
    summary = (
        f'Email a reply to {label}{pdf}. Subject: "{plain_text(payload.subject, 120)}". '
        f'Message: "{plain_text(payload.body, 1500)}".'
    )
    return Plan(summary, facts, {"id": e["id"], **dump(payload)})


async def run_reply(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> dict[str, Any]:
    s = ctx.state
    payload = EnquiryReplyInput.model_validate(args)
    out = await enquiry_reply.send_reply(
        db, args["id"], payload, sender=s.email_sender, settings=s.settings, pdf=s.pdf
    )
    last = out.messages[-1] if out.messages else None
    return {**_brief(out), "sent": bool(last and last.sent), "error": last.error if last else None}


async def plan_resend(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    e, label, facts = await _enquiry(db, args)
    mid = need(args, "messageId", "the reply's id (from getEnquiry's messages)")
    msg = next((m for m in e["messages"] if m["id"] == mid), None)
    if msg is None:
        raise ApiError("not_found", "Reply not found")
    if msg["sent"]:
        raise ApiError("conflict", "This reply was already sent", reason="sent")
    summary = (
        f'Send again the failed reply to {label}, as written: "{plain_text(msg["subject"], 120)}".'
    )
    return Plan(summary, facts, {"id": e["id"], "messageId": mid})


async def run_resend(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    s = ctx.state
    out = await enquiry_reply.resend_reply(
        db, args["id"], args["messageId"], sender=s.email_sender, settings=s.settings, pdf=s.pdf
    )
    msg = next((m for m in out.messages if m.id == args["messageId"]), None)
    return {**_brief(out), "sent": bool(msg and msg.sent), "error": msg.error if msg else None}


ACTIONS: dict[str, Action] = {
    "manageEnquiry.setStatus": Action(plan_status, run_status),
    "manageEnquiry.setFollowUp": Action(plan_follow_up, run_follow_up),
    "manageEnquiry.addNote": Action(plan_note, run_note),
    "manageEnquiry.reply": Action(plan_reply, run_reply),
    "manageEnquiry.resendReply": Action(plan_resend, run_resend),
}
