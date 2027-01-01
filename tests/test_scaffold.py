"""插件脚手架：生成形态、覆盖保护、生成物可被加载器发现并跑通生命周期。"""

from __future__ import annotations

from pathlib import Path

import pytest

from fcatbot.kernel.commands import CommandNode
from fcatbot.kernel.loader import PluginLoader
from fcatbot.tools.new_plugin import PluginSpec, ScaffoldError, create_plugin, main


def test_scaffold_package_plugin(tmp_path: Path) -> None:
    spec = PluginSpec(name="hello_world", description="示例插件", author="tester")
    written = create_plugin(
        spec,
        plugin_dir=tmp_path / "plugins",
        config_dir=tmp_path / "config" / "plugins",
    )

    package = tmp_path / "plugins" / "hello_world"
    assert (package / "__init__.py").exists() and (package / "plugin.py").exists()
    assert (tmp_path / "config" / "plugins" / "hello_world.yaml").exists()
    assert len(written) == 3

    classes = PluginLoader([tmp_path / "plugins"]).discover()
    assert [cls.__name__ for cls in classes] == ["HelloWorldPlugin"]
    plugin_cls = classes[0]
    assert plugin_cls.name == "hello_world"
    assert plugin_cls.default_config == {
        "greeting": "hello from hello_world",
        "prefix": "!hello_world",
    }
    assert plugin_cls.provides == {"hello_world.api": None}
    assert isinstance(plugin_cls.cmd_hello_world, CommandNode)
    # 模板不再有同步壳：没有 init / activate / deactivate
    for legacy in ("init", "activate", "deactivate"):
        assert legacy not in plugin_cls.__dict__, legacy


async def test_scaffolded_plugin_runs_through_manager(workspace, make_manager) -> None:
    create_plugin(
        PluginSpec(name="demo"), plugin_dir=workspace.plugins_dir, config_dir=None
    )
    manager = make_manager()
    (cls,) = manager.discover()
    assert cls.name == "demo"
    assert (await manager.enable("demo"))[0]
    plugin = manager.get("demo")
    assert plugin is not None
    assert plugin.config["prefix"] == "!demo"
    assert manager.services.resolve("demo.api") is plugin
    assert manager.commands.find(["demo"])[0] is not None
    await manager.stop_all()


def test_scaffold_single_file_and_overwrite_guard(tmp_path: Path) -> None:
    spec = PluginSpec(name="quick", mode="single")
    written = create_plugin(spec, plugin_dir=tmp_path / "plugins", config_dir=None)
    assert written == [tmp_path / "plugins" / "quick.py"]

    with pytest.raises(ScaffoldError):
        create_plugin(spec, plugin_dir=tmp_path / "plugins", config_dir=None)

    create_plugin(spec, plugin_dir=tmp_path / "plugins", config_dir=None, force=True)
    classes = PluginLoader([tmp_path / "plugins"]).discover()
    assert [cls.__name__ for cls in classes] == ["QuickPlugin"]


def test_scaffold_rejects_invalid_spec() -> None:
    with pytest.raises(ScaffoldError):
        PluginSpec(name="Bad-Name").normalized()
    with pytest.raises(ScaffoldError):
        PluginSpec(name="class").normalized()
    with pytest.raises(ScaffoldError):
        PluginSpec(name="ok", mode="zip").normalized()


def test_scaffold_spec_defaults(tmp_path: Path) -> None:
    spec = PluginSpec(name="my_tool").normalized()
    assert spec.description == "my_tool 插件"
    assert spec.author == "unknown" and spec.prefix == "!my_tool"
    assert spec.class_name == "MyToolPlugin"
    assert set(spec.context()) == {
        "name",
        "class_name",
        "description",
        "author",
        "version",
        "prefix",
        "app_version",
    }


def test_scaffold_cli(tmp_path: Path, capsys) -> None:
    rc = main(
        [
            "cli_demo",
            "--dir",
            str(tmp_path / "plugins"),
            "--no-config",
            "--mode",
            "single",
            "--description",
            "CLI 生成",
        ]
    )
    assert rc == 0
    generated = tmp_path / "plugins" / "cli_demo.py"
    assert generated.exists()
    assert "CliDemoPlugin" in generated.read_text(encoding="utf-8")
    assert main(["Bad Name"]) == 1
