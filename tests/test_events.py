"""事件总线：双轨订阅、优先级 / cancel / once / filter、发布语义、EventChannel。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from fcatbot.kernel.events import (
    BotEvent,
    Event,
    EventBus,
    EventChannel,
    LifecycleEvent,
    MessageEvent,
    NoticeEvent,
    RawEvent,
    RequestEvent,
    Subscription,
)


class _AnimalEvent(Event):
    name = "animal"


class _CatEvent(_AnimalEvent):
    name = "cat"


# ---------------------------------------------------------------------------
# 双轨订阅：名字 / 类型 / 通配 / RawEvent 动态键
# ---------------------------------------------------------------------------


async def test_named_event_roundtrip_with_sync_handler(bus: EventBus) -> None:
    received: list[tuple[str, Any, str, dict]] = []
    bus.subscribe(
        "sdk.raw",
        lambda e: received.append((e.name, e.data, e.source, dict(e.metadata))),
    )
    await bus.publish(
        Event(
            name="sdk.raw", data="!echo hello", source="sdk", metadata={"user_id": "1"}
        )
    )
    assert received == [("sdk.raw", "!echo hello", "sdk", {"user_id": "1"})]


async def test_unsubscribe_accepts_subscription_or_token(bus: EventBus) -> None:
    hits: list[str] = []
    sub = bus.subscribe("x", lambda e: hits.append("hit"))
    assert isinstance(sub, Subscription)
    assert bus.unsubscribe(sub.token) is True
    assert bus.unsubscribe(sub) is False  # 重复取消返回 False
    await bus.publish(Event(name="x"))
    assert hits == []


async def test_typed_subscription_matches_subclasses(bus: EventBus) -> None:
    got: list[tuple[str, str]] = []
    bus.subscribe(_AnimalEvent, lambda e: got.append(("animal", e.name)))
    bus.subscribe(_CatEvent, lambda e: got.append(("cat", e.name)))
    await bus.publish(_CatEvent())
    await bus.publish(_AnimalEvent())
    # CatEvent 同时命中两个订阅（继承匹配）；同优先级按注册顺序
    assert got == [("animal", "cat"), ("cat", "cat"), ("animal", "animal")]


async def test_raw_event_dynamic_name_and_wildcard(bus: EventBus) -> None:
    got: list[str] = []
    bus.subscribe("raw.*", lambda e: got.append(e.name))
    bus.subscribe("sdk.raw", lambda e: got.append("named"))
    await bus.publish(RawEvent(transport="ws", kind="message", data="frame"))
    await bus.publish(RawEvent(transport="ws", kind="connected"))
    await bus.publish(Event(name="sdk.raw", data="x"))
    assert got == ["raw.ws.message", "raw.ws.connected", "named"]


def test_event_family_defaults() -> None:
    raw = RawEvent(transport="ws", kind="message", data="x")
    assert raw.name == "raw.ws.message" and not raw.cancelled

    class _FakeBot: ...

    for cls in (BotEvent, MessageEvent, NoticeEvent, RequestEvent, LifecycleEvent):
        assert cls(bot=_FakeBot()).name == ""


async def test_async_handler_is_awaited_and_sync_exception_isolated(
    bus: EventBus,
) -> None:
    seen: list[str] = []

    async def slow(event: Event) -> None:
        await asyncio.sleep(0)
        seen.append("async")

    def boom(event: Event) -> None:
        raise RuntimeError("boom")

    bus.subscribe("x", boom, priority=100)
    bus.subscribe("x", slow)
    await bus.publish(Event(name="x"))
    assert seen == ["async"]


# ---------------------------------------------------------------------------
# 分发语义：优先级 / cancel / once / filter
# ---------------------------------------------------------------------------


async def test_priority_order_then_registration_order(bus: EventBus) -> None:
    order: list[str] = []
    bus.subscribe("x", lambda e: order.append("low"), priority=10)
    bus.subscribe("x", lambda e: order.append("high-1"), priority=90)
    bus.subscribe("x", lambda e: order.append("high-2"), priority=90)
    await bus.publish(Event(name="x"))
    assert order == ["high-1", "high-2", "low"]


async def test_cancel_interrupts_following_subscribers(bus: EventBus) -> None:
    order: list[str] = []

    def first(event: Event) -> None:
        order.append("first")
        event.cancel()

    bus.subscribe("x", first, priority=100)
    bus.subscribe("x", lambda e: order.append("second"), priority=10)
    event = await bus.publish(Event(name="x"))
    assert order == ["first"] and event.cancelled is True


async def test_debug_mode_ignores_cancel_interrupt() -> None:
    bus = EventBus(debug=True)
    bus.start()
    order: list[str] = []

    def first(event: Event) -> None:
        order.append("first")
        event.cancel()

    bus.subscribe("x", first, priority=100)
    bus.subscribe("x", lambda e: order.append("second"), priority=10)
    await bus.publish(Event(name="x"))
    await bus.close()
    assert order == ["first", "second"]


async def test_debug_mode_ignores_slow_handler_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def slow_warnings() -> list[logging.LogRecord]:
        return [r for r in caplog.records if "耗时过长" in r.getMessage()]

    caplog.set_level(logging.WARNING, logger="fcatbot.bus")
    quiet = EventBus(slow_handler_warn=0.0, debug=True)
    quiet.subscribe("x", lambda e: None)
    await quiet.publish(Event(name="x"))
    await quiet.close()
    assert slow_warnings() == []

    loud = EventBus(slow_handler_warn=0.0, debug=False)
    loud.subscribe("x", lambda e: None)
    await loud.publish(Event(name="x"))
    await loud.close()
    assert len(slow_warnings()) == 1


async def test_once_subscription(bus: EventBus) -> None:
    count = 0

    def handler(event: Event) -> None:
        nonlocal count
        count += 1

    bus.subscribe("x", handler, once=True)
    await bus.publish(Event(name="x"))
    await bus.publish(Event(name="x"))
    assert count == 1


async def test_subscription_filter_predicate(bus: EventBus) -> None:
    got: list[int] = []
    bus.subscribe("x", lambda e: got.append(e.data), filter=lambda e: e.data % 2 == 0)
    for value in (1, 2, 3, 4):
        await bus.publish(Event(name="x", data=value))
    assert got == [2, 4]


async def test_failing_filter_is_treated_as_no_match(bus: EventBus) -> None:
    got: list[int] = []

    def bad(event: Event) -> bool:
        raise ValueError("bad filter")

    bus.subscribe("x", lambda e: got.append(e.data), filter=bad)
    await bus.publish(Event(name="x", data=1))
    assert got == []


# ---------------------------------------------------------------------------
# 发布语义：publish 等待 / publish_nowait / 嵌套内联 / drain / 背压
# ---------------------------------------------------------------------------


async def test_publish_waits_and_allows_readback(bus: EventBus) -> None:
    release = asyncio.Event()

    async def handler(event: Event) -> None:
        await release.wait()
        event.data = "modified"

    bus.subscribe("x", handler)
    publishing = asyncio.create_task(bus.publish(Event(name="x", data="original")))
    await asyncio.sleep(0)
    assert not publishing.done()  # publish 等待分发完成
    release.set()
    event = await publishing
    assert event.data == "modified"


async def test_publish_nowait_returns_before_dispatch(bus: EventBus) -> None:
    ran: list[str] = []

    async def handler(event: Event) -> None:
        await asyncio.sleep(0)
        ran.append("done")

    bus.subscribe("x", handler)
    bus.publish_nowait(Event(name="x"))
    assert ran == []  # 尚未让出事件循环：分发未开始
    await bus.drain()
    assert ran == ["done"]


async def test_nested_publish_inline_expansion(bus: EventBus) -> None:
    """处理器内的嵌套发布内联展开：不经过队列、不死锁、顺序稳定。"""
    order: list[str] = []

    async def outer(event: Event) -> None:
        order.append("outer-start")
        await bus.publish(Event(name="inner"))
        order.append("outer-end")

    bus.subscribe("outer", outer)
    bus.subscribe("inner", lambda e: order.append("inner"))
    await bus.publish(Event(name="outer"))
    assert order == ["outer-start", "inner", "outer-end"]


async def test_drain_waits_for_queued_events(bus: EventBus) -> None:
    count = 0

    def handler(event: Event) -> None:
        nonlocal count
        count += 1

    bus.subscribe("x", handler)
    for _ in range(5):
        bus.publish_nowait(Event(name="x"))
    await bus.drain()
    assert count == 5


async def test_publish_nowait_drops_when_queue_full() -> None:
    """队列满时 nowait 丢弃（不阻塞、不抛异常）；``await publish`` 才是可靠投递。"""
    bus = EventBus(max_queue=1)
    bus.subscribe("x", lambda e: None)  # 有订阅者才会入队
    bus.publish_nowait(Event(name="x"))
    bus.publish_nowait(Event(name="x"))  # QueueFull → 丢弃
    assert bus._queue.qsize() == 1
    await bus.close()


async def test_await_publish_applies_backpressure_instead_of_dropping() -> None:
    bus = EventBus(max_queue=1)
    bus.start()
    got: list[int] = []
    bus.subscribe("x", lambda e: got.append(e.data))
    await asyncio.gather(*(bus.publish(Event(name="x", data=i)) for i in range(5)))
    assert got == [0, 1, 2, 3, 4]
    await bus.close()


async def test_closed_bus_rejects_new_work() -> None:
    bus = EventBus()
    await bus.close()
    with pytest.raises(RuntimeError):
        bus.subscribe("x", lambda e: None)
    with pytest.raises(RuntimeError):
        await bus.publish(Event(name="x"))


# ---------------------------------------------------------------------------
# EventChannel
# ---------------------------------------------------------------------------


class _FakeScope:
    """实现 ``register_subscription`` 协议的最小作用域。"""

    def __init__(self) -> None:
        self.subscriptions: list[Subscription] = []

    def register_subscription(self, sub: Subscription) -> None:
        self.subscriptions.append(sub)

    def close(self) -> None:
        for sub in list(self.subscriptions):
            sub.cancel()


async def test_channel_filter_and_isinstance(bus: EventBus) -> None:
    got: list[str] = []
    channel: EventChannel = bus.channel.filter_isinstance(_AnimalEvent).filter(
        lambda e: e.name != "cat"
    )
    channel.subscribe_always(lambda e: got.append(e.name))
    await bus.publish(_AnimalEvent())
    await bus.publish(_CatEvent())
    assert got == ["animal"]


async def test_channel_parent_scope_cancels_on_close(bus: EventBus) -> None:
    scope = _FakeScope()
    got: list[int] = []
    bus.channel.parent_scope(scope).subscribe_always(lambda e: got.append(1))
    assert len(scope.subscriptions) == 1
    await bus.publish(Event(name="x"))
    scope.close()
    await bus.publish(Event(name="x"))
    assert got == [1]


async def test_channel_parent_scope_requires_protocol(bus: EventBus) -> None:
    """scope 不满足协议时：报错并回滚已注册的订阅。"""
    with pytest.raises(TypeError, match="register_subscription"):
        bus.channel.parent_scope(object()).subscribe_always(lambda e: None)
    assert len(bus._subs) == 0


async def test_channel_exception_handler_isolates(bus: EventBus) -> None:
    errors: list[str] = []
    after: list[str] = []

    def boom(event: Event) -> None:
        raise ValueError("boom")

    async def on_error(exc: BaseException) -> None:
        errors.append(str(exc))

    bus.channel.exception_handler(on_error).subscribe(boom)
    bus.subscribe("x", lambda e: after.append("after"))
    await bus.publish(Event(name="x"))
    assert errors == ["boom"] and after == ["after"]


async def test_channel_subscribe_once(bus: EventBus) -> None:
    count = 0

    def handler(event: Event) -> None:
        nonlocal count
        count += 1

    bus.channel.subscribe_once(handler, spec="x")
    await bus.publish(Event(name="x"))
    await bus.publish(Event(name="x"))
    assert count == 1


def test_subscription_repr_and_match() -> None:
    sub = Subscription("tok", "raw.*", lambda e: None)
    assert sub.active
    assert sub.matches(RawEvent(transport="ws", kind="message"))
    assert not sub.matches(Event(name="other"))
    assert "raw.*" in repr(sub)
    assert sub.cancel() is True and sub.cancel() is False
