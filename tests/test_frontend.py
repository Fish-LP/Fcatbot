"""控制台前端：日志接管 / 恢复、跨线程输出、停止唤醒；命令补全。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document

from fcatbot.frontend import console as console_mod
from fcatbot.frontend.completer import CommandCompleter
from fcatbot.frontend.console import (
    _CONSOLE_HANDLER_TAG,
    ConsoleApp,
    _PromptToolkitHandler,
)
from fcatbot.kernel.commands import (
    CommandRegistry,
    CommandSpec,
    console_command,
    scan_plugin_commands,
)
from fcatbot.kernel.events import EventBus
from fcatbot.utils.logger import MANAGED_FLAG, _remove_managed_handlers


class _StubPromptSession:
    def __init__(self, *args, **kwargs) -> None:
        self.app = self
        self.exit_calls = 0

    def exit(self) -> None:
        self.exit_calls += 1


@pytest.fixture
def root_logger():
    root = logging.getLogger()
    saved = root.handlers[:]
    try:
        yield root
    finally:
        root.handlers[:] = saved


@pytest.fixture
def make_app(monkeypatch):
    monkeypatch.setattr(console_mod, "PromptSession", _StubPromptSession)
    return lambda: ConsoleApp(EventBus(), lambda: None, commands=CommandRegistry())


def _managed_stream_handler(level: int = logging.INFO) -> logging.StreamHandler:
    handler = logging.StreamHandler()
    handler.setLevel(level)
    setattr(handler, MANAGED_FLAG, True)
    return handler


# ---------------------------------------------------------------------------
# 日志接管 / 恢复
# ---------------------------------------------------------------------------


def test_takeover_replaces_stream_handler_and_marks_managed(
    root_logger, make_app
) -> None:
    original = _managed_stream_handler(logging.WARNING)
    root_logger.handlers[:] = [original]

    make_app()._takeover_logging()

    assert original not in root_logger.handlers
    (handler,) = root_logger.handlers
    assert isinstance(handler, _PromptToolkitHandler)
    assert getattr(handler, _CONSOLE_HANDLER_TAG, False)
    assert getattr(handler, MANAGED_FLAG, False)
    assert handler.level == logging.WARNING
    assert handler.formatter is original.formatter


def test_managed_cleanup_reclaims_prompt_handler(root_logger, make_app) -> None:
    """setup_logging / shutdown_logging 走 _remove_managed_handlers，不能漏掉 console handler。"""
    root_logger.handlers[:] = [_managed_stream_handler()]
    make_app()._takeover_logging()

    _remove_managed_handlers(root_logger)

    assert not any(isinstance(h, _PromptToolkitHandler) for h in root_logger.handlers)


def test_restore_puts_original_handler_back(root_logger, make_app) -> None:
    original = _managed_stream_handler()
    root_logger.handlers[:] = [original]
    app = make_app()

    app._takeover_logging()
    app._restore_logging()

    assert root_logger.handlers == [original]


def test_restore_skips_handler_reinstalled_during_run(root_logger, make_app) -> None:
    root_logger.handlers[:] = [_managed_stream_handler()]
    app = make_app()
    app._takeover_logging()

    # 模拟 console 运行期间再次调用 setup_logging：清旧 handler + 装新 handler
    _remove_managed_handlers(root_logger)
    reinstalled = _managed_stream_handler()
    root_logger.addHandler(reinstalled)

    app._restore_logging()

    assert root_logger.handlers == [reinstalled]


def test_takeover_covers_stream_handler_subclasses(root_logger, make_app) -> None:
    class _CustomStreamHandler(logging.StreamHandler): ...

    original = _CustomStreamHandler()
    original.setLevel(logging.ERROR)
    root_logger.handlers[:] = [original]

    make_app()._takeover_logging()

    (handler,) = root_logger.handlers
    assert isinstance(handler, _PromptToolkitHandler) and handler.level == logging.ERROR


def test_fallback_handler_takes_console_level(
    root_logger, make_app, monkeypatch
) -> None:
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    root_logger.handlers[:] = []

    make_app()._takeover_logging()

    (handler,) = root_logger.handlers
    assert (
        isinstance(handler, _PromptToolkitHandler) and handler.level == logging.WARNING
    )


# ---------------------------------------------------------------------------
# 输出与停止
# ---------------------------------------------------------------------------


async def test_handler_dispatches_emit_to_event_loop_thread(monkeypatch) -> None:
    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(
        console_mod,
        "console_print",
        lambda msg: calls.append((msg, threading.get_ident())),
    )
    loop_thread = threading.get_ident()
    handler = _PromptToolkitHandler(asyncio.get_running_loop())
    loop = asyncio.get_running_loop()
    done = asyncio.Event()

    def _emit_from_worker() -> None:
        handler.emit(
            logging.LogRecord("test", logging.INFO, __file__, 1, "hello", None, None)
        )
        loop.call_soon_threadsafe(done.set)

    await loop.run_in_executor(None, _emit_from_worker)
    await asyncio.wait_for(done.wait(), 2)
    # 让 call_soon 回调跑完
    await asyncio.sleep(0)
    assert calls == [("hello", loop_thread)]


async def test_stop_from_worker_thread_wakes_prompt(root_logger, make_app) -> None:
    app = make_app()
    app._session = _StubPromptSession()
    app._loop = asyncio.get_running_loop()

    await asyncio.get_running_loop().run_in_executor(None, app.stop)

    assert app._running is False
    assert app._session.exit_calls == 1


async def test_stop_unblocks_a_real_prompt(root_logger, make_app) -> None:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    app = make_app()
    with create_pipe_input() as pipe_input:
        app._session = PromptSession(input=pipe_input, output=DummyOutput())
        app._loop = asyncio.get_running_loop()
        app._running = True
        prompt_task = asyncio.create_task(app._session.prompt_async("> "))
        await asyncio.sleep(0)  # 让 prompt 先跑起来
        assert not prompt_task.done()

        app.stop()
        assert await asyncio.wait_for(prompt_task, timeout=2) is None


async def test_run_exits_on_exit_command_and_restores_logging(
    root_logger, monkeypatch
) -> None:
    stopped: list[bool] = []

    class _Session(_StubPromptSession):
        async def prompt_async(self, *args, **kwargs):
            return "exit"

    monkeypatch.setattr(console_mod, "PromptSession", _Session)
    monkeypatch.setattr(console_mod, "_is_interactive", lambda: True)
    monkeypatch.setattr(console_mod, "patch_stdout", contextlib.nullcontext)

    original = _managed_stream_handler()
    root_logger.handlers[:] = [original]
    app = ConsoleApp(
        EventBus(), lambda: stopped.append(True), commands=CommandRegistry()
    )

    await app.run()

    assert stopped == [True]
    assert app._running is False
    assert root_logger.handlers == [original]


async def test_run_returns_immediately_without_tty(
    root_logger, make_app, monkeypatch
) -> None:
    monkeypatch.setattr(console_mod, "_is_interactive", lambda: False)
    original = _managed_stream_handler()
    root_logger.handlers[:] = [original]
    app = make_app()

    await app.run()

    assert app._running is False
    assert root_logger.handlers == [original]


# ---------------------------------------------------------------------------
# 命令补全
# ---------------------------------------------------------------------------


def _completions(completer: CommandCompleter, text: str) -> list:
    return list(completer.get_completions(Document(text), CompleteEvent()))


def _tree() -> CommandRegistry:
    registry = CommandRegistry()
    root = CommandSpec("lp", help="permissions", aliases=["perm"])
    user = CommandSpec("user", help="manage users", aliases=["u"])
    permission = CommandSpec("permission", help="manage permissions")
    set_permission = CommandSpec("set", help="set a permission")
    registry.register(root)
    registry.register_subcommand(root, user)
    registry.register_subcommand(user, permission)
    registry.register_subcommand(permission, set_permission)
    return registry


def test_completes_roots_subcommands_and_aliases() -> None:
    completer = CommandCompleter(_tree())

    roots = _completions(completer, "p")
    assert [item.text for item in roots] == ["perm"]
    assert roots[0].start_position == -1

    children = _completions(completer, "lp u")
    assert {item.text for item in children} == {"u", "user"}
    assert all(item.start_position == -1 for item in children)

    nested = _completions(completer, "lp user permission s")
    assert [(i.text, i.display_meta_text) for i in nested] == [
        ("set", "set a permission")
    ]


def test_does_not_complete_command_arguments() -> None:
    completer = CommandCompleter(_tree())
    assert _completions(completer, "lp user 10001 ") == []
    assert _completions(completer, "lp user permission set echo:use ") == []
    assert _completions(completer, "lp user x") == []


def test_only_indent_offers_all_commands() -> None:
    registry = CommandRegistry()
    registry.register(CommandSpec("echo"))
    completer = CommandCompleter(registry)
    assert [item.text for item in _completions(completer, "   ")] == ["echo"]
    assert _completions(completer, "echo ") == []


def test_custom_argument_completer_receives_previous_arguments() -> None:
    class Commands:
        def _choices(self, args: list[str]) -> list[str]:
            return ["apple", "apricot"] if not args else ["second"]

        @console_command("choose", completer=_choices)
        def cmd_choose(self, args: list[str]) -> str:
            return ""

    registry = CommandRegistry()
    for spec in scan_plugin_commands(Commands(), "test"):
        registry.register(spec)
    completer = CommandCompleter(registry)

    assert [i.text for i in _completions(completer, "choose ap")] == [
        "apple",
        "apricot",
    ]
    assert [i.text for i in _completions(completer, "choose apple sec")] == ["second"]


async def test_enable_and_disable_complete_by_runtime_state(workspace) -> None:
    from conftest import recorder_source

    workspace.configure(plugins={"enabled": ["active"]})
    workspace.plugin("active", recorder_source("active"))
    workspace.plugin("inactive", recorder_source("inactive"))
    app = workspace.app()
    await app.start()
    try:
        completer = CommandCompleter(app.commands)
        assert [i.text for i in _completions(completer, "enable in")] == ["inactive"]
        assert [i.text for i in _completions(completer, "disable ac")] == ["active"]
        assert _completions(completer, "enable inactive ") == []
    finally:
        await app.stop()
