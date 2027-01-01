"""插件管理器：发现、依赖排序、启停 / 重载、配置热加载、错误隔离。"""

from __future__ import annotations

from pathlib import Path

import yaml
from conftest import recorder_source

from fcatbot.kernel.manager import PluginManager, PluginStatus

HEADER = "from fcatbot import FcatbotPlugin\n"


def _deps_source(name: str, deps: list[str]) -> str:
    return (
        HEADER
        + f"\n\nclass P(FcatbotPlugin):\n    name = {name!r}\n    depends_on = {deps!r}\n"
    )


# ---------------------------------------------------------------------------
# 发现
# ---------------------------------------------------------------------------


async def test_discover_finds_package_and_single_file_plugins(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("pkg", recorder_source("pkg"))
    workspace.single("single", recorder_source("single"))
    classes = manager.discover()
    assert sorted(c.name for c in classes) == ["pkg", "single"]
    assert sorted(manager.discovered) == ["pkg", "single"]
    assert [i.status for i in manager.infos()] == [PluginStatus.DISCOVERED] * 2
    assert manager.info("pkg").source == workspace.plugins_dir / "pkg"

    await manager.start_enabled()
    assert [p.name for p in manager.enabled()] == ["pkg", "single"]


async def test_discover_reports_broken_plugin_without_stopping_others(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("good", recorder_source("good"))
    workspace.single("broken", "raise RuntimeError('import time boom')\n")
    classes = manager.discover()
    assert [c.name for c in classes] == ["good"]
    errors = manager.errors()
    assert set(errors) == {"broken"}
    assert "import time boom" in errors["broken"]
    assert manager.info("broken").status is PluginStatus.FAILED
    assert manager.info("good").status is PluginStatus.DISCOVERED


def test_discover_strict_raises_grouped_error(
    manager: PluginManager, workspace
) -> None:
    workspace.single("broken", "syntax error here (\n")
    import pytest

    from fcatbot.kernel.loader import PluginLoadErrorGroup

    with pytest.raises(PluginLoadErrorGroup):
        manager.discover(strict=True)


async def test_invalid_plugin_id_is_a_load_error(
    manager: PluginManager, workspace
) -> None:
    workspace.single("bad", HEADER + "\n\nclass P(FcatbotPlugin):\n    name = '1bad'\n")
    assert manager.discover() == []
    assert "非法的插件 ID" in manager.errors()["1bad"]


def test_register_rejects_duplicate_and_invalid(manager: PluginManager) -> None:
    import textwrap

    import pytest
    from conftest import RECORDER_SOURCE

    ns: dict = {}
    exec(textwrap.dedent(RECORDER_SOURCE).replace("{name}", "'dup'"), ns)
    cls = ns["Recorder"]
    manager.register(cls)
    with pytest.raises(ValueError, match="已被登记"):
        manager.register(cls)

    class Bad:  # type: ignore[misc]
        name = "with space"

    with pytest.raises(ValueError, match="非法的插件 ID"):
        manager.register(Bad)  # type: ignore[arg-type]


def test_rescan_reports_added_and_removed(manager: PluginManager, workspace) -> None:
    workspace.plugin("a", recorder_source("a"))
    manager.discover()
    assert manager.rescan() == {"added": [], "removed": []}
    workspace.plugin("b", recorder_source("b"))
    assert manager.rescan() == {"added": ["b"], "removed": []}
    workspace.remove("a")
    assert manager.rescan() == {"added": [], "removed": ["a"]}
    assert sorted(manager.discovered) == ["b"]


# ---------------------------------------------------------------------------
# 依赖
# ---------------------------------------------------------------------------


async def test_plugins_start_in_dependency_order_and_stop_reversed(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("app", _deps_source("app", ["lib", "util"]))
    workspace.plugin("lib", _deps_source("lib", ["util"]))
    workspace.plugin("util", recorder_source("util"))
    manager.discover()
    await manager.start_enabled()
    assert [p.name for p in manager.enabled()] == ["util", "lib", "app"]

    order: list[str] = []
    for plugin in manager.enabled():
        plugin.push_cleanup(lambda p=plugin: order.append(p.name))
    await manager.stop_all()
    assert order == ["app", "lib", "util"]


async def test_missing_dependency_fails_only_the_dependent(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin(" needy".strip(), _deps_source("needy", ["ghost"]))
    workspace.plugin("fine", recorder_source("fine"))
    manager.discover()
    failed = await manager.start_enabled()
    assert failed == ["needy"]
    assert "缺少依赖: ghost" in manager.errors()["needy"]
    assert [p.name for p in manager.enabled()] == ["fine"]


async def test_failed_dependency_propagates_to_dependents(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin(
        "lib",
        HEADER
        + """

class P(FcatbotPlugin):
    name = "lib"

    def on_load(self) -> None:
        raise RuntimeError("lib cannot start")
""",
    )
    workspace.plugin("app", _deps_source("app", ["lib"]))
    manager.discover()
    failed = await manager.start_enabled()
    assert failed == ["lib", "app"]
    assert "lib cannot start" in manager.errors()["lib"]
    assert "依赖的插件失败: lib" in manager.errors()["app"]


async def test_circular_dependency_is_reported_with_cycle_path(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("a", _deps_source("a", ["b"]))
    workspace.plugin("b", _deps_source("b", ["a"]))
    workspace.plugin("c", _deps_source("c", ["a"]))
    manager.discover()
    assert await manager.start_enabled() == []
    errors = manager.errors()
    assert "循环依赖" in errors["a"] and "a -> b -> a" in errors["a"]
    assert "循环依赖" in errors["b"]
    assert "依赖的插件无法加载: a" in errors["c"]


async def test_enable_refuses_when_dependency_is_not_running(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("lib", recorder_source("lib"))
    workspace.plugin("app", _deps_source("app", ["lib"]))
    manager.discover()
    ok, message = await manager.enable("app")
    assert ok is False and "lib" in message
    assert manager.get("app") is None
    assert (await manager.enable("lib"))[0]
    assert (await manager.enable("app"))[0]


async def test_disable_refuses_while_dependents_run_unless_forced(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("lib", recorder_source("lib"))
    workspace.plugin("app", _deps_source("app", ["lib"]))
    manager.discover()
    await manager.start_enabled()

    ok, message = await manager.disable("lib")
    assert ok is False and "app" in message
    assert manager.get("lib") is not None

    ok, _ = await manager.disable("lib", force=True)
    assert ok is True
    assert manager.get("lib") is None
    assert manager.get("app") is not None  # 依赖方保持运行


# ---------------------------------------------------------------------------
# 启用 / 停用 / 重载
# ---------------------------------------------------------------------------


async def test_enable_is_idempotent_and_uses_fresh_instances(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("p", recorder_source("p"))
    manager.discover()
    assert await manager.enable("p") == (True, "插件 p 已启用")
    first = manager.get("p")
    assert first is not None
    ok, message = await manager.enable("p")
    assert ok is True and "已处于启用状态" in message
    assert manager.get("p") is first

    assert (await manager.disable("p"))[0]
    assert (await manager.enable("p"))[0]
    second = manager.get("p")
    assert second is not None and second is not first
    assert first.calls == ["load", "enable", "disable", "unload"]
    assert second.calls == ["load", "enable"]


async def test_enable_unknown_plugin_lists_what_is_known(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("known", recorder_source("known"))
    manager.discover()
    ok, message = await manager.enable("nope")
    assert ok is False
    assert "未发现插件 'nope'" in message and "known" in message


async def test_disable_plugin_that_is_not_running(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("p", recorder_source("p"))
    manager.discover()
    assert await manager.disable("p") == (True, "插件 p 未在运行，无需停用")
    ok, message = await manager.disable("ghost")
    assert ok is False and "未发现插件" in message


async def test_reload_picks_up_new_code_and_reruns_lifecycle(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("p", recorder_source("p"))
    manager.discover()
    assert (await manager.enable("p"))[0]
    old = manager.get("p")
    assert old is not None

    workspace.plugin(
        "p",
        HEADER
        + """

class Recorder(FcatbotPlugin):
    name = "p"
    version = "2.0.0"

    def on_load(self) -> None:
        self.calls = ["v2-load"]
""",
    )
    ok, message = await manager.reload("p")
    assert ok is True and "已重载" in message
    new = manager.get("p")
    assert new is not None and new is not old
    assert new.version == "2.0.0"
    assert new.calls == ["v2-load"]
    assert old.calls == ["load", "enable", "disable", "unload"]


async def test_reload_with_broken_code_leaves_plugin_stopped_with_error(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("p", recorder_source("p"))
    manager.discover()
    assert (await manager.enable("p"))[0]

    workspace.plugin("p", "this is not python (\n")
    ok, message = await manager.reload("p")
    assert ok is False and "重载失败（插件已停止）" in message
    assert manager.get("p") is None
    assert manager.info("p").status is PluginStatus.FAILED
    assert "p" in manager.errors()

    # 修好后再次 reload 可以恢复（reload 允许从失败状态重试）
    workspace.plugin("p", recorder_source("p"))
    ok, _ = await manager.reload("p")
    assert ok is False  # 未在运行时 reload 被拒绝，需要显式 enable
    assert (await manager.enable("p"))[0]
    assert manager.errors() == {}


async def test_reload_requires_running_plugin(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("p", recorder_source("p"))
    manager.discover()
    ok, message = await manager.reload("p")
    assert ok is False and "未在运行" in message


async def test_min_app_version_gate(manager: PluginManager, workspace) -> None:
    workspace.plugin(
        "old",
        HEADER
        + """

class P(FcatbotPlugin):
    name = "old"
    min_app_version = "99.0.0"
""",
    )
    workspace.plugin(
        "ok",
        HEADER
        + """

class P(FcatbotPlugin):
    name = "ok"
    min_app_version = "5.0.0"
""",
    )
    manager.discover()
    ok, message = await manager.enable("old")
    assert ok is False and ">= 99.0.0" in message
    assert (await manager.enable("ok"))[0]


# ---------------------------------------------------------------------------
# 配置范围：enabled / disabled
# ---------------------------------------------------------------------------


async def test_enabled_list_restricts_startup_but_not_runtime_enable(
    make_manager, workspace
) -> None:
    workspace.configure(plugins={"enabled": ["a"]})
    workspace.plugin("a", recorder_source("a"))
    workspace.plugin("b", recorder_source("b"))
    scoped = make_manager(app_config=workspace.config)
    scoped.discover()
    await scoped.start_enabled()
    assert [p.name for p in scoped.enabled()] == ["a"]
    assert scoped.info("b").enabled_in_config is False
    # 配置排除只影响启动范围；运行期仍可显式启用
    assert (await scoped.enable("b"))[0]


async def test_disabled_list_excludes_plugins(make_manager, workspace) -> None:
    workspace.configure(plugins={"disabled": ["b"]})
    workspace.plugin("a", recorder_source("a"))
    workspace.plugin("b", recorder_source("b"))
    scoped = make_manager(app_config=workspace.config)
    scoped.discover()
    await scoped.start_enabled()
    assert [p.name for p in scoped.enabled()] == ["a"]


async def test_missing_or_empty_enabled_list_means_everything(
    make_manager, workspace
) -> None:
    """``enabled`` 缺省或为空列表都表示全部启用（而不是一个都不启动）。"""
    workspace.plugin("a", recorder_source("a"))
    workspace.plugin("b", recorder_source("b"))
    scoped = make_manager(app_config=workspace.config)
    assert "enabled" not in scoped.app_config["plugins"]
    scoped.discover()
    await scoped.start_enabled()
    assert [p.name for p in scoped.enabled()] == ["a", "b"]
    await scoped.stop_all()

    empty = make_manager(app_config={"plugins": {"enabled": []}})
    empty.discover()
    await empty.start_enabled()
    assert [p.name for p in empty.enabled()] == ["a", "b"]


# ---------------------------------------------------------------------------
# 配置热加载
# ---------------------------------------------------------------------------


async def test_reload_config_notifies_plugin_with_old_and_new(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin(
        "p",
        HEADER
        + """

class P(FcatbotPlugin):
    name = "p"
    default_config = {"greeting": "hi"}
    seen: list = []

    def on_config_changed(self, old, new) -> None:
        self.seen.append((old["greeting"], new["greeting"]))
""",
    )
    manager.discover()
    assert (await manager.enable("p"))[0]
    plugin = manager.get("p")
    assert plugin is not None and plugin.config == {"greeting": "hi"}
    assert manager.plugin_config_path("p").exists()

    assert await manager.reload_config("p") == (True, "配置无变化")
    manager.plugin_config_path("p").write_text("greeting: yo\n", encoding="utf-8")
    assert await manager.reload_config("p") == (True, "配置已重新加载")
    assert plugin.config == {"greeting": "yo"}
    assert plugin.seen == [("hi", "yo")]

    ok, message = await manager.reload_config("ghost")
    assert ok is True and "启用时生效" in message


async def test_reload_config_keeps_old_config_when_new_one_is_invalid(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin(
        "p",
        HEADER
        + """

from pydantic import BaseModel


class Cfg(BaseModel):
    retries: int = 1


class P(FcatbotPlugin):
    name = "p"
    config_model = Cfg
""",
    )
    manager.discover()
    assert (await manager.enable("p"))[0]
    plugin = manager.get("p")
    assert plugin is not None and plugin.config.retries == 1

    manager.plugin_config_path("p").write_text("retries: many\n", encoding="utf-8")
    ok, message = await manager.reload_config("p")
    assert ok is False and "配置校验失败" in message
    assert plugin.config.retries == 1


async def test_reload_config_reports_hook_failure(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin(
        "p",
        HEADER
        + """

class P(FcatbotPlugin):
    name = "p"

    def on_config_changed(self, old, new) -> None:
        raise RuntimeError("cannot reconfigure")
""",
    )
    manager.discover()
    assert (await manager.enable("p"))[0]
    manager.plugin_config_path("p").write_text("x: 1\n", encoding="utf-8")
    ok, message = await manager.reload_config("p")
    assert ok is False and "on_config_changed 失败" in message


async def test_refresh_app_config_updates_enabled_flag(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("p", recorder_source("p"))
    manager.discover()
    assert (await manager.enable("p"))[0]
    plugin = manager.get("p")
    assert plugin is not None
    await manager.refresh_app_config({"plugins": {"enabled": ["other"]}})
    assert plugin.app_config == {"plugins": {"enabled": ["other"]}}
    assert manager.info("p").enabled_in_config is False
    assert manager.app_config["plugins"]["enabled"] == ["other"]


# ---------------------------------------------------------------------------
# 健康检查
# ---------------------------------------------------------------------------


async def test_health_collects_sync_and_async_results(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin(
        "p",
        HEADER
        + """

class P(FcatbotPlugin):
    name = "p"

    async def health(self) -> dict:
        return {"status": "ok", "detail": 1}
""",
    )
    workspace.plugin(
        "q",
        HEADER
        + """

class P(FcatbotPlugin):
    name = "q"

    def health(self) -> dict:
        raise RuntimeError("unreachable")
""",
    )
    manager.discover()
    await manager.start_enabled()
    health = await manager.health()
    assert health["p"] == {"status": "ok", "detail": 1}
    assert health["q"]["status"] == "error" and "unreachable" in health["q"]["error"]
    assert manager.info("p").as_dict()["status"] == "enabled"


def test_default_config_file_is_written_once(manager: PluginManager, workspace) -> None:
    workspace.plugin(
        "p",
        HEADER
        + """

class P(FcatbotPlugin):
    name = "p"
    default_config = {"a": 1}
""",
    )
    manager.discover()
    path = workspace.root / "config" / "plugins" / "p.yaml"
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {"a": 1}
    path.write_text("a: 2\n", encoding="utf-8")
    manager.rescan()
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "a": 2
    }  # 不覆盖用户改动
    assert Path(manager.plugin_config_path("p")) == path


# ---------------------------------------------------------------------------
# 插件 ID ≠ 目录名：一个包导出多个插件
# ---------------------------------------------------------------------------


async def test_one_package_exporting_several_plugins_survives_discover_and_reload(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin(
        "bundle",
        HEADER
        + """

class Lib(FcatbotPlugin):
    name = "Lib"


class App(FcatbotPlugin):
    name = "App"
    depends_on = ["Lib"]
""",
        body="from .plugin import App, Lib\n\n__plugins__ = [Lib, App]\n",
    )
    classes = manager.discover()
    assert sorted(c.name for c in classes) == ["App", "Lib"]
    assert sorted(manager.discovered) == ["App", "Lib"]  # 不会被当成"源码已消失"删掉
    assert manager.rescan() == {"added": [], "removed": []}
    assert sorted(manager.discovered) == ["App", "Lib"]

    await manager.start_enabled()
    assert [p.name for p in manager.enabled()] == ["Lib", "App"]
    assert manager.info("App").source == workspace.plugins_dir / "bundle"

    ok, message = await manager.reload("App")
    assert ok is True, message
    assert [p.name for p in manager.enabled()] == ["Lib", "App"]
    assert manager.get("Lib") is not None


async def test_plugin_id_may_differ_from_directory_name(
    manager: PluginManager, workspace
) -> None:
    workspace.plugin("sydney", recorder_source("Agent"))
    assert [c.name for c in manager.discover()] == ["Agent"]
    assert (await manager.enable("Agent"))[0]
    assert (await manager.reload("Agent"))[0]
    workspace.remove("sydney")
    assert manager.rescan() == {"added": [], "removed": []}  # 仍在运行：不移除
    await manager.stop_all()
    assert manager.rescan() == {"added": [], "removed": ["Agent"]}
