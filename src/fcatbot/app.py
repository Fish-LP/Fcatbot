"""Fcatbot 宿主应用: 装配、启动、停止与 CLI 入口。

- ``FcatbotApp`` 负责基础设施装配（总线 / 权限 / 服务 / 命令 / 身份 / 插件 / 前端）；
- :meth:`FcatbotApp.start` / :meth:`FcatbotApp.stop` 是无头的启动 / 停止入口
  （测试与嵌入场景直接调用）；:meth:`FcatbotApp.run` 在此之上叠加控制台；
- ``main()`` 为 CLI 入口（``pyproject`` 的 ``fcatbot`` 脚本指向 ``fcatbot.app:main``）。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any, TypedDict

import yaml

from fcatbot import __version__
from fcatbot.adapter.spec import UNKNOWN_PLATFORM, TransportSpec
from fcatbot.adapter.transports import (
    ForwardWebSocketTransport,
    HttpTransport,
    Transport,
)
from fcatbot.builtin import AdminCommands
from fcatbot.frontend.console import ConsoleApp, console_print
from fcatbot.kernel.commands import CommandContext, CommandRegistry

# Event 同时作为 ``fcatbot.app.Event`` 对外可见（宿主模块沿用旧引用习惯）
from fcatbot.kernel.events import Event, EventBus, Subscription
from fcatbot.kernel.identity import IdentityRegistry, resolve_subject
from fcatbot.kernel.ids import CORE
from fcatbot.kernel.loader import PluginLoader
from fcatbot.kernel.manager import PluginManager
from fcatbot.kernel.permissions import (
    AllowAllPermissionService,
    LuckPermsAdapter,
    NullPermissionService,
    PermissionService,
)
from fcatbot.kernel.router import CommandRouter
from fcatbot.kernel.services import ServiceRegistry
from fcatbot.kernel.userdata import UserDataStore
from fcatbot.utils import LogConfig, setup_logging, shutdown_logging
from fcatbot.webui.server import WebUI

log = logging.getLogger("fcatbot")

DEFAULT_APP_CONFIG: dict[str, Any] = {
    "default_language": "zh-CN",
    "console": {
        "prefix": "/",
        "allow_without_prefix": True,
    },
    "plugins": {
        "dirs": ["plugins"],
        # 可选白名单 / 黑名单（插件 ID 列表）。两者都缺省时启用全部已发现的插件；
        # 要"只启用部分"请显式写 enabled: [a, b]，要"排除个别"请写 disabled: [c]。
        "data_dir": "data",
    },
    "permissions": {
        "backend": "luckperms",  # allow_all | null | luckperms
        "data_dir": "data/permissions",
        "default_group": "default",
        "console_user": "console",
    },
    "transport": {
        # 新结构: 连接件实例列表（每一项自带 name / platform / mode）。
        # 为空且未配置旧字段时等价于旧 mode=none（不启用任何连接件）。
        # 示例:
        #   connections:
        #     - name: napcat-main
        #       platform: napcat
        #       mode: forward_ws
        #       enabled: true
        #       forward_ws:
        #         url: "ws://127.0.0.1:3001"
        "connections": [],
        # 以下为旧字段，保留用于向后兼容读取（有 connections 时被忽略）。
        "mode": "none",  # none | forward_ws | http
        "forward_ws": {
            "url": "",
            "token": "",
            "token_type": "Bearer",
            "reconnect": True,
            "reconnect_delay": 1.0,
            "max_reconnect_delay": 30.0,
            "heartbeat": 30.0,
        },
        "http": {
            "host": "127.0.0.1",
            "port": 8080,
            "path": "/",
            "api_base_url": "",
            "token": "",
            "token_type": "Bearer",
        },
    },
    "webui": {
        "enabled": True,
        "host": "127.0.0.1",
        "port": 8765,
        "password": "",  # 留空 → 启动时随机生成并打到本地控制台
        "auth_enabled": True,
        "secret_key": "",  # 留空 → 每次启动随机
        "session_ttl": 7 * 24 * 3600,
        "cookie_secure": False,
    },
}


def _cause_chain(exc: BaseException) -> list[BaseException]:
    """沿 ``__cause__`` / ``__context__`` 收集整条异常链（去环）。"""
    out: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        out.append(cur)
        cur = cur.__cause__ or cur.__context__
    return out


def describe_error(err: BaseException) -> str:
    """把插件加载 / 装配失败渲染成多行的、可行动的说明。

    第一行是异常本身；后面按异常链给出针对原因的提示：
    ``ModuleNotFoundError`` → 区分第三方依赖与本地模块；``SyntaxError`` → 精确到文件与行号。
    """
    lines = [f"{err}"]
    hints: list[str] = []
    seen: set[str] = set()
    for exc in _cause_chain(err):
        if isinstance(exc, ModuleNotFoundError) and getattr(exc, "name", None):
            if exc.name:
                top = exc.name.split(".", 1)[0]
            else:
                top = "未知模块"
            hint = (
                f"缺少模块 {exc.name!r}：若是第三方库，先安装它（python -m pip install {top}）；"
                f"若是你自己的插件包 / 模块，检查目录名与 import 路径是否一致"
            )
        elif isinstance(exc, SyntaxError) and getattr(exc, "filename", None):
            hint = f"语法错误：{exc.filename}:{exc.lineno}: {exc.msg}"
        else:
            continue
        if hint not in seen:
            seen.add(hint)
            hints.append(hint)
    for hint in hints:
        lines.append(f"  ↳ {hint}")
    return "\n".join(lines)


def _opt_str(value: Any) -> str | None:
    """配置值 → 去空字符串: ``null`` / 空串 / 纯空白 → ``None``。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _opt_float(value: Any) -> float | None:
    """配置值 → 可选浮点数: ``null`` → ``None``。"""
    if value is None:
        return None
    return float(value)


