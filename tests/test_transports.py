"""连接件基座：Transport 生命周期回调 / 帧级直通 / 原始事件构造；HTTP 连接件入站。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp
import pytest

from fcatbot.adapter.transports import (
    HttpTransport,
    Transport,
    TransportNotConnected,
)
from fcatbot.kernel.events import RawEvent


class _Fake(Transport):
    transport = "fake"

    async def start(self) -> None:
        self._running = True
        self._emit("connected", "conn")

    async def stop(self) -> None:
        self._running = False
        self._emit("closed")

    async def send(self, payload: Any) -> Any:
        return "sent"


async def test_lifecycle_listeners_are_sync_and_isolated(bus) -> None:
    transport = _Fake(bus, name="t1", platform="mock")
    seen: list[tuple[str, Any]] = []
    off = transport.on("connected", lambda conn: seen.append(("a", conn)))
    transport.on("connected", lambda conn: (_ for _ in ()).throw(RuntimeError("boom")))
    transport.on("connected", lambda conn: seen.append(("b", conn)))

    assert (
        transport.name == "t1"
        and transport.platform == "mock"
        and not transport.running
    )
    await transport.start()
    assert seen == [("a", "conn"), ("b", "conn")]  # 抛异常的回调不影响其他回调
    assert off() is True and off() is False
    assert transport.off("connected", lambda conn: None) is False
    await transport.stop()
    assert not transport.running and "name='t1'" in repr(transport)


async def test_async_listener_result_is_scheduled(bus) -> None:
    transport = _Fake(bus)
    ran = asyncio.Event()

    async def listener(conn: Any) -> None:
        ran.set()

    transport.on("connected", listener)
    await transport.start()
    await asyncio.wait_for(ran.wait(), 1)  # 异步回调被 fire-and-forget 调度
    await transport.stop()


def test_raw_listeners_bypass_the_bus(bus) -> None:
    transport = _Fake(bus)
    frames: list[Any] = []
    remove = transport.add_raw_listener(
        lambda payload, kind: frames.append((payload, kind))
    )
    transport._notify_raw_listeners({"x": 1}, "message")
    assert frames == [({"x": 1}, "message")]
    assert remove() is True and remove() is False
    assert transport.remove_raw_listener(lambda p, k: None) is False


def test_build_raw_carries_instance_name_and_platform(bus) -> None:
    transport = _Fake(bus, name="main", platform="napcat")
    event = transport.build_raw("message", {"a": 1}, metadata={"user_id": "1"})
    assert isinstance(event, RawEvent)
    assert event.name == "raw.fake.message"
    assert event.source == "main"
    assert event.metadata == {
        "transport_name": "main",
        "platform": "napcat",
        "user_id": "1",
    }


async def test_wait_started_and_publish_helpers(bus) -> None:
    transport = _Fake(bus)
    assert await transport.wait_started(timeout=0.01) is False  # 未启动
    await transport.start()
    # _Fake 不设置 _started：在超时内未就绪 → False
    assert await transport.wait_started(timeout=0.01) is False
    transport._started.set()
    assert await transport.wait_started(timeout=0.01) is True

    seen: list[str] = []
    bus.subscribe("raw.*", lambda e: seen.append(e.name))
    nowait = transport.publish_raw_nowait("ping")
    assert nowait.name == "raw.fake.ping"
    await bus.drain()
    assert seen == ["raw.fake.ping"]
    await transport.publish_raw("pong")
    assert seen == ["raw.fake.ping", "raw.fake.pong"]


async def test_context_manager_starts_and_stops(bus) -> None:
    async with _Fake(bus) as transport:
        assert transport.running
    assert not transport.running


async def test_http_transport_receives_callbacks_and_can_send(bus) -> None:
    transport = HttpTransport(
        bus, host="127.0.0.1", port=0, path="/cb", name="http-main"
    )
    await transport.start()
    try:
        assert transport.running and transport.port > 0
        assert await transport.wait_started(timeout=1) is True

        seen: list[tuple[str, Any, str]] = []
        bus.subscribe("raw.http.*", lambda e: seen.append((e.name, e.data, e.source)))
        async with aiohttp.ClientSession() as session:
            async with session.post(
                transport.url, json={"post_type": "message", "text": "hi"}
            ) as resp:
                assert resp.status == 200 and (await resp.json()) == {"status": "ok"}
            async with session.post(transport.url, data=b"plain text") as resp:
                assert resp.status == 200
            async with session.post(transport.url, data=b"\xff\xfe") as resp:
                assert resp.status == 200
        await bus.drain()
        # 无法识别种类的载荷（纯文本 / 非 UTF-8）默认 kind 为 "message"
        assert [s[0] for s in seen] == [
            "raw.http.message",
            "raw.http.message",
            "raw.http.message",
        ]
        assert seen[0][1] == {"post_type": "message", "text": "hi"}
        assert seen[1][1] == "plain text"
        assert all(s[2] == "http-main" for s in seen)

        with pytest.raises(TransportNotConnected):
            await transport.send({"x": 1})  # 未配置 api_base_url
    finally:
        await transport.stop()
    assert not transport.running
    await transport.stop()  # 幂等


async def test_http_transport_forwards_outbound_payloads(bus) -> None:
    received: list[Any] = []

    async def handler(request: aiohttp.web.Request) -> aiohttp.web.Response:
        received.append(await request.json())
        return aiohttp.web.json_response({"echo": "ok"})

    app = aiohttp.web.Application()
    app.router.add_post("/api", handler)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    try:
        transport = HttpTransport(
            bus,
            host="127.0.0.1",
            port=0,
            api_base_url=f"http://127.0.0.1:{port}/api",
            token="secret",
        )
        await transport.start()
        try:
            assert await transport.send({"action": "ping"}) == {"echo": "ok"}
            assert received == [{"action": "ping"}]
        finally:
            await transport.stop()
    finally:
        await runner.cleanup()


def test_default_kind_extractor_and_json_sniffing() -> None:
    from fcatbot.adapter.transports import _maybe_json, default_kind_extractor

    assert default_kind_extractor({"post_type": "message"}) == "message"
    assert default_kind_extractor({"type": "x"}) == "x"
    assert default_kind_extractor("plain") == "message"
    assert _maybe_json(json.dumps({"a": 1})) == {"a": 1}
    assert _maybe_json("not json") == "not json"
