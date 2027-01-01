"""宿主应用：无头启动 / 停止、运行时启停、内置命令、连接件与 WebUI 配置装配。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import recorder_source

from fcatbot.adapter.transports import Transport
from fcatbot.app import DEFAULT_APP_CONFIG, FcatbotApp, describe_error, main
from fcatbot.kernel.hooks import invoke

HEADER = "from fcatbot import FcatbotPlugin, console_command, on_event\n"


# ---------------------------------------------------------------------------
# 无头启动 / 停止
# ---------------------------------------------------------------------------


async def test_start_and_stop_run_plugins_headlessly(workspace) -> None:
    workspace.plugin("alpha", recorder_source("alpha"))
    workspace.plugin("beta", recorder_source("beta"))
    app = workspace.app()
    await app.start()
    try:
        assert [p.name for p in app.plugins.enabled()] == ["alpha", "beta"]
        alpha = app.plugins.get("alpha")
        assert alpha is not None and alpha.calls == ["load", "enable"]
        assert app.identity.resolve("p", "1") is None  # 尚无任何账号登记
        assert sorted(s.name for s in app.services.list_by_provider("core")) == [
            "user.data",
            "user.identity",
        ]
        assert "help" in {s.name for s in app.commands.all_roots()}
        assert app.config_path == workspace.config_path
    finally:
        await app.stop()
    assert alpha.calls == ["load", "enable", "disable", "unload"]
    assert app.plugins.enabled() == []
    await app.stop()  # 幂等


async def test_stop_is_idempotent_and_survives_failing_hooks(workspace) -> None:
    workspace.plugin(
        "stubborn",
        HEADER
        + """

class P(FcatbotPlugin):
    name = "stubborn"

    def on_disable(self) -> None:
        raise RuntimeError("no")

    def on_unload(self) -> None:
        raise RuntimeError("never")
""",
    )
    app = workspace.app()
    await app.start()
    await app.stop()
    assert app.plugins.enabled() == []
    assert app.plugins.errors() == {}  # 清理钩子失败不是"加载错误"


async def test_start_continues_when_a_plugin_fails(workspace) -> None:
    workspace.plugin(
        "bad",
        HEADER
        + """

class P(FcatbotPlugin):
    name = "bad"

    def on_load(self) -> None:
        raise RuntimeError("no disk")
""",
    )
    workspace.plugin("good", recorder_source("good"))
    app = workspace.app()
    await app.start()
    try:
        assert [p.name for p in app.plugins.enabled()] == ["good"]
        assert "no disk" in app.plugins.errors()["bad"]
    finally:
        await app.stop()


async def test_default_config_enables_all_discovered_plugins(workspace) -> None:
    """不写 ``plugins.enabled`` 时全部插件都启动——默认值不能是空列表。"""
    workspace.plugin("alpha", recorder_source("alpha"))
    app = workspace.app()
    generated = yaml.safe_load(workspace.config_path.read_text(encoding="utf-8"))
    assert "enabled" not in generated["plugins"]
    await app.start()
    try:
        assert [p.name for p in app.plugins.enabled()] == ["alpha"]
    finally:
        await app.stop()


def test_default_app_config_is_written_once_and_never_overwritten(workspace) -> None:
    path = workspace.write_config()
    before = path.read_text(encoding="utf-8")
    FcatbotApp(path, [workspace.plugins_dir])
    assert path.read_text(encoding="utf-8") == before
    assert set(DEFAULT_APP_CONFIG) >= {
        "console",
        "plugins",
        "permissions",
        "transport",
        "webui",
    }


# ---------------------------------------------------------------------------
# 运行时启停 / 重载 / 重扫描
# ---------------------------------------------------------------------------


async def test_runtime_toggle_and_reload(workspace) -> None:
    workspace.configure(plugins={"enabled": ["alpha"]})
    workspace.plugin("alpha", recorder_source("alpha"))
    workspace.plugin("beta", recorder_source("beta"))
    app = workspace.app()
    await app.start()
    try:
        assert [p.name for p in app.plugins.enabled()] == ["alpha"]
        ok, message = await app.enable_plugin("beta")
        assert ok is True and "beta" in message
        assert (await app.enable_plugin("beta"))[0] is True  # 已启用：幂等
        ok, message = await app.enable_plugin("ghost")
        assert ok is False and "未发现插件" in message

        assert (await app.disable_plugin("beta"))[0] is True
        assert (await app.disable_plugin("beta"))[1].endswith("无需停用")
        assert (await app.disable_plugin("ghost"))[0] is False

        ok, message = await app.reload_plugin("alpha")
        assert ok is True and "已重载" in message
        ok, message = await app.reload_plugin("beta")
        assert ok is False and "未在运行" in message
    finally:
        await app.stop()


async def test_events_flow_from_transport_to_plugin_and_back(workspace) -> None:
    """连接件发布 raw.* → 插件订阅并处理；插件能看到注入的连接件。"""
    workspace.plugin(
        "echo",
        HEADER
        + """

