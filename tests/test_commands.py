"""命令系统：声明、注册表、子命令树、权限派生与同步 / 异步分发。"""

from __future__ import annotations

import pytest

from fcatbot import CommandRegistry, console_command
from fcatbot.kernel.commands import (
    CommandConflict,
    CommandContext,
    CommandError,
    dispatch_command,
    scan_plugin_commands,
    wants_command_args,
)
from fcatbot.kernel.ids import CORE
from fcatbot.kernel.router import CommandRouter


class _Plugin:
    """带命令声明的最小宿主对象（scan_plugin_commands 只需要实例与名字）。"""

    name = "weather"

    @console_command("weather", help="查天气", aliases=["w"], usage="weather <city>")
    def weather(self, args: list[str]) -> str:
        return f"weather:{','.join(args)}"

    @weather.sub_command("query", help="查询")
    def query(self, args: list[str]) -> str:
        return f"query:{','.join(args)}"

    @weather.sub_command("set", aliases=["config"])
    async def set_city(
        self, args: list[str], *, context: CommandContext | None = None
    ) -> str:
        return f"set:{','.join(args)}:{context.source if context else '-'}"

    @console_command("boom", permission="custom:node")
    async def boom(self, args: list[str]) -> str:
        raise RuntimeError("boom")


def _always_allowed(context: CommandContext, node: str) -> bool:
    return True


def _registry() -> CommandRegistry:
    registry = CommandRegistry()
    for spec in scan_plugin_commands(_Plugin(), "weather"):
        registry.register(spec)
    return registry


# ---------------------------------------------------------------------------
# 声明与注册
# ---------------------------------------------------------------------------


def test_subcommand_tree_aliases_and_permission_derivation() -> None:
    registry = _registry()
    roots = registry.all_roots()
    assert [s.name for s in roots] == ["boom", "weather"]

    spec, args = registry.find(["w", "query", "beijing", "today"])
    assert spec is not None and spec.full_name() == "weather query"
    assert args == ["beijing", "today"]
    assert spec.resolved_permission() == "weather:command.query"
    assert spec.usage_text() == "weather query"

    spec, _ = registry.find(["weather", "config"])
    assert spec is not None and spec.name == "set"
    assert spec.resolved_permission() == "weather:command.set"

    boom, _ = registry.find(["boom"])
    assert boom is not None and boom.resolved_permission() == "custom:node"
    assert registry.find(["nope"])[0] is None


def test_framework_commands_use_core_namespace() -> None:
    class Framework:
        name = CORE

        @console_command("help", help="帮助")
        def help_(self, args: list[str]) -> str:
            return "help"

    (spec,) = scan_plugin_commands(Framework(), CORE)
    assert spec.plugin == CORE
    assert spec.resolved_permission() == "core:command.help"
    assert spec.source_text() == CORE


def test_conflicts_are_rejected_and_unregistered_by_plugin() -> None:
    registry = _registry()
    again = next(
        s for s in scan_plugin_commands(_Plugin(), "other") if s.name == "weather"
    )
    with pytest.raises(CommandConflict):
        registry.register(again)  # weather 已被注册
    assert registry.unregister_by_plugin("weather") == 2
    assert registry.all_roots() == []
    assert registry.unregister_by_plugin("weather") == 0


def test_subcommand_name_conflicts_raise_at_class_definition() -> None:
    with pytest.raises(CommandConflict):

        class Bad:
            @console_command("x")
            def x(self, args: list[str]) -> str:
                return ""

            @x.sub_command("dup")
            def dup(self, args: list[str]) -> str:
                return ""

            @x.sub_command("dup")
            def dup2(self, args: list[str]) -> str:
                return ""


def test_command_name_is_derived_from_method_name() -> None:
    class Derived:
        name = "d"

        @console_command
        def cmd_list(self, args: list[str]) -> str:
            return ""

        @console_command("explicit")
        def whatever(self, args: list[str]) -> str:
            return ""

    assert sorted(s.name for s in scan_plugin_commands(Derived(), "d")) == [
        "explicit",
        "list",
    ]


def test_completion_lists_roots_and_subcommands() -> None:
    registry = _registry()
    assert registry.complete("we") == ["weather"]
    assert registry.complete("w") == ["w", "weather"]
    assert registry.complete("weather q") == ["weather query"]
    assert registry.complete("weather s") == ["weather set"]
    assert registry.complete("zzz ") == []
    assert registry.complete("") == sorted(["boom", "weather", "w"])


# ---------------------------------------------------------------------------
# 分发
# ---------------------------------------------------------------------------


