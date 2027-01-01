"""WebUI：访问凭据、页面契约、插件 API 与动态分派。

集成部分用一个最小 ``FakeApp``（真实的 :class:`PluginManager` + 真实配置文件）驱动
真实的 aiohttp 应用，不 mock 框架内部。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fcatbot import FcatbotPlugin, console_command
from fcatbot.kernel.commands import CommandRegistry, scan_plugin_commands
from fcatbot.kernel.events import EventBus
from fcatbot.kernel.identity import IdentityRegistry
from fcatbot.kernel.loader import PluginLoader
from fcatbot.kernel.manager import PluginManager
from fcatbot.kernel.permissions import AllowAllPermissionService
from fcatbot.kernel.services import ServiceRegistry
from fcatbot.kernel.userdata import UserDataStore
from fcatbot.webui.contract import WebUIPages
from fcatbot.webui.server import _PASSWORD_ALPHABET, WebUI

INDEX_HTML = "<html><body>DEMO-INDEX-OK</body></html>"


class FakeApp:
    """WebUI 需要的宿主表面：配置路径 + 插件管理器 + 几个运行时操作。"""

    def __init__(self, root: Path) -> None:
        self.config_path = root / "config" / "app.yaml"
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(
            yaml.safe_dump({"permissions": {"backend": "allow_all"}, "plugins": {}}),
            encoding="utf-8",
        )
        self.bus = EventBus()
        self.commands = CommandRegistry()
        self.plugins = PluginManager(
            loader=PluginLoader([root / "plugins"]),
            bus=self.bus,
            services=ServiceRegistry(),
            commands=self.commands,
            permissions=AllowAllPermissionService(),
            identity=IdentityRegistry(),
            userdata=UserDataStore(),
            app_config=yaml.safe_load(self.config_path.read_text(encoding="utf-8")),
            data_root=root / "data",
            config_dir=self.config_path.parent,
        )

    @property
    def discovered_plugins(self) -> dict[str, type]:
        return self.plugins.discovered

    async def enable_plugin(self, name: str) -> tuple[bool, str]:
        return await self.plugins.enable(name)

    async def disable_plugin(
        self, name: str, *, force: bool = False
    ) -> tuple[bool, str]:
        return await self.plugins.disable(name, force=force)

    async def reload_plugin(self, name: str) -> tuple[bool, str]:
        return await self.plugins.reload(name)

    async def reload_plugin_config(self, name: str) -> tuple[bool, str]:
        return await self.plugins.reload_config(name)

    def rescan_plugins(self) -> dict[str, list[str]]:
        return self.plugins.rescan()


class Demo(FcatbotPlugin):
    """最小插件：一个导航页 + 一个 JSON 接口 + 根静态目录。"""

    name = "Demo"

    def __init__(self) -> None:
        self.web_dir: Path | None = None

    def get_webui(self) -> WebUIPages:
        pages = WebUIPages()
        pages.add_page("Demo Panel", path="", description="d")

        async def hello(request: web.Request) -> web.StreamResponse:
            return web.json_response({"ok": True})

        pages.add_get("/api/hello", hello)
        if self.web_dir is not None:
            pages.add_static("/", self.web_dir)
        return pages


class Broken(FcatbotPlugin):
    name = "Bad"

    def get_webui(self) -> WebUIPages:
        raise RuntimeError("boom")


def _app_with(tmp_path: Path, *classes: type[FcatbotPlugin]) -> FakeApp:
    app = FakeApp(tmp_path)
    for cls in classes:
        app.plugins.register(cls)
    return app


async def _client(ui: WebUI) -> TestClient:
    client = TestClient(TestServer(ui._build_web_app()))
    await client.start_server()
    return client


def _web_dir(tmp_path: Path) -> Path:
    web_dir = tmp_path / "web"
    web_dir.mkdir()
    (web_dir / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    return web_dir


# ===========================================================================
# 访问凭据
# ===========================================================================


def test_password_generated_when_absent(tmp_path: Path) -> None:
    ui = WebUI(FakeApp(tmp_path))
    assert ui.password_generated is True
    assert len(ui._password) == 12
    assert set(ui._password) <= set(_PASSWORD_ALPHABET)


def test_generated_passwords_are_random(tmp_path: Path) -> None:
    app = FakeApp(tmp_path)
    assert len({WebUI(app)._password for _ in range(10)}) == 10


def test_configured_password_is_kept_and_checked(tmp_path: Path) -> None:
    ui = WebUI(FakeApp(tmp_path), password="manual-pw")
    assert ui._password == "manual-pw" and ui.password_generated is False
    assert ui._check_password("manual-pw") is True
    assert ui._check_password("wrong") is False
    assert ui._check_password("") is False


def test_report_prints_locally_once_and_never_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """密码不得进入日志（日志会被广播给 WebSocket 客户端）。"""
    ui = WebUI(FakeApp(tmp_path))
    printed: list[str] = []
    monkeypatch.setattr("fcatbot.frontend.console.console_print", printed.append)
    with caplog.at_level(0):
        assert ui.report_access_password() == ui._password
        assert ui.report_access_password() == ""  # 幂等：第二次不再打印，返回空串
    assert len(printed) == 1
    assert ui._password not in caplog.text


def test_configured_password_is_not_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    printed: list[str] = []
    monkeypatch.setattr("fcatbot.frontend.console.console_print", printed.append)
    assert WebUI(FakeApp(tmp_path), password="cfg").report_access_password() == ""
    assert printed == []


def test_host_wires_webui_config(tmp_path: Path) -> None:
    from fcatbot.app import FcatbotApp

    config_path = tmp_path / "app.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "permissions": {"backend": "allow_all"},
                "webui": {
                    "host": "127.0.0.1",
                    "port": 8765,
                    "password": "cfg-pw",
                    "secret_key": "cfg-key",
                    "session_ttl": 120,
                    "cookie_secure": True,
                },
            }
        ),
        encoding="utf-8",
    )
    app = FcatbotApp(config_path, [tmp_path / "plugins"])
    cfg = app._webui_config
    ui = WebUI(
        app,
        host=cfg["host"],
        port=cfg["port"],
        password=cfg["password"],
        secret_key=cfg["secret_key"],
        session_ttl=cfg["session_ttl"],
        cookie_secure=cfg["cookie_secure"],
    )
    assert ui._password == "cfg-pw" and ui.password_generated is False
    assert ui._secret_key == b"cfg-key"
    assert ui._session_ttl == 120 and ui._cookie_secure is True


# ===========================================================================
# 页面契约（纯逻辑）
# ===========================================================================


def test_pages_sorted_and_duplicate_path_replaced() -> None:
    pages = WebUIPages()
    pages.add_page("Zeta", path="zeta", order=1)
    pages.add_page("Alpha", path="alpha", order=1)
    pages.add_page("Middle", path="middle", order=5)
    pages.add_page("Root", path="", order=0)
    assert [p.title for p in pages.pages] == ["Root", "Alpha", "Zeta", "Middle"]

    pages.add_page("Zeta-Replaced", path="zeta", order=1)
    titles = [p.title for p in pages.pages]
    assert titles == ["Root", "Alpha", "Zeta-Replaced", "Middle"]
    assert sum(1 for p in pages.pages if p.path == "zeta") == 1


def test_resolve_with_params_head_fallback_and_methods() -> None:
    pages = WebUIPages()

    async def handler(request: web.Request) -> web.StreamResponse:  # pragma: no cover
        return web.Response(text="ok")

    pages.add_get("/api/hello", handler)
    pages.add_get("/item/{id}", handler)
    pages.add_route("*", "/anything", handler)

    assert pages.resolve("GET", "/api/hello") == (handler, {})
    assert pages.resolve("GET", "/item/42") == (handler, {"id": "42"})
    assert pages.resolve("GET", "/item/42/") is None  # {id} 不跨段
    assert pages.resolve("HEAD", "/api/hello") == (handler, {})  # HEAD 回退到 GET
    assert pages.resolve("POST", "/api/hello") is None
    for method in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"):
        assert pages.resolve(method, "/anything") is not None


def test_static_resolution_serves_files_and_blocks_traversal(tmp_path: Path) -> None:
    web_dir = _web_dir(tmp_path)
    (web_dir / "sub").mkdir()
    (web_dir / "sub" / "index.html").write_text("SUB-INDEX", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")

    pages = WebUIPages()
    pages.add_static("/", web_dir)

    assert pages.resolve_static("/").read_text(encoding="utf-8") == INDEX_HTML
    assert pages.resolve_static("/sub").read_text(encoding="utf-8") == "SUB-INDEX"
    assert pages.resolve_static("/missing.txt") is None
    assert pages.resolve_static("/../secret.txt") is None
    assert pages.resolve_static("/..%2fsecret.txt") is None


# ===========================================================================
# 集成：清单 / 动态分派 / 鉴权 / 插件 API
# ===========================================================================


async def test_pages_listing_and_plugin_dispatch(tmp_path: Path) -> None:
    app = _app_with(tmp_path, Demo)
    assert (await app.plugins.enable("Demo"))[0]
    app.plugins.get("Demo").web_dir = _web_dir(tmp_path)  # type: ignore[union-attr]
    ui = WebUI(app, auth_enabled=False)
    client = await _client(ui)
    try:
        resp = await client.get("/api/pages")
        assert resp.status == 200
        (page,) = (await resp.json())["pages"]
        assert (page["plugin"], page["title"], page["url"], page["order"]) == (
            "Demo",
            "Demo Panel",
            "/plugin/Demo/",
            100,
        )

        resp = await client.get("/plugin/Demo/")
        assert resp.status == 200 and (await resp.text()).strip() == INDEX_HTML.strip()

        resp = await client.get("/plugin/Demo/api/hello")  # 动态路由优先于静态资源
        assert resp.status == 200 and await resp.json() == {"ok": True}
    finally:
        await client.close()


async def test_broken_unknown_and_stopped_plugins_are_404(tmp_path: Path) -> None:
    app = _app_with(tmp_path, Demo, Broken)
    assert (await app.plugins.enable("Demo"))[0]
    assert (await app.plugins.enable("Bad"))[0]
    ui = WebUI(app, auth_enabled=False)
    client = await _client(ui)
    try:
        assert [
            p["plugin"]
            for p in (await (await client.get("/api/pages")).json())["pages"]
        ] == ["Demo"]
        assert (await client.get("/plugin/Bad/")).status == 404
        assert (await client.get("/plugin/Ghost/")).status == 404
        assert (await client.get("/plugin/..%2fetc")).status in (400, 404)

        # 停用后页面即时消失
        assert (await app.plugins.disable("Demo"))[0]
        assert (await (await client.get("/api/pages")).json())["pages"] == []
        assert (await client.get("/plugin/Demo/")).status == 404
    finally:
        await client.close()


async def test_auth_guards_api_and_pages(tmp_path: Path) -> None:
    app = FakeApp(tmp_path)
    ui = WebUI(app, auth_enabled=True, password="pw")
    client = await _client(ui)
    try:
        resp = await client.get("/api/pages")
        assert resp.status == 401
        assert (await resp.json())["need_login"] is True

        resp = await client.get("/plugin/Demo/", allow_redirects=False)
        assert resp.status == 302 and "/login" in resp.headers["Location"]

        assert (
            await client.post("/api/login", json={"password": "wrong"})
        ).status == 401
        resp = await client.post("/api/login", json={"password": "pw"})
        assert resp.status == 200
        assert (await client.get("/api/pages")).status == 200
        assert (await client.post("/api/logout")).status == 200
        assert (await client.get("/api/pages")).status == 401
    finally:
        await client.close()


async def test_plugin_api_toggle_reload_config_and_rescan(tmp_path: Path) -> None:
    app = _app_with(tmp_path, Demo)
    ui = WebUI(app, auth_enabled=False)
    client = await _client(ui)
    try:
        listing = (await (await client.get("/api/plugins")).json())["plugins"]
        assert listing[0]["name"] == "Demo" and listing[0]["activated"] is False

        resp = await client.post("/api/plugins/Demo/toggle", json={"enabled": True})
        body = await resp.json()
        assert resp.status == 200 and body["ok"] is True
        # enabled 缺省（= 全部）时启用不需要写白名单
        assert "plugins" not in yaml.safe_load(
            app.config_path.read_text(encoding="utf-8")
        ) or (
            "enabled"
            not in yaml.safe_load(app.config_path.read_text(encoding="utf-8"))[
                "plugins"
            ]
        )
        assert (await (await client.get("/api/plugins")).json())["plugins"][0][
            "activated"
        ] is True

        # 停用走黑名单并持久化；再启用则清空黑名单
        resp = await client.post("/api/plugins/Demo/toggle", json={"enabled": False})
        assert (await resp.json())["ok"] is True
        saved = yaml.safe_load(app.config_path.read_text(encoding="utf-8"))
        assert saved["plugins"]["disabled"] == ["Demo"]
        resp = await client.post("/api/plugins/Demo/toggle", json={"enabled": True})
        assert (await resp.json())["ok"] is True
        assert (
            "disabled"
            not in yaml.safe_load(app.config_path.read_text(encoding="utf-8"))[
                "plugins"
            ]
        )
        assert (
            await (
                await client.post("/api/plugins/Demo/toggle", json={"enabled": False})
            ).json()
        )["ok"] is True

        # 未知插件：名字合法但不存在 → 200 + ok=false；非法名字 → 400
        assert (
            await (
                await client.post("/api/plugins/Nope/toggle", json={"enabled": True})
            ).json()
        )["ok"] is False
        assert (await client.post("/api/plugins/Nope/reload", json={})).status == 200
        assert (await client.get("/api/plugins/Nope/config")).status == 200
        assert (await client.get("/api/plugins/bad%20name/config")).status == 400

        resp = await client.get("/api/plugins/Demo/config")
        assert resp.status == 200 and (await resp.json())["exists"] is False

        resp = await client.put(
            "/api/plugins/Demo/config", json={"content": "not: [valid"}
        )
        assert resp.status == 400  # YAML 语法错误
        resp = await client.put("/api/plugins/Demo/config", json={"content": "a: 1\n"})
        assert resp.status == 200 and (await resp.json())["ok"] is True

        resp = await client.post("/api/plugins/rescan", json={})
        assert resp.status == 200 and (await resp.json())["ok"] is True
        resp = await client.post("/api/plugins/Demo/reload", json={})
        assert (
            resp.status == 200 and (await resp.json())["ok"] is False
        )  # 未在运行，不能重载
    finally:
        await client.close()


async def test_websocket_console_runs_commands(tmp_path: Path) -> None:
    class Admin(FcatbotPlugin):
        name = "core"

        @console_command("ping", help="ping")
        async def ping(self, args: list[str]) -> str:
            return "pong " + " ".join(args)

    app = FakeApp(tmp_path)
    for spec in scan_plugin_commands(Admin(), "core"):
        app.commands.register(spec)
    ui = WebUI(app, auth_enabled=False)
    client = await _client(ui)
    try:
        ws = await client.ws_connect("/api/console")

        async def collect(*, stop_after: str) -> list[dict[str, Any]]:
            """读到指定类型的消息为止（跳过连接时的欢迎信息）。"""
            messages: list[dict[str, Any]] = []
            while True:
                message = await ws.receive_json()
                messages.append(message)
                if message["type"] == stop_after:
                    return messages

        def command(text: str) -> dict[str, str]:
            return {"type": "command", "text": text}

        await ws.send_json(command("ping a"))
        messages = await collect(stop_after="output")
        assert {"type": "prompt", "text": "> ping a"} in messages
        assert messages[-1] == {"type": "output", "text": "pong a"}

        await ws.send_json(command("nope"))
        assert (await collect(stop_after="error"))[-1]["type"] == "error"
        await ws.close()
    finally:
        await client.close()
