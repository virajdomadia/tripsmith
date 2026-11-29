"""Take-once store for a previewed assistant enquiry (MCP previewEnquiry -> confirmEnquiry).

Unlike the rate limiter this never fails open: if the backend cannot answer, `put` and `take`
raise `PendingUnavailable` and the caller refuses. Stored values hold raw enquiry args, so they
are never logged.
"""

import logging
import os
import time
from collections.abc import Callable
from typing import Protocol

import httpx

from app.config import Settings

log = logging.getLogger(__name__)


class PendingUnavailable(Exception):
    pass


class PendingStore(Protocol):
    async def put(self, key: str, value: str, *, ttl_seconds: int) -> None: ...

    async def take(self, key: str) -> str | None:
        """Atomic get + delete; None when missing or expired."""
        ...


class UpstashPendingStore:
    def __init__(self, url: str, token: str, *, client: httpx.AsyncClient | None = None) -> None:
        self._url = url.rstrip("/") + "/pipeline"
        self._headers = {"Authorization": f"Bearer {token}"}
        self._client = client or httpx.AsyncClient(timeout=3.0)

    async def _run(self, command: list[str]) -> object:
        try:
            res = await self._client.post(self._url, json=[command], headers=self._headers)
            res.raise_for_status()
            return res.json()[0]["result"]
        except Exception as exc:  # noqa: BLE001 — any failure is "unavailable", never the value
            log.error("Pending store unavailable: %s", type(exc).__name__)
            raise PendingUnavailable from exc

    async def put(self, key: str, value: str, *, ttl_seconds: int) -> None:
        await self._run(["SET", key, value, "EX", str(ttl_seconds)])

    async def take(self, key: str) -> str | None:
        result = await self._run(["GETDEL", key])
        if result is None:
            return None
        if not isinstance(result, str):
            raise PendingUnavailable
        return result


class MemoryPendingStore:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._items: dict[str, tuple[str, float]] = {}

    async def put(self, key: str, value: str, *, ttl_seconds: int) -> None:
        self._items[key] = (value, self._clock() + ttl_seconds)

    async def take(self, key: str) -> str | None:
        item = self._items.pop(key, None)
        if item is None or item[1] <= self._clock():
            return None
        return item[0]


class UnavailablePendingStore:
    """A deployment without Upstash: nothing can be held, so every call refuses."""

    async def put(self, key: str, value: str, *, ttl_seconds: int) -> None:
        raise PendingUnavailable

    async def take(self, key: str) -> str | None:
        raise PendingUnavailable


def build_pending_store(settings: Settings) -> PendingStore:
    if settings.upstash_redis_rest_url and settings.upstash_redis_rest_token:
        return UpstashPendingStore(
            settings.upstash_redis_rest_url, settings.upstash_redis_rest_token.get_secret_value()
        )
    if os.environ.get("VERCEL"):
        return UnavailablePendingStore()
    return MemoryPendingStore()
