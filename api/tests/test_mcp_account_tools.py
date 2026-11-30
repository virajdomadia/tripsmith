"""MCP 4.2: the customer's tools on /mcp/account and the preview → confirm pattern
(services/pending_actions.py over services/account_actions.py). A real MCP client with a real
access token; bookings are made the site's way (tests/test_my_trips.py `setup`)."""

import asyncio
import datetime as dt
import json
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from mcp.client import Client
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.models import (
    Booking,
    BookingCancellation,
    BookingTraveller,
    McpPendingAction,
    McpRequest,
    Package,
    Review,
    SavedPackage,
    TravellerDetail,
)
from app.models.enums import BookingStatus, FoodChoice, IdType, UserRole
from app.services import pending_actions
from app.services.mcp import account as tools
from app.services.mcp.adapter import MCP_TOOL_NAMES
from tests.razorpay_fake import FakeRazorpay
from tests.test_booking_payments import rzp
from tests.test_booking_webhook import OWNER_INBOX
from tests.test_email_send import FakeSender
from tests.test_mcp_account import signed_in
from tests.test_my_trips import REASON, setup
from tests.test_oauth import account_app, connect, running, user

__all__ = ["rzp"]

pytestmark = pytest.mark.db

EMAIL = "asha@example.test"  # the booking's email in test_my_trips.setup
SECRETS = ("1990-02-17", "Ravi Rao", "9123456780", "peanuts-zz", "asthma-zz", "4821")


def body(result: Any) -> dict[str, Any]:
    return json.loads(result.content[0].text)


