"""MCP 4.3: the owner's actions (`services/owner_actions/`), called as pending_actions calls them.

The spec's test: for every write action, the preview (`plan_*`) writes nothing and sends nothing
— no table changes (bar the pending row), no email, no Razorpay call. Then a confirm runs what the
site's route runs."""

import datetime as dt
from dataclasses import dataclass, replace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError
from app.models import (
    Booking,
    Departure,
    Enquiry,
    EnquiryMessage,
    McpPendingAction,
    Package,
    Payment,
    Refund,
    Review,
    User,
    WaitlistEntry,
)
from app.models.enums import (
    BookingStatus,
    CouponKind,
    EnquiryStatus,
    MessageDirection,
    PackageStatus,
    UserRole,
    WaitlistState,
)
from app.schemas.coupons import CouponInput
from app.schemas.leaders import LeaderInput
from app.services import admin_coupons, mcp_actions, owner_actions, pending_actions
from app.services.account import request_cancellation
from app.services.analytics import ist_today
from app.services.booking import desk
from app.services.catalog import admin_destinations, admin_leaders, admin_packages
from app.services.owner_actions import bookings
from app.services.owner_actions.common import dump, rs, show
from tests.razorpay_fake import FakeRazorpay
from tests.test_addons import addon_ids, with_addons
from tests.test_admin_enquiries import make_enquiry
from tests.test_booking_orders import seeded
from tests.test_booking_payments import booking_body, rzp
from tests.test_booking_webhook import mailing, with_webhook_secret
from tests.test_customer_accounts import EMAIL, paid_booking
from tests.test_email_send import FakeSender

__all__ = ["rzp"]

pytestmark = pytest.mark.db

OWNER = "owner@tripsmith.test"
SKIP = {"mcp_pending_actions", "mcp_requests", "alembic_version"}


@dataclass
class World:
    app: FastAPI
    sender: FakeSender
    rzp: FakeRazorpay
    owner_id: str
    paid: str
    pending: str
    later: str  # the package's other departure
    package_id: str
    destination_id: str
    enquiry_id: str
    failed_reply_id: str
    coupon_id: str
    leader_id: str
    review_id: str
    entry_id: str


async def make_world(
    db: AsyncSession, db_app: FastAPI, db_client: AsyncClient, fake: FakeRazorpay
) -> World:
    with_webhook_secret(db_app)
    sender = mailing(db_app)
    pkg, dep = await seeded(db, seats=8)
    later = (
        await db.execute(
            select(Departure.id).where(Departure.package_id == pkg.id, Departure.id != dep.id)
        )
    ).scalar_one()
    paid = await paid_booking(db_client, dep.id, EMAIL, "9000000071", "pay_O43paid01")
    res = await db_client.post(
        "/bookings", json=booking_body(dep.id, 1, email="ravi@example.test", phone="9000000072")
    )
    assert res.status_code == 201, res.text
    pending = res.json()["bookingRef"]
    owner = User(name="Viraj Domadia", email=OWNER, role=UserRole.OWNER)
    customer = (await db.execute(select(User).where(User.email == EMAIL))).scalar_one_or_none()
    if customer is None:
        customer = User(name="Asha Rao", email=EMAIL, role=UserRole.CUSTOMER)
    db.add_all([owner, customer])
    await db.commit()
    reason = "Family wedding moved to these dates, sorry."
    await request_cancellation(db, customer, paid, reason, today=ist_today())
    enquiry = await make_enquiry(db, ref="TS-W00001")
    failed = EnquiryMessage(
        enquiry_id=enquiry.id,
        direction=MessageDirection.OUTBOUND,
        subject="Your Goa trip",
        body="Here are the dates we have.",
        error="Resend was down",
    )
    db.add(failed)
    booking = (await db.execute(select(Booking).where(Booking.ref == paid))).scalar_one()
    review = Review(
        booking_id=booking.id,
        package_id=pkg.id,
        user_id=customer.id,
        rating=5,
        text="Lovely beaches and a calm, kind trip leader.",
    )
    entry = WaitlistEntry(
        departure_id=dep.id,
        name="Meera Iyer",
        email="meera@example.test",
        party=2,
        position=1,
        state=WaitlistState.WAITING,
    )
    db.add_all([review, entry])
    await db.commit()
    coupon = await admin_coupons.create_coupon(
        db,
        CouponInput(
            code="DIWALI", kind=CouponKind.FLAT, amount_paise=1000_00, starts_on=ist_today()
        ),
    )
    leader = await admin_leaders.create_leader(db, LEADER)
    world = World(
        app=db_app,
        sender=sender,
        rzp=fake,
        owner_id=owner.id,
        paid=paid,
        pending=pending,
        later=later,
        package_id=pkg.id,
        destination_id=pkg.destination_id,
        enquiry_id=enquiry.id,
        failed_reply_id=failed.id,
        coupon_id=coupon.id,
        leader_id=leader.id,
        review_id=review.id,
        entry_id=entry.id,
    )
    sender.sent.clear()
    fake.requests.clear()
    return world


