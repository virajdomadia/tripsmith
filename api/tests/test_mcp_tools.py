"""v4 4.0.2, 4.1 and 4.1b: the twelve MCP tools, an adapter over the v3 registry
(docs/04-technical-design-v2-v3.md §v4.2; 03-requirements-v4 R34).

Some read the catalogue; `startBooking`, `startEnquiry` and `notifyMe` hand the customer over to
the site with a link. `previewEnquiry` and `confirmEnquiry` (4.1b) send an enquiry the customer
confirms, through `services/assistant_enquiry.py` (tests/test_assistant_enquiry.py). Nothing pays
or reserves. The parity tests pin that every other tool runs the chat's own `run_tool`, so MCP
holds no business logic.
"""

import datetime as dt
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import delete, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.business import BUSINESS
from app.infra.pending import MemoryPendingStore
from app.models import Departure, Enquiry, McpRequest, Package
from app.schemas.enquiries import EnquiryCreated
from app.services.ai.tools import TOOLS, ToolContext, run_tool
from app.services.analytics import ist_today
from app.services.mcp import adapter
from app.services.mcp.adapter import CONFIRM_SCHEMA, MCP_TOOL_NAMES, absolute_url, enquiry_url
from app.services.pdf.service import PdfService
from scripts.seed import seed
from tests.settings import fixture_content, make_settings
from tests.test_catalog import RecordingStore
from tests.test_email_send import FakeSender
from tests.test_mcp_server import BASE, booted, mcp_app
from tests.test_pdf_service import cover_transport

SITE = "https://tripsmith.example"
NAMES = (
    "listDestinations",
    "searchPackages",
    "getPackageDetails",
    "getReviews",
    "comparePackages",
    "checkAvailability",
    "quotePrice",
    "startBooking",
    "startEnquiry",
    "previewEnquiry",
    "confirmEnquiry",
    "notifyMe",
)
SEND_TOOLS = ("previewEnquiry", "confirmEnquiry")


def client_for(http: object) -> Client:
    return Client(streamable_http_client(f"{BASE}/mcp", http_client=http))  # type: ignore[arg-type]


# --- without a database ---------------------------------------------------------------------------


async def test_exactly_the_twelve_tools_are_listed_with_the_registry_schemas() -> None:
    async with booted(mcp_app()) as http, client_for(http) as client:
        listed = (await client.list_tools()).tools
    tools = {t.name: t for t in listed}
    assert tuple(t.name for t in listed) == NAMES == MCP_TOOL_NAMES
    for name in NAMES:
        if name not in ("startEnquiry", *SEND_TOOLS):
            assert tools[name].input_schema == TOOLS[name].spec.parameters
    # startEnquiry takes what the chat's enquiry handoff takes: trip details, never contacts.
    assert tools["startEnquiry"].input_schema == TOOLS["createEnquiry"].spec.parameters
    assert all(tools[n].description for n in NAMES)
    assert "link" in (tools["startBooking"].description or "")
    assert "link" in (tools["startEnquiry"].description or "")
    assert "previewEnquiry" in (tools["startEnquiry"].description or "")
    assert tools["confirmEnquiry"].input_schema == CONFIRM_SCHEMA


async def test_write_tool_hints() -> None:
    """Every tool but confirmEnquiry only reads; confirmEnquiry sends and emails."""
    async with booted(mcp_app()) as http, client_for(http) as client:
        listed = (await client.list_tools()).tools
    assert len(listed) == 12
    for tool in listed:
        hints = tool.annotations
        assert hints is not None, tool.name
        assert hints.destructive_hint is False, tool.name
        if tool.name == "confirmEnquiry":
            assert hints.read_only_hint is False
            assert hints.idempotent_hint is False
            assert hints.open_world_hint is True
        else:
            assert hints.read_only_hint is True, tool.name
            assert hints.open_world_hint is False, tool.name


