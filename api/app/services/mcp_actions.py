"""MCP 4.3: the audit trail of assistant actions (`mcp_pending_actions`), for the owner.

Every preview an assistant made on any Tripsmith account, newest first, with what became of it.
Read by the `recentMcpActions` tool and the admin's Connected apps page. Summaries are already
plain and redacted at preview (services/pending_actions.py); names come back as the desk shows
them.
"""

import datetime as dt
from collections.abc import Collection
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import McpPendingAction, OAuthClient, User

RECENT = 50
# Spec "Two approval levels": these move money, so they are approved on the admin site only.
MONEY = frozenset(
    {
        "manageBooking.markPaid",
        "manageBooking.markBalancePaid",
        "manageBooking.move",
        "manageBooking.refund",
        "manageBooking.recordRefund",
        "manageBooking.removeAddon",
        "manageBooking.resolveCancellation",
        "counterBooking.create",
    }
)


def state_of(row: McpPendingAction, now: dt.datetime) -> str:
    if row.executed_at is not None:
        if row.result is None:  # claimed, but no outcome was recorded: never "done" (v4 M3)
            return "unknown"
        if row.result.get("error"):
            return "refused"
        return "needs attention" if row.result.get("warning") else "done"
    if row.expires_at <= now:
        return "expired"
    return "awaiting approval on the site" if row.tool in MONEY else "awaiting confirm"


def _problem(result: dict[str, Any] | None) -> str | None:
    if result is None:
        return "No outcome was recorded. Check the booking or item before trying again."
    return result.get("error") or result.get("warning")


async def recent(
    db: AsyncSession, *, limit: int = RECENT, only_emails: Collection[str] | None = None
) -> list[dict[str, Any]]:
    """`only_emails`: just these accounts' rows (the public demo login sees only the demo
    logins' own, review v4 F5)."""
    now = dt.datetime.now(dt.UTC)
    query = (
        select(McpPendingAction, User.name, User.role, OAuthClient.name)
        .join(User, User.id == McpPendingAction.user_id)
        .outerjoin(OAuthClient, OAuthClient.id == McpPendingAction.client_id)
        .order_by(McpPendingAction.created_at.desc())
        .limit(limit)
    )
    if only_emails is not None:
        query = query.where(func.lower(User.email).in_(list(only_emails)))
    rows = (await db.execute(query)).all()
    return [
        {
            "id": row.id,
            "at": row.created_at.isoformat(),
            "by": name,
            "role": role.value,
            "app": app,
            "tool": row.tool,
            "summary": row.summary,
            "state": state_of(row, now),
            "doneAt": row.executed_at.isoformat() if row.executed_at else None,
            "error": _problem(row.result) if row.executed_at else None,
        }
        for row, name, role, app in rows
    ]
