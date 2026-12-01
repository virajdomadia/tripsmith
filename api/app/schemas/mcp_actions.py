"""MCP 4.3: the owner's view of assistant actions, and the approval page for money actions."""

import datetime as dt
from typing import Any, Literal

from pydantic import Field

from app.schemas import ApiModel

ApprovalState = Literal["pending", "expired", "done", "needs attention", "refused", "unknown"]


class McpActionRow(ApiModel):
    id: str
    at: dt.datetime
    by: str = Field(description="Who previewed it, by name (shortened for the demo login)")
    role: str
    app: str | None = Field(description="The assistant's self-reported name")
    tool: str = Field(description="`<tool>.<action>`, e.g. `manageBooking.refund`")
    summary: str
    state: str = Field(
        description="awaiting confirm | awaiting approval on the site | done | needs attention | "
        "refused | unknown | expired"
    )
    done_at: dt.datetime | None
    error: str | None = Field(description="Why it was refused, or what needs attention")


class McpActionList(ApiModel):
    actions: list[McpActionRow] = Field(
        description="Newest first, at most 50; the demo login sees only the demo logins' own"
    )


class McpApproval(ApiModel):
    """`GET /admin/mcp-actions/approval/{code}`: what Approve would do."""

    summary: str
    tool: str
    app: str | None
    created_at: dt.datetime
    expires_at: dt.datetime
    state: ApprovalState
    demo: bool = Field(description="The demo login: Approve is refused")
    error: str | None = Field(description="Why it was refused, once it ran and failed")
    message: str | None = Field(default=None, description="Once done: what happened, in a sentence")
    warning: str | None = Field(
        default=None,
        description="Once done: what did not go through (e.g. a refund Razorpay refused)",
    )


class McpApproved(ApiModel):
    result: dict[str, Any] = Field(description="The booking after the change, in brief")