async def test_preview_schema_hides_honeypot() -> None:
    async with booted(mcp_app()) as http, client_for(http) as client:
        listed = (await client.list_tools()).tools
    schema = next(t for t in listed if t.name == "previewEnquiry").input_schema
    assert "website" not in schema["properties"] and "conversationId" not in schema["properties"]
    assert "website" not in schema["required"] and "conversationId" not in schema["required"]
    assert schema["$defs"]["EnquiryType"]["enum"] == ["standard", "custom", "contact"]
    assert {"name", "phone", "email", "adults", "type"} <= set(schema["required"])


async def test_a_tool_with_no_database_is_an_mcp_tool_error_not_a_crash() -> None:
    async with booted(mcp_app()) as http, client_for(http) as client:  # no DATABASE_URL
        result = await client.call_tool("searchPackages", {"destination": "Goa"})
    assert result.is_error
    assert "unavailable" in result.content[0].text.lower()  # type: ignore[union-attr]


def _deps() -> adapter.WriteDeps:
    settings = make_settings(site_url=SITE)
    return adapter.WriteDeps(
        limiter=None,  # type: ignore[arg-type]  # confirm_enquiry is replaced below
        store=MemoryPendingStore(),
        settings=settings,
        sender=FakeSender(),
        pdf=None,  # type: ignore[arg-type]
        ip="1.2.3.4",
        client_name="ChatGPT",
    )


def _ctx() -> ToolContext:
    now = dt.datetime.now(dt.UTC)
    return ToolContext(db=None, today=now.date(), now=now)  # type: ignore[arg-type]


CONFIRM_ARGS = {"confirmCode": "c0de", "summary": "General enquiry, phone ending 3221"}


