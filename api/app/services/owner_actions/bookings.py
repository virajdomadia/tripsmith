"""MCP 4.3: the owner's booking desk actions — bookings, the waitlist and counter bookings.

Plans read the booking with the desk's own `get_booking` and check the same `can_*` flags the
desk's buttons show (writes nothing, sends nothing; quotes are the site's `move_quote` and
`counter_quote`, which roll back). Runs call the service the desk's route calls. The routes'
chains (refunds, price refresh, emails, waitlist offers after freed seats, the details-link
limit) live here now and the routes call them, so the site and an assistant run the same code.

Money actions (`services/mcp_actions.MONEY`) are approved on the admin site, never in the
assistant; their plans are what the approval page shows.
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError
from app.infra.client_ip import RateLimited
from app.infra.ratelimit import RateLimiter
from app.infra.razorpay import Razorpay
from app.models import Departure, Enquiry, Package, User, WaitlistEntry
from app.models.enums import RefundStatus, WaitlistState
from app.routers.admin import limits as rzp_limits
from app.schemas.admin_bookings import (
    AdminBooking,
    ExtendDueInput,
    MarkPaidInput,
    RefundMadeInput,
    ResolveCancellationInput,
)
from app.schemas.counter import CounterBookingRequest, CounterQuoteRequest
from app.schemas.extras import RemoveAddonInput
from app.schemas.moves import MoveQuoteRequest, MoveRequest
from app.services.analytics import ist_today
from app.services.booking import balance, counter, desk, extras, links, moves, refunds, resolve
from app.services.booking import waitlist as wl
from app.services.booking.after_capture import Notify
from app.services.booking.freshness import refresh_quietly
from app.services.email.changes import send_change_emails
from app.services.email.details import email_details_link
from app.services.email.waitlist import send_due
from app.services.format import short_name
from app.services.owner_actions.common import day, dump, fields_text, need, parse, rs, text
from app.services.pending_actions import Action, Ctx, Plan

DETAILS_LINK_LIMIT = 3  # P19: per booking per day
DETAILS_LINK_WINDOW = 24 * 60 * 60
FREE_COUNTER = (
    "This comes to Rs 0, and the counter takes no free booking (the site refuses it too). "
    "Lower the discount."
)

# --- the chains the desk's routes used to hold ------------------------------------------------


def razorpay_of(state: Any) -> Razorpay:
    rzp: Razorpay | None = getattr(state, "razorpay", None)
    if rzp is None:
        raise ApiError("internal", "Razorpay isn't set up here", status=503)
    return rzp


async def razorpay_limit(state: Any, ref: str) -> None:
    """The admin routes' `owner_razorpay_limit` per booking, for the link actions an assistant
    confirms (they reach Razorpay too)."""
    if not state.settings.public_demo_owner:
        return
    limiter: RateLimiter = state.rate_limiter
    hit = await limiter.hit(
        f"owner-rzp:{ref}",
        limit=rzp_limits.PER_BOOKING_LIMIT,
        window_seconds=rzp_limits.WINDOW_SECONDS,
    )
    if not hit.allowed:
        raise RateLimited(hit.retry_after, rzp_limits.MESSAGE)


async def move_and_notify(
    db: AsyncSession, state: Any, ref: str, payload: MoveRequest, *, by: str
) -> AdminBooking:
    """P7b: move now, then send any refund, refresh prices, email the customer and offer the
    old date's freed seats down its waitlist."""
    notify = Notify.of(state)
    moved = await moves.move_booking(db, ref, payload, by=by)
    await refunds.send_refunds(db, ref, notify.razorpay)
    await refresh_quietly(db, {moved.package_id}, after=f"move of {ref}")
    await send_change_emails(db, notify, ref, moved.change_id, refund_paise=moved.refund_paise)
    await send_due(db, notify)
    return await desk.get_booking(db, ref)


async def cancel_link_and_offer(db: AsyncSession, state: Any, ref: str, *, by: str) -> AdminBooking:
    await links.cancel_link(db, ref, razorpay_of(state), Notify.of(state), by=by)
    await send_due(db, Notify.of(state))  # P6: the freed seats' offers
    return await desk.get_booking(db, ref)


async def release_and_offer(db: AsyncSession, state: Any, ref: str, *, by: str) -> AdminBooking:
    out = await desk.release_hold(db, ref, by=by)
    await send_due(db, Notify.of(state))  # P6: the freed seats' offers
    return out


