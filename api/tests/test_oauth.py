"""MCP 4.2: Tripsmith's OAuth 2.1 server for /mcp/account (services/oauth.py over the SDK's
auth routes): dynamic registration, PKCE, the consent step, resource binding, rotation and
reuse detection, revocation. Driven end to end through the app, as a real client would."""

import base64
import datetime as dt
import hashlib
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.infra.db import get_session
from app.infra.ratelimit import RateLimitResult
from app.main import create_app
from app.models import OAuthGrant, OAuthToken, User
from app.models.enums import UserRole
from app.services import oauth
from app.services.auth.cookie import COOKIE_NAME
from app.services.auth.sessions import open_session
from app.services.mcp import server
from tests.settings import make_settings

HOST = "tripsmith-api.test"
BASE = f"https://{HOST}"
RESOURCE = f"{BASE}/mcp/account"
SITE = "https://tripsmith.test"
SECRET = "oauth-test-secret"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
CUSTOMER = "asha@example.test"


def account_app(engine: AsyncEngine, **overrides: Any) -> FastAPI:
    """The api with /mcp/account issued for BASE, wired to the test database."""
    settings = make_settings(
        mcp_hosts=HOST, api_public_url=BASE, session_secret=SECRET, site_url=SITE, **overrides
    )
    app = create_app(settings=settings)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    app.state.mcp_sessions = factory

    async def override() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = override
    return app


@asynccontextmanager
async def running(app: FastAPI) -> AsyncIterator[httpx2.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=BASE) as http:
            yield http


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode().rstrip("=")


async def user(db: AsyncSession, email: str = CUSTOMER, role: UserRole = UserRole.CUSTOMER) -> User:
    row = User(name="Asha Rao", email=email, role=role)
    db.add(row)
    await db.commit()
    return row


async def cookie_for(db: AsyncSession, who: User) -> dict[str, str]:
    _, token = await open_session(db, who, ip=None, user_agent=None)
    return {"cookie": f"{COOKIE_NAME}={token}"}