INTRO = "Goa is two coasts: the busy north and a quiet, green south full of small coves."
COVER = "https://abc123.public.blob.vercel-storage.com/destinations/goa.jpg"
LEADER = LeaderInput(
    slug="kabir-sen",
    name="Kabir Sen",
    languages=["English", "Hindi"],
    years_leading=6,
    regions=["Goa"],
    bio="Kabir has led small groups along the Konkan coast for six years.",
    phone="9822012345",
)


async def args_for(db: AsyncSession, w: World) -> dict[str, dict[str, Any]]:
    """Arguments for every action; most previews succeed in this world, the rest refuse."""
    pkg = dump(await admin_packages.get_package(db, w.package_id))
    dest = dump(await admin_destinations.get_destination(db, w.destination_id))
    soon = (ist_today() + dt.timedelta(days=90)).isoformat()
    # the frozen fixture predates today's minimums: give them what the editor now asks for
    pkg["summary"] = "Four slow days on North Goa's quieter beaches, with a local guide."
    dest |= {"intro": INTRO, "coverUrl": COVER}
    departure = {
        "date": soon,
        "seatsTotal": 12,
        "priceDoublePaise": 20_000_00,
        "priceTriplePaise": 19_000_00,
        "priceChildPaise": 12_000_00,
        "singleSupplementPaise": 5_000_00,
    }
    return {
        "manageBooking.extendBalanceDue": {"ref": w.paid, "dueOn": soon},
        "manageBooking.checkPaymentLink": {"ref": w.pending},
        "manageBooking.cancelPaymentLink": {"ref": w.pending},
        "manageBooking.emailPaymentLink": {"ref": w.pending},
        "manageBooking.emailDetailsLink": {"ref": w.paid},
        "manageBooking.releaseHold": {"ref": w.pending},
        "manageWaitlist.removeEntry": {"entryId": w.entry_id},
        "manageWaitlist.offerSeats": {"entryId": w.entry_id},
        "manageBooking.markPaid": {"ref": w.pending, "reference": "cash at office"},
        "manageBooking.markBalancePaid": {"ref": w.paid},
        "manageBooking.move": {
            "ref": w.paid,
            "departureId": w.later,
            "settle": "balance",
        },
        "manageBooking.refund": {"ref": w.paid},
        "manageBooking.recordRefund": {"ref": w.paid},
        "manageBooking.removeAddon": {"ref": w.paid, "addonId": "nope"},
        "manageBooking.resolveCancellation": {
            "ref": w.paid,
            "decision": "approve",
            "note": "Approved, refund on its way.",
            "refundPaise": 0,
        },
        "counterBooking.create": {
            "enquiryId": w.enquiry_id,
            "departureId": w.later,
            "travellers": [{"name": "Priya Sharma", "age": 31, "occupancy": "single"}],
            "channel": "enquiry",
            "settle": "paid",
            "method": "cash",
        },
        "manageEnquiry.setStatus": {"id": w.enquiry_id, "status": "contacted"},
        "manageEnquiry.setFollowUp": {"id": w.enquiry_id, "followUpOn": soon},
        "manageEnquiry.addNote": {"id": w.enquiry_id, "body": "Called, wants a sea view."},
        "manageEnquiry.reply": {
            "id": w.enquiry_id,
            "subject": "Your Goa trip",
            "body": "We have seats on both dates.",
        },
        "manageEnquiry.resendReply": {"id": w.enquiry_id, "messageId": w.failed_reply_id},
        "manageCoupon.create": {
            "input": {"code": "NEWYEAR", "kind": "percent", "percent": 10, "startsOn": soon}
        },
        "manageCoupon.update": {"id": w.coupon_id, "input": {"amountPaise": 1500_00}},
        "manageCoupon.setActive": {"id": w.coupon_id, "active": False},
        "manageCoupon.delete": {"id": w.coupon_id},
        "managePackage.create": {"input": {**pkg, "slug": "goa-copy-two", "name": "Goa again"}},
        "managePackage.update": {
            "id": w.package_id,
            "input": {"name": "Goa, slowly", "summary": pkg["summary"]},
        },
        "managePackage.setStatus": {"id": w.package_id, "status": "draft"},
        "managePackage.duplicate": {"id": w.package_id},
        "managePackage.addDeparture": {"id": w.package_id, "input": departure},
        "managePackage.delete": {"id": w.package_id},
        "manageDestination.create": {"input": {**dest, "slug": "goa-south", "name": "South Goa"}},
        "manageDestination.update": {
            "id": w.destination_id,
            "input": {"tagline": "Sun and sand", "intro": INTRO, "coverUrl": COVER},
        },
        "manageDestination.delete": {"id": w.destination_id},
        "manageLeader.create": {"input": {**dump(LEADER), "slug": "nina-rao", "name": "Nina Rao"}},
        "manageLeader.update": {"id": w.leader_id, "input": {"yearsLeading": 7}},
        "manageLeader.setActive": {"id": w.leader_id, "active": False},
        "manageLeader.delete": {"id": w.leader_id},
        "manageReview.publish": {"id": w.review_id},
        "manageReview.hide": {"id": w.review_id},
    }


