"""同步 / 异步单入口分发。

框架里所有"调用插件作者写的函数"的地方——生命周期钩子、事件处理器、命令
处理器、配置变更钩子——都经过 :func:`invoke`。插件作者因此可以按需把任何一个
回调写成 ``def`` 或 ``async def``，框架侧永远是 ``await invoke(fn, ...)``，不存在
"这个钩子必须同步、那个钩子必须异步"的两套规则。

这是统一生命周期的全部机制：没有同步壳，也没有按模式分支的两条调用链。
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Awaitable, Callable
from typing import Any, TypeAlias, TypeVar, Union

__all__ = ["MaybeAwaitable", "invoke", "is_async_callable"]

T = TypeVar("T")

#: 回调的返回类型：同步函数直接给值，异步函数给可等待对象。
MaybeAwaitable: TypeAlias = Union[T, Awaitable[T]]


async def invoke(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """调用 ``func(*args, **kwargs)``；结果是可等待对象时继续等待并返回其值。

    Args:
        func: 任意可调用对象（绑定方法、普通函数、``functools.partial`` 等）。
        *args / **kwargs: 原样透传。

    Returns:
        同步函数的返回值，或异步函数 ``await`` 之后的返回值。
    """
    result = func(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def is_async_callable(func: Callable[..., Any]) -> bool:
    """``func`` 是否是协程函数（看穿 ``functools.partial`` 与绑定方法）。"""
    while isinstance(func, functools.partial):
        func = func.func
    return inspect.iscoroutinefunction(func)
