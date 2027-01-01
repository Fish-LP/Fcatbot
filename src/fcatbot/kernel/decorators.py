"""事件处理器装饰器。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

__all__ = ["EventSpec", "has_event_specs", "iter_event_specs", "on_event"]


@dataclass(frozen=True, slots=True)
class EventSpec:
    """一次 ``@on_event(...)`` 声明。

    同一个方法可以被多次装饰（叠加），每次产生一个 :class:`EventSpec`，
    装配时逐条订阅。
    """

    spec: str | type
    priority: int = 50
    once: bool = False
    filter: Callable[[Any], bool] | None = None


def on_event(
    spec: str | type,
    *,
    priority: int = 50,
    once: bool = False,
    filter: Callable[[Any], bool] | None = None,
) -> Callable[[Any], Any]:
    """标记一个方法为事件处理器。**可叠加**。

    :class:`~fcatbot.kernel.manager.PluginManager` 在插件启用时扫描带此标记的方法并
    自动订阅，停用时自动退订。

    Args:
        spec: 事件类（``isinstance`` 匹配，含子类）/ 事件名（精确或 ``fnmatch`` 通配）。
        priority: 数值越大越先分发；同优先级按订阅顺序。
        once: 触发一次后自动退订。
        filter: 附加谓词，返回 ``False`` 时不调用处理器。

    同一个方法叠加多次即订阅多个事件（每个声明独立生效）::

        @on_event("chat.message.group")
        @on_event("chat.message.private", priority=40, filter=_is_admin)
        async def on_message(self, event) -> None:
            ...

    叠加顺序：离方法最近的装饰器先生效（Python 装饰器自下而上应用），
    :func:`iter_event_specs` 返回的列表保持这一顺序。
    """

    def decorator(func: Any) -> Any:
        specs: list[EventSpec] = list(getattr(func, "__event_specs__", None) or ())
        specs.append(EventSpec(spec=spec, priority=priority, once=once, filter=filter))
        func.__event_specs__ = specs
        return func

    return decorator


def iter_event_specs(func: Any) -> Iterator[EventSpec]:
    """遍历某个方法上声明的全部事件订阅。"""
    yield from getattr(func, "__event_specs__", None) or ()


def has_event_specs(func: Any) -> bool:
    """该方法是否带有任何事件订阅声明。"""
    return bool(getattr(func, "__event_specs__", None))
