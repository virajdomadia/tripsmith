import asyncio
import hashlib
import json
from collections.abc import Awaitable
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.config import Settings
from app.errors import ApiError
from app.infra.pending import MemoryPendingStore, PendingStore, PendingUnavailable
from app.infra.ratelimit import RateLimitResult
from app.models import Enquiry, Package
from app.models.enums import PackageStatus
from app.schemas.enquiries import EnquiryCreate, EnquiryCreated
from app.services.assistant_enquiry import (
    PENDING_TTL,
    PREVIEW_GONE,
    EnquiryPreview,
    confirm_enquiry,
    enquiry_summary,
    mask_email,
    mask_phone,
    plain_text,
    preview_enquiry,
    send_limit_message,
)
from app.services.enquiries import hash_ip, mailbox, submit_enquiry
from app.services.pdf.service import PdfService
from tests.settings import make_settings
from tests.test_email_send import FakeSender
from tests.test_enquiries import seeded
from tests.test_pdf_service import cover_transport


def _payload(**over: object) -> EnquiryCreate:
    data: dict[str, object] = {
        "type": "standard",
        "packageSlug": "kerala-backwaters-munnar",
        "name": "priya sharma",
        "phone": "9876543210",
        "email": "priya.s@gmail.com",
        "travelMonth": "2027-03-01",
        "adults": 2,
        "children": 1,
        "message": "Prefer a houseboat night",
    }
    data.update(over)
    return EnquiryCreate.model_validate(data)


def test_mask_phone() -> None:
    assert mask_phone("9876543210") == "ending 3210"


def test_mask_email() -> None:
    assert mask_email("priya.s@gmail.com") == "p***@gmail.com"
    assert mask_email("a@x.in") == "***@x.in"


def test_plain_text() -> None:
    assert plain_text("Line1\nline2 \u201chi\u201d \u2026") == 'Line1 line2 "hi" ...'
    assert plain_text("a" * 250) == "a" * 200 + "..."


def test_plain_text_drops_invisible_and_bidi_controls() -> None:
    """Review 2026-11-29 L3: the approval prompt must read as what is sent."""
    raw = "Pay \u202eTS-REFUND\u202c ok \u200b x\u2066y\u2069\x00"
    assert plain_text(raw) == "Pay TS-REFUND ok xy"
    hindi = "\u0915\u094d\u200d\u0937"  # ZWJ shapes Indic script: it stays
    assert plain_text(hindi) == hindi


def test_mailbox_folds_aliases_for_limit_keys() -> None:
    """Review 2026-11-29 M1: one inbox is one limit, whatever alias reaches it."""
    assert mailbox("vic.tim+1@gmail.com") == "victim@gmail.com"
    assert mailbox("victim+abc@googlemail.com") == "victim@gmail.com"
    assert mailbox("priya.s+trips@customer.in") == "priya.s@customer.in"
    assert mailbox("priya@customer.in") == "priya@customer.in"


def test_summary_standard() -> None:
    assert enquiry_summary(_payload(), "Kerala Backwaters & Munnar") == (
        "Enquiry about Kerala Backwaters & Munnar for March 2027, 2 adults, 1 child, "
        'from Priya S., phone ending 3210, email p***@gmail.com. Message: "Prefer a houseboat '
        'night".'
    )


def test_summary_has_no_contact_and_is_ascii_safe() -> None:
    s = enquiry_summary(_payload(message="\u201chi\u201d \u2026"), "Kerala")
    assert "9876543210" not in s and "priya.s@" not in s
    assert all(c not in s for c in "\u20b9\u2022\u201c\u201d\u2018\u2019\u2026")


def test_summary_budget_in_rupees() -> None:
    p = _payload(type="custom", budget=40000, preferredDates="mid March", changes="Add Alleppey")
    s = enquiry_summary(p, "Kerala")
    assert s.startswith("Custom trip enquiry about Kerala")
    assert "Budget: Rs 40,000 per person." in s
    assert 'Preferred dates: "mid March".' in s
    assert 'Changes: "Add Alleppey".' in s


