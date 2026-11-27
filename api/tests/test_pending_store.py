import json

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.infra.pending import (
    MemoryPendingStore,
    PendingUnavailable,
    UnavailablePendingStore,
    UpstashPendingStore,
    build_pending_store,
)


async def test_memory_put_take_once() -> None:
    store = MemoryPendingStore()
    await store.put("k", "v", ttl_seconds=300)
    assert await store.take("k") == "v"
    assert await store.take("k") is None


async def test_memory_expires() -> None:
    now = [1000.0]
    store = MemoryPendingStore(clock=lambda: now[0])
    await store.put("k", "v", ttl_seconds=300)
    now[0] += 301
    assert await store.take("k") is None


def _upstash(handler: httpx.MockTransport) -> UpstashPendingStore:
    client = httpx.AsyncClient(transport=handler)
    return UpstashPendingStore("https://u.example/", "tok", client=client)


async def test_upstash_commands() -> None:
    bodies: list[object] = []
    replies = iter([{"result": "OK"}, {"result": "v"}, {"result": None}])

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://u.example/pipeline"
        assert request.headers["Authorization"] == "Bearer tok"
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=[next(replies)])

    store = _upstash(httpx.MockTransport(handler))
    await store.put("k", "v", ttl_seconds=300)
    assert await store.take("k") == "v"
    assert await store.take("k") is None
    assert bodies == [[["SET", "k", "v", "EX", "300"]], [["GETDEL", "k"]], [["GETDEL", "k"]]]


async def test_upstash_error_raises_unavailable() -> None:
    store = _upstash(httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(PendingUnavailable):
        await store.put("k", "v", ttl_seconds=300)
    with pytest.raises(PendingUnavailable):
        await store.take("k")


async def test_build_without_upstash_on_vercel_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VERCEL", "1")
    store = build_pending_store(
        Settings(upstash_redis_rest_url=None, upstash_redis_rest_token=None)  # type: ignore[call-arg]
    )
    assert isinstance(store, UnavailablePendingStore)
    with pytest.raises(PendingUnavailable):
        await store.take("k")


def test_build_with_upstash_and_local_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VERCEL", raising=False)
    local = build_pending_store(
        Settings(upstash_redis_rest_url=None, upstash_redis_rest_token=None)  # type: ignore[call-arg]
    )
    assert isinstance(local, MemoryPendingStore)
    up = build_pending_store(
        Settings(  # type: ignore[call-arg]
            upstash_redis_rest_url="https://u.example", upstash_redis_rest_token=SecretStr("t")
        )
    )
    assert isinstance(up, UpstashPendingStore)
