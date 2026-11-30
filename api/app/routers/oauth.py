"""MCP 4.2: the consent step of `/authorize` (`services/oauth.py`).

The SDK's `/authorize` sends the browser to the web's `/oauth/authorize?request=<signed>`; that
page reads the request here and posts the answer back through a web route handler with the
visitor's session cookie. Consent goes by the site session itself (`current_session`), not
`require_user`: the read-only demo logins may connect too, and their writes are refused later.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError
from app.infra.cache import NO_STORE
from app.infra.db import get_session
from app.models import Session, User
from app.routers.site.guards import same_origin_write
from app.schemas.oauth import (
    ConnectedApp,
    ConnectedApps,
    ConsentAnswer,
    ConsentRedirect,
    ConsentRequest,
)
from app.services import oauth
from app.services.auth.deps import current_session, require_user

router = APIRouter(prefix="/oauth", tags=["oauth"], dependencies=[Depends(same_origin_write)])


@router.get("/request", operation_id="getConsentRequest", response_model_by_alias=True)
async def get_request(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_session)],
    r: Annotated[str, Query(min_length=10, max_length=4000)],
) -> ConsentRequest:
    response.headers.update(NO_STORE)
    name, host = await oauth.describe(db, r, request.app.state.settings.verify_secrets())
    return ConsentRequest(client_name=name, redirect_host=host)


@router.post("/consent", operation_id="answerConsent", response_model_by_alias=True)
async def post_consent(
    payload: ConsentAnswer,
    request: Request,
    response: Response,
    session: Annotated[Session | None, Depends(current_session)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ConsentRedirect:
    response.headers.update(NO_STORE)
    keys = request.app.state.settings.verify_secrets()
    if not payload.allow:
        return ConsentRedirect(redirect_to=oauth.deny_url(payload.request, keys))
    if session is None:
        raise ApiError("unauthorized", "Sign in to continue")
    return ConsentRedirect(redirect_to=await oauth.approve(db, session.user, payload.request, keys))


# --- Connected apps (on My trips and in the admin) ---------------------------------------------

apps_router = APIRouter(
    prefix="/account/connected-apps", tags=["account"], dependencies=[Depends(same_origin_write)]
)


@apps_router.get("", operation_id="listConnectedApps", response_model_by_alias=True)
async def get_connected_apps(
    response: Response,
    user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ConnectedApps:
    response.headers.update(NO_STORE)
    rows = await oauth.connected_apps(db, user.id)
    return ConnectedApps(
        apps=[
            ConnectedApp(id=g.id, name=name, connected_at=g.created_at, last_used_at=g.last_used_at)
            for g, name in rows
        ]
    )


@apps_router.delete(
    "/{grant_id}",
    operation_id="disconnectApp",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def delete_connected_app(
    grant_id: Annotated[str, Path(min_length=1, max_length=40, pattern=r"^[a-z0-9]+$")],
    user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await oauth.revoke_grant(db, user.id, grant_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=NO_STORE)