class Echo(FcatbotPlugin):
    name = "echo"

    def __init__(self) -> None:
        self.seen = []

    @on_event("raw.*")
    async def on_raw(self, event):
        self.seen.append((event.name, event.data, self.transport.name if self.transport else None))
        await self.publish("echo.seen", event.data)

    @console_command("echo", help="回声")
    async def echo(self, args):
        return " ".join(args)
""",
    )
    workspace.configure(
        transport={
            "connections": [
                {
                    "name": "t1",
                    "platform": "mock",
                    "mode": "forward_ws",
                    "forward_ws": {"url": "ws://127.0.0.1:1"},
                }
            ]
        }
    )
    app = workspace.app()
    await app.start()
    try:
        transport = app.transports["t1"]
        assert isinstance(transport, Transport)
        # 事件键由连接件类型决定（raw.<transport>.<kind>），实例名出现在 source / metadata 里
        event = await transport.publish_raw("message", {"raw_message": "hi"})
        assert event.source == "t1" and event.metadata["transport_name"] == "t1"
        echo = app.plugins.get("echo")
        assert echo is not None
        assert echo.seen == [("raw.ws.message", {"raw_message": "hi"}, "t1")]
        assert echo.transport is transport

        handler = app.commands.find(["echo"])[0].handler
        assert await handler(["a", "b"]) == "a b"
    finally:
        await app.stop()
    assert app.transports == {}


async def test_console_command_event_is_routed_with_prefix(workspace) -> None:
    workspace.plugin(
        "cmd",
        HEADER
        + """

class P(FcatbotPlugin):
    name = "cmd"

    @console_command("ping", help="ping")
    def ping(self, args):
        return "pong " + " ".join(args)
""",
    )
    app = workspace.app()
    await app.start()
    try:
        from fcatbot import Event
        from fcatbot import app as app_module

        printed: list[str] = []
        original = app_module.console_print
        app_module.console_print = printed.append
        try:
            event = await app.bus.publish(
                Event(name="console.command", data="/ping x", source="console")
            )
            # 聊天来源且无 user_id：拒绝（并吞掉事件）；带 user_id 在 allow_all 后端下放行
            denied = await app.bus.publish(
                Event(name="console.command", data="/ping", source="chat")
            )
            allowed = await app.bus.publish(
                Event(
                    name="console.command",
                    data="/ping",
                    source="chat",
                    metadata={"user_id": "42"},
                )
            )
        finally:
            app_module.console_print = original
        assert event.cancelled is True
        assert printed == ["pong x", "[命令] 权限不足: 需要 cmd:command.ping", "pong "]
        assert denied.cancelled and allowed.cancelled

        # 有翻译器的事件：命令主体是统一 uid，而不是平台账号 ID
        workspace.plugin(
            "adapter",
            HEADER
            + """

class Adapter(FcatbotPlugin):
    name = "adapter"
    provides = {"translator.chat": None}

    def permission_subject(self, event):
        return str(event.metadata.get("account") or "")

    def permission_context(self, event):
        return {"platform": "chat"}
""",
        )
        assert app.rescan_plugins() == {"added": ["adapter"], "removed": []}
        assert (await app.plugins.enable("adapter"))[0]
        seen_subjects: list[str | None] = []

        async def spy(context, node):
            seen_subjects.append(context.user_id)
            return False

        app._command_router._is_allowed = spy
        await app.bus.publish(
            Event(
                name="console.command",
                data="/ping",
                source="chat",
                metadata={"account": "777"},
            )
        )
        uid = app.identity.resolve("chat", "777")
        assert uid is not None and seen_subjects == [uid]
    finally:
        await app.stop()


async def test_identity_is_tracked_for_message_events(workspace) -> None:
    workspace.configure(plugins={"data_dir": str(workspace.root / "data")})
    workspace.plugin(
        "adapter",
        HEADER
        + """

class Adapter(FcatbotPlugin):
    name = "adapter"
    provides = {"translator.chat": None}

    def permission_subject(self, event):
        return str(event.metadata.get("user_id") or "")

    def permission_context(self, event):
        return {"platform": "chat"}
""",
    )
    app = workspace.app()
    await app.start()
    try:
        from fcatbot import Event

        await app.bus.publish(
            Event(name="chat.message.group", source="chat", metadata={"user_id": 42})
        )
        uid = app.identity.resolve("chat", "42")
        assert uid is not None
        # 非消息事件不触发登记
        await app.bus.publish(
            Event(name="chat.notice", source="chat", metadata={"user_id": 43})
        )
        assert app.identity.resolve("chat", "43") is None
    finally:
        await app.stop()
    assert (workspace.root / "data" / "identity.json").exists()


async def test_rescan_and_config_reload_from_host(workspace) -> None:
    workspace.plugin(
        "p",
        HEADER
        + """