class FcatbotApp:
    def __init__(
        self,
        config_path: Path,
        plugin_dirs: list[Path] | None = None,
        *,
        debug: bool = False,
    ):
        self._config_path = Path(config_path)
        self._debug = bool(debug)
        if debug:
            logging.getLogger().setLevel(logging.DEBUG)
        self._ensure_app_config()
        self._app_config = self._load_app_config()
        self._plugin_dirs = self._resolve_plugin_dirs(plugin_dirs)

        # 基础设施
        self._bus = EventBus(slow_handler_warn=1, debug=self._debug)
        self._permissions = self._build_permissions()
        self._services = ServiceRegistry()
        self._commands = CommandRegistry()
        # 统一身份 / 用户数据（框架级基础设施）：多平台账号 → 一个 uid，
        # 用户维度数据与权限都挂在 uid 上；账号合并由 AccountLink 插件驱动。
        plugins_cfg = dict(self._app_config.get("plugins") or {})
        data_root = Path(plugins_cfg.get("data_dir") or "data")
        self._identity = IdentityRegistry(data_root / "identity.json")
        self._userdata = UserDataStore(data_root / "userdata.json")
        self._services.register(
            "user.identity", self._identity, provider=CORE, force=True
        )
        self._services.register("user.data", self._userdata, provider=CORE, force=True)
        self._transports: dict[str, tuple[TransportSpec, Transport]] = (
            self._build_transports()
        )
        self._webui: WebUI | None = None
        self._webui_config = self._build_webui_config()

        self._loader = PluginLoader(self._plugin_dirs)
        self._plugins = PluginManager(
            loader=self._loader,
            bus=self._bus,
            services=self._services,
            commands=self._commands,
            permissions=self._permissions,
            identity=self._identity,
            userdata=self._userdata,
            app_config=self._app_config,
            data_root=data_root,
            config_dir=self._config_path.parent,
            app_version=__version__,
            transports=self.transports,
            debug=self._debug,
        )
        self._admin = AdminCommands(self)
        _console_cfg = self._app_config.get("console") or {}
        self._command_router = CommandRouter(
            self._commands,
            is_allowed=self._is_command_allowed,
            prefix=str(
                _console_cfg.get("prefix") or DEFAULT_APP_CONFIG["console"]["prefix"]
            ).strip(),
            allow_without_prefix=bool(
                _console_cfg.get("allow_without_prefix")
                or DEFAULT_APP_CONFIG["console"]["allow_without_prefix"]
            ),
        )
        self._command_sub: Subscription | None = None
        self._identity_sub: Subscription | None = None

        self._console: ConsoleApp | None = None
        self._stop_event = asyncio.Event()
        self._cleaned = False
        # 运行时装卸保护：WebUI 按钮 / 命令可能并发触发。
        # asyncio.Lock 延迟到运行中的事件循环内创建（见 _get_runtime_lock）。
        self._runtime_lock: asyncio.Lock | None = None

    def _load_app_config(self) -> dict:
        """读取 ``config/app.yaml``（缺失 / 解析失败时返回空 dict，不阻断启动）。"""
        try:
            with open(self._config_path, encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except FileNotFoundError:
            log.warning("配置文件不存在，使用内置默认值: %s", self._config_path)
            return {}
        except Exception:
            log.exception("读取配置失败，使用内置默认值: %s", self._config_path)
            return {}

    def rescan_plugins(self) -> dict[str, list[str]]:
        """重新扫描插件目录，只刷新发现表，不启用任何插件。

        Returns:
            ``{"added": [...], "removed": [...]}``——相对上次扫描新增 / 消失的插件 ID。
        """
        return self._plugins.rescan()

    def _ensure_app_config(self) -> None:
        """配置文件缺失时落一份带默认值的 ``config/app.yaml``。

        - 已存在则**绝不覆盖**，避免抹掉用户改动；
        - 落盘失败只记日志，由 ``_load_app_config`` 回退到代码内默认值，
          不阻断启动。
        """
        if self._config_path.exists():
            return
        try:
            self._config_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._config_path, "w", encoding="utf-8") as f:
                yaml.dump(DEFAULT_APP_CONFIG, f, allow_unicode=True, sort_keys=False)
            log.info("已生成默认配置文件: %s", self._config_path)
        except Exception:
            log.exception(
                "生成默认配置文件失败，将使用内置默认值: %s", self._config_path
            )

    def _resolve_plugin_dirs(self, plugin_dirs: list[Path] | None) -> list[Path]:
        """插件目录: 显式入参优先，否则读 ``config/app.yaml → plugins.dirs``。

        ``plugins.dirs`` 缺省为 ``["plugins"]``；接受字符串（单个）或列表。
        """
        if plugin_dirs is None:
            raw = (self._app_config.get("plugins") or {}).get("dirs")
            if raw is None:
                raw = ["plugins"]
            elif isinstance(raw, (str, Path)):
                raw = [raw]
            plugin_dirs = [Path(str(d)) for d in raw]
        return [Path(d) for d in plugin_dirs]

    def _build_webui_config(self) -> dict:
        """按 ``config/app.yaml`` 的 ``webui`` 段读取 WebUI 输入参数。

        - ``enabled``（默认 ``True``）: 是否启动 Web 管理界面；
        - ``host``（默认 ``127.0.0.1``）/ ``port``（默认 ``8765``）；
        - ``password``: 访问密码；留空 / ``null`` → 启动时随机生成 12 位，
          并在 WebUI 启动前打印到本地可信控制台（不走日志，避免被广播）；
        - ``secret_key``: 会话签名密钥（留空 → 每次启动随机，重启后旧会话失效）；
        - ``session_ttl``（默认 7 天，秒）；
        - ``cookie_secure``（默认 ``False``；置于 HTTPS 反向代理后应置 ``True``）。
        """
        cfg = self._app_config.get("webui") or {}
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "host": str(cfg.get("host") or "127.0.0.1"),
            "port": int(cfg.get("port", 8765)),
            "password": _opt_str(cfg.get("password")),
            "auth_enabled": bool(cfg.get("auth_enabled", True)),
            "secret_key": _opt_str(cfg.get("secret_key")),
            "session_ttl": int(cfg.get("session_ttl", 7 * 24 * 3600)),
            "cookie_secure": bool(cfg.get("cookie_secure", False)),
        }

    def _build_permissions(self) -> PermissionService:
        """按 ``config/app.yaml`` 的 ``permissions`` 段构建权限后端。

        backend 取值:
        - ``allow_all``（默认）: 开发模式，全部放行；
        - ``null``: 全部拒绝；
        - ``luckperms``: 接入 luckperms-python（组继承 / 通配符 / 上下文 / 临时权限）。

        luckperms 附加选项: ``data_dir``（默认 ``data/permissions``）、
        ``default_group``（游客兜底组，默认 ``default``）。
        """
        cfg = self._app_config.get("permissions") or {}
        backend = str(cfg.get("backend") or "allow_all").strip().lower()

        if backend == "luckperms":
            data_dir = Path(str(cfg.get("data_dir") or "data/permissions"))
            default_group = cfg.get("default_group") or "default"
            console_user = cfg.get("console_user", "console")
            if console_user is not None:
                console_user = str(console_user).strip() or None
            log.info(
                "权限后端: luckperms（data_dir=%s, default_group=%s, console_user=%s）",
                data_dir,
                default_group,
                console_user,
            )
            return LuckPermsAdapter(
                data_dir, default_group=default_group, console_user=console_user
            )
        if backend == "null":
            log.info("权限后端: null（全部拒绝）")
            return NullPermissionService()
        if backend != "allow_all":
            log.warning("未知权限后端 '%s'，已回退 allow_all", backend)
        log.info("权限后端: allow_all（开发模式；生产环境请使用 luckperms）")
        return AllowAllPermissionService()

    def _build_transports(self) -> dict[str, tuple[TransportSpec, Transport]]:
        """按 ``config/app.yaml`` 的 ``transport`` 段构建所有启用的连接件实例。

        优先读取 ``transport.connections``（每项是一个连接件实例，自带
        ``name`` / ``platform`` / ``mode`` / ``enabled``）；若该列表为空或缺失，
        则回退到旧 ``transport.mode`` 单实例逻辑，实例名固定为 ``"default"``、
        platform 为 ``"unknown"``，行为与改造前一致。

        单个实例解析 / 构建失败只跳过该项，不影响其他实例。
        """
        cfg = self._app_config.get("transport") or {}
        connections = cfg.get("connections")

        if not connections:
            legacy = self._build_legacy_transport()
            return {"default": legacy} if legacy else {}

        if cfg.get("mode") not in (None, "", "none"):
            log.warning(
                "检测到 transport.connections 与旧字段 transport.mode 同时存在，"
                "已忽略旧字段（以 connections 为准）"
            )

        result: dict[str, tuple[TransportSpec, Transport]] = {}
        for raw in connections:
            spec = self._parse_transport_spec(raw)
            if spec is None:
                continue
            if not spec.enabled:
                log.info("连接件 '%s' 已禁用（enabled=false），跳过", spec.name)
                continue
            if spec.name in result:
                # 显式报错并跳过，避免两个平台共用实例名导致事件元数据串味。
                log.error("连接件实例名冲突 '%s'，已跳过该重复项", spec.name)
                continue
            transport = self._instantiate_transport(spec)
            if transport is not None:
                result[spec.name] = (spec, transport)
        return result

    def _parse_transport_spec(self, raw: Any) -> TransportSpec | None:
        """校验并解析单个连接件实例配置；非法时返回 ``None``（记录错误）。"""
        if not isinstance(raw, dict):
            log.error("连接件配置项应为映射，实际为 %s，已跳过", type(raw).__name__)
            return None

        name = _opt_str(raw.get("name"))
        if not name:
            log.error("连接件配置缺少 name，已跳过")
            return None

        mode = str(raw.get("mode") or "none").strip().lower()
        if mode in ("", "none", "off", "disabled"):
            log.warning("连接件 '%s' 的 mode=%r 无效，已跳过", name, mode)
            return None
        if mode in ("ws", "forward_websocket"):
            mode = "forward_ws"

        platform = _opt_str(raw.get("platform")) or UNKNOWN_PLATFORM
        enabled = bool(raw.get("enabled", True))
        options = dict(raw.get(mode) or {})
        return TransportSpec(
            name=name,
            platform=platform,
            mode=mode,
            enabled=enabled,
            options=options,
        )

    def _instantiate_transport(self, spec: TransportSpec) -> Transport | None:
        """按 ``spec.mode`` 把 :class:`TransportSpec` 实例化为连接件对象。"""

        class _CommonKwargs(TypedDict):
            name: str
            platform: str

        common: _CommonKwargs = {"name": spec.name, "platform": spec.platform}

        if spec.mode == "forward_ws":
            opts = spec.options
            url = _opt_str(opts.get("url"))
            if not url:
                log.error("连接件 '%s' (forward_ws) 缺少 url，已跳过", spec.name)
                return None
            transport = ForwardWebSocketTransport(
                self._bus,
                url,
                token=_opt_str(opts.get("token")),
                token_type=_opt_str(opts.get("token_type")),
                headers=opts.get("headers") or None,
                reconnect=bool(opts.get("reconnect", True)),
                reconnect_delay=float(opts.get("reconnect_delay", 1.0)),
                max_reconnect_delay=float(opts.get("max_reconnect_delay", 30.0)),
                heartbeat=_opt_float(opts.get("heartbeat", 30.0)),
                **common,
            )
            log.info("连接件 '%s' (%s): forward_ws → %s", spec.name, spec.platform, url)
            return transport

        if spec.mode == "http":
            opts = spec.options
            transport = HttpTransport(
                self._bus,
                host=str(opts.get("host") or "127.0.0.1"),
                port=int(opts.get("port", 8080)),
                path=str(opts.get("path") or "/"),
                api_base_url=_opt_str(opts.get("api_base_url")),
                token=_opt_str(opts.get("token")),
                token_type=_opt_str(opts.get("token_type")),
                headers=opts.get("headers") or None,
                **common,
            )
            log.info(
                "连接件 '%s' (%s): http 监听 %s",
                spec.name,
                spec.platform,
                transport.url,
            )
            return transport

        log.warning("连接件 '%s' 使用未知 mode '%s'，已跳过", spec.name, spec.mode)
        return None

    def _build_legacy_transport(
        self,
    ) -> tuple[TransportSpec, Transport] | None:
        """旧配置回退: 按 ``transport.mode`` 构建单实例（名 ``default``）。

        输入参数（``transport.mode`` 选择形态，其余为对应形态的参数）:

        - ``none``: 不启用；
        - ``forward_ws``: 正向 WebSocket 客户端，参数见 ``transport.forward_ws``
          （``url`` 必填；``token`` / ``headers`` / ``reconnect`` /
          ``reconnect_delay`` / ``max_reconnect_delay`` / ``heartbeat`` 可选）；
        - ``http``: HTTP 回调服务器，参数见 ``transport.http``
          （``host`` / ``port`` / ``path`` / ``api_base_url`` / ``token`` / ``headers``）。
        """
        cfg = self._app_config.get("transport") or {}
        mode = str(cfg.get("mode") or "none").strip().lower()

        if mode in ("", "none", "off", "disabled"):
            log.info("连接件: none（未启用）")
            return None

        if mode in ("forward_ws", "ws", "forward_websocket"):
            spec = TransportSpec(
                name="default",
                platform=UNKNOWN_PLATFORM,
                mode="forward_ws",
                options=dict(cfg.get("forward_ws") or {}),
            )
            transport = self._instantiate_transport(spec)
            return (spec, transport) if transport is not None else None

        if mode == "http":
            spec = TransportSpec(
                name="default",
                platform=UNKNOWN_PLATFORM,
                mode="http",
                options=dict(cfg.get("http") or {}),
            )
            transport = self._instantiate_transport(spec)
            return (spec, transport) if transport is not None else None

        log.warning("未知连接件 mode '%s'，已跳过", mode)
        return None

    async def _track_identity(self, event: Event) -> None:
        """任何平台消息事件都经其翻译器解析出账号并归档到统一身份（低优先级、永不抛出）。"""
        try:
            resolve_subject(event, self._services, self._identity)
        except Exception:
            log.debug("身份登记失败", exc_info=True)

    # ==================== 只读属性 ====================

    @property
    def plugins(self) -> PluginManager:
        """插件管理器（发现 / 启停 / 重载 / 配置）。"""
        return self._plugins

    @property
    def discovered_plugins(self) -> dict[str, type]:
        """已发现的插件（插件 ID → 插件类）。

        插件 ID 取自插件类声明的 ``name``，与插件**目录名**无关。
        """
        return self._plugins.discovered

    @property
    def bus(self) -> EventBus:
        """事件总线。"""
        return self._bus

    @property
    def services(self) -> ServiceRegistry:
        """服务注册表。"""
        return self._services

    @property
    def commands(self) -> CommandRegistry:
        """命令注册表。"""
        return self._commands

    @property
    def permissions(self) -> PermissionService:
        """权限服务。"""
        return self._permissions

    @property
    def identity(self) -> IdentityRegistry:
        """统一身份注册表（框架级；插件侧请用 ``FcatbotPlugin.identity``）。"""
        return self._identity

    @property
    def userdata(self) -> UserDataStore:
        """用户数据仓库（框架级；插件侧请用 ``FcatbotPlugin.userdata``）。"""
        return self._userdata

    @property
    def config_path(self) -> Path:
        """应用配置文件路径。"""
        return self._config_path

    @property
    def transport(self) -> Transport | None:
        """旧 API: 主连接件实例（未启用时为 ``None``）。

        优先返回名为 ``"default"`` 的实例（旧单连接件配置即此名）；
        若不存在则返回首个已启用的连接件，便于旧插件仍能拿到「主」连接件。
        """
        entry = self._transports.get("default")
        if entry is not None:
            return entry[1]
        for _, transport in self._transports.values():
            return transport
        return None

    @property
    def transports(self) -> dict[str, Transport]:
        """全部已启用的连接件实例（实例名 → 连接件）。"""
        return {name: transport for name, (_, transport) in self._transports.items()}

    @property
    def transport_specs(self) -> dict[str, TransportSpec]:
        """全部已启用的连接件描述（实例名 → :class:`TransportSpec`）。"""
        return {name: spec for name, (spec, _) in self._transports.items()}

    # ==================== 运行时启用 / 停用 / 重载 ====================
    #
    # 前端（WebUI）与命令统一走这三个入口。所有入口串行化，避免按钮与命令行
    # 并发触发同名操作时管理器收到交错的生命周期。

    def _get_runtime_lock(self) -> asyncio.Lock:
        """延迟创建运行时锁（``asyncio.Lock`` 需在运行中的事件循环内创建）。"""
        if self._runtime_lock is None:
            self._runtime_lock = asyncio.Lock()
        return self._runtime_lock

    async def enable_plugin(self, name: str) -> tuple[bool, str]:
        """运行时启用插件。参见 :meth:`fcatbot.kernel.manager.PluginManager.enable`。"""
        async with self._get_runtime_lock():
            return await self._plugins.enable(name)

    async def disable_plugin(
        self, name: str, *, force: bool = False
    ) -> tuple[bool, str]:
        """运行时停用插件。参见 :meth:`fcatbot.kernel.manager.PluginManager.disable`。"""
        async with self._get_runtime_lock():
            return await self._plugins.disable(name, force=force)

    async def reload_plugin(self, name: str) -> tuple[bool, str]:
        """运行时热重载插件。参见 :meth:`fcatbot.kernel.manager.PluginManager.reload`。"""
        async with self._get_runtime_lock():
            return await self._plugins.reload(name)

    async def reload_config(self) -> list[str]:
        """重新读取 ``config/app.yaml`` 与所有启用中插件的配置。

        插件配置有变化时调用其 ``on_config_changed``。

        Returns:
            配置校验失败或 ``on_config_changed`` 抛出异常的插件 ID。
        """
        async with self._get_runtime_lock():
            self._app_config = self._load_app_config()
            await self._plugins.refresh_app_config(self._app_config)
            failed: list[str] = []
            for plugin in self._plugins.enabled():
                ok, _message = await self._plugins.reload_config(plugin.name)
                if not ok:
                    failed.append(plugin.name)
            return failed

    async def reload_plugin_config(self, name: str) -> tuple[bool, str]:
        """重新读取单个启用中插件的配置（WebUI 保存配置后调用）。"""
        async with self._get_runtime_lock():
            return await self._plugins.reload_config(name)

    # ==================== 启动 / 停止 ====================

    async def start(self) -> None:
        """启动宿主：总线 → 内置命令 → 身份登记 → 发现并启用插件 → 连接件 → WebUI。

        ``run()`` = ``start()`` + 等待停止信号 + ``stop()``。无头场景（测试、嵌入）
        直接 ``await app.start()`` 即可，不需要控制台。
        """
        log.info("Fcatbot starting ...")
        for plugin_dir in self._plugin_dirs:
            path = Path(plugin_dir)
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError:
                log.exception("创建插件目录失败: %s", path)
        log.info("Plugin dirs: %s", self._plugin_dirs)

        self._bus.start()
        self._admin.register()
        # 控制台命令事件（前缀命令）与统一身份被动登记。
        self._command_sub = self._bus.subscribe(
            "console.command", self._dispatch_console_command, priority=100
        )
        self._identity_sub = self._bus.subscribe(
            "*.message.*", self._track_identity, priority=5
        )

        # ---- 插件发现与启用 ----
        self._plugins.discover()
        if self._loader.last_result and self._loader.last_result.errors:
            for err in self._loader.last_result.errors:
                log.error("%s", describe_error(err))
            if not self._plugins.discovered:
                log.error(
                    "所有插件都加载失败，宿主将以无插件状态继续运行；"
                    "请检查上面的错误日志"
                )
        if not self._plugins.discovered:
            log.warning("No plugins discovered in %s", self._plugin_dirs)

        try:
            await asyncio.wait_for(self._plugins.start_enabled(), timeout=30)
        except TimeoutError:
            log.error("插件启用超过 30s 未完成，继续启动（可能部分插件未启用）")

        log.info(
            "Registered services: %s", [s.name for s in self._services.list_services()]
        )
        log.info(
            "Registered commands: %s", [s.name for s in self._commands.all_roots()]
        )

        # ---- 连接件：此时适配器插件已订阅 raw.*，可以安全建立连接 ----
        self._transport_tasks = [
            asyncio.create_task(
                self._run_transport(name, transport), name=f"transport:{name}"
            )
            for name, transport in self.transports.items()
        ]

        if self._webui_config.get("enabled"):
            await self._start_webui()
        log.info("Fcatbot started. Type 'help' for available commands.")

    async def run(self) -> None:
        """启动宿主、运行控制台直到停止信号，然后停止。CLI 入口调用此方法。"""
        self._console = ConsoleApp(
            self._bus, self._request_shutdown, commands=self._commands
        )
        console_task: asyncio.Task | None = asyncio.create_task(
            self._console.run(), name="console"
        )
        self._transport_tasks = []
        try:
            await self.start()
            await self._stop_event.wait()
        finally:
            if self._console is not None:
                self._console.stop()
            if console_task is not None:
                try:
                    await asyncio.wait_for(console_task, timeout=5)
                except TimeoutError:
                    log.warning("控制台未能优雅退出，强制取消")
                    console_task.cancel()
                    try:
                        await console_task
                    except asyncio.CancelledError:
                        pass
                except asyncio.CancelledError:
                    pass
                except Exception:
                    log.exception("Console task cleanup failed")
            await self.stop()

    async def stop(self) -> None:
        """停止宿主：WebUI → 内置命令 → 插件（逆序）→ 连接件 → 总线 → 身份落盘。

        幂等；每一步的异常都被隔离记录。``run()`` 结束时自动调用。
        """
        if self._cleaned:
            return
        self._cleaned = True
        log.info("Cleaning up ...")

        if self._webui is not None:
            try:
                await self._webui.stop()
            except Exception:
                log.exception("webui.stop failed")
            self._webui = None

        for sub in (self._command_sub, self._identity_sub):
            if sub is not None:
                self._bus.unsubscribe(sub)
        self._command_sub = None
        self._identity_sub = None

        try:
            self._admin.unregister()
        except Exception:
            log.exception("admin.unregister failed")

        try:
            await self._plugins.stop_all()
        except Exception:
            log.exception("stop_all failed")

        for task in getattr(self, "_transport_tasks", ()):
            task.cancel()
        tasks = list(getattr(self, "_transport_tasks", ()))
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for name, result in zip(self.transports, results):
                if isinstance(result, Exception):
                    log.error("连接件任务退出异常: %s", name, exc_info=result)
        self._transport_tasks = []
        for name, (_, transport) in self._transports.items():
            try:
                await transport.stop()
            except Exception:
                log.exception("连接件 %r 停止失败", name)
        self._transports = {}

        try:
            await self._bus.close()
        except Exception:
            log.exception("bus.close failed")

        # 统一身份 / 用户数据落盘（登记是增量的，这里兜底刷盘）
        try:
            self._identity.save()
            self._userdata.save()
        except Exception:
            log.exception("identity/userdata save failed")

        log.info("Cleanup complete")

    async def _start_webui(self) -> None:
        """启动 WebUI（可选）。

        - 找宿主日志的 console handler 作为 WebUI 日志模板；找不到就传 ``None``，
          由 WebUI 自造一个默认 formatter；
        - 任何失败只记录日志，不影响主流程；``self._webui`` 会保持 ``None``。
        """
        console_handler: logging.Handler | None = None
        for handler in logging.getLogger().handlers:
            if isinstance(handler, logging.StreamHandler) and not isinstance(
                handler, logging.FileHandler
            ):
                console_handler = handler
                break

        try:
            self._webui = WebUI(
                self,
                host=self._webui_config["host"],
                port=self._webui_config["port"],
                password=self._webui_config["password"],
                auth_enabled=self._webui_config["auth_enabled"],
                secret_key=self._webui_config["secret_key"],
                session_ttl=self._webui_config["session_ttl"],
                cookie_secure=self._webui_config["cookie_secure"],
                log_handler=console_handler,
                access_log_level=logging.WARN,
            )
            # 在 WebUI 启动**之前**打印（可能自动生成的）访问密码到本地可信控制台。
            # 必须走 console_print 直写终端而非 logging：WebUI 的日志处理器会把
            # 日志广播给所有 WebSocket 客户端，密码进入日志即等于泄露。
            self._webui.report_access_password()
            await self._webui.start()
        except Exception:
            log.exception("WebUI 启动失败")
            self._webui = None

    def _request_shutdown(self) -> None:
        self._stop_event.set()

    async def _dispatch_console_command(self, event: Event) -> None:
        # 命令来源的权限主体与插件侧 has_permission_for 保持一致：能经翻译器解析出
        # 账号的事件用统一 uid；解析不出（控制台 / 无翻译器）时退回 metadata 里的 user_id。
        user_id = event.metadata.get("user_id")
        try:
            resolved = resolve_subject(event, self._services, self._identity)
        except Exception:
            resolved = None
        if resolved is not None:
            user_id = resolved[0]
        context = CommandContext(
            source=str(event.source or ""),
            user_id=str(user_id) if user_id is not None else None,
            group_id=(
                str(event.metadata["group_id"])
                if event.metadata.get("group_id") is not None
                else None
            ),
            metadata=dict(event.metadata),
        )
        result = await self._command_router.handle(str(event.data), context=context)
        if result is None:
            return
        event.cancel()
        if result:
            console_print(str(result))

    async def _is_command_allowed(self, context: CommandContext, node: str) -> bool:
        if context.is_console:
            return True
        if not context.user_id:
            return False
        return await self._permissions.has_permission(context.user_id, node)

    async def _run_transport(self, name: str, transport: Transport) -> None:
        """驱动**单个**连接件实例直到停止信号。

        启动失败 / 运行异常只影响本实例（被隔离记录），不拖垮其他实例；
        无论正常退出还是异常，``finally`` 都会 ``stop()``（幂等）。
        """
        try:
            await transport.start()
            log.info("连接件 '%s' 已启动: %s", name, transport)
            await self._stop_event.wait()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("连接件 '%s' 运行失败", name)
        finally:
            try:
                await transport.stop()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("连接件 '%s' 停止失败", name)
            else:
                log.info("连接件 '%s' 已停止: %s", name, transport)


