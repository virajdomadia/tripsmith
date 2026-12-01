"""MCP 4.2: Tripsmith's own OAuth 2.1 authorization server for `/mcp/account`.

The MCP SDK serves the endpoints (`mcp.server.auth`: metadata, `/register`, `/authorize`,
`/token`, `/revoke`) and does the protocol checks: PKCE S256 is required, the redirect URI must be
registered and the same at `/token`, an expired code or refresh token is refused. This module is
the storage and policy behind them (`OAuthAuthorizationServerProvider`):

- `/authorize` sends the browser to the web's consent page with the request signed (HMAC with
  `SESSION_SECRET`, 10 minutes), so an unauthenticated `/authorize` writes nothing.
- `approve()` runs when the signed-in user clicks Allow: one grant per (user, client), the older
  one revoked, and a single-use code (5 minutes).
- Tokens are opaque and stored as SHA-256 only: access 1 hour, refresh 30 days, rotated on every
  use; a grant ends 7 days (owner) or 90 days (customer) after consent, however it is used.
  A spent code or refresh token presented again revokes its whole grant (reuse detection),
  as does `/revoke` or Connected apps. No grace window (review v4 L2): a client that retries a
  refresh whose answer it lost presents a spent token, so the customer connects again.
- Every token is bound to the one resource, `<api>/mcp/account`; another `resource` is refused.
"""

import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.errors import ApiError
from app.infra.signing import Keys, matches
from app.models import OAuthClient, OAuthGrant, User
from app.models import OAuthToken as TokenRow
from app.models.enums import UserRole
from app.services.auth.sessions import hash_token

log = logging.getLogger(__name__)

ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
CODE_TTL = 300
REQUEST_TTL = 600
TOUCH_EVERY = dt.timedelta(minutes=5)  # how stale `last_used_at` may get (one UPDATE per 5 min)
MAX_REDIRECTS = 5
# Review v4 L6: both ride in the signed request, which the consent page caps at 4,000 characters.
REDIRECT_MAX, STATE_MAX = 500, 1000
# Review v4 L3: rotation never extends a connection past this; an owner's as their site session.
OWNER_LIFETIME, CUSTOMER_LIFETIME = dt.timedelta(days=7), dt.timedelta(days=90)
NAME_MAX = 80
# Schemes a browser must never be sent to with a code in the URL.
_BAD_SCHEMES = {"javascript", "data", "file", "vbscript", "about", "blob"}
_LOOPBACK = {"localhost", "127.0.0.1", "[::1]", "::1"}

REQUEST_GONE = (
    "This connection request has expired or isn't valid. Go back to your assistant and "
    "connect Tripsmith again."
)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _sig(body: str, key: str) -> str:
    return hmac.new(key.encode(), f"oauth-request:{body}".encode(), hashlib.sha256).hexdigest()


def sign_request(fields: dict[str, Any], secret: str, *, now: float | None = None) -> str:
    """The authorization request as `<base64url json>.<hmac>`, valid `REQUEST_TTL` seconds."""
    exp = int(now if now is not None else time.time()) + REQUEST_TTL
    body = _b64(json.dumps({**fields, "exp": exp}, separators=(",", ":")).encode())
    return f"{body}.{_sig(body, secret)}"


def read_request(blob: str, keys: Keys, *, now: float | None = None) -> dict[str, Any] | None:
    """The fields `sign_request` signed, or None when tampered with, unsigned or expired."""
    body, _, sig = blob.rpartition(".")
    if not body or not matches(sig, keys, lambda k: _sig(body, k)):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("exp", 0) < int(now or time.time()):
        return None
    return data


def same_resource(a: str, b: str) -> bool:
    return a.rstrip("/").lower() == b.rstrip("/").lower()


class Code(AuthorizationCode):
    grant_id: str
    row_id: str


class Refresh(RefreshToken):
    grant_id: str
    row_id: str


async def revoke(db: AsyncSession, grant_id: str) -> None:
    await db.execute(
        update(OAuthGrant)
        .where(OAuthGrant.id == grant_id, OAuthGrant.revoked_at.is_(None))
        .values(revoked_at=_now())
    )


