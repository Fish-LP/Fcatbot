"""插件 WebUI 页面契约（基于 aiohttp）。

插件通过覆写 :meth:`~fcatbot.kernel.plugins.FcatbotPlugin.get_webui` 返回一个
:class:`WebUIPages` 实例，即可向 WebUI 挂载可视化页面、HTTP 路由与静态资源::

    from pathlib import Path

    from aiohttp import web

    from fcatbot.kernel.plugins import FcatbotPlugin
    from fcatbot.webui import WebUIPages


    class MyPlugin(FcatbotPlugin):
        name = "MyPlugin"

        def get_webui(self):
            pages = WebUIPages()
            pages.add_page("我的面板", path="", description="示例页面")
            pages.add_get("/api/data", self._webui_data)
            pages.add_static("/", Path(__file__).parent / "web")
            return pages

        async def _webui_data(self, request: web.Request) -> web.Response:
            return web.json_response({"ok": True})

WebUI 会把插件的页面挂载到 ``/plugin/<插件名>/...`` 下：

- ``add_page`` 声明导航项；``path`` 为相对插件根的子路径（``""`` 表示根）。
- ``add_route`` / ``add_get`` / ``add_post`` … 注册后端路由，路径可含 ``{name}``
  形式的路径参数，匹配到的值会写入 ``request.match_info``。
- ``add_static`` 挂载静态目录（如前端 HTML/JS/CSS）。

所有请求都经过 WebUI 的登录鉴权；插件启用 / 停用 / 重载后页面即时生效。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


@dataclass(frozen=True)
class WebPage:
    """WebUI 导航项描述。"""

    title: str
    #: 相对插件根的子路径；``""`` 表示根路径（``/plugin/<name>/``）。
    path: str = ""
    description: str = ""
    #: 可选图标（emoji 或前端约定的图标名）。
    icon: str | None = None
    #: 导航排序，越小越靠前。
    order: int = 100
    #: 是否出现在导航中（``False`` 仍可访问，只是不展示）。
    nav: bool = True


def _normalize_path(path: str) -> str:
    """统一为以单个 ``/`` 开头、无重复斜杠的路径。"""
    normalized = "/" + (path or "").strip().lstrip("/")
    return re.sub(r"/{2,}", "/", normalized)


def _compile_route(path: str) -> re.Pattern[str]:
    """把 ``/a/{id}/b`` 编译为带命名组的正则。"""
    parts: list[str] = ["^"]
    i, n = 0, len(path)
    while i < n:
        ch = path[i]
        if ch == "{":
            end = path.find("}", i + 1)
            if end == -1:
                parts.append(re.escape(ch))
                i += 1
                continue
            name = path[i + 1 : end].strip()
            if name.isidentifier():
                parts.append(f"(?P<{name}>[^/]+)")
            else:
                parts.append("[^/]+")
            i = end + 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def _safe_file(root: Path, relative: str) -> Path | None:
    """把相对路径拼到 ``root`` 下，并阻止目录穿越。

    目标为目录时自动回退到 ``index.html``；不存在或越界返回 ``None``。
    """
    try:
        root_resolved = root.resolve()
    except OSError:
        return None

    candidate = (root_resolved / relative).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None

    if candidate.is_dir():
        candidate = candidate / "index.html"
    return candidate if candidate.is_file() else None


class WebUIPages:
    """插件 WebUI 页面 / 路由 / 静态资源构建器。"""

    def __init__(self) -> None:
        self._pages: list[WebPage] = []
        self._routes: list[tuple[str, re.Pattern[str], Handler]] = []
        self._statics: list[tuple[str, Path]] = []

    # ---------- 页面 ----------

    def add_page(
        self,
        title: str,
        path: str = "",
        *,
        description: str = "",
        icon: str | None = None,
        order: int = 100,
        nav: bool = True,
    ) -> WebPage:
        """声明一个导航页面；重复的 ``path`` 会覆盖旧声明。"""
        page = WebPage(
            title=title,
            path=_normalize_path(path).lstrip("/"),
            description=description,
            icon=icon,
            order=order,
            nav=nav,
        )
        self._pages = [p for p in self._pages if p.path != page.path]
        self._pages.append(page)
        return page

    @property
    def pages(self) -> tuple[WebPage, ...]:
        """按 ``order``、``title`` 排序的页面列表。"""
        return tuple(sorted(self._pages, key=lambda p: (p.order, p.title)))

    # ---------- 路由 ----------

    def add_route(self, method: str, path: str, handler: Handler) -> None:
        """注册一个路由；``method`` 可传 ``"*"`` 匹配任意方法。"""
        self._routes.append(
            (method.upper(), _compile_route(_normalize_path(path)), handler)
        )

    def add_get(self, path: str, handler: Handler) -> None:
        self.add_route("GET", path, handler)

    def add_post(self, path: str, handler: Handler) -> None:
        self.add_route("POST", path, handler)

    def add_put(self, path: str, handler: Handler) -> None:
        self.add_route("PUT", path, handler)

    def add_delete(self, path: str, handler: Handler) -> None:
        self.add_route("DELETE", path, handler)

    def resolve(self, method: str, path: str) -> tuple[Handler, dict[str, str]] | None:
        """按方法 + 路径匹配路由，返回 ``(handler, 路径参数)``。

        ``HEAD`` 请求在没有显式 ``HEAD`` 路由时回退到 ``GET``。
        """
        method = method.upper()
        candidates = (method, "GET") if method == "HEAD" else (method,)
        normalized = _normalize_path(path)
        for registered, pattern, handler in self._routes:
            if registered != "*" and registered not in candidates:
                continue
            match = pattern.match(normalized)
            if match is not None:
                return handler, match.groupdict()
        return None

    # ---------- 静态资源 ----------

    def add_static(self, prefix: str, directory: Path | str) -> None:
        """把目录挂载到 ``prefix`` 下（静态文件按最长前缀匹配）。"""
        self._statics.append((_normalize_path(prefix), Path(directory)))

    def resolve_static(self, path: str) -> Path | None:
        """把请求路径解析为静态文件；无匹配或越界返回 ``None``。"""
        normalized = _normalize_path(path)

        best: tuple[int, Path, str] | None = None
        for prefix, root in self._statics:
            if prefix == "/":
                relative = normalized.lstrip("/")
            elif normalized == prefix or normalized.startswith(prefix + "/"):
                relative = normalized[len(prefix) :].lstrip("/")
            else:
                continue
            if best is None or len(prefix) > best[0]:
                best = (len(prefix), root, relative)

        if best is None:
            return None
        return _safe_file(best[1], best[2])
