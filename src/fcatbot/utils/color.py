from __future__ import annotations

import ctypes
import os
import sys
from functools import lru_cache
from typing import Any, Optional, Union

__all__ = ["Color"]

# ---------------------------------------------------------------------------
# Windows VT 模式检测
# ---------------------------------------------------------------------------

_ENABLE_VT_PROCESSING = 0x0004
_STD_OUTPUT_HANDLE = -11


def _win_vt_mode(enable: bool = False) -> bool:
    """检查或尝试启用 Windows 控制台的虚拟终端模式。"""
    try:
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(_STD_OUTPUT_HANDLE)
        if handle == wintypes.HANDLE(-1).value:
            return False
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if enable:
            return bool(
                kernel32.SetConsoleMode(handle, mode.value | _ENABLE_VT_PROCESSING)
            )
        return bool(mode.value & _ENABLE_VT_PROCESSING)
    except Exception:
        return False


def _is_ansi_supported() -> bool:
    if not sys.platform.startswith("win"):
        return True
    # Windows Terminal / ANSICON 默认支持
    if os.environ.get("WT_SESSION") or os.environ.get("ANSICON"):
        return True
    try:
        if sys.getwindowsversion().major < 10:
            return False
    except AttributeError:
        return False
    return _win_vt_mode(enable=False)


# ---------------------------------------------------------------------------
# ANSI 代码描述符
# ---------------------------------------------------------------------------


class _AnsiCode:
    """不可变的 ANSI 转义码描述符。

    通过类或实例访问时，按 ``Color._ColorEnabled`` 返回原码或空字符串。
    """

    __slots__ = ("_code",)

    def __init__(self, code: str) -> None:
        self._code = code

    def __get__(self, instance: Optional[object], owner: type) -> str:
        return self._code if owner._ColorEnabled else ""

    def __set__(self, instance: object, value: str) -> None:
        raise AttributeError("ANSI 颜色码不可修改")

    def __repr__(self) -> str:
        return f"_AnsiCode({self._code!r})"


class Color:
    """终端颜色与样式命名空间。"""

    _ColorEnabled: bool = _is_ansi_supported()

    # 前景颜色
    Black = _AnsiCode("\033[30m")
    Red = _AnsiCode("\033[31m")
    Green = _AnsiCode("\033[32m")
    Yellow = _AnsiCode("\033[33m")
    Blue = _AnsiCode("\033[34m")
    Magenta = _AnsiCode("\033[35m")
    Cyan = _AnsiCode("\033[36m")
    White = _AnsiCode("\033[37m")
    Gray = _AnsiCode("\033[90m")

    # 背景颜色
    BgBlack = _AnsiCode("\033[40m")
    BgRed = _AnsiCode("\033[41m")
    BgGreen = _AnsiCode("\033[42m")
    BgYellow = _AnsiCode("\033[43m")
    BgBlue = _AnsiCode("\033[44m")
    BgMagenta = _AnsiCode("\033[45m")
    BgCyan = _AnsiCode("\033[46m")
    BgWhite = _AnsiCode("\033[47m")
    BgGray = _AnsiCode("\033[100m")

    # 样式
    Reset = _AnsiCode("\033[0m")
    Bold = _AnsiCode("\033[1m")
    Underline = _AnsiCode("\033[4m")
    Reverse = _AnsiCode("\033[7m")
    Italic = _AnsiCode("\033[3m")
    Blink = _AnsiCode("\033[5m")
    Strike = _AnsiCode("\033[9m")

    # ---- 全局开关 ----

    @classmethod
    def init(cls, force: bool = False) -> bool:
        """检测并初始化颜色支持。``force=True`` 时无条件重新检测。"""
        if force or not cls._ColorEnabled:
            if sys.platform.startswith("win"):
                _win_vt_mode(enable=True)
            cls._ColorEnabled = _is_ansi_supported()
        return cls._ColorEnabled

    @classmethod
    def disable(cls) -> None:
        cls._ColorEnabled = False

    @classmethod
    def enable(cls) -> None:
        cls._ColorEnabled = True

    # ---- 实例：组合 + 上下文管理 ----

    def __init__(self, *codes: str) -> None:
        self._codes = "".join(codes)
        self._original_color_enabled = type(self)._ColorEnabled

    def __enter__(self) -> "Color":
        # 进入时输出已组合的代码，使 with 语义生效
        if self._original_color_enabled:
            sys.stdout.write(self._codes)
        return self

    def __exit__(self, *exc_info: Any) -> None:
        # 进入时若有输出，退出时必须重置；硬编码 reset，不依赖当前开关
        if self._original_color_enabled:
            sys.stdout.write("\033[0m")

    def __str__(self) -> str:
        return self._codes if type(self)._ColorEnabled else ""

    def __repr__(self) -> str:
        return f"Color({self._codes!r})"

    def __add__(self, other: Union[str, "Color"]) -> str:
        return str(self) + str(other)

    def __radd__(self, other: Any) -> str:
        return str(other) + str(self)

    # ---- RGB / 256 色 ----

    @classmethod
    def from_rgb(cls, r: int, g: int, b: int, background: bool = False) -> str:
        if not cls._ColorEnabled:
            return ""
        if not (0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255):
            raise ValueError("RGB 值必须在 0-255 范围内")
        code = 48 if background else 38
        return f"\033[{code};2;{r};{g};{b}m"

    @classmethod
    def rgb(cls, r: int, g: int, b: int) -> str:
        return cls.from_rgb(r, g, b, background=False)

    @classmethod
    def bg_rgb(cls, r: int, g: int, b: int) -> str:
        return cls.from_rgb(r, g, b, background=True)

    @staticmethod
    @lru_cache(maxsize=1024)
    def _rgb_to_256(r: int, g: int, b: int) -> int:
        if r == g == b:
            if r < 8:
                return 16
            if r > 248:
                return 231
            return round(((r - 8) / 247) * 24) + 232
        return (
            16 + 36 * round(r / 255 * 5) + 6 * round(g / 255 * 5) + round(b / 255 * 5)
        )

    @classmethod
    def color256(cls, color_code: int, background: bool = False) -> str:
        if not cls._ColorEnabled:
            return ""
        if not 0 <= color_code <= 255:
            raise ValueError("颜色代码必须在 0-255 范围内")
        code = 48 if background else 38
        return f"\033[{code};5;{color_code}m"

    @classmethod
    def rgb256(cls, r: int, g: int, b: int, background: bool = False) -> str:
        if not cls._ColorEnabled:
            return ""
        if not (0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255):
            raise ValueError("RGB 值必须在 0-255 范围内")
        color_code = cls._rgb_to_256(r, g, b)
        return cls.color256(color_code, background)

    # ---- 便捷输出 ----

    @classmethod
    def print(
        cls, *args: Any, color: str = "", sep: str = " ", end: str = "\n"
    ) -> None:
        text = sep.join(str(a) for a in args)
        print(f"{color}{text}{cls.Reset}", end=end)