# ==================== CLI ====================
#
# 统一入口: 宿主启动（缺省子命令 ``run``）+ 插件脚手架（``new-plugin``）。
# 运行参数（webui / transport / api / plugins.dirs）仍全部来自 config/app.yaml。


def _run_host(args: argparse.Namespace) -> int:
    setup_logging(
        LogConfig(console_level=logging.DEBUG if args.debug else logging.INFO)
    )
    app = FcatbotApp(args.config, debug=args.debug)
    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        log.info("Interrupted")
    except Exception:
        log.exception("Fcatbot 运行期异常，宿主退出")
        return 1
    finally:
        shutdown_logging()
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fcatbot",
        description="Fcatbot CLI —— 宿主启动 / 插件脚手架",
    )
    sub = parser.add_subparsers(dest="command", metavar="{run,new-plugin}")

    # ---- run（缺省子命令）----
    run_p = sub.add_parser(
        "run",
        help="启动宿主（未指定子命令时的缺省行为）",
    )
    run_p.add_argument(
        "-c",
        "--config",
        type=Path,
        default=Path("config/app.yaml"),
        help="设置框架配置文件路径",
    )
    run_p.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="开启调试模式",
    )
    run_p.set_defaults(func=_run_host)

    # ---- new-plugin ----
    # 延迟导入: 避免启动期加载 tools 子包（脚手架不影响宿主启动路径）。
    from fcatbot.tools.new_plugin import add_cli_arguments, run_cli

    np_p = sub.add_parser(
        "new-plugin",
        help="生成 Fcatbot 插件骨架（包 / 单文件）",
    )
    add_cli_arguments(np_p)
    np_p.set_defaults(func=run_cli)

    return parser


def main(argv: list[str] | None = None) -> int:
    """统一 CLI 入口。

    用法::

        fcatbot                                       # 启动宿主（默认）
        fcatbot run -c config/app.yaml -d             # 显式启动 + 调试
        fcatbot new-plugin my_plugin                  # 包模式生成插件
        fcatbot new-plugin my_plugin --mode single --no-config
        fcatbot -h                                    # 顶层帮助
    """
    argv = list(sys.argv[1:] if argv is None else argv)

    # 未给子命令（``fcatbot`` / ``fcatbot -c xxx`` 等）→ 自动补 ``run``；
    # 保留 ``fcatbot -h`` / ``--help`` 展示**顶层**帮助而非 run 的帮助。
    if not argv or (argv[0].startswith("-") and argv[0] not in {"-h", "--help"}):
        argv = ["run", *argv]

    parser = _build_parser()
    args = parser.parse_args(argv)

    func = getattr(args, "func", None)
    if func is None:  # pragma: no cover - 理论不可达
        parser.print_help()
        return 0

    return func(args) or 0


if __name__ == "__main__":
    raise SystemExit(main())