def test_summary_contact_without_package() -> None:
    p = _payload(type="contact", travelMonth=None, children=0, adults=1, message=None)
    assert enquiry_summary(p, None).startswith("General enquiry, 1 adult, from Priya S.")


def test_summary_straightens_quotes_in_name_and_package() -> None:
    s = enquiry_summary(_payload(name="D\u2019Souza"), "Kerala \u201cBest\u201d")
    assert "from D'Souza," in s
    assert 'Enquiry about Kerala "Best" for' in s
    assert all(c not in s for c in "\u201c\u201d\u2018\u2019")


# --- preview / confirm (Task 3) -------------------------------------------------------------


class FakeLimiter:
    """Records every hit; allows unless told to refuse or degrade a key (matched by prefix)."""

    def __init__(self) -> None:
        self.hits: list[tuple[str, int, int]] = []
        self.refuse: dict[str, int] = {}  # key prefix -> retry_after
        self.degrade: set[str] = set()  # key prefixes

    async def hit(self, key: str, *, limit: int, window_seconds: int) -> RateLimitResult:
        self.hits.append((key, limit, window_seconds))
        if any(key.startswith(p) for p in self.degrade):
            return RateLimitResult(allowed=True, degraded=True)
        for prefix, retry in self.refuse.items():
            if key.startswith(prefix):
                return RateLimitResult(allowed=False, retry_after=retry)
        return RateLimitResult(allowed=True)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class DownStore:
    """`put` fails unless `put_ok`; `take` always fails."""

    def __init__(self, *, put_ok: bool = False) -> None:
        self.put_ok, self.inner = put_ok, MemoryPendingStore()

    async def put(self, key: str, value: str, *, ttl_seconds: int) -> None:
        if not self.put_ok:
            raise PendingUnavailable
        await self.inner.put(key, value, ttl_seconds=ttl_seconds)

    async def take(self, key: str) -> str | None:
        raise PendingUnavailable


ARGS: dict[str, Any] = {
    "type": "standard",
    "packageSlug": "north-goa-beaches",
    "name": "Priya Sharma",
    "phone": "+91 98450 22110",
    "email": "Priya@Customer.in",
    "travelMonth": "2026-11",
    "adults": 2,
    "children": 1,
    "message": "Early check-in possible?",
}
SITE = "https://tripsmith.vercel.app"


def _settings() -> Settings:
    return make_settings(
        email_from="Tripsmith <hello@tripsmith.in>",
        owner_notify_email="owner@example.com",
        site_url=SITE,
        session_secret="pepper",
    )


class Kit:
    def __init__(self, store: PendingStore | None = None) -> None:
        self.clock = Clock()
        self.store: PendingStore = store or MemoryPendingStore(clock=self.clock)
        self.limiter = FakeLimiter()
        self.settings = _settings()
        self.sender = FakeSender()
        self.pdf = PdfService(None, self.settings, transport=cover_transport())

    async def preview(self, db: AsyncSession, args: dict[str, Any] | None = None) -> EnquiryPreview:
        return await preview_enquiry(
            db,
            dict(ARGS if args is None else args),
            limiter=self.limiter,
            store=self.store,
            settings=self.settings,
        )

    async def confirm(
        self, db: AsyncSession, code: str, summary: str
    ) -> tuple[EnquiryCreated, str]:
        return await confirm_enquiry(
            db,
            code,
            summary,
            limiter=self.limiter,
            store=self.store,
            settings=self.settings,
            sender=self.sender,
            pdf=self.pdf,
            ip="1.2.3.4",
            client_name="ChatGPT",
        )


def _items(store: PendingStore) -> dict[str, tuple[str, float]]:
    assert isinstance(store, MemoryPendingStore)
    return store._items  # pyright: ignore[reportPrivateUsage]


async def _rows(db: AsyncSession) -> list[Enquiry]:
    return list((await db.execute(select(Enquiry))).scalars())