class P(FcatbotPlugin):
    name = "p"
    default_config = {"x": 1}
    seen = []

    def on_config_changed(self, old, new):
        self.seen.append((old["x"], new["x"]))
""",
    )
    workspace.single("late", recorder_source("late"))
    workspace.remove("late")
    app = workspace.app()
    await app.start()
    try:
        assert sorted(app.discovered_plugins) == ["p"]
        workspace.single("late", recorder_source("late"))
        assert app.rescan_plugins() == {"added": ["late"], "removed": []}
        assert "late" in app.discovered_plugins

        plugin = app.plugins.get("p")
        assert plugin is not None
        (workspace.root / "config" / "plugins" / "p.yaml").write_text(
            "x: 2\n", encoding="utf-8"
        )
        assert await app.reload_config() == []
        assert plugin.config == {"x": 2}
        assert plugin.seen == [(1, 2)]
        assert (await app.reload_plugin_config("late"))[0] is True
    finally:
        await app.stop()


# ---------------------------------------------------------------------------
# 内置命令（经真实注册表执行）
# ---------------------------------------------------------------------------


async def _run(app: FcatbotApp, *tokens: str) -> str | None:
    spec, args = app.commands.find(list(tokens))
    assert spec is not None and spec.handler is not None, tokens
    return await invoke(spec.handler, args)


async def test_builtin_commands_report_plugin_state(workspace) -> None:
    workspace.configure(plugins={"enabled": ["on"]})
    workspace.plugin("on", recorder_source("on"))
    workspace.plugin("off", recorder_source("off"))
    app = workspace.app()
    await app.start()
    try:
        plugins_out = await _run(app, "plugins", "-a")
        assert "[+]" in plugins_out and "on" in plugins_out and "off" in plugins_out
        info = await _run(app, "info", "on")
        assert "启用中" in info and "0.1.0" in info
        assert "未知插件" in (await _run(app, "info", "ghost"))  # type: ignore[operator]
        status = await _run(app, "status")
        assert "活跃插件" in status and "连接件" in status
        assert "core" in (await _run(app, "services"))  # type: ignore[operator]
        assert (await _run(app, "errors")) is not None
        health = await _run(app, "health")
        assert "on" in health  # type: ignore[operator]

        enabled = await _run(app, "enable", "off")
        assert enabled is not None and "off" in enabled
        disabled = await _run(app, "disable", "off")
        assert disabled is not None and "off" in disabled
        assert (await _run(app, "enable")) is not None  # 缺参数 → 用法提示
    finally:
        await app.stop()


async def test_builtin_reload_scan_and_help(workspace) -> None:
    workspace.plugin("p", recorder_source("p"))
    app = workspace.app()
    await app.start()
    try:
        assert "已重载" in (await _run(app, "reload", "p"))  # type: ignore[operator]
        assert "未在运行" in (await _run(app, "reload", "ghost"))  # type: ignore[operator]
        workspace.single("new", recorder_source("new"))
        scan = await _run(app, "scan")
        assert scan is not None and "new" in scan
        help_text = await _run(app, "help", "-a")
        assert help_text is not None and "help" in help_text and "reload" in help_text
        detail = await _run(app, "help", "reload")
        assert detail is not None and "reload <name>|all" in detail
    finally:
        await app.stop()


# ---------------------------------------------------------------------------
# 连接件与配置装配
# ---------------------------------------------------------------------------


class _RecordingTransport(Transport):
    """记录 start / stop 调用的假连接件；``fail=True`` 时启动即抛异常。"""

    transport = "rec"

    def __init__(
        self, bus: Any, calls: list[str], label: str, *, fail: bool = False
    ) -> None:
        super().__init__(bus, name=label, platform="mock")
        self._calls = calls
        self._label = label
        self._fail = fail

    async def start(self) -> None:
        self._calls.append(f"{self._label}:start")
        if self._fail:
            raise RuntimeError("boom")
        self._running = True

    async def stop(self) -> None:
        self._calls.append(f"{self._label}:stop")
        self._running = False

    async def send(self, payload: Any) -> Any:
        return None


async def _until(predicate, *, timeout: float = 2.0) -> None:
    """让出事件循环直到 ``predicate()`` 为真（有界等待，不靠固定 sleep）。"""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("等待条件超时")
        await asyncio.sleep(0)


async def test_transports_are_driven_per_instance_and_isolated(workspace) -> None:
    calls: list[str] = []
    app = workspace.app()
    from fcatbot.adapter.spec import TransportSpec

    # 直接注入假连接件，避免真实网络
    app._transports = {
        "bad": (
            TransportSpec(name="bad", platform="x", mode="forward_ws"),
            _RecordingTransport(app.bus, calls, "bad", fail=True),
        ),
        "good": (
            TransportSpec(name="good", platform="y", mode="forward_ws"),
            _RecordingTransport(app.bus, calls, "good"),
        ),
    }
    await app.start()
    try:
        await _until(lambda: "good:start" in calls and "bad:stop" in calls)
        assert sorted(app.transport_specs) == ["bad", "good"]
        # 第一个已启用的实例作为"主"连接件
        assert app.transport is app.transports["bad"]
    finally:
        await app.stop()
    assert "good:stop" in calls and app.transports == {}


def test_transport_config_shapes(workspace) -> None:
    app = workspace.app(
        transport={
            "connections": [
                {
                    "name": "a",
                    "platform": "napcat",
                    "mode": "forward_ws",
                    "forward_ws": {"url": "ws://x"},
                },
                {
                    "name": "b",
                    "platform": "napcat",
                    "mode": "http",
                    "http": {"port": 9999},
                },
                {"name": "c", "mode": "forward_ws"},
                {"name": "d", "enabled": False, "mode": "http"},
                {"name": "a", "mode": "http"},
                "not-a-dict",
            ]
        }
    )
    assert sorted(app.transport_specs) == ["a", "b"]
    assert app.transport_specs["b"].platform == "napcat"
    assert sorted(app.transports) == ["a", "b"]

    legacy = workspace.app(
        transport={"mode": "forward_ws", "forward_ws": {"url": "ws://legacy"}}
    )
    assert list(legacy.transport_specs) == ["default"]
    assert legacy.transport_specs["default"].platform == "unknown"

    none = workspace.app(transport={"mode": "none"})
    assert none.transport is None and none.transports == {}


def test_plugin_dirs_and_webui_config_from_file(workspace) -> None:
    workspace.configure(
        plugins={"dirs": "custom_plugins"},
        webui={"host": "0.0.0.0", "port": 9000, "password": "  ", "session_ttl": 60},
    )
    app = FcatbotApp(workspace.write_config())  # 不显式传目录：读配置里的 plugins.dirs
    assert [p.name for p in app._plugin_dirs] == ["custom_plugins"]
    assert app._webui_config["host"] == "0.0.0.0"
    assert app._webui_config["port"] == 9000
    assert app._webui_config["password"] is None
    assert app._webui_config["session_ttl"] == 60

    explicit = FcatbotApp(workspace.config_path, [Path("explicit")])
    assert [p.name for p in explicit._plugin_dirs] == ["explicit"]


def test_missing_or_broken_app_config_falls_back_to_defaults(tmp_path: Path) -> None:
    missing = FcatbotApp(tmp_path / "nope" / "app.yaml", [tmp_path / "plugins"])
    assert missing.services.has("user.identity")
    broken_path = tmp_path / "broken.yaml"
    broken_path.write_text(": : :\n", encoding="utf-8")
    broken = FcatbotApp(broken_path, [tmp_path / "plugins"])
    assert broken.transport is None


def test_cli_defaults_to_run_and_builds_parser(capsys) -> None:
    from fcatbot.app import _build_parser

    parser = _build_parser()
    args = parser.parse_args(["run", "-c", "x.yaml"])
    assert args.config == Path("x.yaml") and args.debug is False
    assert parser.parse_args(["new-plugin", "demo"]).name == "demo"
    with pytest.raises(SystemExit) as excinfo:
        main(["-h"])
    assert excinfo.value.code == 0
    assert "Fcatbot CLI" in capsys.readouterr().out


def test_describe_error_lists_hints() -> None:
    try:
        import no_such_module_xyz  # noqa: F401
    except ModuleNotFoundError as exc:
        text = describe_error(exc)
    assert "↳" in text and "no_such_module_xyz" in text


async def test_start_boot_webui_when_enabled(workspace) -> None:
    """WebUI 开启时 start() 要真正把服务拉起来，stop() 要把它关掉。"""
    import aiohttp

    workspace.configure(
        webui={"enabled": True, "host": "127.0.0.1", "port": 0, "auth_enabled": False}
    )
    app = workspace.app()
    await app.start()
    try:
        assert app._webui is not None
        port = app._webui._runner.addresses[0][1]  # port=0 → 由系统分配
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"http://127.0.0.1:{port}/api/plugins", timeout=2
            ) as resp:
                assert resp.status == 200
                assert "plugins" in await resp.json()
    finally:
        await app.stop()
    assert app._webui is None


async def test_start_without_webui_leaves_it_unbuilt(workspace) -> None:
    app = workspace.app()
    await app.start()
    try:
        assert app._webui is None
    finally:
        await app.stop()
