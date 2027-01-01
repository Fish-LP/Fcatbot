"""配置与运行时数据对象：PluginConfig（强 schema、迁移）与 PluginData（动态字段）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import Field

from fcatbot.kernel.stone import JSONBackend, PluginConfig, PluginData, YAMLBackend


class SampleConfig(PluginConfig):
    CONFIG_VERSION = 2

    greeting: str = "hi"
    retries: int = Field(default=1, json_schema_extra={"sensitive": True})

    @classmethod
    def migrate(cls, data: dict, from_version: int) -> dict:
        if from_version < 2:
            data["retries"] = data.pop("attempts", 1)
        return data


def test_config_forbids_dynamic_fields_and_tracks_version() -> None:
    config = SampleConfig(greeting="yo")
    assert config.config_version == 2 and config.greeting == "yo"
    with pytest.raises(Exception):
        config.extra = 1  # type: ignore[attr-defined]
    assert "retries" in config and config["greeting"] == "yo"
    assert config.model_dump()["retries"] == 1


def test_config_migrates_old_file_on_load(tmp_path: Path) -> None:
    path = tmp_path / "cfg.json"
    path.write_text(
        json.dumps({"greeting": "old", "attempts": 5, "config_version": 1}),
        encoding="utf-8",
    )
    config = SampleConfig().set_backend(JSONBackend()).bind(path)
    assert config.retries == 5 and config.greeting == "old"
    assert config.config_version == 2
    config.save()
    assert json.loads(path.read_text(encoding="utf-8"))["config_version"] == 2


def test_bind_as_dir_vs_file_and_heuristic(tmp_path: Path) -> None:
    data = PluginData().set_name("state").set_backend(JSONBackend())
    (tmp_path / "d").mkdir()
    assert data.bind(tmp_path / "d").path == tmp_path / "d" / "state.json"
    assert PluginData().bind(tmp_path / "f.json").path == tmp_path / "f.json"
    assert (
        PluginData().bind(tmp_path / "noext").path == tmp_path / "noext.yml"
    )  # 默认 YAML 后端
    # 启发式：不存在的无后缀路径被当成文件（目录须先创建或传 as_dir=True）
    assert (
        PluginData().set_name("s").bind(tmp_path / "missing", as_dir=True).path
        == tmp_path / "missing" / "s.yml"
    )
    with pytest.raises(RuntimeError):
        PluginData().bind(tmp_path / "d")
    with pytest.raises(RuntimeError):
        PluginData().load()


def test_data_dynamic_fields_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    data = PluginData().set_backend(JSONBackend()).bind(path)
    data.tick_count = 0
    data["tags"] = ["a"]
    data.save()
    reloaded = PluginData().set_backend(JSONBackend()).bind(path)
    assert reloaded.tick_count == 0 and reloaded.tags == ["a"]
    assert set(reloaded) >= {"tick_count", "tags"} and len(reloaded) >= 2
    del reloaded.tick_count
    assert "tick_count" not in reloaded
    with pytest.raises(AttributeError):
        del reloaded._path
    with pytest.raises(AttributeError):
        reloaded.no_such_field


def test_yaml_backend_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "c.yml"
    SampleConfig().set_backend(YAMLBackend()).bind(path)
    assert path.exists()
    config = SampleConfig().set_backend(YAMLBackend()).bind(path)
    assert config.greeting == "hi" and config.is_bound


def test_keep_current_merge_fills_only_unset_fields(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    on_disk = SampleConfig(greeting="disk").set_backend(JSONBackend()).bind(path)
    assert on_disk.greeting == "disk"

    in_memory = SampleConfig(greeting="mine").set_backend(JSONBackend())
    in_memory.bind(path, as_dir=False)  # file_wins：文件值覆盖内存
    assert in_memory.greeting == "disk"

    fresh = SampleConfig(greeting="mine").set_backend(JSONBackend())
    fresh._path = path
    fresh.load(merge="keep_current")
    assert fresh.greeting == "mine"  # 显式设置过的字段保留
    assert fresh.retries == 1  # 未显式设置的字段从文件补齐


def test_unknown_merge_mode_is_rejected(tmp_path: Path) -> None:
    config = SampleConfig().set_backend(JSONBackend()).bind(tmp_path / "c.json")
    with pytest.raises(RuntimeError):
        config.load(merge="bogus")  # type: ignore[arg-type]
