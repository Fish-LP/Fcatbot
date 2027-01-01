"""插件管理器：发现 → 依赖排序 → 启用 / 停用 / 重载 → 配置热加载。

:class:`PluginManager` 是插件生命周期的**唯一编排者**（取代原先 PluginForge 的
同步状态机 + ``IntegrationLayer`` 的异步装配两层结构）。它只做编排，不实现钩子
语义——钩子的同步 / 异步分发在 :mod:`fcatbot.kernel.hooks`，作用域清理在
:class:`~fcatbot.kernel.plugins.FcatbotPlugin`。

依赖语义
--------
- ``depends_on`` 拓扑排序后按序启用，停用时逆序；
- 缺失依赖 / 依赖失败 / 循环依赖 → 本插件标记失败并记录原因，无关插件不受影响；
- 运行期停用被其他启用中插件依赖的插件会被拒绝（``force=True`` 可强制）。

失败语义
--------
单个插件的任何失败都被隔离：记录到 :meth:`PluginManager.errors`，继续处理其余
插件。启用中途失败会走完整的拆卸（见
:meth:`~fcatbot.kernel.plugins.FcatbotPlugin.close_scope`），不留半启动状态。
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from fcatbot.kernel.hooks import invoke
from fcatbot.kernel.identity import IdentityRegistry, IdentityView
from fcatbot.kernel.ids import InvalidPluginId, validate_plugin_id
from fcatbot.kernel.plugins import (
    FcatbotPlugin,
    attach_plugin,
    dependencies_of,
    effective_default_config,
    parse_config,
    register_services,
    unregister_services,
)

if TYPE_CHECKING:
    from fcatbot.kernel.commands import CommandRegistry
    from fcatbot.kernel.events import EventBus
    from fcatbot.kernel.loader import PluginLoader
    from fcatbot.kernel.permissions import PermissionService
    from fcatbot.kernel.services import ServiceRegistry
    from fcatbot.kernel.userdata import UserDataStore

import yaml

log = logging.getLogger("fcatbot.plugins")

__all__ = [
    "PluginInfo",
    "PluginStatus",
    "PluginManager",
]


class PluginStatus(str, Enum):
    """插件在管理器里的状态。"""

    DISCOVERED = "discovered"  # 已发现，未启用（配置排除或尚未启动）
    ENABLED = "enabled"  # on_enable 成功，正在运行
    FAILED = "failed"  # 启用过程中失败，原因见 PluginInfo.error


@dataclass(frozen=True)
class PluginInfo:
    """某个已发现插件的只读描述（供 ``plugins`` / ``info`` 命令与 WebUI 使用）。"""

    name: str
    version: str
    description: str
    author: str
    dependencies: tuple[str, ...]
    status: PluginStatus
    error: str | None = None
    enabled_in_config: bool = True
    source: Path | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "author": self.author,
            "dependencies": list(self.dependencies),
            "status": self.status.value,
            "error": self.error,
            "enabled_in_config": self.enabled_in_config,
            "source": str(self.source) if self.source else None,
        }


@dataclass
class _Entry:
    """管理器内部跟踪的一个插件。

    ``entry`` 是加载器眼中的源目录 / 文件名（``plugins/<entry>/``），**不等于**插件 ID：
    一个包可以导出多个插件（``adapter/`` → MainChat / NapcatAdapter / TencentAdapter），
    插件 ID 也可以与目录名不同（``Sydney/`` → ``Agent``）。重载与"源码是否消失"都按
    ``entry`` 判断。
    """

    cls: type[FcatbotPlugin] | None
    entry: str | None = None
    status: PluginStatus = PluginStatus.DISCOVERED
    error: str | None = None
    enabled_in_config: bool = True
    source: Path | None = None


class PluginManager:
    """插件生命周期编排器。

    Args:
        loader: 三模式插件加载器（目录 / 单文件 / ZIP）。
        bus / services / commands / permissions / identity / userdata:
            框架级基础设施，启用时注入到每个插件。
        app_config: 应用配置快照；``plugins.enabled`` / ``plugins.disabled`` 决定启动范围。
        data_root: 插件数据目录的根（每个插件得到 ``<data_root>/plugins/<id>``）。
        config_dir: 插件配置文件所在目录（``<config_dir>/plugins/<id>.yaml``）。
        app_version: 宿主版本，用于 ``min_app_version`` 校验；``None`` 表示不校验。
        transports: 已启用的连接件实例（连接件名 → 实例），原样注入到插件。
        debug: 调试模式标记，原样注入到插件。
    """

    def __init__(
        self,
        *,
        loader: "PluginLoader",
        bus: "EventBus",
        services: "ServiceRegistry",
        commands: "CommandRegistry",
        permissions: "PermissionService",
        identity: IdentityRegistry,
        userdata: "UserDataStore",
        app_config: Mapping[str, Any],
        data_root: Path,
        config_dir: Path,
        app_version: str | None = None,
        transports: Mapping[str, Any] | None = None,
        debug: bool = False,
    ) -> None:
        self._loader = loader
        self._bus = bus
        self._services = services
        self._commands = commands
        self._permissions = permissions
        self._identity = identity
        self._userdata = userdata
        self._app_config = dict(app_config)
        self._data_root = Path(data_root)
        self._config_dir = Path(config_dir)
        self._app_version = app_version
        self._transports = dict(transports or {})
        self._debug = bool(debug)

        self._entries: dict[str, _Entry] = {}
        #: 启用中的实例，按启用顺序（停用时逆序遍历）。
        self._running: dict[str, FcatbotPlugin] = {}
        self._order: list[str] = []  # 拓扑序（依赖在前）

    # ------------------------------------------------------------------
    # 基础设施（只读）
    # ------------------------------------------------------------------

    @property
    def bus(self) -> "EventBus":
        return self._bus

    @property
    def services(self) -> "ServiceRegistry":
        return self._services

    @property
    def commands(self) -> "CommandRegistry":
        return self._commands

    @property
    def permissions(self) -> "PermissionService":
        return self._permissions

    @property
    def identity(self) -> IdentityRegistry:
        return self._identity

    @property
    def userdata(self) -> "UserDataStore":
        return self._userdata

    @property
    def app_config(self) -> dict[str, Any]:
        return dict(self._app_config)

    # ------------------------------------------------------------------
    # 配置范围
    # ------------------------------------------------------------------

    @property
    def _plugins_config(self) -> Mapping[str, Any]:
        plugins = self._app_config.get("plugins") or {}
        return plugins if isinstance(plugins, Mapping) else {}

    def _is_enabled_in_config(self, name: str) -> bool:
        """``plugins.enabled`` 白名单 / ``plugins.disabled`` 黑名单。

        白名单缺省**或为空列表**都表示"全部启用"（与插件目录 README 的约定一致：
        `enabled: []` 留空 = 全部）；黑名单总是优先生效。
        """
        enabled = self._plugins_config.get("enabled")
        disabled = self._plugins_config.get("disabled") or ()
        if enabled and name not in enabled:
            return False
        return name not in disabled

    # ------------------------------------------------------------------
    # 发现
    # ------------------------------------------------------------------

    def discover(self, *, strict: bool = False) -> list[type[FcatbotPlugin]]:
        """扫描插件目录并刷新已发现插件表；返回新发现的插件类。

        已在运行中的插件不受影响（不会被重复实例化）。同名插件只保留第一个
        成功加载的源；``name`` 不合法的类记为加载错误。

        Args:
            strict: 为 True 时任一插件加载失败即抛 :class:`PluginLoadErrorGroup`。
        """
        loaded = self._loader.discover(strict=strict)
        result = self._loader.last_result
        for err in result.errors if result else ():
            entry = self._entries.setdefault(err.name, _Entry(cls=None))
            entry.status = PluginStatus.FAILED
            entry.error = str(err)

        classes: list[type[FcatbotPlugin]] = []
        for cls in loaded:
            name = getattr(cls, "name", "")
            try:
                validate_plugin_id(name)
            except InvalidPluginId as exc:
                entry = self._entries.setdefault(str(name), _Entry(cls=None))
                entry.status = PluginStatus.FAILED
                entry.error = str(exc)
                continue
            classes.append(cls)
            if name in self._entries and self._entries[name].cls is not None:
                continue  # 同名：已在运行 / 已发现的优先，不覆盖
            # 加载器以源目录名作为模块名加载，因此模块名的首段就是 entry。
            entry_name = (getattr(cls, "__module__", "") or "").split(".", 1)[0] or None
            self._entries[name] = _Entry(
                cls=cls,
                entry=entry_name,
                source=self._loader.get_source_path(entry_name) if entry_name else None,
                enabled_in_config=self._is_enabled_in_config(name),
            )
        # 源码已消失、且不在运行中的插件从发现表移除
        for name in [
            n
            for n, e in self._entries.items()
            if e.cls is not None
            and n not in self._running
            and (e.entry is None or self._loader.get_source_path(e.entry) is None)
        ]:
            del self._entries[name]
        self._ensure_config_files()
        self._rebuild_order()
        return classes

    def rescan(self) -> dict[str, list[str]]:
        """重新扫描目录：只刷新发现表，不启用任何插件。

        Returns:
            ``{"added": [...], "removed": [...]}``——相对上次扫描新增 / 消失的插件 ID。
        """
        before = set(self._entries)
        self.discover()
        after = set(self._entries)
        return {"added": sorted(after - before), "removed": sorted(before - after)}

    def register(self, cls: type[FcatbotPlugin]) -> None:
        """直接登记一个插件类（不经目录扫描）。

        供嵌入宿主或测试使用：把代码里定义的插件类交给管理器，之后的
        启用 / 停用 / 依赖排序与目录里发现的插件完全一致。ID 不合法或与已登记的
        插件重名时抛 :class:`ValueError`。
        """
        name = getattr(cls, "name", "")
        validate_plugin_id(name)
        if name in self._entries and self._entries[name].cls is not None:
            raise ValueError(f"插件 ID {name!r} 已被登记")
        try:
            source_file = inspect.getsourcefile(cls)
        except TypeError:  # exec / REPL 里定义的类没有源文件
            source_file = None
        self._entries[name] = _Entry(
            cls=cls,
            source=Path(source_file) if source_file else None,
            enabled_in_config=self._is_enabled_in_config(name),
        )
        self._ensure_config_files()
        self._rebuild_order()

    @property
    def discovered(self) -> dict[str, type[FcatbotPlugin]]:
        """已发现的插件类（插件 ID → 类），按 ID 排序。"""
        return {
            name: entry.cls
            for name, entry in sorted(self._entries.items())
            if entry.cls is not None
        }

    def _ensure_config_files(self) -> None:
        """为有默认配置的插件落一份默认 ``config/plugins/<id>.yaml``（已存在则不覆盖）。"""
        config_dir = self._config_dir / "plugins"
        try:
            config_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            log.exception("创建插件配置目录失败: %s", config_dir)
            return
        for name, entry in self._entries.items():
            if entry.cls is None:
                continue
            defaults = effective_default_config(entry.cls)
            if not defaults:
                continue
            path = config_dir / f"{name}.yaml"
            if path.exists():
                continue
            try:
                with open(path, "w", encoding="utf-8") as f:
                    yaml.dump(defaults, f, allow_unicode=True, sort_keys=False)
                log.info("已生成默认配置: %s", path)
            except Exception:
                log.exception("生成默认配置失败: %s", path)

    # ------------------------------------------------------------------
    # 依赖排序
    # ------------------------------------------------------------------

    def _rebuild_order(self) -> None:
        """按 ``depends_on`` 做拓扑排序；结果写入 ``self._order``（依赖在前）。

        循环依赖的成员不进入排序结果，状态标记为失败并记录环路径；依赖了
        这些成员的插件同样标记失败（原因指向未能加载的依赖）。
        """
        names = [n for n, e in self._entries.items() if e.cls is not None]
        graph = {
            n: [d for d in dependencies_of(cls) if d in self._entries]
            for n, e in self._entries.items()
            if (cls := e.cls) is not None
        }

        order: list[str] = []
        state: dict[str, int] = {}  # 0 未访问 / 1 访问中 / 2 完成
        stack: list[str] = []

        def visit(node: str) -> bool:
            """返回 False 表示在本子树里检测到环。"""
            status = state.get(node, 0)
            if status == 2:
                return True
            if status == 1:
                if node in stack:  # 不在栈里说明这个环已经记录过了
                    cycle = stack[stack.index(node) :] + [node]
                    for member in cycle:
                        self._fail(member, f"循环依赖: {' -> '.join(cycle)}")
                return False
            state[node] = 1
            stack.append(node)
            for dep in graph.get(node, ()):
                if not visit(dep):
                    stack.pop()
                    return False
            stack.pop()
            state[node] = 2
            order.append(node)
            return True

        for node in names:
            visit(node)
        self._order = order

        for node in names:
            if node in order or self._entries[node].status is PluginStatus.FAILED:
                continue
            blocked = [d for d in graph[node] if d not in order]
            self._fail(node, f"依赖的插件无法加载: {', '.join(blocked)}")

    def _dependents_of(self, name: str) -> list[str]:
        return [
            other
            for other, entry in self._entries.items()
            if entry.cls is not None and name in dependencies_of(entry.cls)
        ]

    def _fail(self, name: str, message: str) -> None:
        entry = self._entries.get(name)
        if entry is None or entry.error == message:
            return
        entry.status = PluginStatus.FAILED
        entry.error = message
        log.error("插件 %r 加载失败: %s", name, message)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def get(self, name: str) -> FcatbotPlugin | None:
        """按 ID 取启用中的插件实例；未启用返回 ``None``。"""
        return self._running.get(name)

    def enabled(self) -> list[FcatbotPlugin]:
        """全部启用中的插件实例，按启用顺序。"""
        return list(self._running.values())

    def infos(self) -> list[PluginInfo]:
        """全部已发现插件（含失败项）的描述，按 ID 排序。"""
        return [self._info(name) for name in sorted(self._entries)]

    def info(self, name: str) -> PluginInfo | None:
        """某个插件的描述；未发现返回 ``None``。"""
        return self._info(name) if name in self._entries else None

    def _info(self, name: str) -> PluginInfo:
        entry = self._entries[name]
        cls = entry.cls
        return PluginInfo(
            name=name,
            version=str(getattr(cls, "version", "?") or "?") if cls else "?",
            description=str(getattr(cls, "description", "") or "") if cls else "",
            author=str(getattr(cls, "author", "") or "") if cls else "",
            dependencies=tuple(dependencies_of(cls)) if cls else (),
            status=entry.status,
            error=entry.error,
            enabled_in_config=entry.enabled_in_config,
            source=entry.source,
        )

    def errors(self) -> dict[str, str]:
        """当前仍应展示的加载 / 启用错误（插件 ID → 原因）。"""
        return {
            name: entry.error
            for name, entry in sorted(self._entries.items())
            if entry.status is PluginStatus.FAILED and entry.error
        }

    # ------------------------------------------------------------------
    # 批量启停
    # ------------------------------------------------------------------

    async def start_enabled(self) -> list[str]:
        """按拓扑序启用所有"配置允许且依赖可用"的插件。

        Returns:
            启用失败的插件 ID 列表。
        """
        failed: list[str] = []
        for name in self._order:
            entry = self._entries.get(name)
            if entry is None or name in self._running:
                continue
            if not entry.enabled_in_config:
                continue
            if entry.cls is None:
                continue
            blocked = [d for d in dependencies_of(entry.cls) if d in failed]
            if blocked:
                self._fail(name, f"依赖的插件失败: {', '.join(blocked)}")
                failed.append(name)
                continue
            missing = [d for d in dependencies_of(entry.cls) if d not in self._entries]
            if missing:
                self._fail(name, f"缺少依赖: {', '.join(missing)}")
                failed.append(name)
                continue
            ok, _message = await self.enable(name)
            if not ok:
                failed.append(name)
        return failed

    async def stop_all(self) -> list[str]:
        """按启用顺序的逆序停用全部插件。

        Returns:
            ``on_disable`` / ``on_unload`` 抛出异常的插件 ID（拆卸仍已完成）。
        """
        soft_failed: list[str] = []
        for plugin in reversed(self.enabled()):
            if await self._stop(plugin):
                soft_failed.append(plugin.name)
        return soft_failed

    # ------------------------------------------------------------------
    # 单个启停 / 重载
    # ------------------------------------------------------------------

    async def enable(self, name: str) -> tuple[bool, str]:
        """启用一个已发现的插件（每次启用都是全新实例）。

        Returns:
            ``(ok, message)``；``message`` 可直接展示给用户。
        """
        entry = self._entries.get(name)
        if entry is None or entry.cls is None:
            known = (
                "、".join(sorted(n for n, e in self._entries.items() if e.cls))
                or "（无）"
            )
            return (
                False,
                f"未发现插件 '{name}'（注意插件 ID ≠ 目录名）；已发现: {known}",
            )
        if name in self._running:
            return True, f"插件 {name} 已处于启用状态"

        unmet = [d for d in dependencies_of(entry.cls) if self.get(d) is None]
        if unmet:
            return False, f"依赖未满足: 请先启用 {', '.join(unmet)}"

        try:
            self._check_version(entry.cls)
            plugin = entry.cls()
        except Exception as exc:
            self._fail(name, f"{type(exc).__name__}: {exc}")
            return False, f"启用失败: {exc}"

        try:
            await self._start(plugin)
        except Exception as exc:
            log.exception("启用插件 %r 失败", name)
            self._fail(name, f"{type(exc).__name__}: {exc}")
            return False, f"启用失败: {exc}"

        self._running[name] = plugin
        entry.status = PluginStatus.ENABLED
        entry.error = None
        log.info("插件 %r 已启用", name)
        return True, f"插件 {name} 已启用"

    async def disable(self, name: str, *, force: bool = False) -> tuple[bool, str]:
        """停用一个启用中的插件：``on_disable`` → 拆卸 → ``on_unload``。

        Args:
            force: 为 ``True`` 时忽略"仍被其他启用中插件依赖"的检查。
        """
        plugin = self.get(name)
        if plugin is None:
            if name in self._entries:
                return True, f"插件 {name} 未在运行，无需停用"
            return False, f"未发现插件 '{name}'"

        dependents = [d for d in self._dependents_of(name) if self.get(d) is not None]
        if dependents and not force:
            return False, f"插件 {name} 仍被以下插件依赖: {', '.join(dependents)}"

        soft_failed = await self._stop(plugin)
        entry = self._entries[name]
        entry.status = PluginStatus.DISCOVERED
        entry.error = None
        log.info("插件 %r 已停用", name)
        if soft_failed:
            return True, f"插件 {name} 已停用（部分清理钩子抛出异常，详见日志）"
        return True, f"插件 {name} 已停用"

    async def reload(self, name: str) -> tuple[bool, str]:
        """热重载：停用 → 清理模块缓存并重新导入 → 启用。

        重新导入失败时插件保持停用状态并记录错误。
        """
        if self.get(name) is None:
            return False, f"插件 {name} 未在运行，无法重载（请先启用）"
        ok, message = await self.disable(name, force=True)
        if not ok:
            return False, message

        entry = self._entries[name]
        if entry.entry is None:
            return False, f"插件 {name} 不是从目录加载的，无法热重载"
        self._loader.clear_cache(entry.entry)
        try:
            classes = self._loader.load_classes(entry.entry)
        except Exception as exc:
            self._fail(name, f"重新导入失败: {type(exc).__name__}: {exc}")
            return False, f"重载失败（插件已停止）: {exc}"

        # 同一个 entry 可能导出多个插件：只替换本插件对应的类，其余兄弟插件
        # 仍持有旧类对象，由它们各自的 reload 负责。
        cls = next((c for c in classes if getattr(c, "name", None) == name), None)
        if cls is None:
            self._fail(name, "重新导入后源码里不再包含本插件")
            return False, f"重载失败（插件已停止）: 源码里不再包含插件 {name}"
        entry.cls = cls
        entry.source = self._loader.get_source_path(entry.entry)
        entry.status = PluginStatus.DISCOVERED
        entry.error = None
        self._ensure_config_files()
        self._rebuild_order()
        ok, message = await self.enable(name)
        if not ok:
            return False, f"重载失败（插件已停止）: {message}"
        return True, f"插件 {name} 已重载"

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------

    def plugin_config_path(self, name: str) -> Path:
        """插件的配置文件路径（文件未必存在）。"""
        return self._config_dir / "plugins" / f"{name}.yaml"

    def load_plugin_config(self, name: str) -> dict[str, Any]:
        """读取插件的 YAML 配置；文件缺失 / 为空 / 解析失败时返回空字典。"""
        path = self.plugin_config_path(name)
        if not path.exists():
            return {}
        try:
            with open(path, encoding="utf-8") as f:
                data = yaml.safe_load(f)
        except Exception:
            log.exception("读取插件配置失败: %s", path)
            return {}
        return dict(data) if isinstance(data, Mapping) else {}

    async def reload_config(self, name: str) -> tuple[bool, str]:
        """重新读取某个插件的配置文件；插件在运行且配置有变化时调用 ``on_config_changed``。

        新配置校验失败时保留旧配置并返回失败；插件未运行时只返回提示（下次启用时读取）。
        """
        plugin = self.get(name)
        if plugin is None:
            # 未运行的插件无需热加载：配置文件会在下次启用时读取。
            return True, f"插件 {name} 未在运行，新配置将在启用时生效"
        new_raw = self.load_plugin_config(name)
        try:
            new_config = parse_config(plugin, new_raw)
        except Exception as exc:
            return False, f"配置校验失败，已保留旧配置: {exc}"

        old = plugin.config
        if _same_config(old, new_config):
            return True, "配置无变化"
        plugin.config = new_config
        try:
            await invoke(plugin.on_config_changed, old, new_config)
        except Exception:
            log.exception("插件 %r 的 on_config_changed 失败", name)
            return False, "配置已更新，但 on_config_changed 失败: 见日志"
        return True, "配置已重新加载"

    async def refresh_app_config(self, app_config: Mapping[str, Any]) -> None:
        """替换应用配置快照并刷新所有启用中插件的配置视图。"""
        self._app_config = dict(app_config)
        for plugin in self.enabled():
            plugin.app_config = self._app_config
            entry = self._entries.get(plugin.name)
            if entry is not None:
                entry.enabled_in_config = self._is_enabled_in_config(plugin.name)

    # ------------------------------------------------------------------
    # 健康检查
    # ------------------------------------------------------------------

    async def health(self) -> dict[str, dict[str, Any]]:
        """逐个调用启用中插件的 ``health()``（同步或异步）；异常记为 ``error``。"""
        result: dict[str, dict[str, Any]] = {}
        for plugin in self.enabled():
            try:
                value = await invoke(plugin.health)
                result[plugin.name] = (
                    dict(value)
                    if isinstance(value, Mapping)
                    else {"status": str(value)}
                )
            except Exception as exc:
                result[plugin.name] = {"status": "error", "error": str(exc)}
        return result

    # ------------------------------------------------------------------
    # 内部：单个插件的生命周期
    # ------------------------------------------------------------------

    def _check_version(self, cls: type[FcatbotPlugin]) -> None:
        required = getattr(cls, "min_app_version", None)
        if required is None or self._app_version is None:
            return
        from packaging.version import InvalidVersion, Version

        try:
            if Version(self._app_version) < Version(str(required)):
                raise RuntimeError(
                    f"插件要求宿主版本 >= {required}，当前为 {self._app_version}"
                )
        except InvalidVersion as exc:
            raise RuntimeError(f"min_app_version {required!r} 不是合法版本号") from exc

    def _inject(self, plugin: FcatbotPlugin) -> None:
        """把框架级依赖注入插件实例，并把 YAML 配置解析成 :attr:`FcatbotPlugin.config`。"""
        name = plugin.name
        plugin.bus = self._bus
        plugin.services = self._services
        plugin.commands = self._commands
        plugin.permissions = self._permissions
        plugin.identity = IdentityView(self._identity)
        plugin._identity = self._identity
        plugin._userdata = self._userdata
        plugin.app_config = self._app_config
        plugin.config = parse_config(plugin, self.load_plugin_config(name))
        plugin.data_dir = self._data_root / "plugins" / name
        plugin.config_file = self.plugin_config_path(name)
        plugin.transports = dict(self._transports)
        plugin.debug = self._debug

    async def _start(self, plugin: FcatbotPlugin) -> None:
        """注入 → 注册服务 → on_load → 装配 → on_enable。

        ``on_load`` 之后的任一步失败都走完整回滚：拆卸（任务 / 订阅 / 命令 / 清理回调）
        并调用 ``on_unload``；``on_load`` 自身失败则只注销服务。
        """
        self._inject(plugin)
        register_services(plugin, self._services)
        try:
            await self._hook(plugin, "on_load", strict=True)
            attach_plugin(plugin, bus=self._bus, commands=self._commands)
            await self._hook(plugin, "on_enable", strict=True)
        except Exception:
            # on_load 已成功的资源由对偶的 on_unload 释放；清理钩子失败不掩盖原始异常。
            await self._teardown(plugin)
            await self._hook(plugin, "on_unload", strict=False)
            raise
        plugin._enabled = True

    async def _stop(self, plugin: FcatbotPlugin) -> bool:
        """``on_disable`` → 拆卸 → ``on_unload`` → 注销服务。

        清理钩子的异常只记录不中断；返回是否有钩子抛出异常。
        """
        self._running.pop(plugin.name, None)
        soft_failed = not await self._hook(plugin, "on_disable", strict=False)
        plugin._enabled = False
        await self._teardown(plugin)
        soft_failed |= not await self._hook(plugin, "on_unload", strict=False)
        return soft_failed

    async def _teardown(self, plugin: FcatbotPlugin) -> None:
        """拆卸：取消任务 → 退订 → 注销命令 → 清理回调 → 注销服务。"""
        try:
            await plugin.close_scope()
        except Exception:
            log.exception("插件 %r 关闭作用域失败", plugin.name)
        unregister_services(plugin, self._services)

    async def _hook(self, plugin: FcatbotPlugin, hook: str, *, strict: bool) -> bool:
        """调用一个生命周期钩子（同步或异步）。

        Args:
            strict: 为 True 时异常向上抛（调用方负责回滚）；为 False 时只记录并返回 False。
        """
        try:
            await invoke(getattr(plugin, hook))
        except Exception:
            log.exception("插件 %r 的 %s() 失败", plugin.name, hook)
            if strict:
                raise
            return False
        return True


def _same_config(old: Any, new: Any) -> bool:
    """比较两份配置是否等价（pydantic 模型按 dump 后比较）。"""
    if type(old) is not type(new):
        return False
    if isinstance(new, Mapping):
        return dict(old) == dict(new)
    dump = getattr(new, "model_dump", None)
    if callable(dump):
        return dump() == old.model_dump()
    return old == new
