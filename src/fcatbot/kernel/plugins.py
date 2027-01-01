"""插件基类：统一生命周期、作用域与装配。

这是插件作者唯一需要继承的类。它只有**一套**生命周期，每个钩子都可以写成
``def`` 或 ``async def``——框架统一 ``await`` 分发（见 :mod:`fcatbot.kernel.hooks`），
不存在"同步钩子链 + 异步钩子链"两套规则。

生命周期
========

::

    on_load      配置已注入、provides 服务已注册；尚未订阅事件 / 注册命令
        │        → 打开文件、建立连接、做一次性校验
    [装配]       框架扫描 @on_event / @console_command，订阅事件、注册命令
        │
    on_enable    事件与命令已生效 → 启动后台任务（self.create_task）
        │
    │  …… 运行 ……
    │
    on_disable   事件与命令仍生效 → 收敛状态、刷盘、通知下线
        │
    [拆卸]       框架取消后台任务、退订事件、注销命令、注销服务
        │
    on_unload    一切已拆卸 → 释放外部资源、最终持久化

失败语义（单插件隔离，不影响其他插件）：

- ``on_load`` 失败 → 不装配、不调用 ``on_enable``，注销已注册的服务；
- ``on_enable`` 失败 → 直接走完整拆卸并调用 ``on_unload``（释放 ``on_load`` 取得的
  资源），插件标记为失败；
- ``on_disable`` / ``on_unload`` 失败 → 记录日志，**拆卸继续进行**。插件不会因为
  清理钩子抛异常而卡在"停不掉"的半死状态。

作用域
======

随插件停用而自动清理的资源有三类，全部登记在插件实例上：

- 后台任务：:meth:`create_task`；停用时 :meth:`cancel_tasks` 统一取消并等待；
- 事件订阅：``@on_event`` 声明的，以及运行期用 :meth:`subscribe` 手动订阅的；
- 清理回调：:meth:`push_cleanup` 登记的同步 / 异步函数，停用时**后进先出**执行，
  发生在 ``on_disable`` 之后、``on_unload`` 之前。

"插件停止 ⇒ 无残留"由机制保证，而不是靠插件作者自觉。

框架注入的属性
==============

启用期间下面这些属性由框架赋值，插件只读使用；未启用的实例上访问会抛
:class:`RuntimeError`，便于尽早发现"在构造函数里用总线"之类的错误：

===================  =======================================================
属性                 含义
===================  =======================================================
``bus``              事件总线
``services``         服务注册表
``commands``         命令注册表
``permissions``      权限服务
``identity``         统一身份的只读视图
``app_config``       应用配置（``config/app.yaml``）
``config``           本插件配置：``dict``，或 :attr:`config_model` 的实例
``data_dir``         本插件专属数据目录（未必已存在，见 :meth:`ensure_data_dir`）
``config_file``      本插件配置文件路径
``transports``       已启用的连接件实例（宿主注入；无连接件时为空映射）
``debug``            是否调试模式
===================  =======================================================
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel, ValidationError

from fcatbot.kernel.commands import (
    CommandConflict,
    CommandRegistry,
    scan_plugin_commands,
)
from fcatbot.kernel.decorators import has_event_specs, iter_event_specs
from fcatbot.kernel.events import Event, EventBus, Subscription
from fcatbot.kernel.hooks import MaybeAwaitable, invoke
from fcatbot.kernel.identity import IdentityRegistry, IdentityView, resolve_subject
from fcatbot.kernel.ids import InvalidPluginId, permission_node, validate_plugin_id
from fcatbot.kernel.permissions import EventTranslator, PermissionService
from fcatbot.kernel.services import ServiceRegistry
from fcatbot.kernel.userdata import ScopedUserData, UserDataStore
from fcatbot.utils import Color

if TYPE_CHECKING:
    from fcatbot.adapter.transports import Transport

__all__ = [
    "FcatbotPlugin",
    "PluginConfigError",
    "PluginStateError",
    "attach_plugin",
    "defaults_from_model",
    "dependencies_of",
    "detach_plugin",
    "parse_config",
    "register_services",
    "unregister_services",
]

#: 生命周期钩子名，按启用时的调用顺序；停用时逆序使用。
LIFECYCLE_HOOKS: tuple[str, ...] = (
    "on_load",
    "on_enable",
    "on_disable",
    "on_unload",
)


class PluginStateError(RuntimeError):
    """在未启用的插件实例上访问框架注入的属性。"""

    def __init__(self, plugin_name: str, attr: str) -> None:
        self.plugin_name = plugin_name
        self.attr = attr
        super().__init__(
            f"插件 {plugin_name!r} 尚未启用，不能访问 {attr!r}；"
            f"请在 on_load / on_enable 或事件处理器中使用"
        )


class FcatbotPlugin:
    """所有 Fcatbot 插件的基类。

    最小示例::

        from fcatbot import FcatbotPlugin, console_command, on_event

        class EchoPlugin(FcatbotPlugin):
            name = "echo"
            version = "1.0.0"

            @on_event("chat.message")
            async def on_message(self, event) -> None:
                if not await self.has_permission_for(event, "use"):
                    return
                await self.publish("echo.reply", event.data)

            @console_command("echo", help="回声")
            def echo(self, args: list[str]) -> str:
                return " ".join(args)          # 同步处理器也可以

            def on_enable(self) -> None:        # 同步钩子也可以
                self.create_task(self._poll(), name="poll")

            async def _poll(self) -> None:
                while True:
                    await asyncio.sleep(60)
                    await self.publish("echo.tick")

    元信息全部是类属性，加载器在发现阶段读取；运行期注入的属性见模块 docstring。
    """

    # ==================== 元信息（类属性） ====================

    #: 插件唯一 ID，同时用作目录名 / 配置文件名 / 数据目录 / 权限命名空间 / 事件来源。
    name: ClassVar[str] = ""
    version: ClassVar[str] = "0.1.0"
    description: ClassVar[str] = ""
    author: ClassVar[str] = ""
    #: 要求的最低宿主版本；``None`` 表示不限制。
    min_app_version: ClassVar[str | None] = None
    #: 依赖的插件 ID。可写序列（``["a", "b"]``）或映射（``{"a": ">=1.0"}``）。
    depends_on: ClassVar[Sequence[str] | Mapping[str, str | None]] = ()
    #: 对外提供的服务：``{"服务名": None | "属性名" | 类型 | 实例}``。
    #: ``None`` 注册插件自身，``"属性名"`` 注册 ``self.<属性名>``，类型会被实例化并
    #: 挂到同名短属性上，其他对象直接注册。
    provides: ClassVar[Mapping[str, Any]] = {}
    #: 强类型配置模型（任意 pydantic 模型，推荐继承 :class:`fcatbot.PluginConfig`）。
    #: 声明后 :attr:`config` 即该模型的实例，且默认配置文件按模型字段自动生成。
    config_model: ClassVar[type[BaseModel] | None] = None
    #: 默认配置；文件里缺少的键由这里补齐。声明了 ``config_model`` 且未显式
    #: 声明本项时，按模型字段默认值自动生成。
    default_config: ClassVar[Mapping[str, Any]] = {}

    # ==================== 框架注入（启用期间只读） ====================
    #
    # 只做类型声明；实例上由 PluginManager 在启用时赋值。未启用时访问会经
    # __getattr__ 抛 PluginStateError。

    bus: EventBus
    services: ServiceRegistry
    commands: CommandRegistry
    permissions: PermissionService
    identity: IdentityView
    app_config: Mapping[str, Any]
    config: Any
    data_dir: Path
    config_file: Path
    transports: Mapping[str, "Transport"]
    debug: bool

    # 由宿主注入的裸注册表（框架内部使用；插件请用 identity / userdata 属性）。
    _identity: IdentityRegistry
    _userdata: UserDataStore
    # 装配状态（框架内部；惰性设置，子类不调 super().__init__ 也安全）。
    _attached: bool
    _commands: CommandRegistry | None
    # 作用域登记表（惰性创建）。
    _tasks: set[asyncio.Task]
    _subscriptions: list[Subscription]
    _cleanups: list[Callable[[], Any]]
    _userdata_view: ScopedUserData | None
    _enabled: bool

    def __init__(self) -> None:
        if not getattr(self, "name", ""):
            raise InvalidPluginId(self.name)
        validate_plugin_id(self.name)
        if self.config_model is not None and "default_config" not in vars(
            self.__class__
        ):
            type(self).default_config = defaults_from_model(self.config_model)
        self._enabled = False

    # ---------- 注入属性的访问保护 ----------

    _INJECTED: ClassVar[frozenset[str]] = frozenset(
        {
            "bus",
            "services",
            "commands",
            "permissions",
            "identity",
            "app_config",
            "config",
            "data_dir",
            "config_file",
            "transports",
            "debug",
            "_identity",
            "_userdata",
        }
    )

    def __getattr__(self, attr: str) -> Any:
        # 只有常规查找失败后才会进来：说明框架尚未注入。
        if attr in FcatbotPlugin._INJECTED:
            raise PluginStateError(getattr(self, "name", type(self).__name__), attr)
        raise AttributeError(
            f"{type(self).__name__!r} object has no attribute {attr!r}"
        )

    @property
    def enabled(self) -> bool:
        """插件是否处于启用状态（``on_enable`` 成功之后、拆卸完成之前）。"""
        return bool(getattr(self, "_enabled", False))

    @property
    def transport(self) -> "Transport | None":
        """ "主"连接件：名为 ``default`` 的实例，否则第一个已启用的实例。"""
        transports = self.transports
        if "default" in transports:
            return transports["default"]
        for transport in transports.values():
            return transport
        return None

    # ==================== 生命周期（同步或异步均可） ====================

    def on_load(self) -> MaybeAwaitable[None]:
        """配置已注入、服务已注册；尚未订阅事件 / 注册命令。

        适合打开文件、建立连接、做一次性校验。不适合启动后台任务——此时事件尚未
        订阅，任务可能错过首帧；后台任务放 :meth:`on_enable`。
        """

    def on_enable(self) -> MaybeAwaitable[None]:
        """事件订阅与命令注册已生效，插件正式可用。适合启动后台任务。"""

    def on_disable(self) -> MaybeAwaitable[None]:
        """即将停止接收事件（拆卸前）。适合收敛状态、刷盘、通知其他插件下线。

        不要在这里启动新的后台任务——紧接着框架就会取消它们。
        """

    def on_unload(self) -> MaybeAwaitable[None]:
        """事件已退订、命令与服务已注销、后台任务已取消。适合释放外部资源。"""

    def on_config_changed(self, old: Any, new: Any) -> MaybeAwaitable[None]:
        """本插件配置在运行期被重新加载（WebUI 编辑或 ``config reload``）。

        调用前 :attr:`config` 已替换为 ``new``。默认实现为空操作。

        Args:
            old: 变更前的配置（与 :attr:`config` 同类型）。
            new: 变更后的配置。
        """

    # ==================== 作用域：任务 / 订阅 / 清理 ====================

    def create_task(self, coro: Any, *, name: str | None = None) -> asyncio.Task:
        """创建随插件停用而取消的后台任务。

        需在运行中的事件循环里调用（``on_enable`` 或事件处理器中）。

        Args:
            coro: 任意可等待对象（协程、Future、Task 均可）。
            name: 任务名后缀；实际名称形如 ``f"{self.name}:{name}"``。

        Returns:
            创建出的 :class:`asyncio.Task`。任务结束后自动移出登记表；
            未捕获异常按 asyncio 默认行为记录到日志。
        """
        task = asyncio.ensure_future(coro)
        if name:
            task.set_name(f"{self.name}:{name}")
        tasks = self._scope("_tasks", set)
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    async def cancel_tasks(self) -> None:
        """取消并等待全部后台任务（由框架在 ``on_disable`` 之后调用）。

        :class:`asyncio.CancelledError` 与业务异常都被吞掉，以免影响停用流程。
        """
        tasks = [task for task in getattr(self, "_tasks", ()) if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def subscribe(
        self,
        spec: str | type | None,
        handler: Callable[[Event], Any],
        *,
        priority: int = 50,
        once: bool = False,
        filter: Callable[[Event], bool] | None = None,
    ) -> Subscription:
        """在运行期手动订阅事件；插件停用时自动退订。

        与 ``@on_event`` 等价，适合需要按配置动态决定订阅什么、或在 ``on_enable``
        里才能确定处理器的场景。

        Args:
            spec: 事件类（``isinstance`` 匹配）/ 事件名（精确或 ``fnmatch`` 通配）/
                ``None``（匹配一切）。
            handler: 接收事件对象的同步或异步函数。
            priority: 数值越大越先分发；同优先级按订阅顺序。
            once: 触发一次后自动退订。
            filter: 附加谓词，返回 False 时不调用处理器。

        Returns:
            取消句柄；手动 :meth:`Subscription.cancel` 等价于退订。
        """
        sub = self.bus.subscribe(
            spec,
            handler,
            priority=priority,
            once=once,
            filter=filter,
        )
        self._scope("_subscriptions", list).append(sub)
        return sub

    def push_cleanup(self, fn: Callable[[], Any]) -> None:
        """登记一个停用时执行的清理函数（同步或异步，后进先出）。

        适合"打开即登记"的资源管理：``on_load`` 里 ``self.conn = await open();
        self.push_cleanup(self.conn.close)``。即使后续钩子失败，清理也会执行。
        """
        self._scope("_cleanups", list).append(fn)

    async def close_scope(self) -> None:
        """关闭作用域：取消任务 → 退订 → 注销命令与服务 → 执行清理回调。

        由 :class:`~fcatbot.kernel.manager.PluginManager` 在 ``on_disable`` 之后、
        ``on_unload`` 之前调用；每一步的异常都被隔离记录，不会中断后续清理。
        """
        await self.cancel_tasks()

        for sub in getattr(self, "_subscriptions", None) or ():
            try:
                sub.cancel()
            except Exception:  # pragma: no cover - cancel 幂等且不抛，纯防御
                self.log.exception("退订失败: %r", sub)
        self._subscriptions = []

        detach_plugin(self)
        await self._run_cleanups()

    async def _run_cleanups(self) -> None:
        cleanups = getattr(self, "_cleanups", None) or []
        self._cleanups = []
        while cleanups:
            fn = cleanups.pop()
            try:
                await invoke(fn)
            except Exception:
                self.log.exception("清理函数执行失败: %r", fn)

    def _scope(self, attr: str, factory: Callable[[], Any]) -> Any:
        value = getattr(self, attr, None)
        if value is None:
            value = factory()
            setattr(self, attr, value)
        return value

    # ==================== 便捷：日志 / 事件 ====================

    @property
    def log(self) -> logging.Logger:
        """本插件专属 logger，名称固定为 ``f"plugin.{self.name}"``。"""
        return logging.getLogger(f"plugin.{self.name}")

    def log_loaded(self) -> None:
        """记录一条「插件 vX.Y.Z 已加载」的标准日志（含描述）。"""
        description = (self.description or "").strip()
        suffix = f" —— {description}" if description else ""
        self.log.info(
            "%s%s v%s 已加载%s%s",
            Color.Green,
            self.name,
            self.version,
            Color.Reset,
            suffix,
        )

    async def publish(self, name: str, data: Any = None, **metadata: Any) -> Event:
        """以本插件为来源发布事件并等待分发完成；返回事件对象。

        Args:
            name: 事件名，约定 ``"{plugin}.{action}"``。
            data: 事件负载。
            **metadata: 附加元数据（不影响事件语义的上下文）。
        """
        return await self.bus.publish(
            Event(name=name, data=data, source=self.name, metadata=metadata)
        )

    def publish_nowait(self, name: str, data: Any = None, **metadata: Any) -> Event:
        """只入队、不等待分发的 :meth:`publish`（队列满时丢弃并告警）。"""
        return self.bus.publish_nowait(
            Event(name=name, data=data, source=self.name, metadata=metadata)
        )

    # ==================== 便捷：权限 ====================
    #
    # 两个层次：
    #   · 原语      has_permission(subject, node, context=...)   —— 主体由调用方给出
    #   · 事件感知  has_permission_for(event, node)             —— 主体由事件解析
    #
    # 节点短名（不含 ":"）自动补上本插件的命名空间："use" → "echo:use"。

    def node(self, path: str) -> str:
        """把权限节点短名补全为 ``<插件 ID>:<路径>``；已含命名空间时原样返回。"""
        return permission_node(self.name, path)

    async def has_permission(
        self,
        subject: str,
        node: str,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> bool:
        """权限检查（原语）。主体与上下文由调用方显式提供。

        Args:
            subject: 权限主体——统一 uid（推荐）或任意后端可识别的字符串。
            node: 权限节点；短名自动加本插件命名空间。
            context: 判定上下文（如 ``{"world": "nether"}``）。
        """
        return await self.permissions.has_permission(
            str(subject), self.node(node), context=dict(context) if context else None
        )

    async def has_any_permission(
        self,
        subject: str,
        nodes: Iterable[str],
        *,
        context: Mapping[str, Any] | None = None,
    ) -> bool:
        """任一节点通过即返回 True（短路）。``nodes`` 为空时返回 False。"""
        for node in nodes:
            if await self.has_permission(subject, node, context=context):
                return True
        return False

    async def has_all_permissions(
        self,
        subject: str,
        nodes: Iterable[str],
        *,
        context: Mapping[str, Any] | None = None,
    ) -> bool:
        """全部节点通过才返回 True（短路）。``nodes`` 为空时返回 True。"""
        for node in nodes:
            if not await self.has_permission(subject, node, context=context):
                return False
        return True

    def translator_for(self, event: Event) -> EventTranslator | None:
        """事件来源对应的权限翻译器（适配器以 ``translator.<source>`` 服务名注册）。"""
        service_name = f"translator.{event.source}"
        translator = self.services.resolve(service_name)
        if translator is None:
            self.log.warning(
                "事件来源 %r 未注册权限翻译器（期望服务 %r）；本次检查拒绝",
                event.source,
                service_name,
            )
        return translator

    def subject_of(self, event: Event) -> tuple[str, dict[str, Any]] | None:
        """事件 → ``(统一 uid, 上下文)``；无法判定主体时返回 ``None``。

        主体经事件来源的翻译器得到 ``(platform, account_id)``，再归到统一 uid。
        同一个人在不同平台的账号因此得到同一个权限主体。上下文里带有
        ``platform`` 与 ``account_id``，需要按平台区分时可用。
        """
        return resolve_subject(
            event, self.services, self._identity, log_missing_translator=self.log
        )

    async def has_permission_for(
        self,
        event: Event,
        node: str,
        *,
        extra_context: Mapping[str, Any] | None = None,
    ) -> bool:
        """**事件感知**的权限检查：主体与上下文从事件解析，``extra_context`` 可覆盖。

        无翻译器或无法判定主体时返回 False（拒绝而不是放行）。
        """
        resolved = self.subject_of(event)
        if resolved is None:
            return False
        subject, context = resolved
        if extra_context:
            context.update(extra_context)
        return await self.has_permission(subject, node, context=context)

    async def has_any_permission_for(
        self,
        event: Event,
        nodes: Iterable[str],
        *,
        extra_context: Mapping[str, Any] | None = None,
    ) -> bool:
        resolved = self.subject_of(event)
        if resolved is None:
            return False
        subject, context = resolved
        if extra_context:
            context.update(extra_context)
        return await self.has_any_permission(subject, nodes, context=context)

    async def has_all_permissions_for(
        self,
        event: Event,
        nodes: Iterable[str],
        *,
        extra_context: Mapping[str, Any] | None = None,
    ) -> bool:
        resolved = self.subject_of(event)
        if resolved is None:
            return False
        subject, context = resolved
        if extra_context:
            context.update(extra_context)
        return await self.has_all_permissions(subject, nodes, context=context)

    async def groups_of(self, subject: str) -> list[str]:
        """主体所属的组；后端不支持时返回空列表。"""
        return await self.permissions.get_groups(str(subject))

    async def meta_of(self, subject: str, key: str) -> str | None:
        """主体的元数据；键不存在时返回 None。"""
        return await self.permissions.get_meta(str(subject), key)

    # ==================== 便捷：服务 ====================

    def get_service(self, name: str) -> Any | None:
        """宽松查询：不存在返回 ``None``。"""
        return self.services.resolve(name)

    def require_service(self, name: str) -> Any:
        """严格查询：不存在抛 :class:`~fcatbot.kernel.services.ServiceNotFound`。"""
        return self.services.require(name)

    async def wait_for_service(self, name: str, *, timeout: float | None = None) -> Any:
        """异步等待服务注册；``timeout`` 为秒，``None`` 表示一直等。"""
        return await self.services.wait_for(name, timeout=timeout)

    # ==================== 便捷：数据目录 ====================

    def get_data_path(self, *parts: str) -> Path:
        """拼出插件数据目录下的路径（只拼接，不创建目录）。"""
        return self.data_dir.joinpath(*parts)

    def ensure_data_dir(self) -> Path:
        """确保数据目录存在并返回它。"""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return self.data_dir

    # ==================== 便捷：统一身份 / 用户数据 ====================

    @property
    def userdata(self) -> ScopedUserData:
        """本插件的用户数据视图（只认自己的命名空间，字段名不带前缀）。"""
        view = getattr(self, "_userdata_view", None)
        if view is None:
            view = ScopedUserData(self._userdata, self.name)
            self._userdata_view = view
        return view

    def uid_of(self, platform: str, account_id: Any, *, nickname: str = "") -> str:
        """``(platform, account_id)`` → 统一 uid（未登记会自动建档）。"""
        return self._identity.ensure(platform, str(account_id), nickname=nickname)

    def uid_of_event(self, event: Event) -> str | None:
        """事件 → 发送者的统一 uid（经翻译器解析；无法判定时返回 ``None``）。"""
        resolved = self.subject_of(event)
        return None if resolved is None else resolved[0]

    def register_merge_strategy(
        self, strategy: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]
    ) -> None:
        """为本插件的用户数据注册账号合并方案。

        ``strategy(target_fields, source_fields) -> merged_fields``；不注册时按
        「同键保留目标、新键迁入」处理。
        """
        self.userdata.set_merge_strategy(strategy)

    # ==================== 可选：WebUI / 健康检查 ====================

    def get_webui(self) -> Any | None:
        """返回要挂载到 WebUI 的页面集合（:class:`fcatbot.webui.contract.WebUIPages`）。

        必须同步且快速；仅在插件启用期间被调用。
        """
        return None

    def health(self) -> MaybeAwaitable[dict[str, Any]]:
        """返回健康状态字典，至少包含 ``{"status": "ok" | "error"}``。"""
        return {"status": "ok"}


# ======================================================================
# 模块级辅助：依赖声明 / 配置解析 / 装配
# ======================================================================


def dependencies_of(obj: type[FcatbotPlugin] | FcatbotPlugin) -> list[str]:
    """读取 ``depends_on`` 并归一为 ID 列表（保持声明顺序、去重）。"""
    raw = getattr(obj, "depends_on", None) or ()
    if isinstance(raw, Mapping):
        names: list[str] = list(raw.keys())
    elif isinstance(raw, str):
        names = [raw]
    else:
        names = [str(name) for name in raw]
    seen: set[str] = set()
    ordered: list[str] = []
    for name in names:
        if name and name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def effective_default_config(cls: type[FcatbotPlugin]) -> dict[str, Any]:
    """插件生效的默认配置（显式 ``default_config``，否则按 ``config_model`` 生成）。"""
    if "default_config" in vars(cls) or cls.config_model is None:
        return dict(getattr(cls, "default_config", None) or {})
    return defaults_from_model(cls.config_model)


def parse_config(plugin: FcatbotPlugin, raw: Mapping[str, Any] | None) -> Any:
    """把 YAML 读到的字典解析成 :attr:`FcatbotPlugin.config`。

    - 声明了 ``config_model``：先补默认值，再 ``model_validate``，失败抛
      :class:`PluginConfigError`（消息里带配置文件位置与逐字段原因）；
    - 否则：返回"默认值 ⊕ 文件值"的普通字典。
    """
    merged = {**effective_default_config(type(plugin)), **dict(raw or {})}
    model = type(plugin).config_model
    if model is None:
        return merged
    try:
        return model.model_validate(merged)
    except ValidationError as exc:
        raise PluginConfigError(plugin.name, exc) from exc


def register_services(plugin: FcatbotPlugin, services: ServiceRegistry) -> int:
    """按 ``provides`` 声明注册服务；返回成功注册的数量。

    同名服务冲突或属性缺失只记日志（该服务跳过），不让单个服务拖垮插件。
    """
    provides = getattr(type(plugin), "provides", None) or {}
    registered = 0
    for svc_name, contract in provides.items():
        try:
            services.register(
                svc_name,
                _resolve_service_instance(plugin, svc_name, contract),
                provider=plugin.name,
            )
            registered += 1
        except Exception:
            plugin.log.exception("注册服务 %r 失败", svc_name)
    return registered


def unregister_services(plugin: FcatbotPlugin, services: ServiceRegistry) -> list[str]:
    """注销插件注册的全部服务，返回被注销的服务名。"""
    return services.unregister_by_provider(plugin.name)


def _resolve_service_instance(
    plugin: FcatbotPlugin, svc_name: str, contract: Any
) -> Any:
    if contract is None:
        return plugin
    if isinstance(contract, str):
        instance = getattr(plugin, contract, None)
        if instance is None:
            raise AttributeError(
                f"provides[{svc_name!r}] 指向的属性 {contract!r} 不存在或为 None"
            )
        return instance
    if isinstance(contract, type):
        instance = contract()
        setattr(plugin, svc_name.rsplit(".", 1)[-1], instance)
        return instance
    return contract


def attach_plugin(
    plugin: FcatbotPlugin, *, bus: EventBus, commands: CommandRegistry
) -> None:
    """装配：订阅 ``@on_event`` 声明的事件、注册 ``@console_command`` 声明的命令。

    重复装配同一实例是空操作。命令名冲突只记日志并跳过该命令。
    """
    if getattr(plugin, "_attached", False):
        return
    subs = plugin._scope("_subscriptions", list)
    for attr_name in dir(type(plugin)):
        func = getattr(type(plugin), attr_name, None)
        if func is None or not has_event_specs(func):
            continue
        bound = getattr(plugin, attr_name)
        for spec in iter_event_specs(func):
            # 每条声明各自包一层，避免同一处理器被多条声明触发时共享状态。
            subs.append(
                bus.subscribe(
                    spec.spec,
                    _make_handler(bound),
                    priority=spec.priority,
                    once=spec.once,
                    filter=spec.filter,
                )
            )
    for spec in scan_plugin_commands(plugin, plugin.name):
        try:
            commands.register(spec)
        except CommandConflict as exc:
            plugin.log.error(
                "命令 %r 与插件 %r 的命令冲突，已跳过", spec.name, exc.existing_plugin
            )
    plugin._commands = commands
    plugin._attached = True


def detach_plugin(plugin: FcatbotPlugin) -> None:
    """拆卸：注销本插件注册的全部命令（事件订阅由 :meth:`FcatbotPlugin.close_scope` 退订）。"""
    commands = getattr(plugin, "_commands", None)
    if commands is not None:
        commands.unregister_by_plugin(plugin.name)
        plugin._commands = None
    plugin._attached = False


def _make_handler(bound: Callable[[Event], Any]) -> Callable[[Event], Any]:
    async def handler(event: Event) -> None:
        await invoke(bound, event)

    return handler


# ======================================================================
# 强类型配置辅助
# ======================================================================


def _format_validation_error(exc: Exception) -> str:
    """把 pydantic ``ValidationError`` 压成逐字段的多行文本。"""
    lines: list[str] = []
    if isinstance(exc, ValidationError):
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", ())) or "<根>"
            lines.append(f"  - {loc}: {err.get('msg', '')}（{err.get('type', '')}）")
        if exc.title and exc.title != "validation":
            lines.append(f"（模型：{exc.title}）")
    else:
        lines.append(f"  - {type(exc).__name__}: {exc}")
    return "\n".join(lines)


class PluginConfigError(RuntimeError):
    """插件配置校验失败——消息里带配置文件位置与逐字段原因。"""

    def __init__(self, plugin_name: str, exc: Exception) -> None:
        self.plugin_name = plugin_name
        self.detail = _format_validation_error(exc)
        super().__init__(
            f"插件 {plugin_name} 配置校验失败，请检查 config/plugins/{plugin_name}.yaml：\n"
            f"{self.detail}"
        )


def _yaml_plain(value: Any) -> Any:
    """把默认值转成可被 ``yaml.safe_load`` 原样读回的纯数据。"""
    from enum import Enum

    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (tuple, set, frozenset)):
        return [_yaml_plain(v) for v in value]
    if isinstance(value, list):
        return [_yaml_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _yaml_plain(v) for k, v in value.items()}
    if isinstance(value, BaseModel):
        return _yaml_plain(value.model_dump(mode="json"))
    return value


def defaults_from_model(model: type[BaseModel]) -> dict[str, Any]:
    """把 pydantic 模型的字段默认值转成可写入 YAML 的 ``default_config`` 字典。

    必填字段不出现（由用户在配置文件里提供）；``config_version`` 是框架内部字段，
    同样不写入。
    """
    defaults: dict[str, Any] = {}
    for name, field in model.model_fields.items():
        if name == "config_version" or field.is_required():
            continue
        defaults[name] = _yaml_plain(field.get_default(call_default_factory=True))
    return defaults
