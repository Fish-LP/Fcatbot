"""宿主装配: 连接件 / HTTP 客户端的**输入参数**来自 ``config/app.yaml``。

覆盖 ``FcatbotApp._build_transport``  对各配置形态的解析:

- ``transport.mode: none``（默认）→ 不启用连接件
- ``transport.mode: forward_ws`` → ``ForwardWebSocketTransport``（url/token/headers/重连/心跳）
- ``transport.mode: http`` → ``HttpTransport``（host/port/path/api_base_url）
- 未知 mode / forward_ws 缺 url → 跳过（返回 ``None``，不抛异常）
- ``api.base_url`` → ``ApiClient``
- ``plugins.dirs`` → 插件目录（CLI 已不再提供 ``-p``）
- ``webui.{enabled,host,port}`` → WebUI 启动参数（CLI 已不再提供 ``--webui*``）

注: 本测试只验证**构造**（读取输入参数），不启动网络（``start()`` 在 ``run()`` 中调用）。

运行: ``.venv\\Scripts\\python.exe -m pytest tests -q``
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import yaml

from fcatbot import app as host_app
from fcatbot.adapter.spec import TransportSpec
from fcatbot.adapter.transports import (
    ForwardWebSocketTransport,
    HttpTransport,
    Transport,
)


def _make_app(
    tmp_path: Path,
    *,
    transport: dict | None = None,
    api: dict | None = None,
    plugins: dict | None = None,
    webui: dict | None = None,
) -> host_app.FcatbotApp:
    config: dict = {"permissions": {"backend": "allow_all"}}
    if transport is not None:
        config["transport"] = transport
    if api is not None:
        config["api"] = api
    if plugins is not None:
        config["plugins"] = plugins
    if webui is not None:
        config["webui"] = webui
    path = tmp_path / "app.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return host_app.FcatbotApp(path, [tmp_path / "plugins"])


def _write_config(tmp_path: Path, config: dict) -> Path:
    path = tmp_path / "app.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# transport
# ---------------------------------------------------------------------------


def test_transport_none_by_default(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    assert app.transport is None


def test_transport_none_mode(tmp_path: Path) -> None:
    app = _make_app(tmp_path, transport={"mode": "none"})
    assert app.transport is None


def test_transport_forward_ws_params(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        transport={
            "mode": "forward_ws",
            "forward_ws": {
                "url": "ws://127.0.0.1:9999/onebot/v11/ws",
                "token": "s3cr3t",
                "headers": {"X-Test": "1"},
                "reconnect": False,
                "reconnect_delay": 2.0,
                "max_reconnect_delay": 10.0,
                "heartbeat": 15.0,
            },
        },
    )
    transport = app.transport
    assert isinstance(transport, ForwardWebSocketTransport)
    assert transport.url == "ws://127.0.0.1:9999/onebot/v11/ws"
    assert transport.running is False


def test_transport_forward_ws_missing_url_skipped(tmp_path: Path) -> None:
    app = _make_app(tmp_path, transport={"mode": "forward_ws", "forward_ws": {}})
    assert app.transport is None


def test_transport_http_params(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        transport={
            "mode": "http",
            "http": {
                "host": "0.0.0.0",
                "port": 9000,
                "path": "/callback",
                "api_base_url": "http://127.0.0.1:3000/",
            },
        },
    )
    transport = app.transport
    assert isinstance(transport, HttpTransport)
    assert transport.port == 9000
    assert transport.url == "http://0.0.0.0:9000/callback"


def test_transport_unknown_mode_skipped(tmp_path: Path) -> None:
    app = _make_app(tmp_path, transport={"mode": "reverse_ws"})
    assert app.transport is None


# ---------------------------------------------------------------------------
# 其余运行参数也从配置文件读取（CLI 只保留 -c/--config）
# ---------------------------------------------------------------------------


def test_plugin_dirs_from_config(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        {"permissions": {"backend": "allow_all"}, "plugins": {"dirs": ["a", "b"]}},
    )
    app = host_app.FcatbotApp(path)
    assert app._plugin_dirs == [Path("a"), Path("b")]


def test_plugin_dirs_default(tmp_path: Path) -> None:
    path = _write_config(tmp_path, {"permissions": {"backend": "allow_all"}})
    assert host_app.FcatbotApp(path)._plugin_dirs == [Path("plugins")]


def test_plugin_dirs_explicit_override(tmp_path: Path) -> None:
    path = _write_config(tmp_path, {"permissions": {"backend": "allow_all"}})
    app = host_app.FcatbotApp(path, [tmp_path / "custom"])
    assert app._plugin_dirs == [tmp_path / "custom"]


def test_webui_config_defaults(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    assert app._webui_config == {
        "enabled": True,
        "host": "127.0.0.1",
        "port": 8765,
        "password": None,
        "auth_enabled": True,
        "secret_key": None,
        "session_ttl": 604800,
        "cookie_secure": False,
    }


def test_webui_config_from_file(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        webui={
            "enabled": False,
            "host": "0.0.0.0",
            "port": 9001,
            "password": "  s3cr3t  ",
            "secret_key": "sign-key",
            "session_ttl": 60,
            "cookie_secure": True,
        },
    )
    assert app._webui_config == {
        "enabled": False,
        "host": "0.0.0.0",
        "port": 9001,
        "password": "s3cr3t",  # 去空字符串
        "auth_enabled": True,
        "secret_key": "sign-key",
        "session_ttl": 60,
        "cookie_secure": True,
    }


def test_webui_blank_password_falls_back_to_generated(tmp_path: Path) -> None:
    app = _make_app(tmp_path, webui={"password": "   "})
    assert app._webui_config["password"] is None


# ---------------------------------------------------------------------------
# ws_task 驱动真实连接后端（取代模拟 sdk.raw 的假循环）
# ---------------------------------------------------------------------------


class _RecordingTransport(Transport):
    """记录 start/stop 调用顺序的假连接件。"""

    transport = "ws"

    def __init__(self, bus: Any, calls: list[str]) -> None:
        super().__init__(bus)
        self._calls = calls

    async def start(self) -> None:
        self._running = True
        self._calls.append("start")

    async def stop(self) -> None:
        self._running = False
        self._calls.append("stop")

    async def send(self, payload: Any) -> Any:  # pragma: no cover - 未使用
        return None


async def _wait_for(predicate: Any, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("等待条件超时")


def test_ws_task_drives_transport(tmp_path: Path) -> None:
    """``_ws_loop``（ws_task）应在收到停止信号后启停连接件。"""

    async def scenario() -> None:
        app = _make_app(tmp_path, transport={"mode": "none"})
        calls: list[str] = []
        spec = TransportSpec(name="default", platform="unknown", mode="forward_ws")
        app._transports = {"default": (spec, _RecordingTransport(app._bus, calls))}

        task = asyncio.create_task(app._ws_loop(), name="ws")
        await _wait_for(lambda: "start" in calls)
        app._request_shutdown()
        await asyncio.wait_for(task, timeout=2.0)

        assert calls == ["start", "stop"]

    asyncio.run(scenario())


def test_ws_task_without_transport_returns(tmp_path: Path) -> None:
    """未启用连接件时 ``ws_task`` 应立即返回（不发假事件）。"""

    async def scenario() -> None:
        app = _make_app(tmp_path, transport={"mode": "none"})
        assert app.transport is None
        await asyncio.wait_for(app._ws_loop(), timeout=1.0)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# transport.connections: 多连接件实例（每项自带 name / platform / mode）
# ---------------------------------------------------------------------------


def test_transport_connections_multi(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        transport={
            "connections": [
                {
                    "name": "napcat-main",
                    "platform": "napcat",
                    "mode": "forward_ws",
                    "forward_ws": {"url": "ws://127.0.0.1:3001"},
                },
                {
                    "name": "llonebot-http",
                    "platform": "llonebot",
                    "mode": "http",
                    "http": {"host": "0.0.0.0", "port": 8081, "path": "/onebot"},
                },
            ]
        },
    )
    assert set(app.transports) == {"napcat-main", "llonebot-http"}
    assert isinstance(app.transports["napcat-main"], ForwardWebSocketTransport)
    assert isinstance(app.transports["llonebot-http"], HttpTransport)
    assert app.transport_specs["napcat-main"].platform == "napcat"
    assert app.transport_specs["llonebot-http"].platform == "llonebot"
    # 实例上携带 name / platform，事件元数据依赖它们
    assert app.transports["napcat-main"].name == "napcat-main"
    assert app.transports["napcat-main"].platform == "napcat"
    # 无 default 时 transport 回退到首个实例
    assert app.transport is app.transports["napcat-main"]


def test_transport_connections_disabled_skipped(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        transport={
            "connections": [
                {
                    "name": "on",
                    "platform": "napcat",
                    "mode": "forward_ws",
                    "forward_ws": {"url": "ws://127.0.0.1:1"},
                },
                {
                    "name": "off",
                    "platform": "napcat",
                    "mode": "forward_ws",
                    "enabled": False,
                    "forward_ws": {"url": "ws://127.0.0.1:2"},
                },
            ]
        },
    )
    assert set(app.transports) == {"on"}


def test_transport_connections_name_conflict_keeps_first(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        transport={
            "connections": [
                {
                    "name": "dup",
                    "platform": "a",
                    "mode": "forward_ws",
                    "forward_ws": {"url": "ws://127.0.0.1:1"},
                },
                {
                    "name": "dup",
                    "platform": "b",
                    "mode": "forward_ws",
                    "forward_ws": {"url": "ws://127.0.0.1:2"},
                },
            ]
        },
    )
    assert set(app.transports) == {"dup"}
    assert app.transport_specs["dup"].platform == "a"


def test_transport_connections_invalid_items_skipped(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        transport={
            "connections": [
                {"platform": "no-name", "mode": "forward_ws"},
                {"name": "no-url", "platform": "x", "mode": "forward_ws"},
                {"name": "bad-mode", "platform": "x", "mode": "reverse_ws"},
                {
                    "name": "ok",
                    "platform": "x",
                    "mode": "forward_ws",
                    "forward_ws": {"url": "ws://127.0.0.1:1"},
                },
            ]
        },
    )
    assert set(app.transports) == {"ok"}


def test_transport_legacy_config_becomes_default_instance(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        transport={"mode": "forward_ws", "forward_ws": {"url": "ws://x:1"}},
    )
    assert isinstance(app.transport, ForwardWebSocketTransport)
    assert app.transport.name == "default"
    assert app.transport_specs["default"].platform == "unknown"


class _FailingTransport(Transport):
    """``start()`` 抛异常的假连接件，用于验证实例级故障隔离。"""

    transport = "ws"

    def __init__(self, bus: Any, calls: list[str], label: str) -> None:
        super().__init__(bus)
        self._calls = calls
        self._label = label

    async def start(self) -> None:
        self._calls.append(f"{self._label}:start")
        raise RuntimeError("boom")

    async def stop(self) -> None:
        self._calls.append(f"{self._label}:stop")

    async def send(self, payload: Any) -> Any:  # pragma: no cover - 未使用
        return None


def test_transport_failure_isolated_between_instances(tmp_path: Path) -> None:
    """一个连接件启动失败不应影响其他连接件。"""

    async def scenario() -> None:
        app = _make_app(tmp_path, transport={"mode": "none"})
        calls: list[str] = []
        app._transports = {
            "bad": (
                TransportSpec(name="bad", platform="x", mode="forward_ws"),
                _FailingTransport(app._bus, calls, "bad"),
            ),
            "good": (
                TransportSpec(name="good", platform="y", mode="forward_ws"),
                _RecordingTransport(app._bus, calls),
            ),
        }

        task = asyncio.create_task(app._ws_loop(), name="ws")
        await _wait_for(lambda: "start" in calls and "bad:stop" in calls)
        app._request_shutdown()
        await asyncio.wait_for(task, timeout=2.0)

        assert "start" in calls  # 健康实例正常启动
        assert "stop" in calls  # 健康实例随停止信号停止
        assert "bad:stop" in calls  # 失败实例仍执行了 stop

    asyncio.run(scenario())