class TripsmithOAuth:
    """`OAuthAuthorizationServerProvider[Code, Refresh, AccessToken]` over Postgres.

    `sessions` and `settings` are read per call, so tests can point the app at their database
    (`app.state.mcp_sessions`) and swap settings after the app is built."""

    def __init__(
        self,
        sessions: Callable[[], async_sessionmaker[AsyncSession]],
        settings: Callable[[], Settings],
        resource: str,
    ) -> None:
        self._sessions = sessions
        self._settings = settings
        self.resource = resource

    # --- clients -------------------------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        async with self._sessions()() as db:
            row = await db.get(OAuthClient, client_id)
        return OAuthClientInformationFull.model_validate(row.info) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = client_info.redirect_uris or []
        if not uris or len(uris) > MAX_REDIRECTS:
            raise RegistrationError("invalid_redirect_uri", "Register 1 to 5 redirect URIs")
        for uri in uris:
            scheme, host = uri.scheme.lower(), (uri.host or "").lower()
            if len(str(uri)) > REDIRECT_MAX:
                raise RegistrationError("invalid_redirect_uri", "That redirect URI is too long")
            if scheme in _BAD_SCHEMES or (scheme == "http" and host not in _LOOPBACK):
                raise RegistrationError(
                    "invalid_redirect_uri", "Redirect URIs must use https (http only on localhost)"
                )
        name = (client_info.client_name or "").strip()[:NAME_MAX] or None
        async with self._sessions()() as db:
            db.add(
                OAuthClient(
                    id=client_info.client_id, name=name, info=client_info.model_dump(mode="json")
                )
            )
            await db.commit()

    # --- authorize -----------------------------------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        resource = params.resource or self.resource
        if not same_resource(resource, self.resource):
            raise AuthorizeError("invalid_target", f"Tokens here are only for {self.resource}")
        if params.state and len(params.state) > STATE_MAX:
            raise AuthorizeError("invalid_request", f"Keep state to {STATE_MAX} characters")
        settings = self._settings()
        secret = settings.session_secret.get_secret_value() if settings.session_secret else ""
        if not secret:
            raise AuthorizeError("temporarily_unavailable", "Sign-in is not configured")
        blob = sign_request(
            {
                "client_id": client.client_id,
                "redirect_uri": str(params.redirect_uri),
                "explicit": params.redirect_uri_provided_explicitly,
                "challenge": params.code_challenge,
                "state": params.state,
                "scopes": params.scopes or [],
                "resource": self.resource,
            },
            secret,
        )
        return f"{settings.site_url.rstrip('/')}/oauth/authorize?request={blob}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Code | None:
        found = await self._load(authorization_code, "code", client.client_id)
        if found is None:
            return None
        row, grant = found
        data = row.data or {}
        return Code(
            code=authorization_code,
            scopes=data.get("scopes", []),
            expires_at=row.expires_at.timestamp(),
            client_id=grant.client_id,
            code_challenge=data["challenge"],
            redirect_uri=AnyUrl(data["redirect_uri"]),
            redirect_uri_provided_explicitly=bool(data.get("explicit")),
            resource=data.get("resource"),
            subject=grant.user_id,
            grant_id=grant.id,
            row_id=row.id,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: Code
    ) -> OAuthToken:
        return await self._spend(
            authorization_code.row_id,
            authorization_code.grant_id,
            authorization_code.scopes,
            authorization_code.resource,
            "authorization code was already used",
        )

    # --- refresh -------------------------------------------------------------------------------

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Refresh | None:
        found = await self._load(refresh_token, "refresh", client.client_id)
        if found is None:
            return None
        row, grant = found
        data = row.data or {}
        return Refresh(
            token=refresh_token,
            client_id=grant.client_id,
            scopes=data.get("scopes", []),
            expires_at=int(row.expires_at.timestamp()),
            resource=data.get("resource"),
            subject=grant.user_id,
            grant_id=grant.id,
            row_id=row.id,
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: Refresh, scopes: list[str]
    ) -> OAuthToken:
        return await self._spend(
            refresh_token.row_id,
            refresh_token.grant_id,
            scopes,
            refresh_token.resource,
            "refresh token was already used",
        )

    # --- access --------------------------------------------------------------------------------

    async def load_access_token(self, token: str) -> AccessToken | None:
        found = await self._load(token, "access", None)
        if found is None:
            return None
        row, grant = found
        now = _now()
        if row.expires_at <= now:
            return None
        if grant.last_used_at is None or grant.last_used_at < now - TOUCH_EVERY:
            async with self._sessions()() as db:
                await db.execute(
                    update(OAuthGrant).where(OAuthGrant.id == grant.id).values(last_used_at=now)
                )
                await db.commit()
        data = row.data or {}
        return AccessToken(
            token=token,
            client_id=grant.client_id,
            scopes=data.get("scopes", []),
            expires_at=int(row.expires_at.timestamp()),
            resource=data.get("resource"),
            subject=grant.user_id,
            claims={"grant": grant.id},
        )

    async def revoke_token(self, token: AccessToken | Refresh) -> None:
        grant_id = (
            token.grant_id if isinstance(token, Refresh) else (token.claims or {}).get("grant")
        )
        if grant_id:
            async with self._sessions()() as db:
                await revoke(db, grant_id)
                await db.commit()

    async def exchange_identity_assertion(self, client: Any, params: Any) -> OAuthToken:
        raise TokenError("unsupported_grant_type", "Not supported here")

    # --- internals -----------------------------------------------------------------------------

    async def _load(
        self, token: str, kind: str, client_id: str | None
    ) -> tuple[TokenRow, OAuthGrant] | None:
        """The live grant's row for `token` (spent rows included: the spender detects reuse)."""
        query = (
            select(TokenRow, OAuthGrant, User.role)
            .join(OAuthGrant, OAuthGrant.id == TokenRow.grant_id)
            .join(User, User.id == OAuthGrant.user_id)
            .where(
                TokenRow.token_hash == hash_token(token),
                TokenRow.kind == kind,
                OAuthGrant.revoked_at.is_(None),
            )
        )
        if client_id is not None:
            query = query.where(OAuthGrant.client_id == client_id)
        async with self._sessions()() as db:
            found = (await db.execute(query)).first()
        if found is None:
            return None
        row, grant, role = found
        lifetime = OWNER_LIFETIME if role == UserRole.OWNER else CUSTOMER_LIFETIME
        return (row, grant) if grant.created_at > _now() - lifetime else None

    async def _spend(
        self, row_id: str, grant_id: str, scopes: list[str], resource: str | None, reused: str
    ) -> OAuthToken:
        """Mark a code or refresh token used, once, and issue a new pair; a second spend is a
        replay, so the whole grant goes."""
        async with self._sessions()() as db:
            spent = await db.execute(
                update(TokenRow)
                .where(TokenRow.id == row_id, TokenRow.used_at.is_(None))
                .values(used_at=_now())
                .returning(TokenRow.id)
            )
            if spent.first() is None:
                await revoke(db, grant_id)
                await db.commit()
                log.warning("OAuth replay: grant %s revoked", grant_id)
                raise TokenError("invalid_grant", reused)
            access, refresh = issue(db, grant_id, scopes, resource or self.resource)
            await db.commit()
        return OAuthToken(
            access_token=access,
            expires_in=ACCESS_TTL,
            refresh_token=refresh,
            scope=" ".join(scopes) or None,
        )