IDS = {"id", "ref", "entryId", "enquiryId", "departureId", "messageId", "addonId"}
GUARDS = {"expectedNetPaise", "expectedTotalPaise"}  # re-checks, not effects


async def full_world(db: AsyncSession, db_client: AsyncClient, w: World) -> dict[str, str]:
    """Review v4 M4: bookings on which the other previews get past their first check: a payment
    link, a deposit, an add-on, a refund to send and one to record. Made the owner's own way
    (approved counter bookings); the refunds by setting the rows a cancellation leaves."""
    await with_addons(db, w.package_id)
    transfer = (await addon_ids(db, w.package_id))["Airport transfers"]
    refs: dict[str, str] = {}
    settles = {
        "link": {"settle": "link", "linkPay": "deposit"},
        "deposit": {"settle": "deposit", "method": "cash"},
        "addon": {"settle": "paid", "method": "cash", "addons": [{"addonId": transfer}]},
        "owed": {"settle": "paid", "method": "cash"},
    }
    for n, (name, settle) in enumerate(settles.items()):
        enquiry = await make_enquiry(
            db, ref=f"TS-W1000{n}", email=f"m{n}@example.test", phone=f"981100000{n}"
        )
        await db.commit()
        args = {
            "enquiryId": enquiry.id,
            "departureId": w.later,
            "travellers": [{"name": "Kabir Sen", "age": 40, "occupancy": "single"}],
            "channel": "enquiry",
            **settle,
        }
        out = await preview(db, w, "counterBooking.create", args)
        code = out["approvalUrl"].rsplit("/", 1)[1]
        on_site = owner_actions.ON_SITE
        done = await pending_actions.approve(db, on_site, w.owner_id, code, ctx_of(w))
        refs[name] = done["ref"]
    owed = refs["owed"]
    row = (await db.execute(select(Booking).where(Booking.ref == owed))).scalar_one()
    payment = (await db.execute(select(Payment).where(Payment.booking_id == row.id))).scalar_one()
    row.status = BookingStatus.CANCELLED  # cancelled with the money still held: all owed back
    db.add(
        Refund(
            booking_id=row.id,
            payment_id=payment.id,
            amount_paise=500_00,
            reason="owner",
            by_hand=True,
        )
    )
    entry = await db.get(WaitlistEntry, w.entry_id)
    assert entry is not None
    entry.state = WaitlistState.WAITING  # seats freed above were offered down the list
    await db.commit()
    w.sender.sent.clear()
    w.rzp.requests.clear()
    return refs