async def details_link_limited(db: AsyncSession, state: Any, ref: str) -> AdminBooking:
    """P19: 3 per booking per day — it mails a real customer."""
    limiter: RateLimiter = state.rate_limiter
    hit = await limiter.hit(
        f"details-link:{ref}", limit=DETAILS_LINK_LIMIT, window_seconds=DETAILS_LINK_WINDOW
    )
    if not hit.allowed:
        raise RateLimited(hit.retry_after, "This booking was sent its details link recently")
    await email_details_link(db, ref, Notify.of(state), today=ist_today())
    return await desk.get_booking(db, ref)


async def waitlist_remove_and_offer(
    db: AsyncSession, state: Any, entry_id: str, *, by_name: str
) -> str:
    departure_id = await wl.owner_remove(db, entry_id, by_name=by_name)
    await send_due(db, Notify.of(state))
    return departure_id


async def waitlist_offer_and_send(
    db: AsyncSession, state: Any, entry_id: str, *, by: str, by_name: str
) -> str:
    departure_id = await wl.owner_offer(db, entry_id, by=by, by_name=by_name)
    await send_due(db, Notify.of(state))
    return departure_id


# --- reading a booking for a plan --------------------------------------------------------------


async def _booking(
    db: AsyncSession, args: dict[str, Any]
) -> tuple[AdminBooking, str, dict[str, Any]]:
    """(the desk's view, its label for a summary, the facts a confirm re-checks)."""
    b = await desk.get_booking(db, need(args, "ref", "the booking ref").upper())
    label = f"booking {b.ref} ({b.package.name}, {day(b.departs)}, {short_name(b.lead_name)})"
    facts = {
        "status": b.status.value,
        "total": b.total_paise,
        "paid": b.paid_paise,
        "toSend": b.refund_to_send_paise,
        "offline": b.refund_offline_paise,
        "short": b.seats_short,
        "balance": dump(b.balance) if b.balance else None,
        "link": b.payment_link.status if b.payment_link else None,
        "cancellation": b.cancellation.status.value if b.cancellation else None,
        "addons": [(a.id, a.removed_at is None) for a in b.addons],
    }
    if facts["balance"]:
        facts["balance"].pop("daysLeft", None)  # changes at midnight, not with the booking
    return b, label, facts


def _brief(b: AdminBooking) -> dict[str, Any]:
    """The booking after a change, with one plain sentence; `warning` when a refund did not go
    through (review v4 F2: never shown as simply done)."""
    done = RefundStatus.PROCESSED
    refunded = sum(r.amount_paise for r in b.refunds if r.status == done)
    stuck = [
        r for r in b.refunds if r.status != done and (r.error or r.status == RefundStatus.FAILED)
    ]
    on_way = [
        r
        for r in b.refunds
        if r.status == RefundStatus.REQUESTED and r.razorpay_refund_id and not r.error
    ]
    message = (
        f"Booking {b.ref} is now {b.status.value.replace('_', ' ')}. Total {rs(b.total_paise)}"
    )
    message += f"; paid {rs(b.paid_paise)} after refunds"
    message += f"; refunded {rs(refunded)}." if refunded else "."
    message += "".join(
        f" Refund of {rs(r.amount_paise)} sent; Razorpay is finishing it." for r in on_way
    )
    warning = " ".join(
        f"Refund of {rs(r.amount_paise)} not sent: {r.error or 'Razorpay refused it'}. "
        "Retry it from the booking."
        for r in stuck
    )
    return {
        "ref": b.ref,
        "status": b.status.value,
        "totalPaise": b.total_paise,
        "paidPaise": b.paid_paise,
        "refundToSendPaise": b.refund_to_send_paise,
        "refundOfflinePaise": b.refund_offline_paise,
        "message": message,
        **({"warning": warning} if warning else {}),
    }


def _refuse(message: str, reason: str | None = None) -> ApiError:
    return ApiError("conflict", message, reason=reason)


def _note(
    model: type[MarkPaidInput] | type[RefundMadeInput], args: dict[str, Any], key: str
) -> str | None:
    value = parse(model, {key: args.get(key)}).model_dump()[key]
    return value if isinstance(value, str) else None


def _said(note: str | None) -> str:
    return f' Note: "{text(note)}".' if note else ""


# --- not money: approved in the assistant ------------------------------------------------------


