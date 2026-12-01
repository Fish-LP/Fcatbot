"""Fcatbot WebUI：管理界面后端与插件页面契约。

- :mod:`fcatbot.webui.server` —— aiohttp 管理界面（登录、插件管理、控制台）。
- :mod:`fcatbot.webui.contract` —— 插件挂载可视化页面的契约（:class:`WebUIPages`）。

插件侧只需 ``from fcatbot.webui import WebPage, WebUIPages``。
"""

from fcatbot.webui.contract import WebPage, WebUIPages

__all__ = ["WebPage", "WebUIPages"]
