"""端到端验证：用假的 OneBot11 / QQ 网关 + HTTP 服务，驱动真实的 Fcatbot 装配流程。

运行（需先安装补丁版 fcatbot 4.3.2、pytest、pytest-asyncio、aiohttp、Pillow、mcstatus）::

    python -m pytest devtools/tests -q

``f3d``（MCCheck 的 3D 渲染依赖）未安装时，全量加载测试会自动跳过 MCCheck。

覆盖：
- NapcatAdapter：WS 连接 → 协议检测 → napcat.message.group → API 调用（echo 应答路由）
- TencentAdapter：token / gateway / HELLO→IDENTIFY→READY → tencent.message.group_at →
  富媒体上传 + 发送
- MainChat：chat.message.* 归一化、权限翻译器、会话 / 回复
- PluginLoader：业务插件 ``from adapter... import`` 的延后重试
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import pytest_asyncio
import yaml
from aiohttp import web
from pluginforge import PluginManager

from fcatbot import CommandRegistry, EventBus, FcatbotPlugin, ServiceRegistry
from fcatbot.kernel.events import Event
from fcatbot.kernel.integration import IntegrationLayer
from fcatbot.kernel.loader import PluginLoader
from fcatbot.kernel.permissions import AllowAllPermissionService

HERE = Path(__file__).resolve().parent
#: 插件目录（默认：交付包里的 plugins/；可用环境变量 FCATBOT4_PLUGINS 覆盖）
PLUGINS_DIR = Path(
    os.environ.get("FCATBOT4_PLUGINS") or HERE.parent.parent / "plugins"
).resolve()


# ======================================================================
# 假 OneBot11（NapCat）服务端
# ======================================================================


class FakeOneBot:
    def __init__(self) -> None:
        self.actions: list[dict[str, Any]] = []
        self.frames: list[dict[str, Any]] = []
        self.ws: Any = None
        self._next_id = 100

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/ws", self._handle)
        return app

    async def _handle(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.ws = ws
        await self.push(
            {
                "post_type": "meta_event",
                "meta_event_type": "lifecycle",
                "sub_type": "connect",
                "time": 1700000000,
                "self_id": 10001,
            }
        )
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                req = json.loads(msg.data)
                self.actions.append(req)
                await ws.send_json(
                    {
                        "status": "ok",
                        "retcode": 0,
                        "echo": req.get("echo"),
                        "data": (
                            {"message_id": self._next_id}
                            if "send_" in req.get("action", "")
                            else {}
                        ),
                    }
                )
                self._next_id += 1
        return ws

    async def push(self, frame: dict[str, Any]) -> None:
        self.frames.append(frame)
        if self.ws is not None:
            await self.ws.send_json(frame)

    def group_message(self, **extra: Any) -> dict[str, Any]:
        frame = {
            "post_type": "message",
            "message_type": "group",
            "sub_type": "normal",
            "time": 1700000001,
            "self_id": 10001,
            "user_id": 20002,
            "group_id": 30003,
            "group_name": "测试群",
            "message_seq": 1,
            "message_id": 500,
            "real_id": 1,
            "real_seq": "1",
            "message": [
                {"type": "at", "data": {"qq": "10001"}},
                {"type": "text", "data": {"text": " /mcc Steve"}},
            ],
            "raw_message": "[CQ:at,qq=10001] /mcc Steve",
            "sender": {
                "user_id": 20002,
                "nickname": "小明",
                "card": "",
                "role": "member",
            },
        }
        frame.update(extra)
        return frame


# ======================================================================
# 假 QQ 开放平台：HTTP + WebSocket 网关
# ======================================================================


class FakeTencent:
    def __init__(self) -> None:
        self.http_calls: list[tuple[str, str, Any]] = []
        self.ws_frames: list[dict[str, Any]] = []
        self.ws: Any = None
        self.ws_url = ""
        self.identify: dict[str, Any] | None = None
        self._ready = asyncio.Event()
        #: 为 True 时，带 msg_id 的发送一律返回官方错误 40034128（被动回复额度用尽）
        self.quota_exhausted = False

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/app/getAppAccessToken", self._token)
        app.router.add_get("/gateway/bot", self._gateway)
        app.router.add_get("/users/@me", self._me)
        app.router.add_route("*", "/v2/{tail:.*}", self._v2)
        app.router.add_get("/ws", self._ws)
        return app

    async def _token(self, request: web.Request) -> web.Response:
        self.http_calls.append(("POST", "/token", await request.json()))
        return web.json_response({"access_token": "FAKE_TOKEN", "expires_in": 7200})

    async def _gateway(self, request: web.Request) -> web.Response:
        self.http_calls.append(("GET", "/gateway", None))
        return web.json_response({"url": self.ws_url, "shards": 1})

    async def _me(self, request: web.Request) -> web.Response:
        self.http_calls.append(("GET", "/users/@me", None))
        return web.json_response({"id": "robot", "username": "测试机器人", "bot": True})

    async def _v2(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else None
        self.http_calls.append((request.method, request.path, body))
        if self.quota_exhausted and isinstance(body, dict) and body.get("msg_id"):
            return web.json_response(
                {"err_code": 40034128, "message": "被动回复时间或次数超限"}, status=400
            )
        if request.path.endswith("/files"):
            return web.json_response({"file_info": "FILE_INFO_123", "ttl": 300})
        if request.method == "DELETE":
            return web.Response(status=204)
        return web.json_response(
            {"id": "MSG_ID_" + str(len(self.http_calls)), "timestamp": "t"}
        )

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.ws = ws
        await ws.send_json({"op": 10, "d": {"heartbeat_interval": 30000}})
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            frame = json.loads(msg.data)
            self.ws_frames.append(frame)
            if frame.get("op") == 2:
                self.identify = frame
                await ws.send_json(
                    {
                        "op": 0,
                        "s": 1,
                        "t": "READY",
                        "d": {
                            "session_id": "SID",
                            "user": {"id": "robot", "username": "bot"},
                        },
                    }
                )
                self._ready.set()
            elif frame.get("op") == 1:
                await ws.send_json({"op": 11})
        return ws

    async def dispatch(self, t: str, d: dict[str, Any]) -> None:
        await self.ws.send_json({"op": 0, "s": 10, "t": t, "d": d})

    async def wait_ready(self) -> None:
        await asyncio.wait_for(self._ready.wait(), 5)


# ======================================================================
# 无头宿主：复刻 FcatbotApp 的装配（不起控制台 / WebUI）
# ======================================================================


class HeadlessHost:
    def __init__(
        self, app_yaml: dict[str, Any], tmp: str, *, full: bool = False
    ) -> None:
        self.tmp = tmp
        Path(tmp, "config", "plugins").mkdir(parents=True, exist_ok=True)
        self.bus = EventBus(slow_handler_warn=None)
        self.permissions = AllowAllPermissionService()
        self.services = ServiceRegistry()
        self.commands = CommandRegistry()
        self.transports: dict[str, Any] = {}
        self.specs: dict[str, Any] = {}
        self._build_transports(app_yaml)
        self.pm = PluginManager(
            str(Path(tmp, "config", "app.yaml")),
            api_version="1",
            app_version="4.3.2",
            app_id="fcatbot",
            pre_activate=self._pre_activate,
        )
        self.integration = IntegrationLayer(
            self.pm, self.bus, self.services, self.commands
        )
        if full:
            self.loader = PluginLoader([PLUGINS_DIR])
        else:
            # 只加载 adapter 包（单个适配器的端到端测试用）
            only = Path(tmp, "plugins")
            only.mkdir(parents=True, exist_ok=True)
            link = only / "adapter"
            if not link.exists():
                link.symlink_to(PLUGINS_DIR / "adapter")
            self.loader = PluginLoader([only])
        self.discovered: dict[str, type] = {}

    def _build_transports(self, app_yaml: dict[str, Any]) -> None:
        from fcatbot.adapter.spec import TransportSpec
        from fcatbot.adapter.transports import ForwardWebSocketTransport

        for raw in (app_yaml.get("transport") or {}).get("connections") or []:
            spec = TransportSpec(
                name=raw["name"],
                platform=raw.get("platform", "unknown"),
                mode=raw["mode"],
                enabled=True,
                options=dict(raw.get(raw["mode"]) or {}),
            )
            if spec.mode == "forward_ws":
                self.transports[spec.name] = ForwardWebSocketTransport(
                    self.bus,
                    spec.options["url"],
                    name=spec.name,
                    platform=spec.platform,
                )
            self.specs[spec.name] = spec

    def _pre_activate(self, plugin, app_config: dict) -> bool:
        from fcatbot.app import safe_name

        plugin._bus = self.bus
        plugin._permissions = self.permissions
        plugin._services = self.services
        plugin._transport = next(iter(self.transports.values()), None)
        plugin._transports = self.transports
        plugin._transport_platforms = {n: s.platform for n, s in self.specs.items()}
        plugin._data_dir = Path(self.tmp) / "data" / "plugins" / safe_name(plugin.name)
        plugin._config_file = (
            Path(self.tmp) / "config" / "plugins" / f"{plugin.name}.yaml"
        )
        plugin._debug = False
        self.services.register_from_plugin(plugin)
        return True

    async def start(
        self, *, enable: list[str] | None = None, allow_register_errors: bool = False
    ) -> None:
        self.bus.start()
        classes = self.loader.discover()
        errors = list(self.loader.last_result.errors) if self.loader.last_result else []
        # WordsLetters 仍是作者标记的「未迁移」停用插件：允许且只允许它报 no BasePlugin
        other = [
            e
            for e in errors
            if not (e.name == "WordsLetters" and "no BasePlugin" in str(e))
        ]
        # 个别插件的第三方依赖（如 MCCheck 的 f3d）在本环境缺失时允许其加载失败
        other = [e for e in other if "No module named" not in str(e)]
        assert not other, [str(e) for e in other]
        if enable is not None:
            classes = [c for c in classes if c.name in enable]
        self.discovered = {c.name: c for c in classes}
        result = self.pm.register_plugins(classes)
        if not allow_register_errors:
            assert not result.errors, [
                str(e.user_facing_message) for e in result.errors
            ]
        failed = await self.integration.start_all()
        assert not failed, failed
        for transport in self.transports.values():
            await transport.start()

    async def stop(self) -> None:
        await self.integration.stop_all()
        for transport in self.transports.values():
            await transport.stop()
        self.pm.deactivate_all()
        await self.bus.close()

    def plugin(self, name: str) -> Any:
        return next(p for p in self.pm.get_active_plugins() if p.name == name)


@pytest.fixture
def plugin_config_dir(tmp_path: Path) -> Path:
    return tmp_path


# ======================================================================
# 测试
# ======================================================================


def adapter_module():
    """取**加载器注册的** ``adapter`` 模块（避免测试进程提前 import 造成类身份分裂）。"""

    return sys.modules["adapter"]


def with_probe(host: "HeadlessHost", define):
    """让 loader 发现 adapter 之后再用它定义探针插件，并把探针追加到发现结果里。"""
    original = host.loader.discover

    def discover_with_probe():
        classes = original()
        return classes + [define(adapter_module())]

    host.loader.discover = discover_with_probe  # type: ignore[method-assign]


@pytest_asyncio.fixture
async def onebot():
    fake = FakeOneBot()
    runner = web.AppRunner(fake.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    fake.url = f"ws://127.0.0.1:{port}/ws"
    yield fake
    await runner.cleanup()


@pytest_asyncio.fixture
async def tencent(monkeypatch):
    fake = FakeTencent()
    runner = web.AppRunner(fake.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    base = f"http://127.0.0.1:{port}"
    fake.ws_url = f"ws://127.0.0.1:{port}/ws"
    fake.base_url = base
    yield fake
    await runner.cleanup()


def write_app_yaml(tmp: Path, connections: list[dict[str, Any]]) -> dict[str, Any]:
    return {"transport": {"connections": connections}}


@pytest.mark.asyncio
async def test_napcat_to_mainchat_roundtrip(tmp_path: Path, onebot: FakeOneBot):
    received: list[Any] = []

    def define(adapter):
        class Probe(adapter.ChatPlugin):
            name = "Probe"

            @adapter.on_chat("group")
            async def on_group(self, event: Event) -> None:
                received.append(event.data)
                assert await self.has_permission_for(event, "probe.use")
                await event.data.reply(
                    adapter.Message("结果：").image("base64://iVBORw0KGgo=")
                )

        return Probe

    app_yaml = write_app_yaml(
        tmp_path,
        [
            {
                "name": "any-name-works",
                "platform": "napcat",
                "mode": "forward_ws",
                "forward_ws": {"url": onebot.url},
            },
        ],
    )
    host = HeadlessHost(app_yaml, str(tmp_path))
    with_probe(host, define)
    await host.start(enable=["NapcatAdapter", "MainChat", "Probe"])
    try:
        await asyncio.sleep(0.2)
        await onebot.push(onebot.group_message())
        await asyncio.sleep(0.4)
        assert len(received) == 1
        msg = received[0]
        assert msg.platform == "napcat" and msg.is_group and msg.group_id == "30003"
        assert msg.user_id == "20002" and msg.text == "/mcc Steve" and msg.at_me
        assert (
            msg.permission["platform"] == "napcat"
            and msg.permission["group"] == "30003"
        )
        sends = [a for a in onebot.actions if a["action"] == "send_group_msg"]
        assert len(sends) == 1
        params = sends[0]["params"]
        assert str(params["group_id"]) == "30003"
        # NapCat 支持引用回复：reply() 默认带 reply 段（渲染成引用）
        assert [seg["type"] for seg in params["message"]] == ["reply", "text", "image"]
        assert params["message"][0]["data"]["id"] == "500"
        assert params["message"][1]["data"]["text"] == "结果："
        assert params["message"][2]["data"]["file"].startswith("base64://")
        assert host.plugin("NapcatAdapter").health()["status"] == "ok"
    finally:
        await host.stop()


@pytest.mark.asyncio
async def test_tencent_to_mainchat_roundtrip(tmp_path: Path, tencent: FakeTencent):
    received: list[Any] = []

    def define(adapter):
        class Probe(adapter.ChatPlugin):
            name = "Probe"

            @adapter.on_chat("group")
            async def on_group(self, event: Event) -> None:
                received.append(event.data)
                await event.data.reply(adapter.Message("你好 ").at("U1"))
                await event.data.reply(
                    adapter.Message(adapter.Image("https://example.com/a.png"))
                )

        return Probe

    app_yaml = write_app_yaml(tmp_path, [])
    host = HeadlessHost(app_yaml, str(tmp_path))
    (tmp_path / "config" / "plugins" / "TencentAdapter.yaml").write_text(
        yaml.safe_dump({"AppID": 123, "AppSecret": "secret", "Sandbox": False}),
        encoding="utf-8",
    )

    def define_with_patch(adapter):
        client = adapter.tencent.api.client.QQAPIClient
        client.TOKEN_ENDPOINT = tencent.base_url + "/app/getAppAccessToken"
        client.BASE_URL_PROD = tencent.base_url
        client.BASE_URL_SANDBOX = tencent.base_url
        return define(adapter)

    with_probe(host, define_with_patch)
    await host.start(enable=["TencentAdapter", "MainChat", "Probe"])
    try:
        await tencent.wait_ready()
        assert tencent.identify and tencent.identify["d"]["token"] == "QQBot FAKE_TOKEN"
        await tencent.dispatch(
            "GROUP_AT_MESSAGE_CREATE",
            {
                "id": "MSG_A",
                "content": " /mcc Steve",
                "group_openid": "G1",
                "author": {
                    "member_openid": "U1",
                    "member_nickname": "小明",
                    "member_role": "admin",
                },
                "attachments": [],
            },
        )
        await asyncio.sleep(0.5)
        assert len(received) == 1
        msg = received[0]
        assert (
            msg.platform == "tencent" and msg.group_id == "G1" and msg.user_id == "U1"
        )
        assert msg.text == "/mcc Steve" and msg.at_me and msg.user_name == "小明"
        assert msg.permission["level"] == "admin" and msg.permission["admin"] == "true"
        texts = [
            c
            for c in tencent.http_calls
            if c[1].endswith("/messages") and c[0] == "POST"
        ]
        assert texts, tencent.http_calls
        assert texts[0][2]["content"] == '你好 <qqbot-at-user id="U1" />'
        assert texts[0][2]["msg_id"] == "MSG_A" and texts[0][2]["msg_seq"] == 1
        files = [c for c in tencent.http_calls if c[1].endswith("/files")]
        assert files and files[0][2]["url"] == "https://example.com/a.png"
        assert texts[1][2]["media"] == {"file_info": "FILE_INFO_123"}
        assert texts[1][2]["msg_seq"] == 2
        assert host.plugin("TencentAdapter").status == "online"
    finally:
        await host.stop()


@pytest.mark.asyncio
async def test_message_sent_and_loader_deferral(tmp_path: Path, onebot: FakeOneBot):
    """NapCat 的 message_sent 上报应分发为 napcat.message_sent.*；加载器应能延后重试依赖 adapter 的插件。"""
    got: list[str] = []
    from fcatbot import on_event

    class Probe(FcatbotPlugin):
        name = "Probe2"

        @on_event("napcat.message_sent.group")
        async def on_sent(self, event: Event) -> None:
            got.append(event.data.extract_plain_text())

    app_yaml = write_app_yaml(
        tmp_path,
        [
            {
                "name": "nc",
                "platform": "napcat",
                "mode": "forward_ws",
                "forward_ws": {"url": onebot.url},
            },
        ],
    )
    host = HeadlessHost(app_yaml, str(tmp_path))
    with_probe(host, lambda adapter: Probe)
    await host.start(enable=["NapcatAdapter", "Probe2"])
    try:
        await asyncio.sleep(0.2)
        await onebot.push(onebot.group_message(post_type="message_sent"))
        await asyncio.sleep(0.3)
        assert [g.strip() for g in got] == ["/mcc Steve"]
    finally:
        await host.stop()
    assert "NapcatAdapter" in host.discovered  # noqa: F841 - 仅为可读性


def test_loader_defers_plugins_importing_later_siblings(tmp_path: Path):
    """按字母序排在 adapter 之前的插件若 import adapter，第一轮失败后应自动重试成功。"""
    plugins_dir = tmp_path / "plugins"
    # aaa_user 按字母序先被扫描，但它 import 的 zzz_lib 排在最后
    (plugins_dir / "aaa_user").mkdir(parents=True)
    (plugins_dir / "aaa_user" / "__init__.py").write_text(
        "from zzz_lib import FLAG\n"
        "from fcatbot import FcatbotPlugin\n"
        "class AaaUser(FcatbotPlugin):\n    name = 'AaaUser'\n    flag = FLAG\n"
        "__plugins__ = [AaaUser]\n",
        encoding="utf-8",
    )
    (plugins_dir / "zzz_lib").mkdir()
    (plugins_dir / "zzz_lib" / "__init__.py").write_text(
        "from fcatbot import FcatbotPlugin\n"
        "FLAG = 42\n"
        "class ZzzLib(FcatbotPlugin):\n    name = 'ZzzLib'\n"
        "__plugins__ = [ZzzLib]\n",
        encoding="utf-8",
    )
    loader = PluginLoader([plugins_dir])
    classes = loader.discover()
    assert loader.last_result is not None and not loader.last_result.errors
    assert sorted(c.name for c in classes) == ["AaaUser", "ZzzLib"]
    assert next(c for c in classes if c.name == "AaaUser").flag == 42
    # 真正缺依赖（第三方包）的插件不应被延后，而是直接报错
    (plugins_dir / "aab_broken").mkdir()
    (plugins_dir / "aab_broken" / "__init__.py").write_text(
        "import definitely_not_installed_pkg\n",
        encoding="utf-8",
    )
    loader = PluginLoader([plugins_dir])
    loader.discover()
    assert loader.last_result is not None
    assert any("aab_broken" in e.name for e in loader.last_result.errors)


@pytest.mark.asyncio
async def test_tencent_private_message_and_quota_fallback(
    tmp_path: Path, tencent: FakeTencent
):
    """单聊消息 → chat.message.private（on_chat() 任意会话）；被动回复额度用尽时退回主动消息。"""
    received: list[Any] = []

    def define(adapter):
        class Probe(adapter.ChatPlugin):
            name = "Probe"

            @adapter.on_chat()
            async def on_any(self, event: Event) -> None:
                received.append(event.data)
                await event.data.reply("hi")

        return Probe

    host = HeadlessHost({"transport": {"connections": []}}, str(tmp_path))
    (tmp_path / "config" / "plugins" / "TencentAdapter.yaml").write_text(
        yaml.safe_dump({"AppID": 1, "AppSecret": "s", "Sandbox": False}),
        encoding="utf-8",
    )

    def define_with_patch(adapter):
        client = adapter.tencent.api.client.QQAPIClient
        client.TOKEN_ENDPOINT = tencent.base_url + "/app/getAppAccessToken"
        client.BASE_URL_PROD = tencent.base_url
        client.BASE_URL_SANDBOX = tencent.base_url
        return define(adapter)

    with_probe(host, define_with_patch)
    await host.start(enable=["TencentAdapter", "MainChat", "Probe"])
    try:
        await tencent.wait_ready()
        tencent.quota_exhausted = True
        await tencent.dispatch(
            "C2C_MESSAGE_CREATE",
            {
                "id": "MSG_P",
                "content": "你好",
                "author": {"user_openid": "U9", "username": "小红"},
                "attachments": [],
            },
        )
        await asyncio.sleep(0.5)
        assert len(received) == 1
        msg = received[0]
        assert msg.kind == "private" and msg.target.id == "U9" and msg.text == "你好"
        assert msg.permission["type"] == "friend" and not msg.at_me
        sends = [c for c in tencent.http_calls if c[1] == "/v2/users/U9/messages"]
        # 第 1 次带 msg_id 被拒（40034128）→ 第 2 次退回主动消息（无 msg_id）
        assert len(sends) == 2
        assert sends[0][2]["msg_id"] == "MSG_P" and "msg_id" not in sends[1][2]
        assert sends[1][2]["content"] == "hi"
    finally:
        await host.stop()


@pytest.mark.asyncio
async def test_chat_plugin_requires_mainchat(tmp_path: Path, onebot: FakeOneBot):
    """ChatPlugin 默认依赖 MainChat：未启用 MainChat 时该插件不会被装配，并给出明确原因。"""
    received: list[Any] = []

    def define(adapter):
        class Probe(adapter.ChatPlugin):
            name = "Probe"

            @adapter.on_chat("group")
            async def on_group(self, event: Event) -> None:
                received.append(event.data)

        return Probe

    app_yaml = write_app_yaml(
        tmp_path,
        [
            {
                "name": "nc",
                "platform": "napcat",
                "mode": "forward_ws",
                "forward_ws": {"url": onebot.url},
            },
        ],
    )
    host = HeadlessHost(app_yaml, str(tmp_path))
    with_probe(host, define)
    await host.start(
        enable=["NapcatAdapter", "Probe"], allow_register_errors=True
    )  # 故意不启用 MainChat
    try:
        assert "Probe" in host.pm.get_load_errors()
        assert "MainChat" in host.pm.get_load_errors()["Probe"]
        await asyncio.sleep(0.2)
        await onebot.push(onebot.group_message())
        await asyncio.sleep(0.3)
        assert received == []
    finally:
        await host.stop()


@pytest.mark.asyncio
async def test_mockchat_roundtrip(tmp_path: Path):
    """MockChat：注入虚拟消息 → MainChat → 探针插件回复 → 出站记录可查。"""
    received: list[Any] = []

    def define(adapter):
        class Probe(adapter.ChatPlugin):
            name = "Probe"

            @adapter.on_chat()
            async def on_any(self, event: Event) -> None:
                msg = event.data
                received.append(msg)
                assert await self.has_permission_for(event, "probe.use")
                await msg.reply(adapter.Message("收到：").text(msg.text).at("10002"))

        return Probe

    app_yaml = write_app_yaml(tmp_path, [])  # 无任何真实连接件
    host = HeadlessHost(app_yaml, str(tmp_path), full=True)
    with_probe(host, define)
    await host.start(enable=["MockChat", "MainChat", "Probe"])
    try:
        mock = host.plugin("MockChat")
        assert host.plugin("MainChat").platforms().keys() >= {"mock"}

        # 群消息（群主身份）
        await mock.inject("group", "30003", "10001", "你好", role="owner")
        await asyncio.sleep(0.4)
        assert len(received) == 1
        msg = received[0]
        assert msg.platform == "mock" and msg.is_group and msg.group_id == "30003"
        assert msg.user_id == "10001" and msg.text == "你好"
        assert msg.permission["level"] == "owner" and msg.permission["admin"] == "true"

        # 出站记录：文本 + @ 段 + 引用（默认回带入站消息 id）
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert len(out) == 1
        record = out[0]
        assert record["kind"] == "group" and record["target_id"] == "30003"
        assert record["reply_to"] == msg.message_id
        assert record["text"] == "↩%s 收到： 你好 @10002" % msg.message_id
        assert record["message_id"].startswith("m-")

        # 撤回
        receipt_target = mock._chat.target("group", "30003")
        from adapter.mainchat.models import ChatReceipt

        receipt = ChatReceipt(
            "mock", receipt_target, record["message_id"], record, mock._chat
        )
        await mock._chat.recall(receipt)
        assert record["recalled"] is True

        # 私聊消息也走通；权限上下文是 friend
        await mock.inject("private", "10002", "10002", "在吗")
        await asyncio.sleep(0.3)
        assert len(received) == 2
        assert received[1].kind == "private" and not received[1].is_group
        assert received[1].permission["type"] == "friend"
        out2 = [r for r in mock.outbox() if r["direction"] == "out"]
        assert len(out2) == 2 and out2[0]["kind"] == "private"

        # 控制台命令门面
        assert mock.clear_log() >= 3 and mock.outbox() == []
    finally:
        await host.stop()


@pytest.mark.asyncio
async def test_wordsletters_game_roundtrip(tmp_path: Path):
    """WordsLetters：/wl on → 开局 → 非法猜测有反馈 → 正确猜测 → 结算。"""
    app_yaml = write_app_yaml(tmp_path, [])
    host = HeadlessHost(app_yaml, str(tmp_path), full=True)
    await host.start(enable=["WordsLetters", "MockChat", "MainChat"])
    try:
        wl = host.plugin("WordsLetters")
        mock = host.plugin("MockChat")
        gid, uid = "30003", "10001"

        # 1) 启用（群主身份注入）
        await mock.inject("group", gid, uid, "/wl on", role="owner")
        await asyncio.sleep(0.3)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any("已启用" in r["text"] for r in out), out

        # 2) 开局（3 阶单词）
        await mock.inject("group", gid, uid, "团队3阶猜单词")
        await asyncio.sleep(0.5)
        session = wl._sessions.get(gid)
        assert session is not None and session.mode == "word"
        target = session.target
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any(
            "机会" in r["text"] and r.get("segments") for r in out
        ), "开局应带规则说明+图"
        _ = len(out)

        # 3) 非法猜测：长度不对 → 有反馈（旧版是静默忽略）
        await mock.inject("group", gid, uid, "hi")
        await asyncio.sleep(0.3)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any(f"谜底是 {len(target)} 个字母" in r["text"] for r in out), out

        # 4) 词库里没有的词 → 反馈
        await mock.inject("group", gid, uid, "qqq")
        await asyncio.sleep(0.3)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any("词库里没有" in r["text"] for r in out), out

        # 5) 先猜一个词库里存在但错误的词 → 本轮反馈带 绿/黄 计数
        wrong = next(
            w
            for w in ("cat", "dog", "sun", "map")
            if w != target.lower() and wl._word_kit.search(w)
        )
        await mock.inject("group", gid, uid, wrong)
        await asyncio.sleep(0.6)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any("绿" in r["text"] and "黄" in r["text"] for r in out), out

        # 6) 正确猜中 → 结算（答案 + 图）
        await mock.inject("group", gid, uid, target)
        await asyncio.sleep(0.6)
        assert gid not in wl._sessions, "猜中后游戏应结束"
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any(target in r["text"] for r in out), out
        # 每轮反馈带 绿/黄 计数
        assert any("绿" in r["text"] and "黄" in r["text"] for r in out), out
    finally:
        await host.stop()


@pytest.mark.asyncio
async def test_agent_tools_and_skills(tmp_path: Path):
    """Agent：agent.api 注册工具 → /tools 可见 → call_tool 走记忆 → 技能加载与匹配。"""
    app_yaml = write_app_yaml(tmp_path, [])
    host = HeadlessHost(app_yaml, str(tmp_path), full=True)

    registered: list[str] = []

    def define(adapter):
        class Probe(FcatbotPlugin):
            name = "ToolProvider"

            async def on_load(self) -> None:
                agent = self.get_service("agent.api")
                if agent is None:
                    return
                agent.register(
                    "toolprovider.echo",
                    "把输入原样返回，测试用",
                    self._echo,
                    inputSchema={
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                    },
                    tags=("测试",),
                    source=self.name,
                )
                registered.append("ok")

            async def on_unload(self) -> None:
                agent = self.get_service("agent.api")
                if agent is not None:
                    agent.unregister_source(self.name)

            async def _echo(self, text: str) -> dict:
                return {"echo": text}

        return Probe

    host.loader.discover()
    _ = adapter_module()
    with_probe(host, define)
    await host.start(enable=["MockChat", "MainChat", "Agent", "ToolProvider"])
    try:
        agent = host.plugin("Agent")
        mock = host.plugin("MockChat")
        assert registered == ["ok"]

        # 1) 工具注册表
        assert agent.tools.get("toolprovider.echo") is not None
        assert agent.tools.get("toolprovider.echo").source == "ToolProvider"
        assert agent.search_tools("测试")[0]["name"] == "toolprovider.echo"

        # 2) 聊天命令 /tools（不经过 LLM）
        await mock.inject("private", "10001", "10001", "/tools")
        await asyncio.sleep(0.4)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any(
            "toolprovider.echo" in r["text"] and "remember" in r["text"] for r in out
        ), out

        # 3) 直接调用工具：记忆写入 + 读回
        await agent.call_tool("remember", {"content": "用户喜欢猫"})
        result = await agent.call_tool("recall", {})
        assert "用户喜欢猫" in result
        memory_items = await agent.memory.texts()
        assert "用户喜欢猫" in memory_items

        # 4) 注销 provider 的全部工具（插件停用时的标准做法）
        assert agent.unregister_source("ToolProvider") == 1
        assert agent.tools.get("toolprovider.echo") is None
    finally:
        await host.stop()

    # 5) 技能：独立于宿主直接测 SkillStore
    from Sydney.core.skills import SkillStore

    skill_dir = tmp_path / "skills"
    skill_dir.mkdir()
    (skill_dir / "daily-brief.md").write_text(
        "---\nname: daily-brief\ndescription: 早晚播报的固定格式\ntriggers: 天气, 早报\n---\n"
        "播报格式：先天气后新闻。",
        encoding="utf-8",
    )
    store = SkillStore(skill_dir)
    assert store.reload() == 1
    assert store.matched_by("今天天气怎么样")[0].name == "daily-brief"
    assert store.matched_by("随便聊聊") == []
    block = store.render_block("来个早报", budget=1000)
    assert "播报格式" in block


@pytest.mark.asyncio
async def test_reminder_roundtrip(tmp_path: Path):
    """Reminder：设置 → 到点回发 → 我的提醒 / 取消。"""
    from Reminder.main import normalize_duration

    # 中文单位归一
    assert normalize_duration("30分钟") == 1800
    assert normalize_duration("1小时30分") == 5400
    assert normalize_duration("90s") == 90

    app_yaml = write_app_yaml(tmp_path, [])
    host = HeadlessHost(app_yaml, str(tmp_path), full=True)
    await host.start(enable=["MockChat", "MainChat", "Reminder"])
    try:
        plugin = host.plugin("Reminder")
        mock = host.plugin("MockChat")
        gid, uid = "30003", "10001"

        # 设置一条 3 秒的提醒
        await mock.inject("group", gid, uid, "提醒 3s 喝水")
        await asyncio.sleep(0.4)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any("已设置" in r["text"] and "喝水" in r["text"] for r in out), out
        assert len(plugin.list_for(uid)) == 1

        # 我的提醒
        await mock.inject("group", gid, uid, "我的提醒")
        await asyncio.sleep(0.3)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any("你有 1 条提醒" in r["text"] for r in out), out

        # 等到点 → reminder.due 事件 → 回发原群（带引用回复由 MainChat 决定）
        await asyncio.sleep(3.2)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any(r["text"].startswith("⏰") and "喝水" in r["text"] for r in out), out
        assert plugin.list_for(uid) == []

        # 取消一条不存在的
        await mock.inject("group", gid, uid, "取消提醒 9999")
        await asyncio.sleep(0.3)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any("没有找到" in r["text"] for r in out), out

        # 设置再取消
        await mock.inject("group", gid, uid, "提醒 1h 测试取消")
        await asyncio.sleep(0.3)
        await mock.inject("group", gid, uid, "我的提醒")
        await asyncio.sleep(0.4)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any("测试取消" in r["text"] for r in out), out
        pending = plugin.list_for(uid)
        assert len(pending) == 1
        rid = pending[0]["id"][:4]
        await mock.inject("group", gid, uid, f"取消提醒 {rid}")
        await asyncio.sleep(0.4)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any(f"已取消 {rid}" in r["text"] for r in out), [
            r["text"][:40] for r in out
        ]
        assert plugin.list_for(uid) == []
    finally:
        await host.stop()


@pytest.mark.asyncio
async def test_poll_roundtrip(tmp_path: Path):
    """Poll：发起 → 投票/改票 → 结果图（strata 渲染非空）→ 提前关闭 → 历史。"""
    app_yaml = write_app_yaml(tmp_path, [])
    host = HeadlessHost(app_yaml, str(tmp_path), full=True)
    await host.start(enable=["MockChat", "MainChat", "Poll"])
    try:
        plugin = host.plugin("Poll")
        mock = host.plugin("MockChat")
        gid, uid, other = "30003", "10001", "10002"

        # 发起
        await mock.inject("group", gid, uid, "发起投票 午饭吃什么 | 火锅 | 烧烤 | 食堂")
        await asyncio.sleep(0.4)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any("投票开始" in r["text"] and "食堂" in r["text"] for r in out), out
        poll = plugin._polls.get(gid)
        assert poll is not None and len(poll.options) == 3

        # 投票 + 改票
        await mock.inject("group", gid, uid, "投票 1")
        await asyncio.sleep(0.3)
        await mock.inject("group", gid, other, "投票 2")
        await asyncio.sleep(0.3)
        await mock.inject("group", gid, uid, "投票 3")  # 改票
        await asyncio.sleep(0.3)
        assert poll.votes == {uid: 2, other: 1}
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any("已改投" in r["text"] for r in out), out

        # 结果：图非空（strata 渲染）+ 文本统计
        await mock.inject("group", gid, uid, "投票结果")
        await asyncio.sleep(0.6)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        chart = next(
            (
                r
                for r in out
                if r.get("segments")
                and any(s["type"] == "image" for s in r["segments"])
            ),
            None,
        )
        assert chart is not None, out
        assert "2 票" in chart["text"], chart["text"]

        # 非法选项
        await mock.inject("group", gid, other, "投票 9")
        await asyncio.sleep(0.3)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any("请在 1-3 里选" in r["text"] for r in out), out

        # 发起者提前关闭
        await mock.inject("group", gid, uid, "结束投票")
        await asyncio.sleep(0.4)
        assert gid not in plugin._polls
        history = list(plugin.data.history)
        assert len(history) == 1 and history[0]["question"] == "午饭吃什么"
        assert history[0]["counts"] == [0, 1, 1]

        # 历史
        await mock.inject("group", gid, uid, "历史投票")
        await asyncio.sleep(0.3)
        out = [r for r in mock.outbox() if r["direction"] == "out"]
        assert any("胜出" in r["text"] for r in out), out
    finally:
        await host.stop()
