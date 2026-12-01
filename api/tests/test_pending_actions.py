"""MCP 4.2: preview → confirm (services/pending_actions.py) with a fake action, so the pattern 4.3's
owner actions reuse is tested on its own: single use, bound to the user and the client, the
summary character for character, expiry, the state fingerprint, and the row as the audit record."""

import datetime as dt
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError
from app.infra.ratelimit import NullRateLimiter
from app.models import McpPendingAction, User
from app.models.enums import UserRole
from app.services import pending_actions as pa
from tests.settings import make_settings

pytestmark = pytest.mark.db


class Fake:
    """An action over `state`: its plan reads `state["v"]`, its run records what it did."""

    def __init__(self) -> None:
        self.state = {"v": 1}
        self.ran: list[str] = []
        self.action = pa.Action(self.plan, self.run)

    async def plan(
        self, db: AsyncSession, user: User, args: dict[str, Any], ctx: pa.Ctx
    ) -> pa.Plan:
        return pa.Plan(f"Do {args['x']}.", {"v": self.state["v"]}, {"x": args["x"]})

    async def run(
        self, db: AsyncSession, user: User, args: dict[str, Any], ctx: pa.Ctx
    ) -> dict[str, Any]:
        self.ran.append(args["x"])
        return {"did": args["x"]}


class State:
    def __init__(self) -> None:
        self.settings = make_settings(demo_read_only_emails="")
        self.rate_limiter = NullRateLimiter()


def ctx(now: dt.datetime | None = None) -> pa.Ctx:
    now = now or dt.datetime.now(dt.UTC)
    return pa.Ctx(state=State(), today=now.date(), now=now)


async def person(db: AsyncSession, email: str) -> str:
    row = User(name="Asha Rao", email=email, role=UserRole.CUSTOMER)
    db.add(row)
    await db.commit()
    return row.id


async def refused(coro: Any) -> str:
    with pytest.raises(ApiError) as exc:
        await coro
    return exc.value.message


async def test_confirm_runs_once_and_the_row_is_the_audit_record(db: AsyncSession) -> None:
    fake, uid = Fake(), await person(db, "asha@example.test")
    shown = await pa.preview(
        db, "doIt", fake.action, uid, {"x": "it", "extra": 1}, ctx(), grant_id=None, client_id="c1"
    )
    code, summary, actions = shown["confirmCode"], shown["summary"], {"doIt": fake.action}
    edited = await refused(pa.confirm(db, actions, uid, "c1", code, summary + " ", ctx()))
    assert edited == pa.PREVIEW_GONE and fake.ran == []  # a changed summary uses up nothing
    done = {"did": "it", "message": "Done. What was approved: Do it."}  # v4 F7: a sentence
    assert await pa.confirm(db, actions, uid, "c1", code, summary, ctx()) == done
    again = await refused(pa.confirm(db, actions, uid, "c1", code, summary, ctx()))
    assert again == pa.PREVIEW_GONE and fake.ran == ["it"]
    row = (await db.execute(select(McpPendingAction))).scalar_one()
    assert row.args == {"x": "it"} and row.result == done and row.executed_at
    assert code not in (row.code_hash, row.summary) and row.summary == "Do it."


async def test_another_user_another_client_or_an_expired_code_is_refused(
    db: AsyncSession,
) -> None:
    fake = Fake()
    uid, other = await person(db, "asha@example.test"), await person(db, "ravi@example.test")
    shown = await pa.preview(
        db, "doIt", fake.action, uid, {"x": "it"}, ctx(), grant_id=None, client_id="c1"
    )
    code, summary, actions = shown["confirmCode"], shown["summary"], {"doIt": fake.action}
    later = ctx(dt.datetime.now(dt.UTC) + dt.timedelta(seconds=pa.PENDING_TTL + 1))
    for who, client, at in ((other, "c1", ctx()), (uid, "c2", ctx()), (uid, "c1", later)):
        assert (
            await refused(pa.confirm(db, actions, who, client, code, summary, at))
            == pa.PREVIEW_GONE
        )
    assert fake.ran == []


async def test_a_changed_state_refuses_and_is_recorded(db: AsyncSession) -> None:
    fake, uid = Fake(), await person(db, "asha@example.test")
    shown = await pa.preview(
        db, "doIt", fake.action, uid, {"x": "it"}, ctx(), grant_id=None, client_id="c1"
    )
    fake.state["v"] = 2
    out = await refused(
        pa.confirm(
            db, {"doIt": fake.action}, uid, "c1", shown["confirmCode"], shown["summary"], ctx()
        )
    )
    assert out == pa.STATE_CHANGED and fake.ran == []
    row = (await db.execute(select(McpPendingAction))).scalar_one()
    assert row.result == {"error": pa.STATE_CHANGED}
