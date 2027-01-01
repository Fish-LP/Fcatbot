"""三模式插件加载器：包 / 单文件 / ZIP、类提取规则、故障隔离与兄弟插件延后重试。"""

from __future__ import annotations

import sys
import zipfile

import pytest

from fcatbot.kernel.loader import PluginLoader, PluginLoadError, PluginLoadErrorGroup

HEADER = "from fcatbot import FcatbotPlugin\n\n\n"


def _class(name: str, cls: str = "P") -> str:
    return f"class {cls}(FcatbotPlugin):\n    name = {name!r}\n"


# ---------------------------------------------------------------------------
# 三种源形态
# ---------------------------------------------------------------------------


def test_loads_package_single_file_and_zip(workspace) -> None:
    workspace.plugin(
        "pkg",
        HEADER + _class("pkg"),
        body="from .plugin import P\n\n__plugins__ = [P]\n",
    )
    workspace.single("single", HEADER + _class("single") + "\n\n__plugins__ = [P]\n")
    zip_path = workspace.plugins_dir / "zipped.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "zipped/__init__.py", HEADER + _class("zipped") + "\n\n__plugins__ = [P]\n"
        )

    loader = PluginLoader([workspace.plugins_dir])
    classes = loader.discover()
    assert sorted(c.name for c in classes) == ["pkg", "single", "zipped"]
    assert [loader.get_source_path(n).name for n in ("pkg", "single", "zipped")] == [
        "pkg",
        "single.py",
        "zipped.zip",
    ]
    assert sys.modules["pkg"].__name__ == "pkg"


def test_directory_without_init_is_ignored(workspace) -> None:
    (workspace.plugins_dir / "not_a_plugin").mkdir()
    (workspace.plugins_dir / "__pycache__").mkdir()
    loader = PluginLoader([workspace.plugins_dir])
    assert loader.discover() == []
    assert loader.last_result.errors == []


def test_invalid_zip_is_skipped_with_warning(workspace, caplog) -> None:
    (workspace.plugins_dir / "empty.zip").write_bytes(b"not a zip")
    loader = PluginLoader([workspace.plugins_dir])
    with caplog.at_level("WARNING"):
        assert loader.discover() == []
    assert any("empty.zip" in r.message for r in caplog.records)


def test_zip_can_be_disabled(workspace) -> None:
    zip_path = workspace.plugins_dir / "zipped.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "zipped/__init__.py", HEADER + _class("zipped") + "\n\n__plugins__ = [P]\n"
        )
    assert PluginLoader([workspace.plugins_dir], enable_zip=False).discover() == []


# ---------------------------------------------------------------------------
# 类提取规则
# ---------------------------------------------------------------------------


def test_plugins_list_takes_precedence(workspace) -> None:
    source = (
        HEADER + _class("wanted", "Wanted") + "\n\n" + _class("unlisted", "Unlisted")
    )
    source += '\n\n__all__ = ["Wanted"]\n__plugins__ = [Wanted]\n'
    workspace.plugin("p", source)
    assert [c.name for c in PluginLoader([workspace.plugins_dir]).discover()] == [
        "wanted"
    ]


def test_all_exports_filter_to_plugin_classes(workspace) -> None:
    source = HEADER + _class("exported", "Exported") + "\n\nNOT_A_PLUGIN = 1\n\n"
    source += '__all__ = ["Exported", "NOT_A_PLUGIN"]\n'
    workspace.plugin("p", source)
    assert [c.name for c in PluginLoader([workspace.plugins_dir]).discover()] == [
        "exported"
    ]


def test_autoscan_skips_reexports_and_imported_bases(workspace) -> None:
    workspace.plugin("base", HEADER + _class("base", "BasePlugin"))
    source = "from base import BasePlugin\n" + HEADER + _class("mine", "Mine") + "\n\n"
    source += "class Child(Mine):\n    name = 'child'\n"
    workspace.plugin("p", source)
    names = sorted(c.name for c in PluginLoader([workspace.plugins_dir]).discover())
    # 导入进来的 BasePlugin 定义在 base 模块里，不会被当成 p 的插件重复发现
    assert names == ["base", "child", "mine"]


def test_module_without_plugin_classes_is_an_error(workspace) -> None:
    workspace.single("empty", "X = 1\n")
    loader = PluginLoader([workspace.plugins_dir])
    assert loader.discover() == []
    assert loader.last_result.errors[0].name == "empty"
    assert "no FcatbotPlugin" in str(loader.last_result.errors[0])


