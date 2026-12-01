"""MCP 4.2: a customer's booking changes, for the site and for MCP alike.

Each change is the site's own service plus what its route used to chain after it (emails,
refunds, the waitlist walk); the routes in `routers/site/account.py` now call these, so the site
and an assistant run the same code. Each also has a check-only `plan_*` (validates, reads,
writes nothing, sends nothing) for the preview → confirm pattern (`services/pending_actions.py`).
"""

import datetime as dt
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.business import refund_tier
from app.errors import ApiError
from app.models import Booking, BookingTraveller, Departure, Package, Review, User
from app.models.enums import BookingStatus
from app.schemas.account import AccountCancellation, CancellationRequest
from app.schemas.changes import ChangeResult
from app.schemas.reviews import AccountReview, ReviewInput
from app.services import reviews
from app.services.account import _refusal as cancel_refusal  # pyright: ignore[reportPrivateUsage]
from app.services.account import owned_by, request_cancellation
from app.services.ai.pii import redact
from app.services.assistant_enquiry import plain_text
from app.services.booking.after_capture import Notify
from app.services.booking.changes import change_options, start_change
from app.services.booking.freshness import refresh_quietly
from app.services.booking.refunds import send_refunds
from app.services.booking.voucher import load_booking_facts
from app.services.email.cancellations import send_cancellation_emails
from app.services.email.changes import send_change_emails
from app.services.email.reviews import send_review_email
from app.services.email.waitlist import send_due
from app.services.format import inr
from app.services.pending_actions import Action, Ctx, Plan
from app.services.reviews import submit_review

NOT_YOURS = "No booking with that reference on your account"
PICK_A_DATE = "Pick one of the dates changeBookingDate listed (its departureId)"


# --- the chains the routes used to hold -----------------------------------------------------


async def cancel_and_notify(
    db: AsyncSession, state: Any, user: User, ref: str, reason: str, *, today: dt.date
) -> AccountCancellation:
    """Record the request, then email the owner and the customer (a lost email never undoes it)."""
    asked = await request_cancellation(db, user, ref, reason, today=today)
    try:
        facts = await load_booking_facts(db, ref)
    finally:
        await db.rollback()
    if facts is not None:
        await send_cancellation_emails(
            state.email_sender,
            state.settings,
            facts,
            reason=asked.reason,
            requested_at=asked.requested_at,
            today=today,
            db=db,
        )
    return asked


async def change_and_notify(
    db: AsyncSession, state: Any, user: User, ref: str, departure_id: str, expected_net: int
) -> ChangeResult:
    """Move the booking; when done at once, send any refund, refresh prices, email both and walk
    the waitlist of the freed date."""
    rzp = getattr(state, "razorpay", None)
    started = await start_change(db, user, ref, departure_id, expected_net, rzp)
    if started.result.state == "done":
        notify = Notify.of(state)
        await send_refunds(db, ref, rzp)
        await refresh_quietly(db, {started.package_id}, after=f"date change on {ref}")
        await send_change_emails(
            db,
            notify,
            ref,
            started.change_id,
            refund_paise=started.result.refund_paise,
            customer_triggered=True,
        )
        await send_due(db, notify)  # the old date's freed seats may have made offers
    return started.result


async def review_and_notify(
    db: AsyncSession, state: Any, user: User, ref: str, payload: ReviewInput
) -> AccountReview:
    review = await submit_review(db, user, ref, payload)
    try:
        facts = await load_booking_facts(db, ref)
    finally:
        await db.rollback()
    if facts is not None:
        await send_review_email(
            state.email_sender,
            state.settings,
            facts,
            rating=review.rating,
            text=review.text,
            db=db,
        )
    return review


# --- plans (check-only) and runs -------------------------------------------------------------