async def test_a_database_error_on_confirm_leaks_no_contact(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Review 2026-11-29 H1: SQLAlchemy's message carries the bound phone, name and email."""

    async def fails(*_: object, **__: object) -> None:
        raise OperationalError(
            "SELECT pg_advisory_xact_lock(hashtext(:key))",
            {"key": "enquiry:9845033201:pkg", "email": "rohan.iyer@customer.in"},
            Exception("canceling statement due to statement timeout"),
        )

    monkeypatch.setattr(adapter, "confirm_enquiry", fails)
    got = await adapter.call(_ctx(), SITE, "confirmEnquiry", dict(CONFIRM_ARGS), _deps())
    assert set(got) == {"error"} and f"{SITE}/contact#enquire" in got["error"]
    seen = got["error"] + caplog.text
    assert "9845033201" not in seen and "rohan.iyer" not in seen
    assert "OperationalError" in caplog.text  # the kind still reaches the function log


@pytest.mark.parametrize("emailed", [True, False])
async def test_confirm_claims_an_email_only_when_one_went(
    monkeypatch: pytest.MonkeyPatch, emailed: bool
) -> None:
    """Review 2026-11-29 M2: no confirmation email (SMTP off, a failed send, the 60-s duplicate)
    must not be reported as sent."""

    async def sent(*_: object, **__: object) -> tuple[EnquiryCreated, str]:
        created = EnquiryCreated(ref="TS-ABC234", first_name="Rohan", package=None, emailed=emailed)
        return created, CONFIRM_ARGS["summary"]

    monkeypatch.setattr(adapter, "confirm_enquiry", sent)
    got = await adapter.call(_ctx(), SITE, "confirmEnquiry", dict(CONFIRM_ARGS), _deps())
    assert got["emailed"] is emailed
    assert ("emailed" in got["next"]) is emailed
    assert BUSINESS["hours"] in got["next"]


async def test_preview_tells_the_model_to_ask_and_wait_for_a_yes() -> None:
    """Review 2026-11-29 (UI/UX M2, M3): the rules reach a model before its first call."""
    async with booted(mcp_app()) as http, client_for(http) as client:
        listed = {t.name: t for t in (await client.list_tools()).tools}
        instructions = client.instructions or ""
    preview = listed["previewEnquiry"].description or ""
    assert "never guess" in preview and "yes" in preview and "startEnquiry" in preview
    assert "previewEnquiry" in instructions and "startEnquiry" in instructions
    props = listed["previewEnquiry"].input_schema["properties"]
    assert all(props[f].get("description") for f in ("phone", "travelMonth", "budget", "name"))
    assert "paise" not in props["budget"]["description"]


def test_a_booking_path_becomes_an_absolute_site_link() -> None:
    path = "/packages/north-goa-beaches?date=2026-12-18&double=1&triple=0&single=0#book"
    assert absolute_url(f"{SITE}/", path) == f"{SITE}{path}"
    assert absolute_url(SITE, path) == f"{SITE}{path}"


def test_the_enquiry_link_is_the_sites_own_form_with_trip_choices_only() -> None:
    """The site pre-fills its enquiry form from these query fields already (web
    `formStateFrom`, PUBLIC_FIELDS). What a person writes, the summary included, never goes in a
    URL (history, logs, Referer): the site's own rule, so no message or note travels here."""
    handoff = {
        "form": "enquiry",
        "summary": "Two adults, a quiet beach week in December.",
        "package": {"slug": "north-goa-beaches", "name": "North Goa"},
        "adults": 2,
        "children": None,
        "month": "2026-12",
    }
    parts = urlsplit(enquiry_url(SITE, handoff))
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == (
        f"{SITE}/packages/north-goa-beaches/enquire"
    )
    assert parse_qs(parts.query) == {"travelMonth": ["2026-12"], "adults": ["2"]}  # no children

    general = urlsplit(enquiry_url(SITE, {**handoff, "package": None, "children": 1}))
    assert general.path == "/contact" and general.fragment == "enquire"
    assert parse_qs(general.query) == {
        "travelMonth": ["2026-12"],
        "adults": ["2"],
        "children": ["1"],
    }

    bare = urlsplit(enquiry_url(SITE, {"form": "enquiry", "summary": "Hills", "package": None}))
    assert (bare.path, bare.query, bare.fragment) == ("/contact", "", "enquire")


# --- with the catalogue: parity with the chat's tools ---------------------------------------------


@pytest.fixture
async def catalog(db: AsyncSession) -> None:
    await seed(db, fixture_content(), RecordingStore(), make_settings())


@pytest.fixture
def mcp_db_app(db_engine: AsyncEngine) -> FastAPI:
    app = mcp_app()
    app.state.mcp_sessions = async_sessionmaker(db_engine, expire_on_commit=False)
    app.state.settings = app.state.settings.model_copy(update={"site_url": SITE})
    return app


async def chat_result(db: AsyncSession, name: str, args: dict[str, Any]) -> dict[str, object]:
    now = dt.datetime.now(dt.UTC)
    result, _ = await run_tool(ToolContext(db, ist_today(now), now), name, args)
    return result


async def mcp_result(app: FastAPI, name: str, args: dict[str, Any]) -> tuple[dict, bool]:
    async with booted(app) as http, client_for(http) as client:
        result = await client.call_tool(name, args)
    return result.structured_content or {}, bool(result.is_error)


@pytest.mark.db
@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("searchPackages", {"destination": "Goa"}),
        ("searchPackages", {"destination": "Maldives"}),
        ("checkAvailability", {"packageSlug": "north-goa-beaches"}),
    ],
)
async def test_the_catalogue_tools_return_exactly_what_the_chat_tools_return(
    catalog: None, db: AsyncSession, mcp_db_app: FastAPI, name: str, args: dict[str, Any]
) -> None:
    got, is_error = await mcp_result(mcp_db_app, name, args)
    assert not is_error
    assert got == await chat_result(db, name, args)


@pytest.mark.db
async def test_start_booking_is_the_chat_handoff_with_an_absolute_link(
    catalog: None, db: AsyncSession, mcp_db_app: FastAPI
) -> None:
    dates = await chat_result(db, "checkAvailability", {"packageSlug": "north-goa-beaches"})
    # The last date: the first ones fall inside the booking cut-off (MIN_DAYS_AHEAD) as the real
    # clock nears the fixture's November departures.
    departure_id = dates["departures"][-1]["departureId"]  # type: ignore[index]
    args = {"departureId": departure_id, "adults": 2}

    got, is_error = await mcp_result(mcp_db_app, "startBooking", args)
    chat = await chat_result(db, "startBooking", args)

    assert "error" not in chat, chat  # the date itself is bookable
    assert not is_error, got
    assert got["url"] == f"{SITE}{chat['url']}"
    assert {k: v for k, v in got.items() if k not in ("url", "next")} == {
        k: v for k, v in chat.items() if k not in ("url", "next")
    }