def issue(db: AsyncSession, grant_id: str, scopes: list[str], resource: str) -> tuple[str, str]:
    """A new access and refresh token for `grant_id` (added to `db`, not committed)."""
    now = _now()
    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    data = {"scopes": scopes, "resource": resource}
    for token, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
        db.add(
            TokenRow(
                grant_id=grant_id,
                kind=kind,
                token_hash=hash_token(token),
                expires_at=now + dt.timedelta(seconds=ttl),
                data=data,
            )
        )
    return access, refresh


async def approve(db: AsyncSession, user: User, blob: str, keys: Keys) -> str:
    """The signed-in user allowed the request: a new grant (replacing their older one for this
    client) and a single-use code → the client's redirect URI with `code` and `state`."""
    req = read_request(blob, keys)
    client = await db.get(OAuthClient, req["client_id"]) if req else None
    if req is None or client is None:
        raise ApiError("validation", REQUEST_GONE, reason="request_gone")
    now = _now()
    # UI review v4 M1: an assistant registers afresh on every connect, so the same app is the
    # same name and callback, not the same client id: one live connection per app.
    live = await db.execute(
        select(OAuthGrant.id, OAuthClient.name, OAuthClient.info)
        .join(OAuthClient, OAuthClient.id == OAuthGrant.client_id)
        .where(OAuthGrant.user_id == user.id, OAuthGrant.revoked_at.is_(None))
    )
    app = (client.name, client.info.get("redirect_uris"))
    same = [g for g, name, info in live.tuples() if (name, info.get("redirect_uris")) == app]
    if same:
        await db.execute(update(OAuthGrant).where(OAuthGrant.id.in_(same)).values(revoked_at=now))
    # Upkeep, as sessions do on sign-in: expired codes and tokens are of no use to anyone.
    await db.execute(delete(TokenRow).where(TokenRow.expires_at < now))
    grant = OAuthGrant(user_id=user.id, client_id=client.id)
    db.add(grant)
    await db.flush()
    code = secrets.token_urlsafe(32)
    db.add(
        TokenRow(
            grant_id=grant.id,
            kind="code",
            token_hash=hash_token(code),
            expires_at=now + dt.timedelta(seconds=CODE_TTL),
            data={
                k: req[k] for k in ("redirect_uri", "explicit", "challenge", "scopes", "resource")
            },
        )
    )
    await db.commit()
    return construct_redirect_uri(req["redirect_uri"], code=code, state=req.get("state"))


