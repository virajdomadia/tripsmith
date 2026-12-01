"""`/admin/mcp-actions*` (MCP 4.3): what assistants did, and the approval page's api.

A money action an assistant previews (`services/mcp_actions.MONEY`) runs only from here: the
owner who previewed it, signed in to the admin site, opens the approval link, reads the summary
and approves. The code in the link alone is not enough: the row must belong to the signed-in
owner. The demo login can read the page but Approve answers with what it would have done.
"""

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError
from app.infra.cache import NO_STORE
from app.infra.db import get_session
from app.models import OAuthClient, Session, User
from app.models.enums import UserRole
from app.routers.admin.limits import owner_razorpay_limit
from app.routers.site.guards import same_origin_write
from app.schemas.mcp_actions import McpActionList, McpApproval, McpApproved
from app.services import mcp_actions, owner_actions, pending_actions
from app.services.analytics import ist_today
from app.services.auth.deps import current_session, is_read_only, require_owner
from app.services.mcp.owner import shape

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(same_origin_write)])

Db = Annotated[AsyncSession, Depends(get_session)]
NOT_FOUND = "No approval waiting at this link for this owner login"


async def signed_in_owner(
    session: Annotated[Session | None, Depends(current_session)],
) -> User:
    """`require_owner` without its read-only refusal: Approve gives the demo login its own
    answer ("this would have done: …")."""
    if session is None:
        raise ApiError("unauthorized", "Sign in to continue")
    if session.user.role != UserRole.OWNER:
        raise ApiError("forbidden", "Owner account required")
    return session.user


@router.get("/mcp-actions", operation_id="listMcpActions", response_model_by_alias=True)
async def list_route(
    request: Request, response: Response, db: Db, owner: Annotated[User, Depends(require_owner)]
) -> McpActionList:
    response.headers.update(NO_STORE)
    demo = is_read_only(request, owner)
    only = request.app.state.settings.read_only_emails() if demo else None
    rows = await mcp_actions.recent(db, only_emails=only)
    return McpActionList.model_validate(shape({"actions": rows}, demo=demo, quote=False))


@router.get(
    "/mcp-actions/approval/{code}", operation_id="getMcpApproval", response_model_by_alias=True
)
async def approval_route(
    code: str,
    request: Request,
    response: Response,
    db: Db,
    owner: Annotated[User, Depends(require_owner)],
) -> McpApproval:
    response.headers.update(NO_STORE)
    demo = is_read_only(request, owner)
    row = await pending_actions.find(db, owner.id, code)
    if row is None or row.tool not in owner_actions.ON_SITE:
        raise ApiError("not_found", NOT_FOUND)
    app = await db.get(OAuthClient, row.client_id)
    state = mcp_actions.state_of(row, dt.datetime.now(dt.UTC))
    result = (row.result or {}) if row.executed_at else {}
    return McpApproval(
        summary=row.summary,
        tool=row.tool,
        app=app.name if app else None,
        created_at=row.created_at,
        expires_at=row.expires_at,
        state="pending" if state.startswith("awaiting") else state,  # type: ignore[arg-type]
        demo=demo,
        error=result.get("error"),
        message=result.get("message"),
        warning=result.get("warning"),
    )


@router.post(
    "/mcp-actions/approval/{code}",
    dependencies=[Depends(owner_razorpay_limit)],
    operation_id="approveMcpAction",
    response_model_by_alias=True,
)
async def approve_route(
    code: str,
    request: Request,
    response: Response,
    db: Db,
    owner: Annotated[User, Depends(signed_in_owner)],
) -> McpApproved:
    """Runs the previewed money action once: 409 `preview_gone` when expired, used or not this
    owner's; 409 `state_changed` when the booking moved on since; 403 for the demo login."""
    response.headers.update(NO_STORE)
    now = dt.datetime.now(dt.UTC)
    ctx = pending_actions.Ctx(state=request.app.state, today=ist_today(), now=now)
    done = await pending_actions.approve(db, owner_actions.ON_SITE, owner.id, code, ctx)
    return McpApproved(result=shape(done, demo=False, quote=False))
