"""权限：LuckPerms 适配器语义、宿主后端选择、``lp`` 命令集。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from conftest import Workspace

from fcatbot import app as host_app
from fcatbot.kernel.commands import CommandContext, accepts_context
from fcatbot.kernel.hooks import invoke
from fcatbot.kernel.permissions import (
    AllowAllPermissionService,
    LuckPermsAdapter,
    NullPermissionService,
)

ECHO_SOURCE = """
from fcatbot import FcatbotPlugin


class Echo(FcatbotPlugin):
    name = "echo"
"""


async def _run_command(
    registry: Any, text: str, context: CommandContext | None = None
) -> str:
    """执行命令文本（直调处理器，与 AdminCommands 分发语义一致）。"""
    spec, args = registry.find(text.split())
    assert spec is not None and spec.handler is not None, text
    if context is not None and accepts_context(spec.handler):
        return str(await invoke(spec.handler, args, context=context))
    return str(await invoke(spec.handler, args))


def _lp_app(tmp_path: Path, **extra: Any) -> host_app.FcatbotApp:
    """带 luckperms 后端、已注册内置命令的宿主（不起插件）。"""
    config = tmp_path / "app.yaml"
    config.write_text(
        "permissions:\n"
        "  backend: luckperms\n"
        f"  data_dir: {tmp_path / 'perms'}\n"
        "plugins:\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        + "".join(f"{k}: {v!r}\n" for k, v in extra.items()),
        encoding="utf-8",
    )
    app = host_app.FcatbotApp(config, [])
    app._admin.register()
    return app


# ---------------------------------------------------------------------------
# LuckPermsAdapter（真实 luckperms-python）
# ---------------------------------------------------------------------------


def test_adapter_bootstraps_default_group(tmp_path: Path) -> None:
    adapter = LuckPermsAdapter(tmp_path / "perms")
    assert adapter.manager.get_group("default") is not None
    assert adapter.manager.get_group("default") is not None  # 幂等


async def test_console_identity_has_all_permissions(tmp_path: Path) -> None:
    """控制台身份（默认 ``console``）引导即获得 ``*``，且服务层直接放行。"""
    adapter = LuckPermsAdapter(tmp_path / "perms")
    console = adapter.manager.get_user("console")
    assert console is not None and any(n.key == "*" and n.value for n in console.nodes)
    assert adapter.manager.check("console", "任意.节点", None) is True
    assert await adapter.has_permission("console", "luckperms.editor") is True

    # 幂等：重新加载不重复授予
    stars = [
        n.key
        for n in LuckPermsAdapter(tmp_path / "perms").manager.get_user("console").nodes
        if n.key == "*"
    ]
    assert stars == ["*"]

    # 可禁用：console_user=None 时不创建、不放行
    plain = LuckPermsAdapter(tmp_path / "plain", console_user=None)
    assert plain.manager.get_user("console") is None
    assert await plain.has_permission("console", "任意.节点") is False


async def test_adapter_guest_inherits_default_group(tmp_path: Path) -> None:
    adapter = LuckPermsAdapter(tmp_path / "perms")
    before = await adapter.has_permission("10001", "echo:use")
    adapter.manager.group_add_node("default", "echo:use", True)
    granted = await adapter.has_permission("10001", "echo:use")
    other = await adapter.has_permission("10001", "weather:use")
    assert (before, granted, other) == (False, True, False)


async def test_adapter_inheritance_wildcard_deny_and_context(tmp_path: Path) -> None:
    """这里用的是 LuckPerms 原生节点（点分通配），与框架的 ``插件:节点`` 约定无关。"""
    adapter = LuckPermsAdapter(tmp_path / "perms")
    m = adapter.manager
    m.create_group("vip", weight=50)
    m.create_group("mod", weight=100)
    m.group_inherit("mod", "vip")
    m.group_add_node("vip", "plugin.*", True)
    m.group_add_node("mod", "plugin.ban", False)  # 显式拒绝覆盖通配符
    m.create_user("10001", "Alice")
    m.user_add_group("10001", "mod")
    m.user_add_node("10001", "chat.fly", True, {"group_id": "123456"})

    assert await adapter.has_permission("10001", "plugin.chat") is True
    assert await adapter.has_permission("10001", "plugin.ban") is False
    assert (
        await adapter.has_permission(
            "10001", "chat.fly", context={"group_id": "123456"}
        )
        is True
    )
    assert (
        await adapter.has_permission("10001", "chat.fly", context={"group_id": "999"})
        is False
    )
    assert await adapter.has_permission("10001", "chat.fly") is False


async def test_adapter_temp_permission_expires(tmp_path: Path) -> None:
    adapter = LuckPermsAdapter(tmp_path / "perms")
    m = adapter.manager
    m.create_user("10001")
    m.user_add_node("10001", "temp:node", True, duration=0.1)  # type: ignore[arg-type]
    before = await adapter.has_permission("10001", "temp:node")
    await asyncio.sleep(0.15)  # 临时权限过期依赖真实时间流逝
    assert (before, await adapter.has_permission("10001", "temp:node")) == (True, False)


async def test_adapter_groups_prefix_and_meta(tmp_path: Path) -> None:
    adapter = LuckPermsAdapter(tmp_path / "perms")
    m = adapter.manager
    guest_groups = await adapter.get_groups("10001")
    m.create_user("10001")
    m.user_add_group("10001", "default")
    m.user_add_node("10001", "prefix.100.&cVIP", True)
    assert guest_groups == ["default"]
    assert await adapter.get_groups("10001") == ["default"]
    assert await adapter.get_prefix("10001") == "&cVIP"
    assert await adapter.get_suffix("10001") == ""
    assert await adapter.get_meta("10001", "suffix") is None


async def test_adapter_exception_safety(tmp_path: Path) -> None:
    """底层异常 → 日志 + 安全默认值（False / 空），不向上抛出。"""

    class _BrokenManager:
        def check(self, *args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("boom")

        def get_user(self, uid: str) -> Any:
            raise RuntimeError("boom")

        def get_group(self, name: str) -> Any:
            raise RuntimeError("boom")

    adapter = LuckPermsAdapter(tmp_path / "perms")
    adapter._manager = _BrokenManager()  # type: ignore[assignment]
    assert await adapter.has_permission("1", "x") is False
    assert await adapter.get_groups("1") == []
    assert await adapter.get_prefix("1") == ""
    assert await adapter.get_meta("1", "prefix") is None


# ---------------------------------------------------------------------------
# 宿主装配：config/app.yaml → permissions.backend
# ---------------------------------------------------------------------------


def test_app_selects_backend_from_config(workspace) -> None:
    def app_with(permissions: dict | None) -> host_app.FcatbotApp:
        config = {"permissions": permissions} if permissions is not None else {}
        path = workspace.root / f"perm_{abs(hash(str(permissions)))}.yaml"
        import yaml

        path.write_text(yaml.safe_dump(config), encoding="utf-8")
        return host_app.FcatbotApp(path, [])

    assert isinstance(
        app_with({"backend": "luckperms", "data_dir": "p"}).permissions,
        LuckPermsAdapter,
    )
    assert isinstance(app_with({"backend": "null"}).permissions, NullPermissionService)
    assert isinstance(app_with(None).permissions, AllowAllPermissionService)
    assert isinstance(
        app_with({"backend": "nope"}).permissions, AllowAllPermissionService
    )


# ---------------------------------------------------------------------------
# 端到端：插件 × luckperms（短节点自动落到插件命名空间）
# ---------------------------------------------------------------------------


async def test_plugin_permission_goes_through_luckperms(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path)
    workspace.configure(
        permissions={"backend": "luckperms", "data_dir": str(tmp_path / "perms")}
    )
    workspace.plugin("echo", ECHO_SOURCE)
    app = workspace.app()
    await app.start()
    try:
        adapter = app.permissions
        assert isinstance(adapter, LuckPermsAdapter)
        manager = adapter.manager
        echo = app.plugins.get("echo")
        assert echo is not None

        assert not await echo.has_permission("10001", "use")  # 未授权 → 拒绝
        manager.create_user("10001", "Tester")
        manager.user_add_node("10001", "echo:use", True)
        assert await echo.has_permission("10001", "use")  # 显式授权 → 放行
        manager.user_add_node("10001", "echo:use", False)
        assert not await echo.has_permission("10001", "use")  # 显式拒绝覆盖
    finally:
        await app.stop()


# ---------------------------------------------------------------------------
# lp 命令集
# ---------------------------------------------------------------------------


async def test_lp_commands_with_luckperms_backend(tmp_path: Path) -> None:
    app = _lp_app(tmp_path)
    registry = app.commands

    # user permission set / check / unset
    assert "= 允许" in await _run_command(
        registry, "lp user 30001 permission set echo:use"
    )
    assert "→ 允许" in await _run_command(
        registry, "lp user 30001 permission check echo:use"
    )
    assert "= 拒绝" in await _run_command(
        registry, "lp user 30001 permission set echo:use false"
    )
    assert "→ 拒绝" in await _run_command(
        registry, "lp user 30001 permission check echo:use"
    )
    assert "已移除" in await _run_command(
        registry, "lp user 30001 permission unset echo:use"
    )
    assert "→ 拒绝" in await _run_command(
        registry, "lp user 30001 permission check echo:use"
    )

    # settemp / unsettemp
    assert "临时 30m" in await _run_command(
        registry, "lp user 30001 permission settemp temp:node true 30m"
    )
    assert "→ 允许" in await _run_command(
        registry, "lp user 30001 permission check temp:node"
    )
    assert "已移除" in await _run_command(
        registry, "lp user 30001 permission unsettemp temp:node"
    )
    assert "→ 拒绝" in await _run_command(
        registry, "lp user 30001 permission check temp:node"
    )

    # 上下文参数
    await _run_command(
        registry, "lp user 30002 permission set chat:fly true group_id=999"
    )
    assert "→ 允许" in await _run_command(
        registry, "lp user 30002 permission check chat:fly group_id=999"
    )
    assert "→ 拒绝" in await _run_command(
        registry, "lp user 30002 permission check chat:fly group_id=111"
    )

    # 组流程与继承
    assert "已创建组 vip (weight=50)" in await _run_command(
        registry, "lp creategroup vip 50"
    )
    assert "= 允许" in await _run_command(
        registry, "lp group vip permission set weather:use true"
    )
    assert "已加入组 vip" in await _run_command(
        registry, "lp user 40001 parent add vip"
    )
    assert "→ 允许" in await _run_command(
        registry, "lp user 40001 permission check weather:use"
    )
    assert "vip" in await _run_command(registry, "lp user 40001 parent info")
    assert "已创建组 staff" in await _run_command(registry, "lp creategroup staff 10")
    assert "现在继承 vip" in await _run_command(
        registry, "lp group staff parent add vip"
    )
    assert "已加入组 staff" in await _run_command(
        registry, "lp user 40002 parent add staff"
    )
    assert "→ 允许" in await _run_command(
        registry, "lp user 40002 permission check weather:use"
    )
    assert "已移出组 staff" in await _run_command(
        registry, "lp user 40002 parent remove staff"
    )
    assert "→ 拒绝" in await _run_command(
        registry, "lp user 40002 permission check weather:use"
    )
    assert "组已设为 vip" in await _run_command(
        registry, "lp user 40002 parent set vip"
    )
    assert "→ 允许" in await _run_command(
        registry, "lp user 40002 permission check weather:use"
    )
    assert "已清空继承组" in await _run_command(registry, "lp user 40002 parent clear")
    assert "→ 拒绝" in await _run_command(
        registry, "lp user 40002 permission check weather:use"
    )

    # meta setprefix → 适配器可见
    assert "prefix = &cVIP" in await _run_command(
        registry, "lp user 30001 meta setprefix 100 &cVIP"
    )
    assert await app.permissions.get_prefix("30001") == "&cVIP"

    # 轨道与晋升
    assert "已创建组 mod" in await _run_command(registry, "lp creategroup mod 100")
    assert "已创建轨道 stafftrack" in await _run_command(
        registry, "lp createtrack stafftrack vip mod"
    )
    assert "已晋升到 'vip'" in await _run_command(
        registry, "lp user 50001 promote stafftrack"
    )
    assert "已晋升到 'mod'" in await _run_command(
        registry, "lp user 50001 promote stafftrack"
    )
    assert "最高级" in await _run_command(registry, "lp user 50001 promote stafftrack")
    assert "已降级到 'vip'" in await _run_command(
        registry, "lp user 50001 demote stafftrack"
    )

    out = await _run_command(registry, "lp listgroups")
    assert "vip" in out and "staff" in out
    assert "stafftrack" in await _run_command(registry, "lp listtracks")
    out = await _run_command(registry, "lp track stafftrack info")
    assert "[1] vip" in out and "[2] mod" in out
    assert "已删除组 staff" in await _run_command(registry, "lp deletegroup staff")


async def test_lp_commands_require_luckperms_backend(workspace) -> None:
    app = workspace.app()
    await app.start()
    try:
        spec, args = app.commands.find(["lp", "user", "1", "info"])
        assert spec is not None and spec.handler is not None
        assert "luckperms" in str(await invoke(spec.handler, args))
    finally:
        await app.stop()


async def test_lp_official_and_reference_commands(tmp_path: Path) -> None:
    """官方命令面（info/sync/tree/creategroup/setweight/showtracks…）+ 参考扩展。"""
    app = _lp_app(tmp_path)
    registry = app.commands
    adapter = app.permissions
    assert isinstance(adapter, LuckPermsAdapter)
    manager = adapter.manager

    out = await _run_command(registry, "lp info")
    assert "数据目录" in out and "用户数" in out
    assert "已同步" in await _run_command(registry, "lp sync")

    out = await _run_command(registry, "lp check me echo:use")
    assert "console" in out and "→ 允许" in out
    out = await _run_command(registry, "lp user me info")
    assert "console" in out and "*" in out
    await _run_command(registry, "lp user 70001 permission set echo:use true")
    assert "→ 允许" in await _run_command(registry, "lp check 70001 echo:use")

    await _run_command(registry, "lp verbose on")
    await _run_command(registry, "lp check 70001 echo:use")
    out = await _run_command(registry, "lp verbose upload")
    assert "最近权限检查记录" in out and "echo:use" in out
    assert "已关闭" in await _run_command(registry, "lp verbose off")

    assert "已创建组 vip (weight=50" in await _run_command(
        registry, "lp creategroup vip 50"
    )
    await _run_command(registry, "lp group vip permission set weather:use true")
    await _run_command(registry, "lp user 70002 parent add vip")
    out = await _run_command(registry, "lp tree 70002")
    assert "vip" in out and "weight=50" in out and "weather:use" in out

    out = await _run_command(registry, "lp creategroup mod Mod组 100")
    assert "display=Mod组" in out and manager.get_group("mod").weight == 100
    assert "权重已设为 77" in await _run_command(registry, "lp group mod setweight 77")
    assert "显示名已设为 Mod-2" in await _run_command(
        registry, "lp group mod setdisplayname Mod-2"
    )
    assert "已创建组 aux" in await _run_command(
        registry, "lp group aux create 5 辅助组"
    )

    await _run_command(registry, "lp createtrack stafftrack vip mod")
    assert "stafftrack" in await _run_command(registry, "lp user 70002 showtracks")
    assert "stafftrack" in await _run_command(registry, "lp group mod showtracks")

    await _run_command(registry, "lp user 70001 permission settemp temp:node true 30m")
    out = await _run_command(registry, "lp user 70001 permission info")
    assert "echo:use" in out and "temp:node" in out and "临时" in out
    assert "已清空" in await _run_command(registry, "lp user 70001 permission clear")
    assert "→ 拒绝" in await _run_command(registry, "lp check 70001 echo:use")

    assert "已清空全部组" in await _run_command(registry, "lp track stafftrack clear")
    assert "(空)" in await _run_command(registry, "lp track stafftrack info")

    assert "根管理员" in await _run_command(registry, "lp root 79999")
    assert manager.check("79999", "任意.节点", None) is True


async def test_lp_chat_context_gate(tmp_path: Path) -> None:
    """聊天来源：动作级门禁、* 保护、lp root 拒绝、me 解析。"""
    app = _lp_app(tmp_path)
    registry = app.commands
    await _run_command(
        registry, "lp user 80001 permission set luckperms.user.permission.set true"
    )
    chat = CommandContext(source="chat", user_id="80001", group_id="555")

    out = await _run_command(
        registry, "lp user 80002 permission set echo:use true", context=chat
    )
    assert "= 允许" in out
    out = await _run_command(
        registry, "lp user 80002 permission set * true", context=chat
    )
    assert "禁止" in out
    out = await _run_command(
        registry,
        "lp user 80002 permission set x.y true",
        context=CommandContext(source="chat", user_id="80003"),
    )
    assert "权限不足" in out
    out = await _run_command(registry, "lp root 80004", context=chat)
    assert "仅允许在控制台" in out
    out = await _run_command(registry, "lp check me echo:use", context=chat)
    assert "80001" in out and "→ 拒绝" in out
    out = await _run_command(
        registry, "lp check me echo:use", context=CommandContext(source="chat")
    )
    assert "无法解析" in out


class _CollectHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


async def test_lp_editor_commands(tmp_path: Path) -> None:
    """lp editor / lp applyedits：网络操作转后台任务（假会话隔离网络）。"""

    class _FakeSession:
        def __init__(self) -> None:
            self.applied: list[str] = []

        async def open(self) -> str:
            return "https://luckperms.net/editor/FAKE123"

        async def close(self) -> None:
            return None

        async def apply_edits(self, code: str) -> None:
            self.applied.append(code)

    app = _lp_app(tmp_path)
    registry = app.commands
    lp = app._admin._lp
    fake = _FakeSession()
    lp._create_webeditor_session = lambda: fake  # type: ignore[method-assign]

    async def drain() -> None:
        pending = list(getattr(lp, "_tasks", ()))
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    collector = _CollectHandler()
    lp_logger = logging.getLogger("fcatbot.lp")
    prev_level = lp_logger.level
    lp_logger.setLevel(logging.INFO)
    lp_logger.addHandler(collector)
    try:
        assert "后台" in await _run_command(registry, "lp editor")
        await drain()
        assert any("FAKE123" in m for m in collector.messages), collector.messages

        assert "后台" in await _run_command(registry, "lp applyedits abc123")
        await drain()
        assert fake.applied == ["abc123"]
        assert any("已应用 edits: abc123" in m for m in collector.messages)
    finally:
        lp_logger.removeHandler(collector)
        lp_logger.setLevel(prev_level)