def test_malformed_plugins_list_is_an_error(workspace) -> None:
    workspace.single("p", HEADER + _class("p") + "\n\n__plugins__ = P\n")
    loader = PluginLoader([workspace.plugins_dir])
    assert loader.discover() == []
    assert "must be list or tuple" in str(loader.last_result.errors[0])


# ---------------------------------------------------------------------------
# 故障隔离与依赖顺序
# ---------------------------------------------------------------------------


def test_broken_plugin_does_not_stop_discovery(workspace) -> None:
    workspace.single("a_broken", "raise SystemExit('bye')\n")
    workspace.single("b_syntax", "def (:\n")
    workspace.single("c_good", HEADER + _class("c_good") + "\n\n__plugins__ = [P]\n")
    loader = PluginLoader([workspace.plugins_dir])
    assert [c.name for c in loader.discover()] == ["c_good"]
    assert sorted(e.name for e in loader.last_result.errors) == ["a_broken", "b_syntax"]

    with pytest.raises(PluginLoadErrorGroup) as excinfo:
        loader.discover(strict=True)
    assert len(excinfo.value.errors) == 2


def test_sibling_import_is_deferred_until_dependency_loads(workspace) -> None:
    """业务插件 ``import lib``（兄弟插件）时，即使 lib 排在后面也能加载成功。"""
    workspace.plugin(
        "aaa_app",
        "import lib\n"
        + HEADER
        + "class P(FcatbotPlugin):\n    name = 'aaa_app'\n    tool = lib.Tool\n",
    )
    workspace.plugin("lib", "class Tool:\n    pass\n\n\n" + HEADER + _class("lib"))
    classes = PluginLoader([workspace.plugins_dir]).discover()
    by_name = {c.name: c for c in classes}
    assert set(by_name) == {"aaa_app", "lib"}
    assert by_name["aaa_app"].tool is sys.modules["lib"].Tool


def test_missing_third_party_dependency_is_reported_not_retried(workspace) -> None:
    workspace.single(
        "app",
        "import no_such_third_party_lib\n"
        + HEADER
        + _class("app")
        + "\n\n__plugins__ = [P]\n",
    )
    loader = PluginLoader([workspace.plugins_dir])
    assert loader.discover() == []
    err = loader.last_result.errors[0]
    assert "no_such_third_party_lib" in str(err)


def test_same_name_across_dirs_first_wins(tmp_path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    for directory, version in ((first, "1"), (second, "2")):
        directory.mkdir()
        (directory / "dup").mkdir()
        (directory / "dup" / "__init__.py").write_text(
            HEADER
            + f"class P(FcatbotPlugin):\n    name = 'dup'\n    version = '{version}'\n",
            encoding="utf-8",
        )
    loader = PluginLoader([first, second])
    classes = loader.discover()
    assert [c.version for c in classes] == ["1"]


def test_load_class_and_clear_cache_for_reload(workspace) -> None:
    workspace.plugin("p", HEADER + _class("p"))
    loader = PluginLoader([workspace.plugins_dir])
    first = loader.load_class("p")
    assert first.name == "p" and sys.modules["p"].P is first

    workspace.plugin("p", HEADER + _class("p") + "\n\nMARKER = 2\n")
    stale = sys.modules["p"]
    loader.clear_cache("p")
    second = loader.load_class("p")
    assert second is not first
    assert sys.modules["p"] is not stale
    assert getattr(sys.modules["p"], "MARKER", None) == 2
    assert loader.get_source_path("missing") is None
    with pytest.raises(PluginLoadError):
        loader.load_class("missing")


def test_load_timeout_is_bounded(workspace) -> None:
    workspace.single(
        "slow",
        "import time\n"
        "READY = __import__('threading').Event()\n"
        "READY.set()\n"
        "time.sleep(30)\n",
    )
    loader = PluginLoader([workspace.plugins_dir], load_timeout=0.2)
    assert loader.discover() == []
    assert "timed out" in str(loader.last_result.errors[0])


def test_describe_error_explains_missing_module_and_syntax_error() -> None:
    from fcatbot.app import describe_error

    try:
        import no_such_module_xyz  # noqa: F401
    except ModuleNotFoundError as exc:
        text = describe_error(exc)
    assert "pip install no_such_module_xyz" in text

    try:
        compile("def (:\n", "plugin.py", "exec")
    except SyntaxError as exc:
        text = describe_error(exc)
    assert "plugin.py:1" in text
