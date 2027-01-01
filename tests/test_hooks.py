"""同步 / 异步单入口分发（统一生命周期的底层机制）。"""

from __future__ import annotations

import functools

import pytest

from fcatbot.kernel.hooks import invoke, is_async_callable


async def test_invoke_returns_sync_value() -> None:
    assert await invoke(lambda: 7) == 7


async def test_invoke_awaits_coroutine_function() -> None:
    async def add(a: int, b: int) -> int:
        return a + b

    assert await invoke(add, 1, b=2) == 3


async def test_invoke_awaits_returned_awaitable_from_sync_function() -> None:
    """同步函数返回一个可等待对象（如 ``asyncio.gather`` 的结果）也会被等待。"""

    async def inner() -> str:
        return "done"

    assert await invoke(lambda: inner()) == "done"


async def test_invoke_supports_bound_methods_and_partials() -> None:
    class Gate:
        async def check(self, value: int) -> bool:
            return value > 0

    gate = Gate()
    assert await invoke(gate.check, 1) is True
    assert await invoke(functools.partial(gate.check, -1)) is False


async def test_invoke_propagates_exceptions() -> None:
    async def boom() -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await invoke(boom)


def test_is_async_callable_sees_through_partials() -> None:
    async def a() -> None: ...

    def b() -> None: ...

    assert is_async_callable(a) is True
    assert is_async_callable(functools.partial(a)) is True
    assert is_async_callable(b) is False
    assert is_async_callable(functools.partial(b)) is False