async def full_args(db: AsyncSession, db_client: AsyncClient, w: World) -> dict[str, Any]:
    """`args_for`, with the nine previews that used to refuse at once given a booking each."""
    every = await args_for(db, w)
    refs = await full_world(db, db_client, w)
    dep = await desk.get_booking(db, refs["deposit"])
    addon = await desk.get_booking(db, refs["addon"])
    await db.rollback()
    assert dep.balance is not None
    due = dep.balance.due_on + dt.timedelta(days=1)
    every |= {
        "manageBooking.extendBalanceDue": {"ref": refs["deposit"], "dueOn": due.isoformat()},
        "manageBooking.checkPaymentLink": {"ref": refs["link"]},
        "manageBooking.cancelPaymentLink": {"ref": refs["link"]},
        "manageBooking.emailPaymentLink": {"ref": refs["link"]},
        "manageBooking.emailDetailsLink": {"ref": refs["addon"]},
        "manageBooking.markBalancePaid": {"ref": refs["deposit"], "reference": "UTR 4021998877"},
        "manageBooking.refund": {"ref": refs["owed"], "note": "Trip called off"},
        "manageBooking.recordRefund": {"ref": refs["owed"], "note": "Cash at the office"},
        "manageBooking.removeAddon": {
            "ref": refs["addon"],
            "addonId": addon.addons[0].id,
            "note": "Not needed",
        },
    }
    return every


def _leaves(value: Any, path: tuple[Any, ...] = ()) -> list[tuple[tuple[Any, ...], Any]]:
    if isinstance(value, dict):
        return [x for k, v in value.items() for x in _leaves(v, (*path, k))]
    if isinstance(value, list):
        return [x for i, v in enumerate(value) for x in _leaves(v, (*path, i))]
    return [(path, value)]


def _at(value: Any, path: tuple[Any, ...]) -> Any:
    for p in path:
        try:
            value = value[p]
        except (KeyError, IndexError, TypeError):
            return object()  # missing: never equal
    return value


def not_in_summary(plan: pending_actions.Plan) -> list[str]:
    """Review v4 H1: every value the run gets (`plan.args`) that the change sets is in the
    summary, in full. Ids name the target (the summary names it in words); an update's
    unchanged fields are skipped (they equal what the plan read)."""
    shown = " ".join(plan.summary.split()).lower()
    missing = []
    for path, value in _leaves(plan.args):
        if path[0] in IDS | GUARDS or value in (None, ""):
            continue
        if path[0] == "input" and _at(plan.facts, path[1:]) == value:
            continue
        key = next(p for p in reversed(path) if isinstance(p, str))
        want = key if isinstance(value, bool) else show(key, value).strip('"')
        if " ".join(want.split()).lower() not in shown:
            missing.append(f"{'.'.join(map(str, path))}={want[:40]}")
    return missing


async def test_every_plan_writes_nothing_and_sends_nothing(
    db: AsyncSession, db_app: FastAPI, db_client: AsyncClient, rzp: FakeRazorpay
) -> None:
    """Every one of the 40 previews gets past its checks in this world (review v4 M4), writes
    nothing, sends nothing, and its summary shows everything its run would do (H1)."""
    w = await make_world(db, db_app, db_client, rzp)
    every = await full_args(db, db_client, w)
    assert set(every) == set(owner_actions.ACTIONS)  # every write action is covered
    owner = (await db.execute(select(User).where(User.id == w.owner_id))).scalar_one()
    before = await snapshot(db)
    refused, hidden = {}, {}
    for key, args in every.items():
        try:
            out = await preview(db, w, key, args)
        except ApiError as exc:
            refused[key] = f"{exc.message} {exc.field_errors}"
        else:
            assert ("approvalUrl" in out) == (key in owner_actions.ON_SITE), key
            assert ("confirmCode" in out) == (key not in owner_actions.ON_SITE), key
            plan = await owner_actions.ACTIONS[key].plan(db, owner, args, ctx_of(w))
            await db.rollback()
            assert plan.summary == out["summary"], key
            if missing := not_in_summary(plan):
                hidden[key] = missing
        assert await snapshot(db) == before, f"{key} wrote"
        assert w.sender.sent == [], f"{key} sent an email"
        assert w.rzp.requests == [], f"{key} called Razorpay"
    assert refused == {}
    assert hidden == {}


