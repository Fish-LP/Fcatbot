"""测试基础设施：无头宿主、假插件源码生成器、总线 / 注册表 fixture。

约定
----
- 全部测试用 ``async def test_...``（pytest-asyncio auto 模式），不再在同步测试里
  手写 ``asyncio.run(scenario())``；
- 不用 ``sleep`` 等待"大概好了"：需要等待的地方用 ``asyncio.Event`` /
  ``wait_for`` 加显式超时；
- 不访问 ``app._xxx`` 私有成员：通过 :meth:`FcatbotApp.start` / :meth:`FcatbotApp.stop`
  与公开属性驱动宿主。
"""

from __future__ import annotations

import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml

from fcatbot.app import FcatbotApp
from fcatbot.kernel.commands import CommandRegistry
from fcatbot.kernel.events import EventBus
from fcatbot.kernel.identity import IdentityRegistry
from fcatbot.kernel.loader import PluginLoader
from fcatbot.kernel.manager import PluginManager
from fcatbot.kernel.permissions import AllowAllPermissionService
from fcatbot.kernel.services import ServiceRegistry
from fcatbot.kernel.userdata import UserDataStore

# ---------------------------------------------------------------------
# 共享 fixture
# ---------------------------------------------------------------------
sys.dont_write_bytecode = True


@pytest.fixture
async def bus() -> EventBus:
    """已启动分发 worker 的事件总线；测试结束后关闭。"""
    event_bus = EventBus(slow_handler_warn=None)
    event_bus.start()
    yield event_bus
    await event_bus.close()


@pytest.fixture
def services() -> ServiceRegistry:
    return ServiceRegistry()


@pytest.fixture
def commands() -> CommandRegistry:
    return CommandRegistry()


@pytest.fixture
def make_manager(
    workspace: Workspace,
    bus: EventBus,
    services: ServiceRegistry,
    commands: CommandRegistry,
):
    """构造最小插件管理器的工厂：``make_manager()`` 或 ``make_manager(permissions=...)``。"""

    def factory(
        *,
        permissions: AllowAllPermissionService | Any = None,
        app_config: dict[str, Any] | None = None,
        transports: dict[str, Any] | None = None,
    ) -> PluginManager:
        return PluginManager(
            loader=PluginLoader([workspace.plugins_dir]),
            bus=bus,
            services=services,
            commands=commands,
            permissions=permissions or AllowAllPermissionService(),
            identity=IdentityRegistry(),
            userdata=UserDataStore(),
            app_config=app_config or {},
            data_root=workspace.root / "data",
            config_dir=workspace.root / "config",
            app_version="5.0.0",
            transports=transports,
        )

    return factory


@pytest.fixture
def manager(make_manager) -> PluginManager:
    """一个只接了假权限后端的最小插件管理器（不经过 FcatbotApp）。"""
    return make_manager()


# ---------------------------------------------------------------------
# 工作区
# ---------------------------------------------------------------------

BASE_APP_CONFIG: dict[str, Any] = {
    "permissions": {"backend": "allow_all"},
    "webui": {"enabled": False},
    "transport": {"connections": []},
}


@dataclass
class Workspace:
    """一个临时工作目录：``app.yaml`` + ``plugins/`` + 便捷的源码写入方法。"""

    root: Path
    plugins_dir: Path = field(init=False)
    config_path: Path = field(init=False)
    config: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.plugins_dir = self.root / "plugins"
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "config" / "app.yaml"
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config = {
            **BASE_APP_CONFIG,
            # data_dir 必须是绝对路径：相对路径会相对当前工作目录解析，污染仓库
            "plugins": {
                "dirs": [str(self.plugins_dir)],
                "data_dir": str(self.root / "data"),
            },
        }

    # ---- 写配置 ----

    def configure(self, **sections: Any) -> Workspace:
        """覆盖 ``app.yaml`` 的顶层段（``plugins`` / ``transport`` / ``permissions`` ...）。"""
        for key, value in sections.items():
            if key == "plugins":
                value = {**self.config["plugins"], **value}
            self.config[key] = value
        return self

    def write_config(self) -> Path:
        self.config_path.write_text(
            yaml.safe_dump(self.config, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        return self.config_path

    # ---- 写插件源码 ----

    def plugin(self, name: str, source: str, *, body: str | None = None) -> Path:
        """以**包模式**写入插件：``plugins/<name>/__init__.py``。

        ``source`` 是模块级源码（通常包含 ``from fcatbot import FcatbotPlugin`` 与插件类）；
        给了 ``body`` 时拆成 ``__init__.py``（导出）+ ``plugin.py``（实现）。
        """
        source = textwrap.dedent(source).lstrip("\n")
        package = self.plugins_dir / name
        package.mkdir(parents=True, exist_ok=True)
        if body is None:
            (package / "__init__.py").write_text(source, encoding="utf-8")
        else:
            (package / "plugin.py").write_text(source, encoding="utf-8")
            (package / "__init__.py").write_text(
                textwrap.dedent(body).lstrip("\n"), encoding="utf-8"
            )
        return package

    def single(self, name: str, source: str) -> Path:
        """以**单文件模式**写入插件：``plugins/<name>.py``。"""
        path = self.plugins_dir / f"{name}.py"
        path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")
        return path

    def remove(self, name: str) -> None:
        """删除一个插件源（包或单文件）。"""
        for path in (self.plugins_dir / name, self.plugins_dir / f"{name}.py"):
            if path.is_dir():
                for child in sorted(path.rglob("*"), reverse=True):
                    child.unlink()
                path.rmdir()
            elif path.exists():
                path.unlink()

    # ---- 建宿主 ----

    def app(self, **sections: Any) -> FcatbotApp:
        """按当前配置构造一个（尚未启动的）无头宿主。"""
        self.configure(**sections)
        return FcatbotApp(self.write_config(), [self.plugins_dir])


@pytest.fixture
def workspace(tmp_path: Path) -> Workspace:
    return Workspace(tmp_path)


# ---------------------------------------------------------------------
# 常用假插件源码
# ---------------------------------------------------------------------

#: 记录生命周期调用顺序的插件；每个实例把自己的调用序列存在 ``calls`` 里。
#: ``on_enable`` 故意写成 async、其余写成 sync，顺带验证同步 / 异步混合分发。
RECORDER_SOURCE = """
    from fcatbot import FcatbotPlugin


    class Recorder(FcatbotPlugin):
        name = {name}

        def __init__(self) -> None:
            self.calls: list[str] = []

        def on_load(self) -> None:
            self.calls.append("load")

        async def on_enable(self) -> None:
            self.calls.append("enable")

        def on_disable(self) -> None:
            self.calls.append("disable")

        async def on_unload(self) -> None:
            self.calls.append("unload")
"""


def recorder_source(name: str, cls: str = "Recorder") -> str:
    """生成一个名为 ``name`` 的 recorder 插件源码。"""
    return RECORDER_SOURCE.replace("{name}", repr(name)).replace(
        "class Recorder", f"class {cls}"
    )