async def plan_extend(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    due = parse(ExtendDueInput, {"dueOn": args.get("dueOn")}, "the new due day").due_on
    if b.balance is None or not b.balance.can_extend:
        raise _refuse("This booking has no balance whose due day can move", "not_on_deposit")
    if not b.balance.due_on < due <= b.balance.extend_until:
        raise ApiError(
            "validation",
            f"Pick a day after {day(b.balance.due_on)} and by {day(b.balance.extend_until)}",
        )
    summary = (
        f"Move the balance due day of {label} from {day(b.balance.due_on)} to {day(due)}; "
        f"{rs(b.balance.balance_paise)} is still to pay. Reminders follow the new day."
    )
    return Plan(summary, facts, {"ref": b.ref, "dueOn": due.isoformat()})


async def run_extend(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    due = ExtendDueInput.model_validate({"dueOn": args["dueOn"]}).due_on
    await balance.extend_due(db, args["ref"], due, by=user.id)
    return _brief(await desk.get_booking(db, args["ref"]))


async def plan_check_link(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    if b.payment_link is None or not b.payment_link.can_check:
        raise _refuse("This booking has no payment link to check", "no_link")
    summary = (
        f"Ask Razorpay whether the payment link of {label} ({rs(b.payment_link.amount_paise)}) "
        "was paid; if it was, the booking is confirmed and the customer emailed."
    )
    return Plan(summary, facts, {"ref": b.ref})


async def run_check_link(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    await razorpay_limit(ctx.state, args["ref"])
    await links.sync_link(db, args["ref"], razorpay_of(ctx.state), Notify.of(ctx.state))
    return _brief(await desk.get_booking(db, args["ref"]))


async def plan_cancel_link(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    if b.payment_link is None or not b.payment_link.can_cancel:
        raise _refuse("This booking has no open payment link", "no_link")
    summary = (
        f"Cancel the unpaid payment link of {label} ({rs(b.payment_link.amount_paise)}) and "
        f"release the {len(b.travellers)} seat(s) it holds."
    )
    return Plan(summary, facts, {"ref": b.ref})


async def run_cancel_link(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    await razorpay_limit(ctx.state, args["ref"])
    return _brief(await cancel_link_and_offer(db, ctx.state, args["ref"], by=user.id))


async def plan_email_link(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    if b.payment_link is None or b.payment_link.status != "open":
        raise _refuse("This booking has no open payment link", "no_link")
    amount = rs(b.payment_link.amount_paise)
    summary = f"Email the open payment link ({amount}) to the customer of {label}."
    return Plan(summary, facts, {"ref": b.ref})


async def run_email_link(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    await links.email_link(db, args["ref"], Notify.of(ctx.state))
    return _brief(await desk.get_booking(db, args["ref"]))


async def plan_details_link(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    if not b.can_send_details_link:
        raise _refuse("No traveller details are missing that the customer can still fill in")
    summary = (
        f"Email the customer of {label} which traveller details are missing, with the link "
        "to fill them in."
    )
    return Plan(summary, facts, {"ref": b.ref})


async def run_details_link(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    return _brief(await details_link_limited(db, ctx.state, args["ref"]))


async def plan_release(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    if not b.can_release:
        raise _refuse("Only a pending booking's hold can be released")
    summary = (
        f"Release the unpaid hold of {label}: its {len(b.travellers)} seat(s) go back on sale."
    )
    return Plan(summary, facts, {"ref": b.ref})


async def run_release(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    return _brief(await release_and_offer(db, ctx.state, args["ref"], by=user.id))


async def _entry(
    db: AsyncSession, args: dict[str, Any]
) -> tuple[WaitlistEntry, str, dict[str, Any]]:
    found = (
        await db.execute(
            select(WaitlistEntry, Departure.date, Package.name)
            .join(Departure, Departure.id == WaitlistEntry.departure_id)
            .join(Package, Package.id == Departure.package_id)
            .where(WaitlistEntry.id == need(args, "entryId", "the waitlist place's id"))
        )
    ).first()
    if found is None:
        raise ApiError("not_found", "That waitlist place no longer exists")
    entry, date, package = found
    label = f"{short_name(entry.name)}'s place ({entry.party} seat(s)) on {package}, {day(date)}"
    facts = {"state": entry.state.value, "offerNo": entry.offer_no, "position": entry.position}
    return entry, label, facts


async def plan_wl_remove(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    entry, label, facts = await _entry(db, args)
    if entry.state not in wl.LIVE:
        raise _refuse(f"This place is already {entry.state.value}", "not_live")
    summary = f"Take {label} off the waitlist; seats its offer held go down the list."
    return Plan(summary, facts, {"entryId": entry.id})


async def run_wl_remove(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    dep = await waitlist_remove_and_offer(
        db, ctx.state, args["entryId"], by_name=short_name(user.name)
    )
    return {"entryId": args["entryId"], "departureId": dep, "removed": True}


async def plan_wl_offer(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    entry, label, facts = await _entry(db, args)
    if entry.state != WaitlistState.WAITING:
        raise _refuse(wl.NOT_WAITING, "not_waiting")
    summary = f"Offer seats to {label} now, out of turn; they are emailed a link to book."
    return Plan(summary, facts, {"entryId": entry.id})


async def run_wl_offer(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    uid, name = user.id, short_name(user.name)
    dep = await waitlist_offer_and_send(db, ctx.state, args["entryId"], by=uid, by_name=name)
    return {"entryId": args["entryId"], "departureId": dep, "offered": True}


# --- money: approved on the admin site ---------------------------------------------------------


async def plan_mark_paid(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    reference = _note(MarkPaidInput, args, "reference")
    if not b.can_mark_paid:
        raise _refuse("Only a pending (or lapsed) booking can be marked paid")
    if b.seats_short > 0:
        raise _refuse(f"The party no longer fits: {b.seats_short} seat(s) short", "seats_short")
    ref_text = f' Reference: "{text(reference)}".' if reference else ""
    summary = (
        f"Record {rs(b.total_paise - b.paid_paise)} received offline for {label} and confirm "
        f"it; the customer gets the confirmation email.{ref_text}"
    )
    return Plan(summary, facts, {"ref": b.ref, "reference": reference})


async def run_mark_paid(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    out = await desk.mark_paid(db, args["ref"], args["reference"], Notify.of(ctx.state), by=user.id)
    return _brief(out)


async def plan_balance_paid(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    reference = _note(MarkPaidInput, args, "reference")
    if b.balance is None or not b.balance.can_mark_paid:
        raise _refuse("This booking has no balance to settle", "not_on_deposit")
    ref_text = f' Reference: "{text(reference)}".' if reference else ""
    summary = (
        f"Record the balance of {rs(b.balance.balance_paise)} received offline for {label}; it "
        f"is then paid in full and the customer emailed.{ref_text}"
    )
    return Plan(summary, facts, {"ref": b.ref, "reference": reference})


async def run_balance_paid(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    notify = Notify.of(ctx.state)
    await balance.mark_balance_paid(db, args["ref"], args["reference"], notify, by=user.id)
    return _brief(await desk.get_booking(db, args["ref"]))


_MOVE_KEYS = ("departureId", "travellers", "feePaise", "feeReason", "settle", "method", "reference")


async def plan_move(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    wanted = {k: args[k] for k in _MOVE_KEYS if args.get(k) is not None}
    req = parse(MoveQuoteRequest, wanted, "the move")
    q = await moves.move_quote(db, b.ref, req)
    if not q.fits:
        raise _refuse(f"Not enough seats: {q.seats_left} left", "sold_out")
    payload = parse(MoveRequest, {**wanted, "expectedNetPaise": q.net_paise}, "the move")
    target = (
        await db.execute(select(Departure.date).where(Departure.id == req.departure_id))
    ).scalar_one()
    money = (
        f"Refund {rs(q.refund_paise)} to the customer's payment."
        if q.refund_paise
        else f"The customer then owes {rs(q.owed_paise)}."
        if q.owed_paise
        else "Nothing more to pay or refund."
    )
    rest = {k: v for k, v in wanted.items() if k != "departureId"}
    details = f" Details: {fields_text(rest)}." if rest else ""
    summary = (
        f"Move {label} to {day(target)}. New fare {rs(q.fare_paise)} plus fee {rs(q.fee_paise)} "
        f"= new total {rs(q.total_paise)}; paid so far {rs(q.paid_paise)}. {money} "
        f"The customer is emailed.{details}"
    )
    facts = {**facts, "quote": dump(q)}
    stored = {"ref": b.ref, **wanted, "expectedNetPaise": payload.expected_net_paise}
    return Plan(summary, facts, stored)


async def run_move(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> dict[str, Any]:
    payload = MoveRequest.model_validate({k: v for k, v in args.items() if k != "ref"})
    return _brief(await move_and_notify(db, ctx.state, args["ref"], payload, by=user.id))


async def plan_refund(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    note = _note(RefundMadeInput, args, "note")
    if b.refund_to_send_paise <= 0:
        raise _refuse("There is no refund to send on this booking", "no_refund")
    amount = rs(b.refund_to_send_paise)
    summary = f"Refund {amount} through Razorpay to the customer of {label}.{_said(note)}"
    return Plan(summary, facts, {"ref": b.ref, "note": note})


async def run_refund(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    rzp = getattr(ctx.state, "razorpay", None)
    await refunds.send_owed(db, args["ref"], rzp, by=user.id, note=args["note"])
    return _brief(await desk.get_booking(db, args["ref"]))


async def plan_record_refund(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    note = _note(RefundMadeInput, args, "note")
    if b.refund_offline_paise <= 0:
        raise _refuse("No offline refund is waiting on this booking", "no_refund")
    summary = (
        f"Record that {rs(b.refund_offline_paise)} was handed back offline to the customer of "
        f"{label}.{_said(note)}"
    )
    return Plan(summary, facts, {"ref": b.ref, "note": note})


async def run_record_refund(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    await refunds.record_by_hand(db, args["ref"], args["note"], by=user.id)
    return _brief(await desk.get_booking(db, args["ref"]))


async def plan_remove_addon(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    addon_id = need(args, "addonId", "the add-on's id (from getBooking's addons)")
    note = parse(RemoveAddonInput, {"note": args.get("note")}, "the note").note
    addon = next((a for a in b.addons if a.id == addon_id and a.removed_at is None), None)
    if addon is None:
        raise ApiError("not_found", "No such add-on on this booking (or it was taken off)")
    if not b.can_remove_addons:
        raise _refuse("Add-ons come off only a confirmed or part-paid booking")
    summary = (
        f'Take "{addon.name}" off {label} and refund its {rs(addon.amount_paise)} in full.'
        f"{_said(note)}"
    )
    return Plan(summary, facts, {"ref": b.ref, "addonId": addon_id, "note": note})


async def run_remove_addon(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    await extras.remove_addon(
        db,
        args["ref"],
        args["addonId"],
        by=user.id,
        note=args["note"],
        razorpay=getattr(ctx.state, "razorpay", None),
    )
    return _brief(await desk.get_booking(db, args["ref"]))


async def plan_resolve(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    b, label, facts = await _booking(db, args)
    payload = parse(
        ResolveCancellationInput,
        {k: args.get(k) for k in ("decision", "note", "refundPaise")},
        "the decision",
    )
    c = b.cancellation
    if c is None or c.status.value != "requested":
        raise _refuse("This booking has no cancellation request waiting", "resolved")
    if payload.decision == "approve":
        if not c.can_approve:
            raise _refuse("The booking no longer holds its seats", "not_active")
        refund = payload.refund_paise or 0
        if refund > b.paid_paise:
            raise ApiError(
                "validation", f"The refund can be at most what was paid, {rs(b.paid_paise)}"
            )
        policy = rs(c.suggested_refund_paise)
        less = " (less than" if refund < c.suggested_refund_paise else " (the"
        what = (
            f"Approve the cancellation of {label}: the booking is cancelled, its seats freed, "
            f"and {rs(refund)} refunded{less} policy's {policy})."
        )
    else:
        what = f"Reject the cancellation request of {label}: the booking stands."
    summary = f'{what} The customer is emailed this note: "{text(payload.note)}"'
    return Plan(summary, facts, {"ref": b.ref, **dump(payload)})


async def run_resolve(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    payload = ResolveCancellationInput.model_validate(args)
    asked = (await desk.get_booking(db, args["ref"])).cancellation
    if asked is None:
        raise _refuse("This booking has no cancellation request waiting", "resolved")
    notify = Notify.of(ctx.state)
    out = await resolve.resolve_cancellation(db, asked.id, payload, notify, by=user.id)
    return _brief(out)


_COUNTER_KEYS = (
    "departureId",
    "travellers",
    "couponCode",
    "addons",
    "manual",
    "channel",
    "settle",
    "method",
    "reference",
    "linkPay",
)


async def _counter_request(
    db: AsyncSession, args: dict[str, Any]
) -> tuple[CounterBookingRequest, Enquiry]:
    """The counter booking for an enquiry: its contact is read from the enquiry, so no phone or
    email ever passes through the assistant or the pending row."""
    enquiry = await db.get(Enquiry, need(args, "enquiryId", "the enquiry it books (enquiryId)"))
    if enquiry is None:
        raise ApiError("not_found", "Enquiry not found")
    contact = {"name": enquiry.name, "phone": enquiry.phone, "email": enquiry.email}
    fields = {k: args[k] for k in _COUNTER_KEYS if args.get(k) is not None}
    req = parse(
        CounterBookingRequest,
        {
            **fields,
            "contact": contact,
            "enquiryId": enquiry.id,
            "expectedTotalPaise": args.get("expectedTotalPaise") or 1,
        },
        "the counter booking",
    )
    return req, enquiry


async def plan_counter(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    req, enquiry = await _counter_request(db, args)
    quote_req = parse(
        CounterQuoteRequest,
        {
            "departureId": req.departure_id,
            "travellers": [{"occupancy": t.occupancy, "age": t.age} for t in req.travellers],
            "couponCode": req.coupon_code,
            "email": enquiry.email,
            "addons": [dump(a) for a in req.addons],
            "manual": dump(req.manual) if req.manual else None,
        },
        "the counter booking",
    )
    quote = await counter.counter_quote(db, quote_req)
    dep = await db.get(Departure, req.departure_id)
    pkg = await db.get(Package, dep.package_id) if dep else None
    if dep is None or pkg is None:
        raise ApiError("not_found", "Departure not found")
    if quote.total_paise <= 0:  # the site's counter takes no free booking either
        raise ApiError("validation", FREE_COUNTER)
    total, dep_offer = rs(quote.total_paise), quote.deposit
    on_deposit = req.settle == "deposit" or (req.settle == "link" and req.link_pay == "deposit")
    if on_deposit and dep_offer is None:
        raise _refuse("This trip offers no deposit on this date; take it in full", "no_deposit")
    later = (
        f"the balance of {rs(dep_offer.balance_paise)} is due by {day(dep_offer.due_on)}"
        if dep_offer
        else ""
    )
    if req.settle == "paid":
        take = f"{total} taken now ({req.method}), confirmed at once"
    elif req.settle == "deposit" and dep_offer:
        take = f"a deposit of {rs(dep_offer.amount_paise)} taken now ({req.method}); {later}"
    elif on_deposit and dep_offer:
        take = (
            f"a Razorpay payment link for the deposit of {rs(dep_offer.amount_paise)}, seats "
            f"held until paid; then {later}"
        )
    else:
        take = f"a Razorpay payment link for the full {total}, seats held until paid"
    stored = {k: v for k, v in dump(req).items() if k in _COUNTER_KEYS}
    shown = {k: v for k, v in stored.items() if k != "departureId"}
    summary = (
        f"Book {pkg.name} on {day(dep.date)} at the counter for enquiry {enquiry.ref} "
        f"({short_name(enquiry.name)}), {len(req.travellers)} traveller(s), total "
        f"{total}: {take}. Details: {fields_text(shown)}."
    )
    stored |= {"enquiryId": enquiry.id, "expectedTotalPaise": quote.total_paise}
    return Plan(summary, {"quote": dump(quote)}, stored)


async def run_counter(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    req, _ = await _counter_request(db, args)
    ref = await counter.create_counter_booking(db, req, by=user.id, notify=Notify.of(ctx.state))
    return _brief(await desk.get_booking(db, ref))


ACTIONS: dict[str, Action] = {
    "manageBooking.extendBalanceDue": Action(plan_extend, run_extend),
    "manageBooking.checkPaymentLink": Action(plan_check_link, run_check_link),
    "manageBooking.cancelPaymentLink": Action(plan_cancel_link, run_cancel_link),
    "manageBooking.emailPaymentLink": Action(plan_email_link, run_email_link),
    "manageBooking.emailDetailsLink": Action(plan_details_link, run_details_link),
    "manageBooking.releaseHold": Action(plan_release, run_release),
    "manageWaitlist.removeEntry": Action(plan_wl_remove, run_wl_remove),
    "manageWaitlist.offerSeats": Action(plan_wl_offer, run_wl_offer),
    "manageBooking.markPaid": Action(plan_mark_paid, run_mark_paid),
    "manageBooking.markBalancePaid": Action(plan_balance_paid, run_balance_paid),
    "manageBooking.move": Action(plan_move, run_move),
    "manageBooking.refund": Action(plan_refund, run_refund),
    "manageBooking.recordRefund": Action(plan_record_refund, run_record_refund),
    "manageBooking.removeAddon": Action(plan_remove_addon, run_remove_addon),
    "manageBooking.resolveCancellation": Action(plan_resolve, run_resolve),
    "counterBooking.create": Action(plan_counter, run_counter),
}