async def snapshot(db: AsyncSession) -> dict[str, str]:
    tables = (
        await db.execute(
            text("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
        )
    ).scalars()
    out = {}
    for t in sorted(set(tables) - SKIP):
        q = f"SELECT md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) FROM \"{t}\" x"  # noqa: S608
        out[t] = (await db.execute(text(q))).scalar_one()
    await db.rollback()
    return out


def ctx_of(w: World) -> pending_actions.Ctx:
    now = dt.datetime.now(dt.UTC)
    return pending_actions.Ctx(state=w.app.state, today=ist_today(), now=now)


async def preview(db: AsyncSession, w: World, key: str, args: dict[str, Any]) -> dict[str, Any]:
    return await pending_actions.preview(
        db,
        key,
        owner_actions.ACTIONS[key],
        w.owner_id,
        args,
        ctx_of(w),
        grant_id=None,
        client_id="test-client",
        approval=key in owner_actions.ON_SITE,
    )


async def confirm(db: AsyncSession, w: World, out: dict[str, Any]) -> dict[str, Any]:
    return await pending_actions.confirm(
        db,
        owner_actions.CONFIRMABLE,
        w.owner_id,
        "test-client",
        out["confirmCode"],
        out["summary"],
        ctx_of(w),
    )


async def test_confirmed_actions_do_what_the_site_does(
    db: AsyncSession, db_app: FastAPI, db_client: AsyncClient, rzp: FakeRazorpay
) -> None:
    w = await make_world(db, db_app, db_client, rzp)
    every = await args_for(db, w)
    for key in (
        "manageEnquiry.setStatus",
        "manageEnquiry.addNote",
        "manageCoupon.update",
        "manageReview.publish",
        "manageWaitlist.offerSeats",
        "manageBooking.releaseHold",
        "managePackage.update",
    ):
        out = await confirm(db, w, await preview(db, w, key, every[key]))
        assert "error" not in out, (key, out)
    enquiry = (await db.execute(select(Enquiry).where(Enquiry.id == w.enquiry_id))).scalar_one()
    assert enquiry.status == EnquiryStatus.CONTACTED
    coupon = await admin_coupons.get_coupon(db, w.coupon_id)
    assert coupon.amount_paise == 1500_00 and coupon.code == "DIWALI"
    review = (await db.execute(select(Review).where(Review.id == w.review_id))).scalar_one()
    assert review.approved is True
    entry = (
        await db.execute(select(WaitlistEntry).where(WaitlistEntry.id == w.entry_id))
    ).scalar_one()
    assert entry.state == WaitlistState.OFFERED
    pending = (await db.execute(select(Booking).where(Booking.ref == w.pending))).scalar_one()
    assert pending.status == BookingStatus.CANCELLED
    pkg = (await db.execute(select(Package).where(Package.id == w.package_id))).scalar_one()
    assert pkg.name == "Goa, slowly" and pkg.status == PackageStatus.LIVE
    assert any("meera@example.test" in m.to for m in w.sender.sent)  # the waitlist offer email


async def test_confirm_refuses_a_money_action_and_leaves_it_for_the_site(
    db: AsyncSession, db_app: FastAPI, db_client: AsyncClient, rzp: FakeRazorpay
) -> None:
    w = await make_world(db, db_app, db_client, rzp)
    out = await preview(db, w, "manageBooking.markPaid", {"ref": w.pending})
    code = out["approvalUrl"].rsplit("/", 1)[1]
    with pytest.raises(ApiError) as refused:
        await confirm(db, w, {"confirmCode": code, "summary": out["summary"]})
    assert refused.value.message == pending_actions.ON_SITE
    done = await pending_actions.approve(db, owner_actions.ON_SITE, w.owner_id, code, ctx_of(w))
    assert done["status"] == "confirmed"


async def test_update_merges_partial_input_and_says_what_changes(
    db: AsyncSession, db_app: FastAPI, db_client: AsyncClient, rzp: FakeRazorpay
) -> None:
    w = await make_world(db, db_app, db_client, rzp)
    out = await preview(
        db, w, "manageCoupon.update", {"id": w.coupon_id, "input": {"amountPaise": 1500_00}}
    )
    assert out["summary"] == "Update coupon DIWALI: amountPaise: Rs 1,000 -> Rs 1,500."  # v4 L1
    with pytest.raises(ApiError) as bad:
        await preview(db, w, "manageCoupon.update", {"id": w.coupon_id, "input": {"bogus": 1}})
    assert "bogus" in bad.value.message


async def test_a_summary_shows_the_whole_text_and_every_price_it_changes(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    rzp: FakeRazorpay,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review v4 H1: an email body is never cut, a repriced departure lists old -> new, and a
    change too long to show whole is refused, not shortened."""
    w = await make_world(db, db_app, db_client, rzp)
    body = ("Thanks for asking about Goa. " * 60) + "To hold your seats pay to UPI HIDDEN-TAIL."
    args = {"id": w.enquiry_id, "subject": "Your Goa trip", "body": body}
    out = await preview(db, w, "manageEnquiry.reply", args)
    assert out["summary"].endswith('Message: "' + body.strip() + '"')
    pkg = dump(await admin_packages.get_package(db, w.package_id))
    await db.rollback()
    first = pkg["departures"][0]
    old = first["priceDoublePaise"]
    first["priceDoublePaise"] = 100
    summary = "Four slow days on North Goa's quieter beaches, with a local guide."
    change = {"departures": pkg["departures"], "summary": summary}
    out = await preview(db, w, "managePackage.update", {"id": w.package_id, "input": change})
    when = show("date", first["date"])
    assert f"departures {when} priceDoublePaise: {rs(old)} -> Rs 1" in out["summary"]
    monkeypatch.setattr(pending_actions, "SUMMARY_MAX", len(out["summary"]) - 1)
    with pytest.raises(ApiError) as long:
        await preview(db, w, "managePackage.update", {"id": w.package_id, "input": change})
    assert long.value.message == pending_actions.TOO_LONG


async def test_a_free_counter_booking_is_refused_at_preview(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    rzp: FakeRazorpay,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review v4 L2: Rs 0 can never be approved (the site refuses it too), so say so at once."""
    w = await make_world(db, db_app, db_client, rzp)
    args = (await args_for(db, w))["counterBooking.create"]
    real = bookings.counter.counter_quote

    async def free(*a: Any, **k: Any) -> Any:
        return (await real(*a, **k)).model_copy(update={"total_paise": 0})

    monkeypatch.setattr(bookings.counter, "counter_quote", free)
    with pytest.raises(ApiError) as refused:
        await preview(db, w, "counterBooking.create", args)
    assert refused.value.message == bookings.FREE_COUNTER


async def test_an_unexpected_failure_is_recorded_never_done(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    rzp: FakeRazorpay,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review v4 M3: a crash inside the run (not an ApiError) leaves the row refused with a
    reason, so the approval page and the audit list never say "done"."""
    w = await make_world(db, db_app, db_client, rzp)
    out = await preview(db, w, "manageBooking.markPaid", {"ref": w.pending})
    code = out["approvalUrl"].rsplit("/", 1)[1]
    act = owner_actions.ON_SITE["manageBooking.markPaid"]

    async def boom(*_: Any) -> dict[str, Any]:
        raise RuntimeError("network down")

    monkeypatch.setitem(owner_actions.ON_SITE, "manageBooking.markPaid", replace(act, run=boom))
    with pytest.raises(RuntimeError):
        await pending_actions.approve(db, owner_actions.ON_SITE, w.owner_id, code, ctx_of(w))
    row = (await db.execute(select(McpPendingAction))).scalars().all()[-1]
    assert row.result == {"error": pending_actions.UNEXPECTED}
    assert mcp_actions.state_of(row, dt.datetime.now(dt.UTC)) == "refused"
    row.result = None  # a claim with no outcome recorded at all
    assert mcp_actions.state_of(row, dt.datetime.now(dt.UTC)) == "unknown"