CASES = json.loads((Path(__file__).parent / "fixtures" / "enquiry_cases.json").read_text("utf-8"))


def _body(body: dict[str, Any]) -> dict[str, Any]:
    return {k: ("a" * 1001 if v == "@@LONG_1001@@" else v) for k, v in body.items()}


@pytest.mark.db
async def test_preview_validation_matches_site(db: AsyncSession, db_client: AsyncClient) -> None:
    await seeded(db)
    kit = Kit()
    cases = [c["body"] for c in CASES["invalid"]]
    cases.append({**ARGS, "packageSlug": "no-such-trip"})  # the live-package check, too
    for body in map(_body, cases):
        res = await db_client.post("/enquiries", json=body)
        assert res.status_code == 400, body
        with pytest.raises(ApiError) as caught:
            await kit.preview(db, body)
        assert caught.value.code == "validation"
        assert caught.value.field_errors == res.json()["error"]["fieldErrors"], body
    assert _items(kit.store) == {}
    assert kit.limiter.hits == []


@pytest.mark.db
async def test_preview_stores_raw_args_and_returns_code(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    preview = await kit.preview(db)
    assert preview.expires_in_seconds == PENDING_TTL == 300
    assert preview.summary.startswith("Enquiry about North Goa Beaches for November 2026")
    assert "9845022110" not in preview.summary and "priya@" not in preview.summary
    keys = list(_items(kit.store))
    assert len(keys) == 1 and keys[0].startswith("mcp-enq:")
    assert preview.confirm_code not in keys[0]
    assert keys[0] == "mcp-enq:" + hashlib.sha256(preview.confirm_code.encode()).hexdigest()
    stored = json.loads(_items(kit.store)[keys[0]][0])
    assert stored == {"args": ARGS, "summary": preview.summary}
    assert [h[1:] for h in kit.limiter.hits] == [(10, 3600), (10, 3600)]
    assert all("9845022110" not in k and "customer" not in k for k, *_ in kit.limiter.hits)
    assert await _rows(db) == []
    assert kit.sender.sent == []


@pytest.mark.db
async def test_preview_ignores_honeypot_and_conversation(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    preview = await kit.preview(db, {**ARGS, "website": "bot", "conversationId": "c_1"})
    stored = json.loads(next(iter(_items(kit.store).values()))[0])
    assert "website" not in stored["args"] and "conversationId" not in stored["args"]
    created, _ = await kit.confirm(db, preview.confirm_code, preview.summary)
    rows = await _rows(db)
    assert len(rows) == 1 and rows[0].ref == created.ref and rows[0].conversation_id is None


@pytest.mark.db
async def test_preview_refuses_chat_handoff_type(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    with pytest.raises(ApiError) as caught:
        await kit.preview(db, {**ARGS, "type": "chat-handoff", "conversationId": "c_1"})
    assert caught.value.code == "validation"
    assert caught.value.field_errors == {"type": "Choose another enquiry type"}
    assert _items(kit.store) == {}


_COMPARED = (
    "type", "package_id", "name", "phone", "email", "travel_month", "adults", "children",
    "message", "preferred_dates", "budget_paise", "changes", "status", "email_status",
    "ip_hash", "conversation_id",
)  # fmt: skip


@pytest.mark.db
async def test_confirm_creates_same_as_site(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    preview = await kit.preview(db)
    created, summary = await kit.confirm(db, preview.confirm_code, preview.summary)
    assert summary == preview.summary
    assert created.package is not None and created.package.slug == "north-goa-beaches"
    (row,) = await _rows(db)
    assert row.ref == created.ref and row.user_agent == "mcp:ChatGPT"
    assert sorted(m.to for m in kit.sender.sent) == ["owner@example.com", "priya@customer.in"]
    visitor = next(m for m in kit.sender.sent if m.to == "priya@customer.in")
    assert len(visitor.attachments) == 1  # the itinerary PDF, as on the site
    mine = {f: getattr(row, f) for f in _COMPARED}

    await db.execute(delete(Enquiry))
    await db.commit()
    site = await submit_enquiry(
        db,
        EnquiryCreate.model_validate(ARGS),
        ip="1.2.3.4",
        user_agent="UA",
        sender=FakeSender(),
        settings=kit.settings,
        pdf=kit.pdf,
    )
    (other,) = await _rows(db)
    assert other.ref == site.ref
    assert {f: getattr(other, f) for f in _COMPARED} == mine


@pytest.mark.db
async def test_confirm_keeps_budget_in_rupees(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    args = {**ARGS, "type": "custom", "budget": 40000, "changes": "Add a night"}
    preview = await kit.preview(db, args)
    assert "Budget: Rs 40,000 per person." in preview.summary
    await kit.confirm(db, preview.confirm_code, preview.summary)
    (row,) = await _rows(db)
    assert row.budget_paise == 4_000_000


async def _gone(kit: Kit, db: AsyncSession, code: str, summary: str) -> None:
    with pytest.raises(ApiError) as caught:
        await kit.confirm(db, code, summary)
    assert caught.value.reason == "preview_gone"
    assert caught.value.message == PREVIEW_GONE


@pytest.mark.db
async def test_confirm_code_single_use(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    preview = await kit.preview(db)
    await kit.confirm(db, preview.confirm_code, preview.summary)
    await _gone(kit, db, preview.confirm_code, preview.summary)
    await _gone(kit, db, "never-issued", preview.summary)
    assert len(await _rows(db)) == 1


@pytest.mark.db
async def test_confirm_refuses_summary_off_by_one_char(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    preview = await kit.preview(db)
    await _gone(kit, db, preview.confirm_code, preview.summary[:-1])
    await _gone(kit, db, preview.confirm_code, preview.summary)  # used up by the wrong try
    # Review 2026-11-29 (UI/UX M1): the one refusal tells a model to copy the summary exactly.
    assert "exactly" in PREVIEW_GONE and "summary" in PREVIEW_GONE
    assert await _rows(db) == []


@pytest.mark.db
async def test_confirm_expired(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    preview = await kit.preview(db)
    kit.clock.now += 301
    await _gone(kit, db, preview.confirm_code, preview.summary)
    assert await _rows(db) == []


@pytest.mark.db
async def test_concurrent_confirms_create_one_enquiry(
    db: AsyncSession, db_engine: AsyncEngine
) -> None:
    await seeded(db)
    kit = Kit()
    preview = await kit.preview(db)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)

    async def go() -> object:
        async with factory() as session:
            try:
                return (await kit.confirm(session, preview.confirm_code, preview.summary))[0]
            except ApiError as exc:
                return exc.reason

    results = await asyncio.gather(*(go() for _ in range(4)))
    assert sum(isinstance(r, EnquiryCreated) for r in results) == 1
    assert results.count("preview_gone") == 3
    assert len(await _rows(db)) == 1


@pytest.mark.db
async def test_confirm_after_package_unpublished(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    preview = await kit.preview(db)
    await db.execute(
        update(Package)
        .where(Package.slug == "north-goa-beaches")
        .values(status=PackageStatus.DRAFT)
    )
    await db.commit()
    with pytest.raises(ApiError) as caught:
        await kit.confirm(db, preview.confirm_code, preview.summary)
    assert caught.value.code == "validation"
    assert caught.value.field_errors == {"packageSlug": "That trip is no longer available"}
    assert await _rows(db) == [] and kit.sender.sent == []


@pytest.mark.db
async def test_send_limits_keys_are_hashed_and_messages_identical(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    preview = await kit.preview(db)
    kit.limiter.hits.clear()
    await kit.confirm(db, preview.confirm_code, preview.summary)
    phone = hash_ip("phone:9845022110", secret="pepper")
    email = hash_ip("email:priya@customer.in", secret="pepper")
    assert kit.limiter.hits == [
        (f"mcp-enq:phone:{phone}", 3, 86400),
        (f"mcp-enq:email:{email}", 3, 86400),
        ("mcp-enq:pkg:north-goa-beaches", 20, 3600),
        ("mcp-enq:all", 30, 3600),
    ]
    assert all("9845022110" not in k and "customer" not in k for k, *_ in kit.limiter.hits)

    messages: set[str] = set()
    windows = {"mcp-enq:phone:": 80000, "mcp-enq:email:": 50000, "mcp-enq:pkg:": 600}
    for prefix in ("mcp-enq:phone:", "mcp-enq:email:", "mcp-enq:pkg:", "mcp-enq:all"):
        await db.execute(delete(Enquiry))
        await db.commit()
        kit.limiter.refuse = {prefix: windows.get(prefix, 3000)}
        again = await kit.preview(db)
        with pytest.raises(ApiError) as caught:
            await kit.confirm(db, again.confirm_code, again.summary)
        assert caught.value.code == "rate_limited"
        messages.add(caught.value.message)
        assert await _rows(db) == []
    # Review 2026-11-29 L1/L4: the wait would tell a day limit (a contact) from an hourly one.
    assert messages == {send_limit_message(SITE)}
    assert messages == {
        "Tripsmith can't take another enquiry from here right now. Try again later, or use the "
        f"enquiry form: {SITE}/contact#enquire"
    }


@pytest.mark.db
async def test_email_aliases_share_one_send_limit_and_the_address_is_kept(
    db: AsyncSession,
) -> None:
    await seeded(db)
    kit = Kit()
    preview = await kit.preview(db, {**ARGS, "email": "Pri.ya+trip2@gmail.com"})
    kit.limiter.hits.clear()
    await kit.confirm(db, preview.confirm_code, preview.summary)
    inbox = hash_ip("email:priya@gmail.com", secret="pepper")
    assert (f"mcp-enq:email:{inbox}", 3, 86400) in kit.limiter.hits
    (row,) = await _rows(db)
    assert row.email == "pri.ya+trip2@gmail.com"


@pytest.mark.db
async def test_preview_parks_only_the_form_fields(db: AsyncSession) -> None:
    """Review 2026-11-29 L4: unknown arguments are not written to the pending store."""
    await seeded(db)
    kit = Kit()
    await kit.preview(db, {**ARGS, "junk": "x" * 10_000, "website": "bot"})
    ((value, _),) = _items(kit.store).values()
    assert set(json.loads(value)["args"]) == set(ARGS)


@pytest.mark.db
async def test_preview_limits_refuse(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    kit.limiter.refuse = {"mcp-prev:email:": 120}
    with pytest.raises(ApiError) as caught:
        await kit.preview(db)
    assert caught.value.code == "rate_limited" and "Try again later" in caught.value.message
    assert _items(kit.store) == {}


async def _unavailable(call: Awaitable[object]) -> None:
    with pytest.raises(ApiError) as caught:
        await call
    assert caught.value.reason == "unavailable"
    assert f"{SITE}/contact#enquire" in caught.value.message


@pytest.mark.db
async def test_degraded_limiter_or_store_refuses(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    kit.limiter.degrade = {"mcp-prev:"}
    await _unavailable(kit.preview(db))
    assert _items(kit.store) == {}

    kit.limiter.degrade = {"mcp-enq:all"}
    preview = await kit.preview(db)
    await _unavailable(kit.confirm(db, preview.confirm_code, preview.summary))

    await _unavailable(Kit(DownStore()).preview(db))
    down = Kit(DownStore(put_ok=True))
    preview = await down.preview(db)
    await _unavailable(down.confirm(db, preview.confirm_code, preview.summary))
    assert await _rows(db) == []


@pytest.mark.db
async def test_duplicate_within_60s_returns_existing_ref(db: AsyncSession) -> None:
    await seeded(db)
    kit = Kit()
    first = await kit.preview(db)
    one, _ = await kit.confirm(db, first.confirm_code, first.summary)
    kit.clock.now += 10
    second = await kit.preview(db)
    two, _ = await kit.confirm(db, second.confirm_code, second.summary)
    assert one.ref == two.ref
    assert len(await _rows(db)) == 1
