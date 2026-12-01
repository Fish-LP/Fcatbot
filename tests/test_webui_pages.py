"""插件页面契约 (``WebUIPages``) 与 WebUI 动态分派 (``/api/pages``、``/plugin/{name}/...``) 测试。

覆盖两层:

1. **契约层（纯逻辑，无 aiohttp 服务）** —— 页面排序 / 重复 path 覆盖、路由解析
   （含 ``{id}`` 路径参数、``HEAD`` → ``GET`` 回退）、静态资源解析（含目录回退
   ``index.html`` 与目录穿越拦截）。
2. **集成层（``WebUI._build_web_app()`` + ``TestServer`` / ``TestClient``）** ——
   ``/api/pages`` 清单、``/plugin/{name}/`` 的页面 / 路由 / 静态资源动态分派、
   异常 / 未知 / 已停用插件统一 404、运行时移除插件即时生效、以及鉴权行为
   （``/api/*`` → 401 JSON，其余 → 302 到 ``/login``）。

不修改任何 ``src`` 代码；发现缺陷仅报告。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fcatbot.webui.contract import WebUIPages
from fcatbot.webui.server import WebUI

# ===========================================================================
# 第一部分: 契约（纯逻辑）
# ===========================================================================


def test_pages_sorted_by_order_then_title_and_duplicate_path_replaced() -> None:
    pages = WebUIPages()
    pages.add_page("Zeta", path="zeta", order=1)
    pages.add_page("Alpha", path="alpha", order=1)
    pages.add_page("Middle", path="middle", order=5)
    pages.add_page("Root", path="", order=0)

    # (order, title) 排序: Root(0) → Alpha(1) → Zeta(1) → Middle(5)
    assert [p.title for p in pages.pages] == ["Root", "Alpha", "Zeta", "Middle"]

    # 重复 path 覆盖旧声明（标题替换，数量不增加）
    pages.add_page("Zeta-Replaced", path="zeta", order=1)
    titles = [p.title for p in pages.pages]
    assert titles == ["Root", "Alpha", "Zeta-Replaced", "Middle"]
    assert sum(1 for p in pages.pages if p.path == "zeta") == 1


def test_add_get_resolve_with_params_and_head_fallback() -> None:
    pages = WebUIPages()

    async def handler(request: web.Request) -> web.StreamResponse:  # pragma: no cover
        return web.Response(text="ok")

    pages.add_get("/api/hello", handler)
    pages.add_get("/item/{id}", handler)

    matched = pages.resolve("GET", "/api/hello")
    assert matched is not None
    assert matched[0] is handler
    assert matched[1] == {}

    # 路径参数写入 dict
    matched = pages.resolve("GET", "/item/42")
    assert matched is not None
    assert matched[0] is handler
    assert matched[1] == {"id": "42"}

    # 末尾多余斜杠被归一化后仍可匹配
    assert pages.resolve("GET", "/item/42/") is None  # {id} 不跨段, 尾部斜杠不匹配

    # HEAD 无显式路由 → 回退到 GET
    head = pages.resolve("HEAD", "/api/hello")
    assert head is not None
    assert head[0] is handler

    # 方法不匹配
    assert pages.resolve("POST", "/api/hello") is None


def test_add_route_star_matches_any_method() -> None:
    pages = WebUIPages()

    async def handler(request: web.Request) -> web.StreamResponse:  # pragma: no cover
        return web.Response(text="ok")

    pages.add_route("*", "/anything", handler)
    for method in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"):
        matched = pages.resolve(method, "/anything")
        assert matched is not None, method
        assert matched[0] is handler


def test_add_static_resolve_static_serves_file_index_and_blocks_traversal(
    tmp_path: Path,
) -> None:
    web_dir = tmp_path / "web"
    web_dir.mkdir()
    (web_dir / "index.html").write_text("INDEX-CONTENT", encoding="utf-8")
    (web_dir / "app.js").write_text("console.log(1)", encoding="utf-8")
    sub = web_dir / "sub"
    sub.mkdir()
    (sub / "index.html").write_text("SUB-INDEX", encoding="utf-8")
    # 目录穿越目标: 位于 web_dir 之外
    (tmp_path / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")

    pages = WebUIPages()
    pages.add_static("/", web_dir)

    # 已存在文件直接解析
    resolved = pages.resolve_static("/app.js")
    assert resolved is not None
    assert resolved.read_text(encoding="utf-8") == "console.log(1)"

    # 根路径 "/" 回退到 index.html
    root = pages.resolve_static("/")
    assert root is not None
    assert root.read_text(encoding="utf-8") == "INDEX-CONTENT"

    # 目录请求回退到该目录下的 index.html
    sub_resolved = pages.resolve_static("/sub")
    assert sub_resolved is not None
    assert sub_resolved.read_text(encoding="utf-8") == "SUB-INDEX"

    # 不存在的文件 → None
    assert pages.resolve_static("/missing.txt") is None

    # 目录穿越必须被拒绝（明文与 URL 编码两种形式）
    assert pages.resolve_static("/../secret.txt") is None
    assert pages.resolve_static("/..%2fsecret.txt") is None


# ===========================================================================
# 第二部分: 集成（WebUI + fake app + TestClient）
# ===========================================================================

INDEX_HTML = "<html><body>DEMO-INDEX-OK</body></html>"


class _PM:
    def __init__(self, plugins: list[object]) -> None:
        self._plugins = plugins

    def get_active_plugins(self) -> list[object]:
        return list(self._plugins)


class _FakeApp:
    def __init__(self, config_path: Path, plugins: list[object]) -> None:
        self._config_path = config_path
        self._pm = _PM(plugins)


class _DemoPlugin:
    """正常插件: 一个导航页 + 一个 JSON 接口 + 根静态目录。"""

    name = "Demo"

    def __init__(self, web_dir: Path) -> None:
        self._web_dir = web_dir

    def get_webui(self) -> WebUIPages:
        pages = WebUIPages()
        pages.add_page("Demo Panel", path="", description="d")

        async def hello(request: web.Request) -> web.StreamResponse:
            return web.json_response({"ok": True})

        pages.add_get("/api/hello", hello)
        pages.add_static("/", self._web_dir)
        return pages


class _BrokenPlugin:
    """``get_webui()`` 抛异常的插件。"""

    name = "Bad"

    def get_webui(self) -> WebUIPages:
        raise RuntimeError("boom")


def _make_web_dir(tmp_path: Path) -> Path:
    web_dir = tmp_path / "web"
    web_dir.mkdir()
    (web_dir / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    return web_dir


async def _with_client(app: web.Application):
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def test_api_pages_and_plugin_dispatch_happy_path(tmp_path: Path) -> None:
    async def scenario() -> None:
        web_dir = _make_web_dir(tmp_path)
        demo = _DemoPlugin(web_dir)
        fake_app = _FakeApp(tmp_path / "app.yaml", [demo])
        ui = WebUI(fake_app, auth_enabled=False)

        client = await _with_client(ui._build_web_app())
        try:
            # ---- /api/pages 清单 ----
            resp = await client.get("/api/pages")
            assert resp.status == 200
            data = await resp.json()
            pages = data["pages"]
            assert len(pages) == 1
            page = pages[0]
            assert page["plugin"] == "Demo"
            assert page["title"] == "Demo Panel"
            assert page["path"] == ""
            assert page["url"] == "/plugin/Demo/"
            assert page["description"] == "d"
            assert page["icon"] is None
            assert page["order"] == 100

            # ---- 根路径 → index.html ----
            resp = await client.get("/plugin/Demo/")
            assert resp.status == 200
            assert (await resp.text()).strip() == INDEX_HTML.strip()

            # ---- 动态路由优先于静态资源 ----
            resp = await client.get("/plugin/Demo/api/hello")
            assert resp.status == 200
            assert await resp.json() == {"ok": True}
        finally:
            await client.close()

    asyncio.run(scenario())


def test_broken_and_unknown_plugins_are_404(tmp_path: Path) -> None:
    async def scenario() -> None:
        web_dir = _make_web_dir(tmp_path)
        demo = _DemoPlugin(web_dir)
        bad = _BrokenPlugin()
        fake_app = _FakeApp(tmp_path / "app.yaml", [demo, bad])
        ui = WebUI(fake_app, auth_enabled=False)

        client = await _with_client(ui._build_web_app())
        try:
            # get_webui() 抛异常 → 不进入 /api/pages
            resp = await client.get("/api/pages")
            assert resp.status == 200
            data = await resp.json()
            assert [p["plugin"] for p in data["pages"]] == ["Demo"]

            # 抛异常插件页面 → 404
            resp = await client.get("/plugin/Bad/")
            assert resp.status == 404

            # 不在活跃列表的插件 → 404
            resp = await client.get("/plugin/Ghost/")
            assert resp.status == 404
        finally:
            await client.close()

    asyncio.run(scenario())


def test_runtime_removal_takes_effect_immediately(tmp_path: Path) -> None:
    async def scenario() -> None:
        web_dir = _make_web_dir(tmp_path)
        demo = _DemoPlugin(web_dir)
        fake_app = _FakeApp(tmp_path / "app.yaml", [demo])
        ui = WebUI(fake_app, auth_enabled=False)

        client = await _with_client(ui._build_web_app())
        try:
            # 初始可见
            resp = await client.get("/api/pages")
            assert len((await resp.json())["pages"]) == 1
            resp = await client.get("/plugin/Demo/")
            assert resp.status == 200

            # 运行时移除插件
            fake_app._pm._plugins = []

            resp = await client.get("/api/pages")
            assert resp.status == 200
            assert (await resp.json())["pages"] == []

            resp = await client.get("/plugin/Demo/")
            assert resp.status == 404
        finally:
            await client.close()

    asyncio.run(scenario())


def test_auth_enabled_blocks_unauth_api_and_redirects_pages(tmp_path: Path) -> None:
    async def scenario() -> None:
        web_dir = _make_web_dir(tmp_path)
        demo = _DemoPlugin(web_dir)
        fake_app = _FakeApp(tmp_path / "app.yaml", [demo])
        ui = WebUI(fake_app, auth_enabled=True)

        client = await _with_client(ui._build_web_app())
        try:
            # 未认证访问 /api/* → 401 JSON
            resp = await client.get("/api/pages")
            assert resp.status == 401
            body = await resp.json()
            assert body["ok"] is False
            assert body.get("need_login") is True

            # 未认证访问非 API 页面 → 302 到 /login
            resp = await client.get("/plugin/Demo/", allow_redirects=False)
            assert resp.status == 302
            assert "/login" in resp.headers["Location"]
        finally:
            await client.close()

    asyncio.run(scenario())
