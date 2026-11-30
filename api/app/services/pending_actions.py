"""MCP 4.2: preview → confirm for every signed-in MCP write (spec "The write pattern").

A write tool runs its action's `plan` (check-only: validates, reads, writes nothing, sends
nothing) and stores the result in `mcp_pending_actions`: the summary, the normalised arguments,
a fingerprint of what the plan read, and the SHA-256 of a one-time code. `confirmAction(code,
summary)` claims the row in one UPDATE (unexpired, unused, same user, same OAuth client, the
summary character for character), plans again, refuses if the fingerprint changed, then runs
the action, the same service function the site's route calls. The executed row is the audit
record (`executed_at`, `result`).

Generic on purpose: 4.3's owner actions plug in their own `Action`s.

Arguments are stored as the plan normalised them: free text has been `pii.redact()`ed at
preview, shown so in the summary, and is executed as shown. Planners never take ID numbers,
dates of birth or medical details (no tool accepts them).
"""

import datetime as dt
import hashlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError
from app.infra.ratelimit import RateLimiter
from app.models import McpPendingAction, User
from app.services.auth.deps import READ_ONLY_MESSAGE, READ_ONLY_REASON

log = logging.getLogger(__name__)

PENDING_TTL = 300
CONFIRM_LIMIT = 20  # confirmed writes per user per hour
HOUR = 3600
PREVIEW_GONE = (
    "That preview has expired, was already used, or its summary was changed. Run the tool again "
    "for a new preview, show the customer the new summary, and pass it to confirmAction exactly "
    "as returned."
)
STATE_CHANGED = "This booking changed since the preview. Run the tool again for a new preview."
TOO_MANY = "Too many changes from this account in the last hour. Try again later."
LIMITER_DOWN = "Tripsmith can't take changes right now. Try again shortly."
PREVIEW_NEXT = (
    "Nothing has changed yet. Show the customer this summary word for word. Call confirmAction "
    "with this confirmCode and the same summary, unchanged, only after they say yes in this "
    "conversation. The code expires in 5 minutes."
)


@dataclass(frozen=True)
class Ctx:
    """What actions need from the app (`app.state`: settings, email sender, Razorpay, limiter)."""

    state: Any
    today: dt.date
    now: dt.datetime


@dataclass(frozen=True)
class Plan:
    summary: str  # plain characters only, so a model copies it unchanged
    facts: dict[str, Any]  # what the plan read; a change between preview and confirm refuses
    args: dict[str, Any]  # what `run` gets, normalised
    link: str | None = None  # do it on the site instead (e.g. money is owed): no code issued
    extra: dict[str, Any] = field(default_factory=dict)  # shown with the preview


Planner = Callable[[AsyncSession, User, dict[str, Any], Ctx], Awaitable[Plan]]
Runner = Callable[[AsyncSession, User, dict[str, Any], Ctx], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class Action:
    plan: Planner
    run: Runner


def fingerprint(facts: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode()).hexdigest()


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


async def fresh_user(db: AsyncSession, user_id: str) -> User:
    """The user, reloaded: a commit or rollback by a service expires loaded rows."""
    user = await db.get(User, user_id, populate_existing=True)
    if user is None:
        raise ApiError("unauthorized", "Your Tripsmith account is gone")
    return user


async def preview(
    db: AsyncSession,
    tool: str,
    action: Action,
    user_id: str,
    args: dict[str, Any],
    ctx: Ctx,
    *,
    grant_id: str | None,
    client_id: str,
) -> dict[str, Any]:
    """Plan, store, and return `{summary, confirmCode, expiresInSeconds, next}` (or the plan's
    site link). Raises the plan's `ApiError` unchanged."""
    try:
        plan = await action.plan(db, await fresh_user(db, user_id), args, ctx)
    finally:
        await db.rollback()  # a plan only reads
    if plan.link is not None:
        return {"summary": plan.summary, "url": plan.link, **plan.extra}
    code = secrets.token_urlsafe(24)
    db.add(
        McpPendingAction(
            user_id=user_id,
            grant_id=grant_id,
            client_id=client_id,
            tool=tool,
            args=plan.args,
            summary=plan.summary,
            code_hash=_hash(code),
            fingerprint=fingerprint(plan.facts),
            expires_at=ctx.now + dt.timedelta(seconds=PENDING_TTL),
        )
    )
    await db.commit()
    return {
        "summary": plan.summary,
        "confirmCode": code,
        "expiresInSeconds": PENDING_TTL,
        **plan.extra,
        "next": PREVIEW_NEXT,
    }


async def confirm(
    db: AsyncSession,
    actions: Mapping[str, Action],
    user_id: str,
    client_id: str,
    code: str,
    summary: str,
    ctx: Ctx,
) -> dict[str, Any]:
    """Run a previewed action once. Every refusal is an `ApiError`; one that reached the row
    is recorded on it."""
    user = await fresh_user(db, user_id)
    if user.email.lower() in ctx.state.settings.read_only_emails():
        raise ApiError("forbidden", READ_ONLY_MESSAGE, reason=READ_ONLY_REASON)
    limiter: RateLimiter = ctx.state.rate_limiter
    hit = await limiter.hit(f"mcp-confirm:{user_id}", limit=CONFIRM_LIMIT, window_seconds=HOUR)
    if hit.degraded:
        raise ApiError("internal", LIMITER_DOWN, status=503)
    if not hit.allowed:
        raise ApiError("rate_limited", TOO_MANY)
    claimed = (
        await db.execute(
            update(McpPendingAction)
            .where(
                McpPendingAction.code_hash == _hash(code),
                McpPendingAction.user_id == user_id,
                McpPendingAction.client_id == client_id,
                McpPendingAction.summary == summary,
                McpPendingAction.executed_at.is_(None),
                McpPendingAction.expires_at > ctx.now,
            )
            .values(executed_at=ctx.now)
            .returning(
                McpPendingAction.id,
                McpPendingAction.tool,
                McpPendingAction.args,
                McpPendingAction.fingerprint,
            )
        )
    ).first()
    await db.commit()  # the claim: a second confirm of this code finds nothing
    if claimed is None or claimed.tool not in actions:
        raise ApiError("conflict", PREVIEW_GONE, reason="preview_gone")
    row_id, action, args = claimed.id, actions[claimed.tool], dict(claimed.args)

    try:
        plan = await actions[claimed.tool].plan(db, await fresh_user(db, user_id), args, ctx)
        same = plan.link is None and fingerprint(plan.facts) == claimed.fingerprint
        await db.rollback()
        if not same:
            raise ApiError("conflict", STATE_CHANGED, reason="state_changed")
        result = await action.run(db, await fresh_user(db, user_id), args, ctx)
    except ApiError as exc:
        await db.rollback()
        await _record(db, row_id, {"error": exc.message})
        raise
    await _record(db, row_id, result)
    return result


async def _record(db: AsyncSession, row_id: str, result: dict[str, Any]) -> None:
    await db.execute(
        update(McpPendingAction)
        .where(McpPendingAction.id == row_id)
        .values(result=json.loads(json.dumps(result, default=str)))
    )
    await db.commit()