async def call(client: Client, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return body(await client.call_tool(name, args))


class World:
    """A seeded trip, a paid booking for EMAIL, and the account app running with its sender."""

    def __init__(self, app: FastAPI, http: Any, ref: str, sender: FakeSender) -> None:
        self.app, self.http, self.ref, self.sender = app, http, ref, sender


async def world(
    db: AsyncSession, db_app: FastAPI, db_client: AsyncClient
) -> tuple[str, FakeSender]:
    _, ref = await setup(db, db_app, db_client)
    return ref, FakeSender()


def app_for(engine: AsyncEngine, sender: FakeSender, **settings: Any) -> FastAPI:
    # Live-mode email to the owner's inbox, as tests/test_booking_webhook.mailing sets the site up.
    mail = {"email_from": "Tripsmith <hello@tripsmith.in>", "owner_notify_email": OWNER_INBOX}
    app = account_app(engine, **mail, **settings)
    app.state.email_sender = sender
    return app


async def preview_cancel(client: Client, ref: str) -> dict[str, Any]:
    out = await call(client, "requestCancellation", {"ref": ref, "reason": REASON})
    assert "confirmCode" in out, out
    return out


async def test_a_customer_lists_exactly_its_tools_with_hints(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    app = account_app(db_engine)
    async with running(app) as http:
        c = await connect(http, db, await user(db))
        async with signed_in(app, c.access) as client:
            listed = {t.name: t for t in (await client.list_tools()).tools}
    assert list(listed) == [*MCP_TOOL_NAMES, *tools.NAMES]
    assert listed["confirmAction"].annotations.read_only_hint is False  # type: ignore[union-attr]
    assert listed["saveTrip"].annotations.read_only_hint is False  # type: ignore[union-attr]
    for name in ("myBookings", "getMyBooking", "requestCancellation", "payBalance"):
        assert listed[name].annotations.read_only_hint is True  # type: ignore[union-attr]


async def test_my_bookings_and_one_booking_match_the_site(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    db_engine: AsyncEngine,
    rzp: FakeRazorpay,
) -> None:
    ref, sender = await world(db, db_app, db_client)
    app = app_for(db_engine, sender)
    async with running(app) as http:
        c = await connect(http, db, await user(db, EMAIL))
        async with signed_in(app, c.access) as client:
            mine = await call(client, "myBookings", {})
            one = await call(client, "getMyBooking", {"ref": ref})
    assert [b["ref"] for b in mine["bookings"]] == [ref] and mine["email"] == EMAIL
    row = (await db.execute(select(Booking).where(Booking.ref == ref))).scalar_one()
    assert one["ref"] == ref and one["paidPaise"] == row.paid_paise == one["totalPaise"]
    assert one["manageUrl"].endswith(f"/account/bookings/{ref}")
    assert one["voucherUrl"].startswith("https://tripsmith-api.test/bookings/")


async def test_a_customer_cannot_read_another_customers_booking(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    db_engine: AsyncEngine,
    rzp: FakeRazorpay,
) -> None:
    ref, sender = await world(db, db_app, db_client)
    app = app_for(db_engine, sender)
    async with running(app) as http:
        c = await connect(http, db, await user(db, "ravi@example.test"))
        async with signed_in(app, c.access) as client:
            theirs = await call(client, "getMyBooking", {"ref": ref})
            unknown = await call(client, "getMyBooking", {"ref": "TB-ZZZZZZ"})
            cancel = await call(client, "requestCancellation", {"ref": ref, "reason": REASON})
            link = await call(client, "payBalance", {"ref": ref})
            mine = await call(client, "myBookings", {})
    assert theirs == unknown == cancel == link == {"error": tools.NOT_YOURS}
    assert mine["bookings"] == []


async def test_get_my_booking_never_returns_sensitive_fields(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    db_engine: AsyncEngine,
    rzp: FakeRazorpay,
) -> None:
    ref, sender = await world(db, db_app, db_client)
    booking = (await db.execute(select(Booking).where(Booking.ref == ref))).scalar_one()
    traveller = (
        await db.execute(select(BookingTraveller).where(BookingTraveller.booking_id == booking.id))
    ).scalar_one()
    db.add(
        TravellerDetail(
            traveller_id=traveller.id,
            booking_id=booking.id,
            id_type=IdType.PASSPORT,
            id_number_enc="enc-not-a-real-number",
            id_last4="4821",
            dob=dt.date(1990, 2, 17),
            emergency_name="Ravi Rao",
            emergency_relation="brother",
            emergency_phone="9123456780",
            food=FoodChoice.VEG,
            allergies="peanuts-zz",
            medical="asthma-zz",
        )
    )
    await db.commit()
    app = app_for(db_engine, sender)
    async with running(app) as http:
        c = await connect(http, db, await user(db, EMAIL))
        async with signed_in(app, c.access) as client:
            text = json.dumps(await call(client, "getMyBooking", {"ref": ref}))
            await call(client, "updateTravellerDetails", {"ref": ref})
    for secret in SECRETS:
        assert secret not in text, secret
    for key in ("dob", "medical", "allergies", "emergency", "idMasked", "idType", "food"):
        assert f'"{key}' not in text, key
    logged = json.dumps([r.args for r in (await db.execute(select(McpRequest))).scalars()])
    assert not any(s in logged for s in SECRETS)


async def test_a_cancellation_preview_changes_nothing_and_confirm_does_what_the_site_does(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    db_engine: AsyncEngine,
    rzp: FakeRazorpay,
) -> None:
    ref, sender = await world(db, db_app, db_client)
    app = app_for(db_engine, sender)
    async with running(app) as http:
        c = await connect(http, db, await user(db, EMAIL))
        async with signed_in(app, c.access) as client:
            shown = await preview_cancel(client, ref)
            assert (
                await db.execute(select(func.count()).select_from(BookingCancellation))
            ).scalar_one() == 0
            assert sender.sent == []
            assert ref in shown["summary"] and "Nothing is cancelled until" in shown["summary"]
            assert all(ord(ch) < 128 for ch in shown["summary"])  # plain characters only
            done = await call(
                client,
                "confirmAction",
                {"confirmCode": shown["confirmCode"], "summary": shown["summary"]},
            )
            again = await call(
                client,
                "confirmAction",
                {"confirmCode": shown["confirmCode"], "summary": shown["summary"]},
            )
    assert done["done"] is True and done["cancellation"]["status"] == "requested"
    assert again == {"error": pending_actions.PREVIEW_GONE}  # reused
    asked = (await db.execute(select(BookingCancellation))).scalar_one()
    assert asked.reason == REASON
    assert len(sender.sent) == 2  # the owner's request and the customer's acknowledgement
    audit = (await db.execute(select(McpPendingAction))).scalar_one()
    assert (
        audit.executed_at is not None
        and (audit.result or {})["cancellation"]["status"] == "requested"
    )
    assert set(audit.args) == {"ref", "reason"} and audit.code_hash != shown["confirmCode"]


async def test_confirm_refuses_expired_other_user_other_client_and_a_changed_summary(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    db_engine: AsyncEngine,
    rzp: FakeRazorpay,
) -> None:
    ref, sender = await world(db, db_app, db_client)
    app = app_for(db_engine, sender)
    async with running(app) as http:
        asha = await user(db, EMAIL)
        first = await connect(http, db, asha)
        second = await connect(http, db, asha)  # another client for the same customer
        ravi = await connect(http, db, await user(db, "ravi@example.test"))
        async with signed_in(app, first.access) as client:
            shown = await preview_cancel(client, ref)
            code, summary = shown["confirmCode"], shown["summary"]
            edited = await call(
                client, "confirmAction", {"confirmCode": code, "summary": summary + " "}
            )
        async with signed_in(app, second.access) as client:
            other_client = await call(
                client, "confirmAction", {"confirmCode": code, "summary": summary}
            )
        async with signed_in(app, ravi.access) as client:
            other_user = await call(
                client, "confirmAction", {"confirmCode": code, "summary": summary}
            )
        await db.execute(
            update(McpPendingAction).values(
                expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
            )
        )
        await db.commit()
        async with signed_in(app, first.access) as client:
            expired = await call(client, "confirmAction", {"confirmCode": code, "summary": summary})
    gone = {"error": pending_actions.PREVIEW_GONE}
    assert edited == other_client == other_user == expired == gone
    assert (
        await db.execute(select(func.count()).select_from(BookingCancellation))
    ).scalar_one() == 0


async def test_confirm_refuses_when_the_booking_changed_since_the_preview(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    db_engine: AsyncEngine,
    rzp: FakeRazorpay,
) -> None:
    ref, sender = await world(db, db_app, db_client)
    app = app_for(db_engine, sender)
    async with running(app) as http:
        c = await connect(http, db, await user(db, EMAIL))
        async with signed_in(app, c.access) as client:
            shown = await preview_cancel(client, ref)
            await db.execute(
                update(Booking)
                .where(Booking.ref == ref)
                .values(paid_paise=Booking.paid_paise - 100)
            )
            await db.commit()
            out = await call(
                client,
                "confirmAction",
                {"confirmCode": shown["confirmCode"], "summary": shown["summary"]},
            )
    assert out == {"error": pending_actions.STATE_CHANGED}
    assert (
        await db.execute(select(func.count()).select_from(BookingCancellation))
    ).scalar_one() == 0
    audit = (await db.execute(select(McpPendingAction))).scalar_one()
    assert audit.result == {"error": pending_actions.STATE_CHANGED}


async def test_two_concurrent_confirms_execute_once(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    db_engine: AsyncEngine,
    rzp: FakeRazorpay,
) -> None:
    ref, sender = await world(db, db_app, db_client)
    app = app_for(db_engine, sender)
    async with running(app) as http:
        c = await connect(http, db, await user(db, EMAIL))
        async with signed_in(app, c.access) as client:
            shown = await preview_cancel(client, ref)
        args = {"confirmCode": shown["confirmCode"], "summary": shown["summary"]}

        async def one() -> dict[str, Any]:
            async with signed_in(app, c.access) as client:
                return await call(client, "confirmAction", args)

        results = await asyncio.gather(one(), one())
    assert sorted("done" in r for r in results) == [False, True]
    assert (
        await db.execute(select(func.count()).select_from(BookingCancellation))
    ).scalar_one() == 1


async def test_a_read_only_login_can_preview_but_not_confirm_or_save(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    db_engine: AsyncEngine,
    rzp: FakeRazorpay,
) -> None:
    ref, sender = await world(db, db_app, db_client)
    app = app_for(db_engine, sender, demo_read_only_emails=EMAIL)
    async with running(app) as http:
        c = await connect(http, db, await user(db, EMAIL))
        async with signed_in(app, c.access) as client:
            shown = await preview_cancel(client, ref)
            out = await call(
                client,
                "confirmAction",
                {"confirmCode": shown["confirmCode"], "summary": shown["summary"]},
            )
            slug = (await db.execute(select(Package.slug))).scalars().first()
            saved = await call(client, "saveTrip", {"slug": slug})
    assert "read-only" in out["error"] and "read-only" in saved["error"]
    assert (
        await db.execute(select(func.count()).select_from(BookingCancellation))
    ).scalar_one() == 0


async def test_a_date_change_that_costs_money_returns_a_site_link(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    db_engine: AsyncEngine,
    rzp: FakeRazorpay,
) -> None:
    ref, sender = await world(db, db_app, db_client)
    app = app_for(db_engine, sender)
    async with running(app) as http:
        c = await connect(http, db, await user(db, EMAIL))
        async with signed_in(app, c.access) as client:
            options = await call(client, "changeBookingDate", {"ref": ref})
            [dearer] = options["options"]  # the later, dearer date (test_booking_orders.seeded)
            out = await call(
                client, "changeBookingDate", {"ref": ref, "departureId": dearer["departureId"]}
            )
    assert "confirmCode" not in out and out["url"].endswith(f"/account/bookings/{ref}")
    assert "paid on Tripsmith's site" in out["summary"]
    assert (await db.execute(select(func.count()).select_from(McpPendingAction))).scalar_one() == 0


async def test_a_review_is_previewed_then_sent(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    db_engine: AsyncEngine,
    rzp: FakeRazorpay,
) -> None:
    ref, sender = await world(db, db_app, db_client)
    text = "Lovely trip, the beach shacks were great and the guide knew everything."
    app = app_for(db_engine, sender)
    async with running(app) as http:
        c = await connect(http, db, await user(db, EMAIL))
        async with signed_in(app, c.access) as client:
            early = await call(client, "submitReview", {"ref": ref, "rating": 5, "text": text})
            await db.execute(
                update(Booking).where(Booking.ref == ref).values(status=BookingStatus.COMPLETED)
            )
            await db.commit()
            shown = await call(client, "submitReview", {"ref": ref, "rating": 5, "text": text})
            done = await call(
                client,
                "confirmAction",
                {"confirmCode": shown["confirmCode"], "summary": shown["summary"]},
            )
    assert "once you're back" in early["error"]
    assert done["review"]["rating"] == 5
    assert (await db.execute(select(Review.text))).scalar_one() == text


async def test_save_and_unsave(
    db: AsyncSession,
    db_app: FastAPI,
    db_client: AsyncClient,
    db_engine: AsyncEngine,
    rzp: FakeRazorpay,
) -> None:
    _, sender = await world(db, db_app, db_client)
    slug = (await db.execute(select(Package.slug))).scalars().first()
    app = app_for(db_engine, sender)
    async with running(app) as http:
        c = await connect(http, db, await user(db, EMAIL))
        async with signed_in(app, c.access) as client:
            assert (await call(client, "saveTrip", {"slug": slug}))["saved"] == [slug]
            listed = await call(client, "mySavedTrips", {})
            assert (await call(client, "unsaveTrip", {"slug": slug}))["saved"] == []
    assert len(listed["items"]) == 1
    assert (await db.execute(select(func.count()).select_from(SavedPackage))).scalar_one() == 0


async def test_an_owner_cannot_call_customer_tools(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    app = account_app(db_engine)
    async with running(app) as http:
        c = await connect(http, db, await user(db, "owner@example.test", UserRole.OWNER))
        async with signed_in(app, c.access) as client:
            out = await call(client, "myBookings", {})
    assert "no tool called 'myBookings'" in out["error"]
