from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import threading
import time
import warnings
from contextvars import ContextVar
from dataclasses import dataclass, field
from logging.handlers import QueueListener, TimedRotatingFileHandler
from queue import Queue
from typing import Any, Dict, List, Optional, Union

from fcatbot.utils.color import Color

__all__ = [
    "LogConfig",
    "RequestId",
    "TraceId",
    "MANAGED_FLAG",
    "set_request_id",
    "set_trace_id",
    "reset_request_id",
    "reset_trace_id",
    "setup_logging",
    "shutdown_logging",
    "get_logger",
    "ContextFilter",
    "DynamicFormatter",
    "JsonFormatter",
]

__author__ = "Fish-LP <Fish.zh@outlook.com>"
__version__ = "3.1.0"

# 上下文变量
RequestId: ContextVar[Optional[str]] = ContextVar("request_id", default=None)
TraceId: ContextVar[Optional[str]] = ContextVar("trace_id", default=None)

# handler 的"本模块管理"标记
_MANAGED_FLAG = "_fcatbot_managed"
MANAGED_FLAG = _MANAGED_FLAG


def set_request_id(rid: str) -> None:
    RequestId.set(rid)


def reset_request_id() -> None:
    RequestId.set(None)


def set_trace_id(tid: str) -> None:
    TraceId.set(tid)


def reset_trace_id() -> None:
    TraceId.set(None)


@dataclass
class LogConfig:
    console_level: Union[int, str] = "INFO"
    file_level: Union[int, str] = "DEBUG"
    log_dir: str = "./logs"
    file_name: str = "bot.log"
    backup_count: int = 7
    use_color: bool = True
    use_json: bool = False
    utc: bool = False
    redirect_rules: Dict[str, str] = field(default_factory=dict)
    queue_size: int = 1000

    def __post_init__(self) -> None:
        if isinstance(self.console_level, str):
            self.console_level = self._parse_level(self.console_level, logging.INFO)
        if isinstance(self.file_level, str):
            self.file_level = self._parse_level(self.file_level, logging.DEBUG)
        if self.backup_count < 0:
            raise ValueError("backup_count 不能为负数")

    @staticmethod
    def _parse_level(level: str, default: int) -> int:
        val = getattr(logging, str(level).upper(), None)
        if not isinstance(val, int):
            warnings.warn(f"日志级别 '{level}' 无效，使用默认值。")
            return default
        return val

    @classmethod
    def from_env(cls) -> "LogConfig":
        redirect = os.getenv("LOG_REDIRECT_RULES", "{}")
        try:
            redirect_rules = json.loads(redirect)
            if not isinstance(redirect_rules, dict):
                raise ValueError
        except (json.JSONDecodeError, ValueError):
            redirect_rules = {}
            warnings.warn("LOG_REDIRECT_RULES 格式无效，使用空规则")

        try:
            backup_count = int(os.getenv("BACKUP_COUNT", "7"))
        except ValueError:
            backup_count = 7
            warnings.warn("BACKUP_COUNT 无效，使用默认 7")

        return cls(
            console_level=os.getenv("LOG_LEVEL", "INFO"),
            file_level=os.getenv("FILE_LOG_LEVEL", "DEBUG"),
            log_dir=os.getenv("LOG_FILE_PATH", "./logs"),
            file_name=os.getenv("LOG_FILE_NAME", "bot.log"),
            backup_count=backup_count,
            use_color=os.getenv("LOG_COLOR", "true").lower() == "true",
            use_json=os.getenv("LOG_JSON_FORMAT", "false").lower() == "true",
            utc=os.getenv("LOG_UTC", "false").lower() == "true",
            redirect_rules=redirect_rules,
        )


# ---------- 格式化器与过滤器 ----------
class _AnsiStripper:
    AnsiRe = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")

    @classmethod
    def strip(cls, text: str) -> str:
        return cls.AnsiRe.sub("", text)


class _NoColor:
    """无颜色占位: 任何属性访问都返回空串。"""

    def __getattr__(self, _name: str) -> str:
        return ""