def rs(paise: int) -> str:
    """Plain-character rupees for a summary: `Rs 12,400`."""
    return inr(paise // 100).replace("₹", "Rs ")


def day(d: dt.date) -> str:
    return f"{d.day} {d:%b %Y}"


def _fields(exc: ValidationError) -> dict[str, str]:
    return {".".join(str(p) for p in e["loc"]) or "body": e["msg"] for e in exc.errors()}


def _text(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    return redact(value) if isinstance(value, str) else ""


async def _booking(db: AsyncSession, user: User, ref: object) -> tuple[Booking, Package, dt.date]:
    if not isinstance(ref, str):
        raise ApiError("validation", "Pass the booking ref, e.g. TB-AB12CD")
    found = (
        await db.execute(
            select(Booking, Package, Departure.date)
            .join(Package, Package.id == Booking.package_id)
            .join(Departure, Departure.id == Booking.departure_id)
            .where(Booking.ref == ref.strip().upper(), owned_by(user))
            .options(selectinload(Booking.cancellation))
        )
    ).first()
    if found is None:
        raise ApiError("not_found", NOT_YOURS)
    return found[0], found[1], found[2]


async def _party(db: AsyncSession, booking_id: str) -> int:
    return (
        await db.execute(select(func.count()).where(BookingTraveller.booking_id == booking_id))
    ).scalar_one()


async def plan_cancellation(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    try:
        reason = CancellationRequest(reason=_text(args, "reason")).reason
    except ValidationError as exc:
        raise ApiError("validation", "Check the reason", field_errors=_fields(exc)) from None
    booking, pkg, departs = await _booking(db, user, args.get("ref"))
    if refused := cancel_refusal(booking, departs, ctx.today):
        raise ApiError("conflict", refused[1], reason=refused[0])
    days_out = (departs - ctx.today).days
    party = await _party(db, booking.id)
    people = "1 traveller" if party == 1 else f"{party} travellers"
    summary = (
        f"Ask Tripsmith to cancel booking {booking.ref} ({pkg.name}, departing "
        f"{day(departs)}, {people}). Today is {days_out} days before departure, so the "
        f'cancellation policy gives: {refund_tier(days_out)}. Reason: "{plain_text(reason, 500)}". '
        "Nothing is cancelled until Tripsmith replies, usually within a day."
    )
    facts = {
        "status": booking.status.value,
        "paid": booking.paid_paise,
        "total": booking.total_paise,
        "departs": departs.isoformat(),
        "daysOut": days_out,
    }
    return Plan(summary, facts, {"ref": booking.ref, "reason": reason})


async def run_cancellation(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    asked = await cancel_and_notify(
        db, ctx.state, user, args["ref"], args["reason"], today=ctx.today
    )
    shown = asked.model_dump(mode="json", by_alias=True)
    shown["customerWrote"] = shown.pop("reason")  # spec: customer-written text is labelled
    return {"ref": args["ref"], "cancellation": shown}


async def plan_change(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    booking, pkg, departs = await _booking(db, user, args.get("ref"))
    ref, name = booking.ref, pkg.name  # change_options rolls back, expiring both rows
    options = await change_options(db, user, ref, now=ctx.now)
    chosen = next((o for o in options.options if o.departure_id == args.get("departureId")), None)
    if chosen is None:
        raise ApiError("validation", PICK_A_DATE, field_errors={"departureId": PICK_A_DATE})
    if not chosen.bookable:
        raise ApiError("conflict", "That date can't take this booking any more", reason="sold_out")
    people = "1 traveller" if options.party == 1 else f"{options.party} travellers"
    money = (
        f"Tripsmith refunds {rs(chosen.refund_paise)} to the original payment."
        if chosen.refund_paise
        else "Nothing more to pay now."
    )
    summary = (
        f"Move booking {ref} ({name}, {people}) from {day(departs)} to "
        f"{day(chosen.date)}. Change fee {rs(chosen.fee_paise)}; new total "
        f"{rs(chosen.total_paise)}. {money}"
    )
    facts = chosen.model_dump(mode="json", exclude={"seats_left", "unbookable"})
    args = {"ref": ref, "departureId": chosen.departure_id, "net": chosen.net_paise}
    if chosen.pay_now_paise > 0:  # money moves only on the site (Razorpay Checkout)
        link = f"{ctx.state.settings.site_url.rstrip('/')}/account/bookings/{ref}"
        summary += f" The move costs {rs(chosen.pay_now_paise)} now, paid on Tripsmith's site."
        return Plan(summary.replace(" Nothing more to pay now.", ""), facts, args, link=link)
    return Plan(summary, facts, args)


async def run_change(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    result = await change_and_notify(
        db, ctx.state, user, args["ref"], args["departureId"], args["net"]
    )
    return result.model_dump(mode="json", by_alias=True, exclude={"order_id", "key_id"})


async def plan_review(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    try:
        payload = ReviewInput(rating=args.get("rating"), text=_text(args, "text"))  # type: ignore[arg-type]
    except ValidationError as exc:
        raise ApiError("validation", "Check the review", field_errors=_fields(exc)) from None
    booking, pkg, _ = await _booking(db, user, args.get("ref"))
    if booking.status != BookingStatus.COMPLETED:
        raise ApiError("conflict", reviews.NOT_COMPLETED, reason="not_completed")
    reviewed = (await db.execute(select(Review.id).where(Review.booking_id == booking.id))).first()
    if reviewed is not None:
        raise ApiError("conflict", reviews.ALREADY_REVIEWED, reason="already_reviewed")
    stars = "1 star" if payload.rating == 1 else f"{payload.rating} stars"
    summary = (
        f"Send a review of {pkg.name} (booking {booking.ref}): {stars}, "
        f'"{plain_text(payload.text, 1000)}". Tripsmith publishes reviews after a check; '
        "a sent review can't be edited."
    )
    facts = {"status": booking.status.value, "reviewed": False}
    return Plan(
        summary, facts, {"ref": booking.ref, "rating": payload.rating, "text": payload.text}
    )


async def run_review(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    payload = ReviewInput(rating=args["rating"], text=args["text"])
    review = await review_and_notify(db, ctx.state, user, args["ref"], payload)
    shown = review.model_dump(mode="json", by_alias=True)
    shown["customerWrote"] = shown.pop("text")
    return {"ref": args["ref"], "review": shown}


ACTIONS: dict[str, Action] = {
    "requestCancellation": Action(plan_cancellation, run_cancellation),
    "changeBookingDate": Action(plan_change, run_change),
    "submitReview": Action(plan_review, run_review),
}