@pytest.mark.db
async def test_start_enquiry_returns_a_form_link_and_creates_no_enquiry(
    catalog: None, db: AsyncSession, mcp_db_app: FastAPI
) -> None:
    args = {
        "summary": "Two adults want a quiet beach week in December, around ₹40k each.",
        "packageSlug": "north-goa-beaches",
        "adults": 2,
        "month": "2026-12",
    }
    got, is_error = await mcp_result(mcp_db_app, "startEnquiry", args)
    handoff = await chat_result(db, "createEnquiry", args)

    assert not is_error
    assert got["url"] == enquiry_url(SITE, handoff)
    assert urlsplit(str(got["url"])).path == "/packages/north-goa-beaches/enquire"
    # The chat's redacted summary goes back to the assistant to suggest, never into the link.
    assert got["summary"] == handoff["summary"]
    assert "summary" not in str(got["url"]) and "quiet" not in str(got["url"])
    assert (await db.execute(select(func.count()).select_from(Enquiry))).scalar_one() == 0


@pytest.mark.db
async def test_bad_arguments_come_back_as_a_tool_error(catalog: None, mcp_db_app: FastAPI) -> None:
    got, is_error = await mcp_result(mcp_db_app, "startBooking", {"departureId": "x", "adults": 0})
    assert is_error
    assert "Invalid arguments" in str(got.get("error"))


# --- v4.1: notifyMe, agency contact, parity of the other new tools --------------------------------


def _urls(value: object) -> list[tuple[str, object]]:
    """Every `...Url` field in a result, however deep."""
    found: list[tuple[str, object]] = []
    if isinstance(value, dict):
        for k, v in value.items():
            if k.endswith("Url") or k == "url":
                found.append((k, v))
            found.extend(_urls(v))
    elif isinstance(value, list):
        for v in value:
            found.extend(_urls(v))
    return found


def _relative(value: object) -> object:
    """A result with the site's origin stripped from every URL, to compare with the chat's.
    Every `...Url` field must carry the origin first: a relative link is useless to a remote
    client, and stripping would otherwise hide it."""
    for key, url in _urls(value):
        assert isinstance(url, str) and url.startswith(f"{SITE}/"), (key, url)
    if isinstance(value, dict):
        return {k: _relative(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_relative(v) for v in value]
    if isinstance(value, str) and value.startswith(SITE):
        return value[len(SITE) :]
    return value


async def _bookable_departure_id(db: AsyncSession) -> str:
    dates = await chat_result(db, "checkAvailability", {"packageSlug": "north-goa-beaches"})
    return str(dates["departures"][-1]["departureId"])  # type: ignore[index]


@pytest.mark.db
@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("listDestinations", {}),
        ("getPackageDetails", {"packageSlug": "north-goa-beaches"}),
        ("getReviews", {"packageSlug": "north-goa-beaches"}),
        ("comparePackages", {"packageSlugs": ["north-goa-beaches", "goa-quiet-escape"]}),
        ("searchPackages", {"onOffer": True}),
    ],
)
async def test_the_read_tools_return_exactly_what_run_tool_returns(
    catalog: None, db: AsyncSession, mcp_db_app: FastAPI, name: str, args: dict[str, Any]
) -> None:
    got, is_error = await mcp_result(mcp_db_app, name, args)
    assert not is_error, got
    assert _relative(got) == await chat_result(db, name, args)


