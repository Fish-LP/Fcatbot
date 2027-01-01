"""插件基类：统一生命周期、作用域、配置注入与权限便捷方法。

这些测试通过 :meth:`PluginManager.register` 直接登记代码里定义的插件类，
用真实的管理器驱动——不手工注入私有属性。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import BaseModel

from fcatbot import FcatbotPlugin, console_command, on_event
from fcatbot.kernel.events import Event
from fcatbot.kernel.manager import PluginManager
from fcatbot.kernel.plugins import (
    PluginConfigError,
    PluginStateError,
    dependencies_of,
    parse_config,
)


class Lifecycle(FcatbotPlugin):
    name = "lifecycle"

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.loaded_with_commands: bool | None = None
        self.enabled_with_commands: bool | None = None
        self.enabled_flag_at_disable: bool | None = None

    @console_command("lc", help="x")
    def cmd(self, args: list[str]) -> str:
        return "ok"

    def on_load(self) -> None:
        self.calls.append("load")
        self.loaded_with_commands = self.commands.find(["lc"])[0] is not None

    async def on_enable(self) -> None:
        self.calls.append("enable")
        self.enabled_with_commands = self.commands.find(["lc"])[0] is not None
        self.create_task(self._ticker(), name="ticker")

    def on_disable(self) -> None:
        self.calls.append("disable")
        self.enabled_flag_at_disable = self.enabled
        self.enabled_with_commands = self.commands.find(["lc"])[0] is not None

    async def on_unload(self) -> None:
        self.calls.append("unload")
        self.unloaded_without_commands = self.commands.find(["lc"])[0] is None

    async def _ticker(self) -> None:
        while True:
            await asyncio.sleep(3600)


# ---------------------------------------------------------------------------
# 顺序与装配时机
# ---------------------------------------------------------------------------


async def test_lifecycle_order_and_wiring(manager: PluginManager) -> None:
    manager.register(Lifecycle)
    ok, _ = await manager.enable("lifecycle")
    assert ok
    plugin = manager.get("lifecycle")
    assert plugin is not None and isinstance(plugin, Lifecycle)
    assert plugin.calls == ["load", "enable"]
    assert plugin.loaded_with_commands is False  # on_load 时尚未注册命令
    assert plugin.enabled_with_commands is True  # on_enable 时命令已生效

    await manager.stop_all()
    assert plugin.calls == ["load", "enable", "disable", "unload"]
    assert plugin.enabled_flag_at_disable is True
    assert plugin.unloaded_without_commands is True
    assert not getattr(plugin, "_tasks")  # 后台任务已取消并回收
    assert manager.get("lifecycle") is None
    assert not plugin.enabled


async def test_every_hook_may_be_sync_or_async(manager: PluginManager) -> None:
    """同一个插件里同步 / 异步钩子可以随意混搭。"""

    class Mixed(FcatbotPlugin):
        name = "mixed"

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def on_load(self) -> None:
            self.calls.append("load")

        def on_enable(self) -> None:
            self.calls.append("enable")

        async def on_disable(self) -> None:
            self.calls.append("disable")

        def on_unload(self) -> None:
            self.calls.append("unload")

    manager.register(Mixed)
    assert (await manager.enable("mixed"))[0]
    plugin = manager.get("mixed")
    assert plugin is not None and plugin.calls == ["load", "enable"]
    await manager.stop_all()
    assert plugin.calls == ["load", "enable", "disable", "unload"]


async def test_hooks_can_await_framework_apis(manager: PluginManager) -> None:
    class Checker(FcatbotPlugin):
        name = "checker"

        def __init__(self) -> None:
            self.result: bool | None = None
            self.published: list[str] = []

        @on_event("checker.ping")
        async def on_ping(self, event: Event) -> None:
            self.published.append(event.data)

        async def on_enable(self) -> None:
            self.result = await self.has_permission("u1", "use")
            await self.publish("checker.ping", "hi")

    manager.register(Checker)
    assert (await manager.enable("checker"))[0]
    plugin = manager.get("checker")
    assert plugin is not None
    # on_enable 里发布的事件能被自己（已装配）收到
    assert plugin.result is True
    assert plugin.published == ["hi"]
    await manager.stop_all()


# ---------------------------------------------------------------------------
# 失败语义
# ---------------------------------------------------------------------------


async def test_on_load_failure_rolls_back_services_and_commands(
    manager: PluginManager,
) -> None:
    class Boom(FcatbotPlugin):
        name = "boom"
        provides = {"boom.api": None}

        @console_command("boomcmd", help="x")
        def cmd(self, args: list[str]) -> str:
            return "x"

        def on_load(self) -> None:
            raise RuntimeError("no disk")

        def on_enable(self) -> None:  # pragma: no cover - 不应被调用
            raise AssertionError("on_enable must not run")

    manager.register(Boom)
    ok, message = await manager.enable("boom")
    assert ok is False and "no disk" in message
    assert manager.get("boom") is None
    assert manager.services.resolve("boom.api") is None
    assert manager.commands.find(["boomcmd"])[0] is None
    assert manager.errors() == {"boom": "RuntimeError: no disk"}
    assert manager.info("boom").status.value == "failed"


async def test_on_enable_failure_releases_what_on_load_acquired(
    manager: PluginManager,
) -> None:
    """on_enable 失败 → 走完整拆卸：退订、注销命令 / 服务、on_unload、清理回调。"""

    instances: list["Halfway"] = []

    class Halfway(FcatbotPlugin):
        name = "halfway"
        provides = {"halfway.api": None}

        def __init__(self) -> None:
            self.calls: list[str] = []
            instances.append(self)

        @on_event("halfway.go")
        async def on_go(self, event: Event) -> None:  # pragma: no cover - 不应收到
            self.calls.append("event")

        @console_command("halfway", help="x")
        def cmd(self, args: list[str]) -> str:
            return "x"

        async def on_load(self) -> None:
            self.calls.append("load")
            self.push_cleanup(lambda: self.calls.append("cleanup"))

        async def on_enable(self) -> None:
            self.calls.append("enable")
            raise RuntimeError("cannot connect")

        async def on_unload(self) -> None:
            self.calls.append("unload")

    manager.register(Halfway)
    ok, message = await manager.enable("halfway")
    assert ok is False and "cannot connect" in message

    # 刚被丢弃的实例仍被测试持有，用来检查清理结果
    (instance,) = instances
    assert instance.calls == ["load", "enable", "cleanup", "unload"]
    assert manager.services.resolve("halfway.api") is None
    assert manager.commands.find(["halfway"])[0] is None
    await manager.bus.publish(Event(name="halfway.go"))
    assert "event" not in instance.calls


async def test_on_disable_failure_does_not_block_teardown(
    manager: PluginManager,
) -> None:
    class Stubborn(FcatbotPlugin):
        name = "stubborn"

        def __init__(self) -> None:
            self.calls: list[str] = []

        @console_command("stubborn", help="x")
        def cmd(self, args: list[str]) -> str:
            return "x"

        def on_disable(self) -> None:
            self.calls.append("disable")
            raise RuntimeError("refuses to stop")

        def on_unload(self) -> None:
            self.calls.append("unload")

    manager.register(Stubborn)
    assert (await manager.enable("stubborn"))[0]
    plugin = manager.get("stubborn")
    assert plugin is not None
    soft_failed = await manager.stop_all()
    # 清理钩子失败被记录，但拆卸照常完成
    assert soft_failed == ["stubborn"]
    assert plugin.calls == ["disable", "unload"]
    assert manager.get("stubborn") is None
    assert manager.commands.find(["stubborn"])[0] is None
    # 失败不留痕：下次仍可正常再启用
    assert (await manager.enable("stubborn"))[0]


# ---------------------------------------------------------------------------
# 作用域：任务 / 订阅 / 清理
# ---------------------------------------------------------------------------


async def test_scope_tasks_are_cancelled_on_stop(manager: PluginManager) -> None:
    started = asyncio.Event()
    finally_ran = asyncio.Event()

    class Worker(FcatbotPlugin):
        name = "worker"

        async def on_enable(self) -> None:
            self.create_task(self._loop(), name="loop")

        async def _loop(self) -> None:
            try:
                started.set()
                while True:
                    await asyncio.sleep(3600)
            finally:
                finally_ran.set()

    manager.register(Worker)
    assert (await manager.enable("worker"))[0]
    await asyncio.wait_for(started.wait(), 1)
    plugin = manager.get("worker")
    assert plugin is not None and len(plugin._tasks) == 1
    assert next(iter(plugin._tasks)).get_name() == "worker:loop"

    await manager.stop_all()
    await asyncio.wait_for(finally_ran.wait(), 1)
    assert not plugin._tasks


async def test_imperative_subscribe_is_scoped_to_plugin(manager: PluginManager) -> None:
    class Listener(FcatbotPlugin):
        name = "listener"

        def __init__(self) -> None:
            self.seen: list[str] = []

        def on_enable(self) -> None:
            self.subscribe("scope.*", self.on_any, priority=10)
            self.subscribe("scope.once", self.on_once, once=True)

        async def on_any(self, event: Event) -> None:
            self.seen.append(event.name)

        async def on_once(self, event: Event) -> None:
            self.seen.append("once:" + event.name)

    manager.register(Listener)
    assert (await manager.enable("listener"))[0]
    plugin = manager.get("listener")
    assert plugin is not None

    await manager.bus.publish(Event(name="scope.a"))
    await manager.bus.publish(Event(name="scope.once"))
    await manager.bus.publish(Event(name="scope.once"))
    await manager.bus.publish(Event(name="other.a"))
    # ``scope.*`` 也能收到 ``scope.once``；once 只作用于声明它的那条订阅，
    # 高优先级（50）的 once 处理器先于低优先级（10）的通配处理器。
    assert plugin.seen == ["scope.a", "once:scope.once", "scope.once", "scope.once"]

    await manager.stop_all()
    await manager.bus.publish(Event(name="scope.b"))
    assert "scope.b" not in plugin.seen


async def test_cleanups_run_lifo_between_disable_and_unload(
    manager: PluginManager,
) -> None:
    class Owned(FcatbotPlugin):
        name = "owned"

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def on_load(self) -> None:
            self.push_cleanup(lambda: self.calls.append("sync-cleanup"))
            self.push_cleanup(self._async_cleanup)

        async def _async_cleanup(self) -> None:
            self.calls.append("async-cleanup")

        def on_disable(self) -> None:
            self.calls.append("disable")

        def on_unload(self) -> None:
            self.calls.append("unload")

    manager.register(Owned)
    assert (await manager.enable("owned"))[0]
    plugin = manager.get("owned")
    assert plugin is not None
    await manager.stop_all()
    assert plugin.calls == ["disable", "async-cleanup", "sync-cleanup", "unload"]


async def test_failing_cleanup_does_not_stop_other_cleanups(
    manager: PluginManager,
) -> None:
    class Leaky(FcatbotPlugin):
        name = "leaky"

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def on_load(self) -> None:
            self.push_cleanup(lambda: self.calls.append("first"))
            self.push_cleanup(self._boom)
            self.push_cleanup(lambda: self.calls.append("last"))

        def _boom(self) -> None:
            raise RuntimeError("cleanup failed")

    manager.register(Leaky)
    assert (await manager.enable("leaky"))[0]
    plugin = manager.get("leaky")
    assert plugin is not None
    await manager.stop_all()
    assert plugin.calls == ["last", "first"]


# ---------------------------------------------------------------------------
# 注入属性的保护与形态
# ---------------------------------------------------------------------------


def test_injected_attributes_are_guarded_before_enable() -> None:
    plugin = Lifecycle()
    with pytest.raises(PluginStateError, match="bus"):
        _ = plugin.bus
    with pytest.raises(AttributeError):
        _ = plugin.no_such_attribute


async def test_injected_attributes_have_documented_shapes(
    manager: PluginManager, workspace
) -> None:
    class Probe(FcatbotPlugin):
        name = "probe"

    manager.register(Probe)
    assert (await manager.enable("probe"))[0]
    plugin = manager.get("probe")
    assert plugin is not None
    assert plugin.bus is manager.bus
    assert plugin.services is manager.services
    assert plugin.permissions is manager.permissions
    assert plugin.identity.resolve("p", "1") is None
    assert plugin.transports == {} and plugin.transport is None
    assert plugin.data_dir == workspace.root / "data" / "plugins" / "probe"
    assert plugin.config_file == workspace.root / "config" / "plugins" / "probe.yaml"
    assert plugin.config == {} and dict(plugin.app_config) == {}
    assert plugin.debug is False and plugin.enabled is True
    assert plugin.log.name == "plugin.probe"
    await manager.stop_all()


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


class GreetingConfig(BaseModel):
    greeting: str = "hello"
    prefix: str = "!"
    retries: int = 3


class Typed(FcatbotPlugin):
    name = "typed"
    config_model = GreetingConfig


def test_config_model_generates_default_config_file(
    manager: PluginManager, workspace
) -> None:
    manager.register(Typed)
    text = (workspace.root / "config" / "plugins" / "typed.yaml").read_text(
        encoding="utf-8"
    )
    assert "greeting: hello" in text and "prefix: '!'" in text


async def test_config_model_is_validated_and_merged_with_file(
    manager: PluginManager, workspace
) -> None:
    (workspace.root / "config" / "plugins").mkdir(parents=True, exist_ok=True)
    (workspace.root / "config" / "plugins" / "typed.yaml").write_text(
        "prefix: '?'\n", encoding="utf-8"
    )
    manager.register(Typed)
    assert (await manager.enable("typed"))[0]
    plugin = manager.get("typed")
    assert plugin is not None
    assert isinstance(plugin.config, GreetingConfig)
    assert plugin.config.prefix == "?"  # 文件值
    assert plugin.config.greeting == "hello"  # 模型默认值
    await manager.stop_all()


async def test_invalid_config_fails_enable_with_actionable_error(
    manager: PluginManager, workspace
) -> None:
    (workspace.root / "config" / "plugins").mkdir(parents=True, exist_ok=True)
    (workspace.root / "config" / "plugins" / "typed.yaml").write_text(
        "retries: many\n", encoding="utf-8"
    )
    manager.register(Typed)
    ok, message = await manager.enable("typed")
    assert ok is False
    assert "config/plugins/typed.yaml" in message
    assert "retries" in message
    assert manager.get("typed") is None


def test_plain_dict_config_merges_defaults() -> None:
    class Plain(FcatbotPlugin):
        name = "plain"
        default_config = {"a": 1, "b": "x"}

    plugin = Plain()
    assert parse_config(plugin, {"b": "y", "c": 3}) == {"a": 1, "b": "y", "c": 3}
    assert parse_config(plugin, None) == {"a": 1, "b": "x"}


def test_explicit_default_config_wins_over_model_defaults() -> None:
    class Override(Typed):
        name = "override"
        default_config = {"greeting": "hi", "prefix": "#", "retries": 9}

    config = parse_config(Override(), None)
    assert isinstance(config, GreetingConfig)
    assert (config.greeting, config.prefix, config.retries) == ("hi", "#", 9)


def test_parse_config_wraps_validation_error() -> None:
    with pytest.raises(PluginConfigError) as excinfo:
        parse_config(Typed(), {"retries": "many"})
    assert excinfo.value.plugin_name == "typed"
    assert isinstance(excinfo.value.__cause__, Exception)


# ---------------------------------------------------------------------------
# 权限 / 身份便捷方法
# ---------------------------------------------------------------------------


class RecordingPermissions:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.allowed: set[tuple[str, str]] = set()

    async def has_permission(self, user_id: str, node: str, *, context=None) -> bool:
        self.calls.append((str(user_id), str(node), dict(context) if context else None))
        return (str(user_id), str(node)) in self.allowed

    async def get_groups(self, user_id: str) -> list[str]:
        return []

    async def get_meta(self, user_id: str, key: str) -> str | None:
        return None


@pytest.fixture
def recording_permissions() -> RecordingPermissions:
    return RecordingPermissions()


class Consumer(FcatbotPlugin):
    name = "consumer"


async def test_has_permission_namespaces_short_nodes(
    make_manager, recording_permissions: RecordingPermissions
) -> None:
    manager = make_manager(permissions=recording_permissions)
    manager.register(Consumer)
    assert (await manager.enable("consumer"))[0]
    plugin = manager.get("consumer")
    assert plugin is not None
    recording_permissions.allowed.add(("u1", "consumer:use"))

    assert await plugin.has_permission("u1", "use", context={"k": "v"}) is True
    assert recording_permissions.calls[-1] == ("u1", "consumer:use", {"k": "v"})
    # 全限定节点原样透传
    assert await plugin.has_permission("u1", "other:admin") is False
    assert recording_permissions.calls[-1] == ("u1", "other:admin", None)
    # 任一 / 全部
    assert await plugin.has_any_permission("u1", ["nope", "use"]) is True
    assert await plugin.has_all_permissions("u1", ["use", "nope"]) is False
    assert await plugin.has_all_permissions("u1", []) is True
    assert await plugin.has_any_permission("u1", []) is False
    await manager.stop_all()


async def test_event_aware_checks_resolve_subject_to_uid(
    make_manager, recording_permissions: RecordingPermissions
) -> None:
    """事件 → (platform, account) → uid；同一人的两个平台账号得到同一个权限主体。"""
    manager = make_manager(permissions=recording_permissions)

    class Adapter(FcatbotPlugin):
        name = "adapter"
        provides = {"translator.adapter": None}

        def permission_subject(self, event: Event) -> str | None:
            user = event.metadata.get("user_id")
            return str(user) if user is not None else None

        def permission_context(self, event: Event) -> dict[str, Any]:
            return {"platform": event.metadata.get("platform", "p"), "contact": "group"}

    manager.register(Adapter)
    manager.register(Consumer)
    assert (await manager.enable("adapter"))[0]
    assert (await manager.enable("consumer"))[0]
    plugin = manager.get("consumer")
    assert plugin is not None

    from_a = Event(
        name="x.message", source="adapter", metadata={"user_id": "7", "platform": "a"}
    )
    from_b = Event(
        name="x.message", source="adapter", metadata={"user_id": "7", "platform": "b"}
    )
    uid_a = plugin.uid_of_event(from_a)
    uid_b = plugin.uid_of_event(from_b)
    assert uid_a and uid_b
    # 两个账号各自建档；合并后 uid 相同 → 权限主体相同
    manager.identity.bind_account("b", "7", uid_a)
    assert plugin.uid_of_event(from_b) == uid_a
    recording_permissions.allowed.add((uid_a, "consumer:use"))

    assert await plugin.has_permission_for(from_a, "use") is True
    subject, node, context = recording_permissions.calls[-1]
    assert (subject, node) == (uid_a, "consumer:use")
    assert context == {"platform": "a", "contact": "group", "account_id": "7"}

    assert await plugin.has_permission_for(from_b, "use") is True
    assert recording_permissions.calls[-1][0] == uid_a

    # extra_context 覆盖同名键
    await plugin.has_permission_for(from_a, "use", extra_context={"contact": "private"})
    assert recording_permissions.calls[-1][2]["contact"] == "private"

    # 无主体 / 无翻译器 → 直接拒绝，不查后端
    before = len(recording_permissions.calls)
    assert (
        await plugin.has_permission_for(Event(name="x", source="adapter"), "use")
        is False
    )
    assert (
        await plugin.has_permission_for(
            Event(name="x", source="unknown", metadata={"user_id": "1"}), "use"
        )
        is False
    )
    assert len(recording_permissions.calls) == before
    await manager.stop_all()


def test_dependencies_of_accepts_sequence_mapping_or_string() -> None:
    class Seq(FcatbotPlugin):
        name = "seq"
        depends_on = ["a", "b", "a"]

    class Map_(FcatbotPlugin):
        name = "map"
        depends_on = {"a": ">=1", "b": None}

    class One(FcatbotPlugin):
        name = "one"
        depends_on = "a"

    class None_(FcatbotPlugin):
        name = "none"

    assert dependencies_of(Seq) == ["a", "b"]
    assert dependencies_of(Map_) == ["a", "b"]
    assert dependencies_of(One) == ["a"]
    assert dependencies_of(None_) == []