class ContextFilter(logging.Filter):
    """注入 request_id / trace_id；不覆盖用户通过 extra 显式设置的值。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id"):
            record.request_id = RequestId.get() or ""
        if not hasattr(record, "trace_id"):
            record.trace_id = TraceId.get() or ""
        return True


class DynamicFormatter(logging.Formatter):
    """按 level 选择 fmt 的格式化器。

    颜色在 ``__init__`` 时锁定为快照；之后调用 ``Color.enable()/disable()``
    不会影响已创建的实例。若需切换颜色，请在 ``setup_logging`` 之前完成。
    """

    def __init__(
        self,
        fmt_dict: Dict[str, str],
        datefmt: Optional[str] = None,
        use_color: bool = True,
        strip_ansi_for_file: bool = False,
    ):
        super().__init__(datefmt=datefmt)
        self.use_color = use_color
        self.strip_ansi = strip_ansi_for_file
        self._formatters: Dict[str, logging.Formatter] = {
            level: logging.Formatter(fmt, datefmt=datefmt)
            for level, fmt in fmt_dict.items()
        }
        self._default = next(iter(self._formatters.values()), logging.Formatter())

        if use_color:
            self._level_colors: Dict[str, str] = {
                "DEBUG": Color.Cyan,
                "INFO": Color.Green,
                "WARNING": Color.Yellow,
                "ERROR": Color.Red,
                "CRITICAL": Color.Magenta + Color.Bold,
            }
            self._reset = Color.Reset
            self._magenta = Color.Magenta
        else:
            self._level_colors = {}
            self._reset = ""
            self._magenta = ""

    def format(self, record: logging.LogRecord) -> str:
        # 在副本上注入 extras，避免污染原始 record
        rec = logging.makeLogRecord(record.__dict__)
        if self.use_color:
            color = self._level_colors.get(record.levelname, "")
            rec.colored_levelname = f"{color}{record.levelname:8}{self._reset}"
            rec.colored_name = f"{self._magenta}{record.name}{self._reset}"
        else:
            rec.colored_levelname = record.levelname
            rec.colored_name = record.name

        formatter = self._formatters.get(record.levelname, self._default)
        msg = formatter.format(rec)

        if self.strip_ansi:
            msg = _AnsiStripper.strip(msg)
        return msg


class JsonFormatter(logging.Formatter):
    _StdRecordKeys = frozenset(
        {
            "name",
            "msg",
            "args",
            "levelname",
            "levelno",
            "pathname",
            "filename",
            "module",
            "exc_info",
            "exc_text",
            "stack_info",
            "lineno",
            "funcName",
            "created",
            "msecs",
            "relativeCreated",
            "thread",
            "threadName",
            "processName",
            "process",
            "message",
            "asctime",
            "taskName",
        }
    )

    def __init__(
        self,
        fmt_dict: Optional[Dict[str, str]] = None,
        datefmt: Optional[str] = None,
        extra_fields: Optional[List[str]] = None,
    ):
        super().__init__(datefmt=datefmt)
        self.extra_fields = extra_fields or [
            "request_id",
            "trace_id",
            "funcName",
            "threadName",
        ]

    def format(self, record: logging.LogRecord) -> str:
        log_obj: Dict[str, Any] = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "filename": record.filename,
            "lineno": record.lineno,
        }
        for key in self.extra_fields:
            value = getattr(record, key, None)
            if value is not None:
                log_obj[key] = value

        for key, value in record.__dict__.items():
            if (
                key not in self._StdRecordKeys
                and key not in self.extra_fields
                and value is not None
            ):
                log_obj[key] = value

        if record.exc_info:
            log_obj["exc_info"] = self.formatException(record.exc_info)
        if record.stack_info:
            log_obj["stack_info"] = self.formatStack(record.stack_info)

        return json.dumps(log_obj, ensure_ascii=False, default=str)


# ---------- 格式模板 ----------
def _make_formats(use_color: bool) -> Dict[str, Dict[str, str]]:
    c: Any = Color if use_color else _NoColor()
    return {
        "console": {
            "DEBUG": (
                f"{c.Cyan}[%(asctime)s.%(msecs)03d]{c.Reset} "
                f"{c.Blue}%(colored_levelname)-8s{c.Reset} "
                f"{c.Gray}[%(threadName)s|%(processName)s]{c.Reset} "
                f"{c.Magenta}%(colored_name)s{c.Reset} "
                f"{c.Yellow}%(filename)s:%(lineno)d %(funcName)s{c.Reset} "
                f"| %(message)s"
            ),
            "INFO": (
                f"{c.Cyan}[%(asctime)s]{c.Reset} "
                f"{c.Green}%(colored_levelname)-8s{c.Reset} "
                f"{c.Magenta}%(colored_name)s{c.Reset} ➜ %(message)s"
            ),
            "WARNING": (
                f"{c.Cyan}[%(asctime)s]{c.Reset} "
                f"{c.Yellow}%(colored_levelname)-8s{c.Reset} "
                f"{c.Magenta}%(colored_name)s{c.Reset} "
                f"{c.Yellow}➜{c.Reset} %(message)s"
            ),
            "ERROR": (
                f"{c.Cyan}[%(asctime)s]{c.Reset} "
                f"{c.Red}%(colored_levelname)-8s{c.Reset} "
                f"{c.Gray}[%(filename)s:%(lineno)d]{c.Reset} "
                f"{c.Magenta}%(colored_name)s{c.Reset} "
                f"{c.Red}➜{c.Reset} %(message)s"
            ),
            "CRITICAL": (
                f"{c.Cyan}[%(asctime)s]{c.Reset} "
                f"{c.Red}{c.Bold}%(colored_levelname)-8s{c.Reset} "
                f"{c.Gray}{{%(module)s}}{c.Reset} "
                f"{c.Magenta}[%(filename)s]{c.Reset} "
                f"{c.Magenta}%(colored_name)s{c.Reset}:{c.Magenta}%(lineno)d{c.Reset} "
                f"{c.Red}➜{c.Reset} %(message)s"
            ),
        },
        "file": {
            "DEBUG": "[%(asctime)s] %(levelname)-8s [%(threadName)s|%(processName)s] %(name)s (%(filename)s:%(funcName)s:%(lineno)d) | %(message)s",
            "INFO": "[%(asctime)s] %(levelname)-8s %(name)s ➜ %(message)s",
            "WARNING": "[%(asctime)s] %(levelname)-8s %(name)s ➜ %(message)s",
            "ERROR": "[%(asctime)s] %(levelname)-8s [%(filename)s]%(name)s:%(lineno)d ➜ %(message)s",
            "CRITICAL": "[%(asctime)s] %(levelname)-8s {%(module)s}[%(filename)s]%(name)s:%(lineno)d ➜ %(message)s",
        },
    }


# ---------- handler 管理工具 ----------
_listener: Optional[QueueListener] = None
_redirect_logger_names: set[str] = set()
_setup_lock = threading.Lock()


def _mark(h: logging.Handler) -> logging.Handler:
    setattr(h, _MANAGED_FLAG, True)
    return h


def _is_managed(h: logging.Handler) -> bool:
    return getattr(h, _MANAGED_FLAG, False)


def _remove_managed_handlers(
    logger: logging.Logger, handler_type: Optional[type] = None
) -> None:
    """只清理本模块创建的 handler，保留外部注入的 handler。"""
    for h in logger.handlers[:]:
        if _is_managed(h) and (handler_type is None or isinstance(h, handler_type)):
            logger.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass


def _make_file_formatter(
    config: "LogConfig", formats: Dict[str, Dict[str, str]]
) -> logging.Formatter:
    if config.use_json:
        return JsonFormatter(datefmt="%Y-%m-%d %H:%M:%S")
    return DynamicFormatter(
        fmt_dict=formats["file"],
        datefmt="%Y-%m-%d %H:%M:%S",
        use_color=False,
        strip_ansi_for_file=True,
    )


# ---------- 核心安装函数 ----------
def setup_logging(config: Optional[LogConfig] = None) -> Optional[QueueListener]:
    global _listener

    with _setup_lock:
        if config is None:
            config = LogConfig.from_env()

        os.makedirs(config.log_dir, exist_ok=True)
        color_enabled = config.use_color and Color._ColorEnabled
        formats = _make_formats(use_color=color_enabled)

        root = logging.getLogger()
        root.setLevel(logging.DEBUG)

        # 1) 先移除 root 上的 managed handlers（阻止新日志进入旧 queue）
        _remove_managed_handlers(root)

        # 2) 停止旧 listener（消费完 queue 中剩余项），并关闭它持有的 handler
        if _listener is not None:
            _listener.stop()
            for h in getattr(_listener, "handlers", ()):
                try:
                    h.close()
                except Exception:
                    pass
            _listener = None

        # 3) 清理上一次的重定向 logger（恢复 propagate，避免静默）
        for name in _redirect_logger_names:
            logger = logging.getLogger(name)
            _remove_managed_handlers(logger)
            logger.propagate = True
        _redirect_logger_names.clear()

        converter = time.gmtime if config.utc else time.localtime

        # 4) 控制台
        console_fmt = DynamicFormatter(
            fmt_dict=formats["console"],
            datefmt="%H:%M:%S",
            use_color=color_enabled,
        )
        console_fmt.converter = converter

        console_handler = _mark(logging.StreamHandler())
        console_handler.setLevel(config.console_level)
        console_handler.setFormatter(console_fmt)
        console_handler.addFilter(ContextFilter())

        # 5) 主文件
        root_file_path = os.path.join(config.log_dir, config.file_name)
        file_formatter = _make_file_formatter(config, formats)
        file_formatter.converter = converter

        file_handler = _mark(
            TimedRotatingFileHandler(
                filename=root_file_path,
                when="midnight",
                interval=1,
                backupCount=config.backup_count,
                encoding="utf-8",
                utc=config.utc,
            )
        )
        file_handler.setLevel(config.file_level)
        file_handler.setFormatter(file_formatter)
        file_handler.addFilter(ContextFilter())

        # 6) 重定向 logger
        for logger_name, filename in config.redirect_rules.items():
            redirect_path = os.path.join(config.log_dir, filename)
            redirect_handler = _mark(
                TimedRotatingFileHandler(
                    filename=redirect_path,
                    when="midnight",
                    interval=1,
                    backupCount=config.backup_count,
                    encoding="utf-8",
                    utc=config.utc,
                )
            )
            redirect_handler.setLevel(config.file_level)
            redirect_handler.setFormatter(file_formatter)
            redirect_handler.addFilter(ContextFilter())

            logger = logging.getLogger(logger_name)
            logger.setLevel(config.file_level)
            _remove_managed_handlers(logger)
            logger.addHandler(redirect_handler)
            logger.propagate = False
            _redirect_logger_names.add(logger_name)

        # 7) 挂到 root
        if config.queue_size > 0:
            from logging.handlers import QueueHandler

            log_queue: Queue = Queue(maxsize=config.queue_size)
            queue_handler = _mark(QueueHandler(log_queue))
            queue_handler.addFilter(ContextFilter())

            root.addHandler(console_handler)
            root.addHandler(queue_handler)

            listener = QueueListener(
                log_queue, file_handler, respect_handler_level=True
            )
            listener.start()
            _listener = listener
            return listener

        root.addHandler(console_handler)
        root.addHandler(file_handler)
        return None


class _MergingLoggerAdapter(logging.LoggerAdapter):
    """合并 extra 而不是覆盖，兼容 Python 3.13 之前的 LoggerAdapter。"""

    def process(self, msg, kwargs):
        base = self.extra or {}
        extra = kwargs.get("extra")
        if extra:
            kwargs["extra"] = {**base, **extra}
        else:
            kwargs["extra"] = base
        return msg, kwargs


def get_logger(
    name: str, extra: Optional[Dict[str, Any]] = None
) -> logging.LoggerAdapter:
    logger = logging.getLogger(name)
    return _MergingLoggerAdapter(logger, dict(extra) if extra else {})


def shutdown_logging() -> None:
    """停止 QueueListener 并关闭所有由本模块管理的 handler。

    不调用 logging.shutdown()，避免关闭外部注入的 handler。
    如需关闭所有 handler，请自行调用 logging.shutdown()。
    """
    global _listener
    with _setup_lock:
        # 1) 先移除 managed handlers，阻止新日志进入 queue
        root = logging.getLogger()
        _remove_managed_handlers(root)

        # 2) 停止 listener，消费完剩余项后关闭其 handler
        if _listener is not None:
            try:
                _listener.stop()
            except Exception:
                thread = getattr(_listener, "_thread", None)
                if thread is not None:
                    try:
                        thread.join(timeout=5)
                    except Exception:
                        pass
            for h in getattr(_listener, "handlers", ()):
                try:
                    h.close()
                except Exception:
                    pass
            _listener = None

        # 3) 清理重定向 logger
        for name in _redirect_logger_names:
            logger = logging.getLogger(name)
            _remove_managed_handlers(logger)
            logger.propagate = True
        _redirect_logger_names.clear()


# ---------- 示例 ----------
if __name__ == "__main__":
    Color.init()
    cfg = LogConfig(console_level="DEBUG", use_json=False)
    listener = setup_logging(cfg)

    log = get_logger("modern_logger")
    set_request_id("req-0426-001")
    set_trace_id("trace-abc-123")

    log.debug("调试信息，带文件位置")
    log.info("普通信息，简洁格式")
    log.warning("警告信息")
    log.error("错误信息")
    log.critical("严重错误")

    # 测试异常输出
    try:
        _ = 1 / 0
    except ZeroDivisionError:
        log.error("除零错误", exc_info=True)

    shutdown_logging()
