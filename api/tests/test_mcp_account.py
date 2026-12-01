"""MCP 4.2: /mcp/account, the signed-in MCP endpoint. A real MCP client connects with an access
token from the OAuth flow (tests/test_oauth.py); the user's role picks the tools; calls are
limited per connection (fail closed) and logged with the user and the client."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx2
import pytest
from fastapi import FastAPI
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.models import McpRequest, OAuthGrant
from app.models.enums import UserRole
from app.services.mcp import prompts
from app.services.mcp.adapter import MCP_TOOL_NAMES
from app.services.mcp.owner import NAMES as OWNER_TOOLS
from tests.test_mcp_server import BASE as PUBLIC_BASE
from tests.test_mcp_server import booted, mcp_app
from tests.test_oauth import BASE, Recording, account_app, connect, running, user
from tests.test_oauth import Refusing as RefusingLimiter

pytestmark = pytest.mark.db


@asynccontextmanager
async def signed_in(app: FastAPI, access: str) -> AsyncIterator[Client]:
    """An MCP client on /mcp/account carrying `access` (the app must already be running)."""
    transport = httpx2.ASGITransport(app=app)
    headers = {"authorization": f"Bearer {access}"}
    async with (
        httpx2.AsyncClient(transport=transport, base_url=BASE, headers=headers) as http,
        Client(streamable_http_client(f"{BASE}/mcp/account", http_client=http)) as client,
    ):
        yield client


async def access_for(
    app: FastAPI, http: httpx2.AsyncClient, db: AsyncSession, role: UserRole, email: str
) -> str:
    return (await connect(http, db, await user(db, email, role))).access


async def test_owner_gets_the_public_and_owner_tools_and_a_customer_at_least_the_public(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    app = account_app(db_engine)
    async with running(app) as http:
        owner = await access_for(app, http, db, UserRole.OWNER, "owner@example.test")
        customer = await access_for(app, http, db, UserRole.CUSTOMER, "asha@example.test")
        async with signed_in(app, owner) as client:
            owner_tools = [t.name for t in (await client.list_tools()).tools]
        async with signed_in(app, customer) as client:
            customer_tools = [t.name for t in (await client.list_tools()).tools]
    assert owner_tools == [*MCP_TOOL_NAMES, *OWNER_TOOLS]  # 4.3
    assert set(MCP_TOOL_NAMES) <= set(customer_tools)


async def test_the_anonymous_mcp_is_unchanged() -> None:
    async with booted(mcp_app()) as http:
        async with Client(streamable_http_client(f"{PUBLIC_BASE}/mcp", http_client=http)) as c:
            assert [t.name for t in (await c.list_tools()).tools] == list(MCP_TOOL_NAMES)


async def test_an_account_call_is_logged_with_its_user_and_client(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    app = account_app(db_engine)
    async with running(app) as http:
        access = await access_for(app, http, db, UserRole.CUSTOMER, "asha@example.test")
        async with signed_in(app, access) as client:
            await client.call_tool("listDestinations", {})
    grant = (await db.execute(select(OAuthGrant))).scalar_one()
    row = (await db.execute(select(McpRequest))).scalar_one()
    assert (row.user_id, row.client_id) == (grant.user_id, grant.client_id)


async def test_a_degraded_limiter_refuses_account_calls(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    app = account_app(db_engine)
    async with running(app) as http:
        access = await access_for(app, http, db, UserRole.CUSTOMER, "asha@example.test")
        app.state.rate_limiter = RefusingLimiter(degraded=True)
        async with signed_in(app, access) as client:
            result = await client.call_tool("listDestinations", {})
    assert result.is_error and "can't take requests right now" in result.content[0].text  # type: ignore[union-attr]


async def test_a_prompt_on_the_account_endpoint_counts_against_the_connection(
    db_engine: AsyncEngine, db: AsyncSession
) -> None:
    """Review v4 L5: per connection, as its tool calls, never the assistant's shared address."""
    app = account_app(db_engine)
    async with running(app) as http:
        access = await access_for(app, http, db, UserRole.CUSTOMER, "asha@example.test")
        app.state.rate_limiter = rec = Recording()
        async with signed_in(app, access) as client:
            await client.get_prompt(prompts.PLAN_A_TRIP, {})
    grant = (await db.execute(select(OAuthGrant))).scalar_one()
    assert list(rec.keys) == [f"mcp-acct:{grant.id}"]
