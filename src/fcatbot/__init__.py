"""Fcatbot —— 可插拔的应用框架（事件总线 / 插件 / 命令 / 权限 / 服务 / 统一身份）。

本模块是**插件作者的唯一入口**：常用 API 均在此导出。包布局:
``kernel/``（平台无关内核）、``adapter/``（连接件基座：正向 WS / HTTP）、
``frontend/``（控制台）、``webui/``（Web 管理界面）、``utils/``；应用装配与
CLI 见 :mod:`fcatbot.app`。
"""

from fcatbot.adapter.transports import (
    ForwardWebSocketTransport,
    HttpTransport,
    Transport,
    TransportError,
    TransportNotConnected,
)
from fcatbot.kernel.args import (
    CommandArgs,
    fmt_duration,
    fmt_remain,
    parse_bool,
    parse_context,
    parse_duration,
    parse_int,
)
from fcatbot.kernel.commands import (
    CommandConflict,
    CommandContext,
    CommandError,
    CommandRegistry,
    CommandSpec,
    console_command,
)
from fcatbot.kernel.decorators import EventSpec, on_event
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
from fcatbot.kernel.hooks import invoke
from fcatbot.kernel.identity import IdentityRegistry, IdentityView, new_uid
from fcatbot.kernel.ids import CORE, InvalidPluginId, permission_node
from fcatbot.kernel.loader import PluginLoader, PluginLoadError
from fcatbot.kernel.manager import PluginInfo, PluginManager, PluginStatus
from fcatbot.kernel.permissions import (
    AllowAllPermissionService,
    BasePermissionService,
    EventTranslator,
    LuckPermsAdapter,
    NullPermissionService,
    PermissionService,
    translator_get,
)
from fcatbot.kernel.plugins import (
    FcatbotPlugin,
    PluginConfigError,
    PluginStateError,
    defaults_from_model,
)
from fcatbot.kernel.router import CommandRouter
from fcatbot.kernel.services import (
    ServiceConflict,
    ServiceError,
    ServiceInfo,
    ServiceNotFound,
    ServiceRegistry,
)
from fcatbot.kernel.stone import JSONBackend, PluginConfig, PluginData, YAMLBackend
from fcatbot.kernel.userdata import UserDataStore, default_merge_strategy
from fcatbot.tools.client import APIClient, ApiRequest
from fcatbot.utils.unixargs import ArgParseError, ParsedArgs, UnixParser, parse_unix

__version__ = "5.0.1"

__all__ = [
    # 版本
    "__version__",
    # 插件
    "FcatbotPlugin",
    "PluginConfigError",
    "PluginStateError",
    "PluginManager",
    "PluginInfo",
    "PluginStatus",
    "PluginLoader",
    "PluginLoadError",
    "InvalidPluginId",
    "defaults_from_model",
    "on_event",
    "EventSpec",
    "console_command",
    "invoke",
    "CORE",
    # 事件
    "Event",
    "RawEvent",
    "BotEvent",
    "MessageEvent",
    "NoticeEvent",
    "RequestEvent",
    "LifecycleEvent",
    "EventBus",
    "EventChannel",
    "Subscription",
    # 命令
    "CommandRegistry",
    "CommandRouter",
    "CommandSpec",
    "CommandContext",
    "CommandError",
    "CommandConflict",
    "CommandArgs",
    # 权限
    "PermissionService",
    "BasePermissionService",
    "NullPermissionService",
    "AllowAllPermissionService",
    "LuckPermsAdapter",
    "EventTranslator",
    "translator_get",
    "permission_node",
    # 服务
    "ServiceRegistry",
    "ServiceInfo",
    "ServiceError",
    "ServiceNotFound",
    "ServiceConflict",
    # 统一身份 / 用户数据
    "IdentityRegistry",
    "IdentityView",
    "new_uid",
    "UserDataStore",
    "default_merge_strategy",
    # 配置与数据
    "PluginConfig",
    "PluginData",
    "YAMLBackend",
    "JSONBackend",
    # 连接件
    "Transport",
    "TransportError",
    "TransportNotConnected",
    "ForwardWebSocketTransport",
    "HttpTransport",
    "APIClient",
    "ApiRequest",
    # 参数工具
    "UnixParser",
    "ParsedArgs",
    "parse_unix",
    "parse_bool",
    "parse_int",
    "parse_duration",
    "parse_context",
    "fmt_duration",
    "fmt_remain",
    "ArgParseError",
]