def deny_url(blob: str, keys: Keys) -> str:
    """The client's redirect URI with `error=access_denied` (the user clicked Cancel)."""
    req = read_request(blob, keys)
    if req is None:
        raise ApiError("validation", REQUEST_GONE, reason="request_gone")
    return construct_redirect_uri(
        req["redirect_uri"], error="access_denied", state=req.get("state")
    )


async def describe(db: AsyncSession, blob: str, keys: Keys) -> tuple[str | None, str]:
    """For the consent page: the client's self-reported name and where it sends the user back."""
    req = read_request(blob, keys)
    client = await db.get(OAuthClient, req["client_id"]) if req else None
    if req is None or client is None:
        raise ApiError("validation", REQUEST_GONE, reason="request_gone")
    return client.name, urlparse(req["redirect_uri"]).netloc or req["redirect_uri"]


async def connected_apps(db: AsyncSession, user_id: str) -> list[tuple[OAuthGrant, str | None]]:
    """The user's live connections, newest first, each with the client's self-reported name."""
    rows = await db.execute(
        select(OAuthGrant, OAuthClient.name)
        .join(OAuthClient, OAuthClient.id == OAuthGrant.client_id)
        .where(OAuthGrant.user_id == user_id, OAuthGrant.revoked_at.is_(None))
        .order_by(OAuthGrant.created_at.desc())
    )
    return [(grant, name) for grant, name in rows.tuples()]


async def revoke_grant(db: AsyncSession, user_id: str, grant_id: str) -> None:
    """Disconnect: every token of the grant stops at once. 404 when it isn't the user's."""
    done = await db.execute(
        update(OAuthGrant)
        .where(
            OAuthGrant.id == grant_id,
            OAuthGrant.user_id == user_id,
            OAuthGrant.revoked_at.is_(None),
        )
        .values(revoked_at=_now())
        .returning(OAuthGrant.id)
    )
    if done.first() is None:
        await db.rollback()
        raise ApiError("not_found", "No connected app with that id on your account")
    await db.commit()
