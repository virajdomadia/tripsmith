"""`/mcp` without the MCP SDK at import time (2026-12-13).

Every request to a cold Vercel function pays `import app.main` in Active CPU, and the SDK is about
0.6 s of it, while almost no request is an MCP call. So the app registers this small ASGI endpoint
at `/mcp` instead, and the first MCP request imports `server.py`, builds the SDK app and starts its
session manager; later requests go straight to the SDK.

The session manager still has to run for the app's lifetime, inside a task group the lifespan
owns (`running`), the same lifetime `app.main.lifespan` gave it when it entered `run()` itself.
"""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import anyio
from anyio.abc import TaskGroup, TaskStatus
from fastapi import FastAPI
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import Settings

if TYPE_CHECKING:
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

PATH = "/mcp"  # services/mcp/server.PATH; a test keeps them equal


class LazyMcp:
    """The ASGI app at `/mcp`: builds the SDK endpoint on the first request."""

    def __init__(self, app: FastAPI, settings: Settings, environ: Mapping[str, str]) -> None:
        self._app = app
        self._settings = settings
        self._environ = environ
        self._tasks: TaskGroup | None = None
        self._lock: anyio.Lock | None = None
        self._handler: ASGIApp | None = None

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """For the app's lifespan: the task group the session manager will run in, once started."""
        async with anyio.create_task_group() as tasks:
            self._tasks, self._lock = tasks, anyio.Lock()
            try:
                yield
            finally:
                tasks.cancel_scope.cancel()
                self._tasks = self._lock = self._handler = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        handler = self._handler or await self._start()
        await handler(scope, receive, send)

    async def _start(self) -> ASGIApp:
        if self._tasks is None or self._lock is None:
            raise RuntimeError("/mcp needs the app's lifespan running (LazyMcp.running)")
        async with self._lock:
            if self._handler is None:
                from app.services.mcp import server

                manager, handler = server.build(self._app, self._settings, self._environ)
                await self._tasks.start(_run, manager)
                self._handler = handler
        return self._handler


async def _run(manager: "StreamableHTTPSessionManager", *, task_status: TaskStatus[None]) -> None:
    async with manager.run():
        task_status.started()
        await anyio.sleep_forever()


def mount(app: FastAPI, settings: Settings, environ: Mapping[str, str]) -> LazyMcp:
    """Add POST/GET/DELETE /mcp to `app`; return the endpoint whose `running()` the lifespan must
    enter."""
    endpoint = LazyMcp(app, settings, environ)
    # One plain route, as the SDK's own app has (no Mount, so no /mcp/ redirect); the SDK answers
    # the methods it does not serve itself.
    app.router.routes.append(Route(PATH, endpoint=endpoint))
    return endpoint
