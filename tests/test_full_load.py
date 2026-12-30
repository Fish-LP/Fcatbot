"""全量加载：用真实加载器把 ``out/plugins`` 下全部插件装配一遍（无连接件、无网络）。

目的：验证标准化后的所有业务插件都能在补丁版框架上完成
发现 → 依赖检查 → init → on_load → 装配（事件订阅 / 命令注册），并能正确停用。
"""

from __future__ import annotations

from pathlib import Path

from test_e2e import HeadlessHost

EXPECTED = [
    "History",
    "MCCheck",
    "Mcping",
    "MockChat",
    "PointChallenge",
    "RconManager",
    "RconRegister",
    "Agent",
    "Poll",
    "Reminder",
    "TxText",
    "WordsLetters",
    "NapcatAdapter",
    "TencentAdapter",
    "MainChat",
]


async def test_full_plugin_tree_loads(tmp_path: Path):
    host = HeadlessHost({"transport": {"connections": []}}, str(tmp_path), full=True)
    await host.start()
    try:
        active = sorted(p.name for p in host.pm.get_active_plugins())
        missing = [
            e for e in host.loader.last_result.errors if "No module named" in str(e)
        ]
        skipped = {e.name for e in missing}
        expected = sorted(n for n in EXPECTED if n not in skipped)
        assert active == expected, (active, [str(e) for e in missing])
        # 每个聊天插件都能拿到 MainChat；服务齐全
        services = {s.name for s in host.services.list_services()}
        for name in (
            "chat.api",
            "translator.chat",
            "chat.platform.napcat",
            "chat.platform.tencent",
            "chat.platform.mock",
            "napcat.api",
            "tencent.qq.api",
            "translator.napcat",
            "translator.tencent",
            "translator.mock",
            "tencent.menu",
            "mockchat.api",
            "rcon.service",
            "rcon.self",
            "history.history",
            "agent.api",
            "reminder.api",
        ):
            assert name in services, name
        # 统一聊天事件有订阅者
        subs = [s for s in host.bus._subs if s.spec and "chat.message" in str(s.spec)]
        assert subs, "没有插件订阅 chat.message.*"
        # Tencent 未配置凭证：应如实报告 error 而不是抛异常
        tx = host.plugin("TencentAdapter")
        assert tx.status == "error" and "AppID" in tx.last_error
        assert host.plugin("MainChat").platforms().keys() >= {"napcat", "tencent"}
    finally:
        await host.stop()