async def register(http: httpx2.AsyncClient, redirect: str = REDIRECT, name: str = "Claude") -> str:
    res = await http.post(
        "/register",
        json={
            "redirect_uris": [redirect],
            "client_name": name,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["client_id"]


def query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


async def authorize(
    http: httpx2.AsyncClient,
    client_id: str,
    challenge: str | None,
    *,
    resource: str = RESOURCE,
    redirect: str = REDIRECT,
    state: str = "st-1",
) -> httpx2.Response:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect,
        "state": state,
        "resource": resource,
        "code_challenge_method": "S256",
    }
    if challenge is not None:
        params["code_challenge"] = challenge
    return await http.get("/authorize", params=params)


async def consent(http: httpx2.AsyncClient, cookie: dict[str, str], blob: str) -> str:
    res = await http.post("/oauth/consent", json={"request": blob, "allow": True}, headers=cookie)
    assert res.status_code == 200, res.text
    return res.json()["redirectTo"]


async def token(http: httpx2.AsyncClient, **form: str) -> httpx2.Response:
    return await http.post("/token", data=form)


@dataclass
class Connected:
    client_id: str
    verifier: str
    code: str
    access: str
    refresh: str


async def connect(
    http: httpx2.AsyncClient, db: AsyncSession, who: User, name: str = "Claude"
) -> Connected:
    """Register → authorize (PKCE) → consent as `who` → exchange the code."""
    client_id = await register(http, name=name)
    verifier, challenge = pkce()
    res = await authorize(http, client_id, challenge)
    assert res.status_code == 302, res.text
    target = res.headers["location"]
    assert target.startswith(f"{SITE}/oauth/authorize?request=")
    back = await consent(http, await cookie_for(db, who), query(target)["request"])
    assert back.startswith(REDIRECT) and query(back)["state"] == "st-1"
    code = query(back)["code"]
    res = await token(
        http,
        grant_type="authorization_code",
        code=code,
        redirect_uri=REDIRECT,
        client_id=client_id,
        code_verifier=verifier,
        resource=RESOURCE,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    return Connected(client_id, verifier, code, body["access_token"], body["refresh_token"])


async def mcp_status(http: httpx2.AsyncClient, access: str) -> int:
    res = await http.post(
        "/mcp/account",
        headers={
            "authorization": f"Bearer {access}",
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
    )
    return res.status_code


# --- units -------------------------------------------------------------------------------------


def test_a_signed_request_is_tamper_proof_and_expires() -> None:
    blob = oauth.sign_request({"client_id": "c"}, "k", now=1000)
    assert oauth.read_request(blob, "k", now=1000)["client_id"] == "c"  # type: ignore[index]
    assert oauth.read_request(blob, "other", now=1000) is None
    assert oauth.read_request(blob, "k", now=1000 + oauth.REQUEST_TTL + 1) is None
    body, sig = blob.split(".")
    forged = base64.urlsafe_b64encode(b'{"client_id":"evil","exp":99999}').decode()
    assert oauth.read_request(f"{forged}.{sig}", "k", now=1000) is None
    assert oauth.read_request("garbage", "k") is None


# --- db ----------------------------------------------------------------------------------------

pytestmark = pytest.mark.db


async def test_metadata_points_at_this_api(db_engine: AsyncEngine) -> None:
    async with running(account_app(db_engine)) as http:
        meta = (await http.get("/.well-known/oauth-authorization-server")).json()
        prm = (await http.get("/.well-known/oauth-protected-resource/mcp/account")).json()
    assert meta["issuer"] == BASE
    assert meta["authorization_endpoint"] == f"{BASE}/authorize"
    assert meta["registration_endpoint"] == f"{BASE}/register"
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert prm["resource"] == RESOURCE and prm["authorization_servers"] == [BASE]


async def test_full_code_flow_gives_tokens_bound_to_the_resource(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    who = await user(db)
    async with running(account_app(db_engine)) as http:
        c = await connect(http, db, who)
        assert await mcp_status(http, c.access) == 200
        assert await mcp_status(http, "not-a-token") == 401
    rows = (await db.execute(select(OAuthToken.token_hash))).scalars().all()
    assert c.access not in rows and hashlib.sha256(c.access.encode()).hexdigest() in rows


async def test_without_a_token_the_401_points_at_the_resource_metadata(
    db_engine: AsyncEngine,
) -> None:
    async with running(account_app(db_engine)) as http:
        res = await http.post("/mcp/account", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert res.status_code == 401
    assert (
        f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp/account"'
        in res.headers["www-authenticate"]
    )


async def test_pkce_is_required(db_engine: AsyncEngine, db: AsyncSession) -> None:
    who = await user(db)
    async with running(account_app(db_engine)) as http:
        client_id = await register(http)
        res = await authorize(http, client_id, None)  # no code_challenge
        assert res.status_code == 400 and res.json()["error"] == "invalid_request"
        verifier, challenge = pkce()
        res = await authorize(http, client_id, challenge)
        back = await consent(
            http, await cookie_for(db, who), query(res.headers["location"])["request"]
        )
        bad = await token(
            http,
            grant_type="authorization_code",
            code=query(back)["code"],
            redirect_uri=REDIRECT,
            client_id=client_id,
            code_verifier=pkce()[0],  # someone else's verifier
        )
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"


async def test_wrong_redirect_uri_is_refused(db_engine: AsyncEngine, db: AsyncSession) -> None:
    who = await user(db)
    async with running(account_app(db_engine)) as http:
        client_id = await register(http)
        verifier, challenge = pkce()
        res = await authorize(http, client_id, challenge, redirect="https://evil.example/cb")
        assert res.status_code == 400  # never redirected to an unregistered URI
        res = await authorize(http, client_id, challenge)
        back = await consent(
            http, await cookie_for(db, who), query(res.headers["location"])["request"]
        )
        bad = await token(
            http,
            grant_type="authorization_code",
            code=query(back)["code"],
            redirect_uri="https://claude.ai/other",
            client_id=client_id,
            code_verifier=verifier,
        )
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_request"


async def test_registration_refuses_unsafe_redirects(db_engine: AsyncEngine) -> None:
    async with running(account_app(db_engine)) as http:
        for uri in ("http://evil.example/cb", "javascript:alert(1)"):
            res = await http.post(
                "/register", json={"redirect_uris": [uri], "token_endpoint_auth_method": "none"}
            )
            assert res.status_code == 400, uri
        assert await register(http, "http://localhost:33418/callback")  # Claude Code et al.


async def test_reused_code_is_refused_and_revokes_the_grant(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    who = await user(db)
    async with running(account_app(db_engine)) as http:
        c = await connect(http, db, who)
        again = await token(
            http,
            grant_type="authorization_code",
            code=c.code,
            redirect_uri=REDIRECT,
            client_id=c.client_id,
            code_verifier=c.verifier,
        )
        assert again.status_code == 400 and again.json()["error"] == "invalid_grant"
        assert await mcp_status(http, c.access) == 401  # the first exchange's tokens are dead


async def test_expired_code_is_refused(db_engine: AsyncEngine, db: AsyncSession) -> None:
    who = await user(db)
    async with running(account_app(db_engine)) as http:
        client_id = await register(http)
        verifier, challenge = pkce()
        res = await authorize(http, client_id, challenge)
        back = await consent(
            http, await cookie_for(db, who), query(res.headers["location"])["request"]
        )
        await db.execute(
            update(OAuthToken).where(OAuthToken.kind == "code").values(expires_at=oauth._now())  # pyright: ignore[reportPrivateUsage]
        )
        await db.commit()
        bad = await token(
            http,
            grant_type="authorization_code",
            code=query(back)["code"],
            redirect_uri=REDIRECT,
            client_id=client_id,
            code_verifier=verifier,
        )
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"


async def test_token_for_another_resource(db_engine: AsyncEngine) -> None:
    async with running(account_app(db_engine)) as http:
        client_id = await register(http)
        res = await authorize(http, client_id, pkce()[1], resource="https://evil.example/mcp")
    assert res.status_code == 400 and res.json()["error"] == "invalid_target"  # no redirect (L1)


async def test_a_token_bound_elsewhere_is_refused_at_the_resource(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    who = await user(db)
    async with running(account_app(db_engine)) as http:
        c = await connect(http, db, who)
        row = (await db.execute(select(OAuthToken).where(OAuthToken.kind == "access"))).scalar_one()
        row.data = {"scopes": [], "resource": "https://evil.example/mcp"}
        await db.commit()
        assert await mcp_status(http, c.access) == 401


async def test_revoked_token_is_refused(db_engine: AsyncEngine, db: AsyncSession) -> None:
    who = await user(db)
    async with running(account_app(db_engine)) as http:
        c = await connect(http, db, who)
        res = await http.post(
            "/revoke", data={"token": c.access, "client_id": c.client_id, "client_secret": ""}
        )  # the SDK model requires the field, even empty, for a public client
        assert res.status_code == 200
        assert await mcp_status(http, c.access) == 401
        refreshed = await token(
            http, grant_type="refresh_token", refresh_token=c.refresh, client_id=c.client_id
        )
        assert refreshed.status_code == 400  # the whole grant went


async def test_refresh_rotates(db_engine: AsyncEngine, db: AsyncSession) -> None:
    who = await user(db)
    async with running(account_app(db_engine)) as http:
        c = await connect(http, db, who)
        res = await token(
            http, grant_type="refresh_token", refresh_token=c.refresh, client_id=c.client_id
        )
        assert res.status_code == 200, res.text
        new = res.json()
        assert new["refresh_token"] != c.refresh and new["expires_in"] == oauth.ACCESS_TTL
        assert await mcp_status(http, new["access_token"]) == 200


async def test_refresh_reuse_revokes_the_grant(db_engine: AsyncEngine, db: AsyncSession) -> None:
    who = await user(db)
    async with running(account_app(db_engine)) as http:
        c = await connect(http, db, who)
        first = await token(
            http, grant_type="refresh_token", refresh_token=c.refresh, client_id=c.client_id
        )
        new = first.json()
        replay = await token(
            http, grant_type="refresh_token", refresh_token=c.refresh, client_id=c.client_id
        )
        assert replay.status_code == 400 and replay.json()["error"] == "invalid_grant"
        assert await mcp_status(http, new["access_token"]) == 401
        res = await token(
            http,
            grant_type="refresh_token",
            refresh_token=new["refresh_token"],
            client_id=c.client_id,
        )
        assert res.status_code == 400


async def test_consent_requires_a_session_and_refuses_a_tampered_request(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    who = await user(db)
    async with running(account_app(db_engine)) as http:
        client_id = await register(http)
        res = await authorize(http, client_id, pkce()[1])
        blob = query(res.headers["location"])["request"]
        anon = await http.post("/oauth/consent", json={"request": blob, "allow": True})
        assert anon.status_code == 401
        cookie = await cookie_for(db, who)
        bad = await http.post(
            "/oauth/consent", json={"request": blob[:-2] + "00", "allow": True}, headers=cookie
        )
        assert bad.status_code == 400
        cross = await http.post(
            "/oauth/consent",
            json={"request": blob, "allow": True},
            headers={**cookie, "sec-fetch-site": "cross-site"},
        )
        assert cross.status_code == 403
        shown = await http.get("/oauth/request", params={"r": blob})
        assert shown.json() == {"clientName": "Claude", "redirectHost": "claude.ai"}
        denied = await http.post("/oauth/consent", json={"request": blob, "allow": False})
        assert query(denied.json()["redirectTo"]) == {"error": "access_denied", "state": "st-1"}


async def test_consenting_again_replaces_the_old_grant(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    who = await user(db)
    async with running(account_app(db_engine)) as http:
        first = await connect(http, db, who)
        client_id = first.client_id
        _, challenge = pkce()
        res = await authorize(http, client_id, challenge)
        await consent(http, await cookie_for(db, who), query(res.headers["location"])["request"])
        assert await mcp_status(http, first.access) == 401
    live = (
        (await db.execute(select(OAuthGrant).where(OAuthGrant.revoked_at.is_(None))))
        .scalars()
        .all()
    )
    assert len(live) == 1


class Refusing:
    def __init__(self, degraded: bool = False) -> None:
        self.degraded = degraded

    async def hit(self, key: str, *, limit: int, window_seconds: int) -> RateLimitResult:
        return RateLimitResult(allowed=False, retry_after=60, degraded=self.degraded)


async def test_register_and_token_refuse_over_a_limit_or_without_a_limiter(
    db_engine: AsyncEngine,
) -> None:
    app = account_app(db_engine)
    async with running(app) as http:
        for degraded in (False, True):  # over the limit, or no limiter: refused either way
            app.state.rate_limiter = Refusing(degraded)
            assert (await http.post("/register", json={})).status_code == 429
            assert (await http.post("/token", data={"client_id": "c"})).status_code == 429


class Recording:
    """Allows everything; keeps each key it was asked about, with its limit."""

    def __init__(self) -> None:
        self.keys: dict[str, int] = {}

    async def hit(self, key: str, *, limit: int, window_seconds: int) -> RateLimitResult:
        self.keys[key] = limit
        return RateLimitResult(allowed=True)


async def test_oauth_limits_tolerate_an_assistants_shared_address(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    """Review v4 M3: ChatGPT and Claude call /register and /token from shared servers, so /token
    is counted per client with only a high per-address ceiling, and /register per address and
    site-wide with room for many customers connecting from one vendor."""
    app = account_app(db_engine)
    app.state.rate_limiter = rec = Recording()
    async with running(app) as http:
        app.state.rate_limiter = rec
        c = await connect(http, db, await user(db))
    oauth_keys = {k: v for k, v in rec.keys.items() if k.startswith("oauth-")}
    ip = next(k for k in oauth_keys if k.startswith("oauth-token:ip:")).removeprefix(
        "oauth-token:ip:"
    )
    assert oauth_keys == {
        f"oauth-token:client:{c.client_id}": server.TOKEN_CLIENT_LIMIT,
        f"oauth-token:ip:{ip}": server.TOKEN_IP_LIMIT,
        f"oauth-register:ip:{ip}": server.REGISTER_IP_LIMIT,
        "oauth-register:all": server.REGISTER_SITE_LIMIT,
    }
    assert server.TOKEN_IP_LIMIT >= 2000 and server.REGISTER_IP_LIMIT >= 200


async def test_authorize_errors_never_redirect(db_engine: AsyncEngine) -> None:
    """Review v4 L1: anyone can register a redirect URI, so an error redirect would make the
    api an open redirect. Errors are a page here; only a good request moves on (to consent)."""
    evil = "https://evil.example/landing"
    async with running(account_app(db_engine)) as http:
        cid = await register(http, evil)
        _, ch = pkce()
        wrong_target = await authorize(http, cid, ch, resource="https://x.example", redirect=evil)
        no_pkce = await authorize(http, cid, None, redirect=evil)
        long_state = await authorize(http, cid, ch, redirect=evil, state="s" * 1001)
        good = await authorize(http, cid, ch, redirect=evil, state="s" * 1000)
    for res in (wrong_target, no_pkce, long_state):
        assert res.status_code == 400 and "location" not in res.headers, res.text
        assert "evil.example" not in res.text
    assert long_state.json()["error"] == "invalid_request"
    assert good.status_code == 302 and good.headers["location"].startswith(f"{SITE}/oauth/")


async def test_registration_refuses_a_very_long_redirect(db_engine: AsyncEngine) -> None:
    """Review v4 L6: the signed request carries the redirect and `state`, and has a size cap."""
    async with running(account_app(db_engine)) as http:
        res = await http.post(
            "/register",
            json={"redirect_uris": ["https://a.example/" + "x" * 500], "client_name": "Long"},
        )
    assert res.status_code == 400


async def test_a_grant_ends_after_its_absolute_lifetime(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    """Review v4 L3: rotation never extends a connection past 7 days for an owner (as the owner's
    site session) or 90 days for a customer."""
    async with running(account_app(db_engine)) as http:
        owner = await connect(http, db, await user(db, "owner@example.test", UserRole.OWNER))
        asha = await connect(http, db, await user(db))
        await db.execute(update(OAuthGrant).values(created_at=func.now() - dt.timedelta(days=8)))
        await db.commit()
        assert await mcp_status(http, owner.access) == 401
        assert await mcp_status(http, asha.access) == 200
        form = {"grant_type": "refresh_token", "client_id": owner.client_id}
        assert (await token(http, refresh_token=owner.refresh, **form)).status_code == 400
        await db.execute(update(OAuthGrant).values(created_at=func.now() - dt.timedelta(days=91)))
        await db.commit()
        assert await mcp_status(http, asha.access) == 401


async def test_connecting_the_same_app_again_replaces_the_old_connection(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    """UI review v4 M1: an assistant registers afresh on every connect, so the same app (name
    and callback) connected twice was two identical rows in Connected apps."""
    asha = await user(db)
    async with running(account_app(db_engine)) as http:
        first = await connect(http, db, asha)
        second = await connect(http, db, asha)
        other = await connect(http, db, asha, name="ChatGPT")
        assert await mcp_status(http, first.access) == 401
        assert await mcp_status(http, second.access) == 200
        assert await mcp_status(http, other.access) == 200


async def test_connected_apps_lists_only_mine_and_revoke_kills_tokens(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    asha, ravi = await user(db), await user(db, "ravi@example.test")
    async with running(account_app(db_engine)) as http:
        c = await connect(http, db, asha)
        await connect(http, db, ravi)
        mine = await cookie_for(db, asha)
        listed = (await http.get("/account/connected-apps", headers=mine)).json()["apps"]
        assert [a["name"] for a in listed] == ["Claude"] and listed[0]["lastUsedAt"] is None
        theirs = await http.get("/account/connected-apps", headers=await cookie_for(db, ravi))
        ravi_grant = theirs.json()["apps"][0]["id"]
        res = await http.delete(f"/account/connected-apps/{ravi_grant}", headers=mine)
        assert res.status_code == 404  # not Asha's to disconnect
        res = await http.delete(f"/account/connected-apps/{listed[0]['id']}", headers=mine)
        assert res.status_code == 204
        assert await mcp_status(http, c.access) == 401
        assert (await http.get("/account/connected-apps", headers=mine)).json()["apps"] == []
        assert (await http.get("/account/connected-apps")).status_code == 401