@pytest.mark.db
async def test_page_and_pdf_links_are_absolute_for_a_remote_client(
    catalog: None, mcp_db_app: FastAPI
) -> None:
    details, is_error = await mcp_result(
        mcp_db_app, "getPackageDetails", {"packageSlug": "north-goa-beaches"}
    )
    assert not is_error, details
    assert details["pageUrl"] == f"{SITE}/packages/north-goa-beaches"
    assert details["itineraryPdfUrl"] == f"{SITE}/packages/north-goa-beaches/itinerary.pdf"


@pytest.mark.db
async def test_compare_links_are_absolute_for_a_remote_client(
    catalog: None, mcp_db_app: FastAPI
) -> None:
    compared, is_error = await mcp_result(
        mcp_db_app, "comparePackages", {"packageSlugs": ["north-goa-beaches", "goa-quiet-escape"]}
    )
    assert not is_error, compared
    urls = [t["pageUrl"] for t in compared["trips"]]  # type: ignore[index, union-attr]
    assert urls and all(u.startswith(f"{SITE}/packages/") for u in urls)


@pytest.mark.db
async def test_quote_price_returns_exactly_what_run_tool_returns(
    catalog: None, db: AsyncSession, mcp_db_app: FastAPI
) -> None:
    args = {"departureId": await _bookable_departure_id(db), "adults": 2}
    got, is_error = await mcp_result(mcp_db_app, "quotePrice", args)
    assert not is_error, got
    assert _relative(got) == await chat_result(db, "quotePrice", args)


@pytest.mark.db
async def test_notify_me_full_departure_gives_waitlist_link(
    catalog: None, db: AsyncSession, mcp_db_app: FastAPI
) -> None:
    departure_id = await _bookable_departure_id(db)
    departure = (
        await db.execute(select(Departure).where(Departure.id == departure_id))
    ).scalar_one()
    departure.seats_total = 0  # nothing left to sell
    await db.commit()
    args = {"packageSlug": "north-goa-beaches", "departureId": departure_id}

    got, is_error = await mcp_result(mcp_db_app, "notifyMe", args)
    chat = await chat_result(db, "notifyMe", args)

    assert not is_error, got
    assert chat["kind"] == "waitlist"
    parts = urlsplit(str(got["url"]))
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{SITE}/packages/north-goa-beaches"
    assert parts.fragment == "book"
    assert parse_qs(parts.query)["date"] == [departure.date.isoformat()]
    assert _relative({k: v for k, v in got.items() if k != "next"}) == chat
    assert "Nothing is sent by this tool" in str(got["next"])


@pytest.mark.db
async def test_notify_me_no_dates_gives_new_dates_link(
    catalog: None, db: AsyncSession, mcp_db_app: FastAPI
) -> None:
    package_id = select(Package.id).where(Package.slug == "north-goa-beaches")
    await db.execute(delete(Departure).where(Departure.package_id.in_(package_id)))
    await db.commit()
    args = {"packageSlug": "north-goa-beaches"}

    got, is_error = await mcp_result(mcp_db_app, "notifyMe", args)
    chat = await chat_result(db, "notifyMe", args)

    assert not is_error, got
    assert chat == {"kind": "newDates", "url": "/packages/north-goa-beaches#notify"}
    assert got["url"] == f"{SITE}/packages/north-goa-beaches#notify"
    assert got["kind"] == "newDates"


@pytest.mark.db
async def test_notify_me_with_seats_points_to_start_booking(
    catalog: None, db: AsyncSession, mcp_db_app: FastAPI
) -> None:
    args = {"packageSlug": "north-goa-beaches", "departureId": await _bookable_departure_id(db)}
    got, is_error = await mcp_result(mcp_db_app, "notifyMe", args)
    assert is_error
    assert got == {"error": "That trip still has seats — use startBooking."}
    assert await chat_result(db, "notifyMe", args) == got


@pytest.mark.db
async def test_start_enquiry_includes_agency_contact(catalog: None, mcp_db_app: FastAPI) -> None:
    got, is_error = await mcp_result(
        mcp_db_app, "startEnquiry", {"summary": "Two adults, a quiet beach week in December."}
    )
    assert not is_error
    assert got["contact"] == {
        "phone": BUSINESS["phone_display"],
        "email": BUSINESS["email"],
        "hours": BUSINESS["hours"],
    }


