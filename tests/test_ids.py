"""统一标识：插件 ID / 权限节点 / 账号键。"""

from __future__ import annotations

import pytest

from fcatbot.kernel.ids import (
    CORE,
    InvalidPluginId,
    account_key,
    parse_account_key,
    parse_permission_node,
    permission_node,
    validate_plugin_id,
)


@pytest.mark.parametrize("name", ["echo", "Echo", "NapcatAdapter", "a1_b-2", "x" * 64])
def test_valid_plugin_ids_pass_through(name: str) -> None:
    assert validate_plugin_id(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "1abc",
        "_abc",
        "-abc",
        "with space",
        "has.dot",
        "has:colon",
        "x" * 65,
        "../etc",
        None,
    ],
)
def test_invalid_plugin_ids_are_rejected(name: object) -> None:
    with pytest.raises(InvalidPluginId):
        validate_plugin_id(name)  # type: ignore[arg-type]


def test_permission_node_namespaces_short_paths() -> None:
    assert permission_node("echo", "use") == "echo:use"
    assert permission_node("echo", "admin.reset") == "echo:admin.reset"


def test_permission_node_keeps_qualified_paths() -> None:
    assert permission_node("echo", "other:admin") == "other:admin"


def test_permission_node_rejects_empty_path() -> None:
    with pytest.raises(ValueError):
        permission_node("echo", "")


def test_parse_permission_node_roundtrip() -> None:
    assert parse_permission_node("echo:command.echo") == ("echo", "command.echo")
    assert parse_permission_node("bare") == ("", "bare")


def test_account_key_roundtrip() -> None:
    key = account_key("napcat", 12345)
    assert key == "napcat:12345"
    assert parse_account_key(key) == ("napcat", "12345")
    assert parse_account_key("nocolon") == ("", "nocolon")


def test_core_is_a_reserved_looking_but_valid_id() -> None:
    assert validate_plugin_id(CORE) == CORE