async def test_dispatch_handles_sync_async_and_context_injection() -> None:
    registry = _registry()
    ctx = CommandContext(source="console")
    assert (
        await dispatch_command(
            registry, ["weather", "x"], context=ctx, is_allowed=_always_allowed
        )
        == "weather:x"
    )
    assert (
        await dispatch_command(
            registry, ["weather", "query", "a"], context=ctx, is_allowed=_always_allowed
        )
        == "query:a"
    )
    assert (
        await dispatch_command(
            registry,
            ["weather", "config", "b"],
            context=ctx,
            is_allowed=_always_allowed,
        )
        == "set:b:console"
    )
    assert (
        await dispatch_command(
            registry, ["unknown"], context=ctx, is_allowed=_always_allowed
        )
        is None
    )


async def test_dispatch_wraps_args_when_handler_annotates_command_args() -> None:
    """第一个形参注解为 ``CommandArgs``（含字符串注解）时，分发器传参数流而不是 list。"""
    from fcatbot import CommandArgs

    class CursorPlugin(_Plugin):
        @console_command("cursor", help="参数流")
        def cmd_cursor(self, args: CommandArgs, context: CommandContext) -> str:
            return f"{args.next()}|{args.rest_join()}|{context.source}"

        @console_command("plain", help="列表")
        def cmd_plain(self, args: list[str], context: CommandContext) -> str:
            return ",".join(args)

    registry = CommandRegistry()
    for spec in scan_plugin_commands(CursorPlugin(), "cursor"):
        registry.register(spec)
    ctx = CommandContext(source="console")
    assert (
        await dispatch_command(
            registry, ["cursor", "a", "b", "c"], context=ctx, is_allowed=_always_allowed
        )
        == "a|b c|console"
    )
    assert (
        await dispatch_command(
            registry, ["plain", "a", "b"], context=ctx, is_allowed=_always_allowed
        )
        == "a,b"
    )
    spec, _ = registry.find(["cursor"])
    assert spec is not None and wants_command_args(spec.handler) is True
    spec, _ = registry.find(["plain"])
    assert spec is not None and wants_command_args(spec.handler) is False
    assert wants_command_args(lambda args: args) is False


async def test_dispatch_denies_when_not_allowed() -> None:
    registry = _registry()
    seen: list[str] = []

    async def deny(context: CommandContext, node: str) -> bool:
        seen.append(node)
        return False

    result = await dispatch_command(
        registry, ["weather", "query"], context=CommandContext(), is_allowed=deny
    )
    assert result == "[命令] 权限不足: 需要 weather:command.query"
    assert seen == ["weather:command.query"]


# ---------------------------------------------------------------------------
# CommandRouter
# ---------------------------------------------------------------------------


async def test_router_strips_prefix_and_reports_failures() -> None:
    router = CommandRouter(_registry(), is_allowed=_always_allowed, prefix="/")
    assert await router.handle("/weather Paris") == "weather:Paris"
    assert await router.handle("weather Paris") is None  # 无前缀：不是给我的
    assert await router.handle("   ") is None
    assert await router.handle(None) is None  # type: ignore[arg-type]
    assert await router.handle("/boom") == "[命令] 执行失败（详见日志）"

    tolerant = CommandRouter(
        _registry(), is_allowed=_always_allowed, prefix="/", allow_without_prefix=True
    )
    assert await tolerant.handle("weather x") == "weather:x"
    assert await tolerant.handle("/") is None


async def test_router_supports_async_authorization_and_custom_tokenizer() -> None:
    async def is_allowed(context: CommandContext, node: str) -> bool:
        return context.user_id == "admin"

    calls: list[list[str]] = []

    def tokenizer(raw: str) -> list[str]:
        tokens = raw.split("|")
        calls.append(tokens)
        return tokens

    router = CommandRouter(_registry(), is_allowed=is_allowed, tokenizer=tokenizer)
    assert (
        await router.handle(
            "weather|a|b", context=CommandContext(source="chat", user_id="admin")
        )
        == "weather:a,b"
    )
    assert calls == [["weather", "a", "b"]]
    assert "权限不足" in (await router.handle("weather", context=CommandContext(source="chat", user_id="guest")))  # type: ignore[operator]

    def broken(raw: str) -> list[str]:
        raise ValueError("bad tokenizer")

    assert (
        await CommandRouter(
            _registry(), is_allowed=_always_allowed, tokenizer=broken
        ).handle("x")
        is None
    )


def test_command_context_shape() -> None:
    assert CommandContext().is_console is True
    assert CommandContext(source="chat", user_id="1").is_console is False


def test_command_error_is_runtime_error() -> None:
    assert issubclass(CommandError, RuntimeError)
    assert issubclass(CommandConflict, CommandError)