@pytest.mark.db
async def test_notify_me_closed_waitlist_says_so(
    catalog: None, db: AsyncSession, mcp_db_app: FastAPI
) -> None:
    departure = (
        await db.execute(select(Departure).where(Departure.id == await _bookable_departure_id(db)))
    ).scalar_one()
    departure.seats_total = 0
    departure.date = ist_today(dt.datetime.now(dt.UTC)) + dt.timedelta(days=1)  # inside cut-off
    await db.commit()
    args = {"packageSlug": "north-goa-beaches", "departureId": departure.id}

    got, is_error = await mcp_result(mcp_db_app, "notifyMe", args)

    assert is_error
    assert got == {"error": "That date is full and its waitlist has closed."}


@pytest.mark.db
async def test_notify_me_slug_only_with_dates_asks_for_the_departure_id(
    catalog: None, db: AsyncSession, mcp_db_app: FastAPI
) -> None:
    package_id = select(Package.id).where(Package.slug == "north-goa-beaches")
    for d in (
        await db.execute(select(Departure).where(Departure.package_id.in_(package_id)))
    ).scalars():
        d.seats_total = 0  # every upcoming date sold out
    await db.commit()

    got, is_error = await mcp_result(mcp_db_app, "notifyMe", {"packageSlug": "north-goa-beaches"})

    assert is_error
    assert "departureId" in str(got["error"]) and "still has seats" not in str(got["error"])


# --- v4.1b: send an enquiry from inside the assistant ---------------------------------------------


@pytest.mark.db
async def test_preview_then_confirm_sends_one_enquiry_without_echoing_contact(
    catalog: None, db: AsyncSession, mcp_db_app: FastAPI
) -> None:
    """End to end over MCP; the service rules are pinned in tests/test_assistant_enquiry.py."""
    settings = mcp_db_app.state.settings.model_copy(
        update={"owner_notify_email": "owner@example.com", "email_from": "hello@tripsmith.in"}
    )
    mcp_db_app.state.settings = settings
    mcp_db_app.state.pending_store = MemoryPendingStore()
    mcp_db_app.state.email_sender = sender = FakeSender()
    mcp_db_app.state.pdf = PdfService(None, settings, transport=cover_transport())
    args = {
        "type": "standard",
        "packageSlug": "north-goa-beaches",
        "name": "Rohan Iyer",
        "phone": "+91 98450 33221",
        "email": "rohan.iyer@customer.in",
        "travelMonth": "2027-01",
        "adults": 2,
    }
    async with booted(mcp_db_app) as http, client_for(http) as client:
        preview = await client.call_tool("previewEnquiry", args)
        shown = preview.structured_content or {}
        assert not preview.is_error, shown
        assert (await db.execute(select(func.count()).select_from(Enquiry))).scalar_one() == 0
        confirm = await client.call_tool(
            "confirmEnquiry",
            {"confirmCode": shown["confirmCode"], "summary": shown["summary"]},
        )
    sent = confirm.structured_content or {}
    assert not confirm.is_error, sent
    assert str(sent["ref"]).startswith("TS-") and sent["summary"] == shown["summary"]
    assert BUSINESS["hours"] in str(sent["next"])
    for result in (preview, confirm):
        text = result.content[0].text  # type: ignore[union-attr]
        assert "9845033221" not in text and "98450 33221" not in text
        assert "rohan.iyer@" not in text
    (row,) = (await db.execute(select(Enquiry))).scalars()
    assert row.ref == sent["ref"] and (row.user_agent or "").startswith("mcp:")
    assert {m.to for m in sender.sent} == {"owner@example.com", "rohan.iyer@customer.in"}
    logged = {r.name: r.args for r in (await db.execute(select(McpRequest))).scalars()}
    assert {logged["previewEnquiry"][k] for k in ("name", "phone", "email")} == {"[removed]"}
    assert "confirmCode" not in logged["confirmEnquiry"]
    assert "98450" not in str(logged) and "rohan.iyer@" not in str(logged)
