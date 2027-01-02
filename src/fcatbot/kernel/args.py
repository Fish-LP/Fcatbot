"""命令参数解析流与格式化工具。

分两层：

- **静态方法**：纯函数，任何地方可直接复用（``CommandArgs.parse_duration("30m")``）；
- **实例方法**：包装一段 token 列表，按位置顺序消费，支持三种取值语义：

  ==============  ========================  ===========================
  语义            方法                      缺失 / 非法时
  ==============  ========================  ===========================
  探测（可选）    ``take_*``                返回 ``default``，不消费
  三态（显式）    ``try_take_*``            返回 ``TakeResult``
  必选（严格）    ``expect_*``              抛 :class:`ArgParseError`
  ==============  ========================  ===========================

  链尾**必须**落到 ``finish()`` / ``rest_join()`` / ``split_context()``
  之一，否则未消费的 token 会被静默丢弃。

典型用法::

    from fcatbot.kernel.args import ArgParseError, CommandArgs

    a = CommandArgs(rest)
    node = a.require("权限节点")
    value = a.take_bool(default=True)          # 非 bool → 不消费，返回 True
    duration = a.expect_duration()              # 缺或错都抛错
    ctx, extra = a.split_context()
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import (
    Any,
    Callable,
    Dict,
    Generic,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
)

__all__ = [
    "ArgParseError",
    "CommandArgs",
    "Take",
    "TakeResult",
]

# ---------------------------------------------------------------------------
# 可复用的词表 / 单位
# ---------------------------------------------------------------------------

_BOOL_TRUE = frozenset({"true", "t", "yes", "y", "1", "allow"})
_BOOL_FALSE = frozenset({"false", "f", "no", "n", "0", "deny"})
_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

# 参数解析失败异常与 :mod:`fcatbot.utils.unixargs` 共用同一个类，
# 避免同一个名字两份定义（两处异常互不兼容，调用方没法统一 except）。
from fcatbot.utils.unixargs import ArgParseError  # noqa: E402  (re-export)

T = TypeVar("T")


# ---------------------------------------------------------------------------
# 三态结果
# ---------------------------------------------------------------------------


class Take(Enum):
    """一次类型化取值的结果状态。"""

    OK = "ok"  # 匹配并消费
    MISSING = "missing"  # 无 token（游标到尾）
    INVALID = "invalid"  # 有 token 但格式不符（未消费）


@dataclass(frozen=True)
class TakeResult(Generic[T]):
    """``try_take_*`` 的统一返回类型。

    - ``OK``：``value`` 已填充，token 已消费；
    - ``MISSING``：游标已到尾，未消费；
    - ``INVALID``：``raw`` 为原始 token，未消费。
    """

    status: Take
    value: Optional[T] = None
    raw: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.status is Take.OK

    @property
    def missing(self) -> bool:
        return self.status is Take.MISSING

    @property
    def invalid(self) -> bool:
        return self.status is Take.INVALID


class CommandArgs:
    """命令参数解析流。

    实例包装一个 ``List[str]`` 并维护内部游标。三类取值方法遵循统一约定：

    - ``take_*``     —— 探测：匹配则消费返回结果；否则返回 ``default`` 且不消费；
    - ``try_take_*`` —— 三态：返回 :class:`TakeResult`，显式区分 ``OK/MISSING/INVALID``；
    - ``expect_*``   —— 必选：缺失或非法都抛 :class:`ArgParseError`。

    可选位置参数（如 LuckPerms 的 ``[true|false] [时长]``）请用 ``take_*``：
    不匹配不消费，天然支持「下一个 token 不知道是什么类型」的场景。
    必选位置参数用 ``expect_*``；需要区分「没写」和「写错」时用 ``try_take_*``。
    """

    # ------------------------------------------------------------------
    # 构造 / 状态
    # ------------------------------------------------------------------

    def __init__(self, tokens: Optional[Sequence[str]] = None) -> None:
        self._tokens: List[str] = list(tokens or [])
        self._index: int = 0

    @property
    def index(self) -> int:
        """当前游标（已消费 token 数）。"""
        return self._index

    def is_empty(self) -> bool:
        return self._index >= len(self._tokens)

    def remaining_count(self) -> int:
        return len(self._tokens) - self._index

    def peek(self) -> Optional[str]:
        """看一眼下一个 token（不消费）。"""
        if self._index >= len(self._tokens):
            return None
        return self._tokens[self._index]

    def remaining(self) -> List[str]:
        """未消费的 token 列表。"""
        return self._tokens[self._index :]

    def rest_join(self, sep: str = " ") -> str:
        """把剩余 token 拼接为字符串（消费它们）。"""
        text = sep.join(self._tokens[self._index :])
        self._index = len(self._tokens)
        return text

    def next(self) -> Optional[str]:
        """取下一个 token；耗尽返回 None。"""
        if self._index >= len(self._tokens):
            return None
        token = self._tokens[self._index]
        self._index += 1
        return token

    def require(self, label: str = "参数") -> str:
        """取下一个 token；缺失抛 :class:`ArgParseError`。"""
        token = self.next()
        if token is None:
            raise ArgParseError(f"缺少{label}")
        return token

    # ------------------------------------------------------------------
    # 底层：探测 + 三态
    # ------------------------------------------------------------------

    def _try_take(
        self,
        parser: Callable[..., Optional[T]],
        **kwargs: Any,
    ) -> TakeResult[T]:
        """探测式消费的核心：匹配则消费并返回 OK，否则不消费。

        **parser 契约**——``parser(token, **kwargs)``：

        - 返回 ``None``  → 非法 / 不匹配（``INVALID``，不消费）；
        - 返回**任何非 None 值** → 合法（``OK``，消费并装入 ``value``）。

        合法值的判定用 ``is None``，不是 ``if not parsed``：所以 ``False`` /
        ``0`` / ``""`` / ``[]`` 这些「假值」都算合法，不会被误判为非法。
        若未来需要「空容器也视为非法」的 parser，请另起 ``_try_take_strict``
        或让 parser 返回带哨兵的包装类型，**不要**复用本方法改判定语义。
        """
        token = self.peek()
        if token is None:
            return TakeResult(Take.MISSING)
        parsed = parser(token, **kwargs)
        if parsed is None:
            return TakeResult(Take.INVALID, raw=token)
        self._index += 1
        return TakeResult(Take.OK, value=parsed, raw=token)

    def try_take_bool(self) -> TakeResult[bool]:
        return self._try_take(self.parse_bool)

    def try_take_int(self, *, allow_negative: bool = True) -> TakeResult[int]:
        return self._try_take(self.parse_int, allow_negative=allow_negative)

    def try_take_position(self) -> TakeResult[int]:
        """1-based 位置 → 0-based 索引；``0`` / 负数 / 非整数都算 INVALID。"""
        return self._try_take(self.parse_position)

    def try_take_duration(self) -> TakeResult[int]:
        return self._try_take(self.parse_duration)

    # ------------------------------------------------------------------
    # 探测语义（宽松，可选位置参数用这组）
    # ------------------------------------------------------------------

    def take_bool(self, *, default: Optional[bool] = None) -> Optional[bool]:
        """下一 token 是布尔词则消费；否则返回 ``default`` 且不消费。"""
        r = self.try_take_bool()
        return r.value if r.ok else default

    def take_int(
        self,
        *,
        allow_negative: bool = True,
        default: Optional[int] = None,
    ) -> Optional[int]:
        """下一 token 是整数则消费；否则返回 ``default`` 且不消费。"""
        r = self.try_take_int(allow_negative=allow_negative)
        return r.value if r.ok else default

    def take_position(self, *, default: Optional[int] = None) -> Optional[int]:
        """1-based 位置 → 0-based 索引；非正整数返回 ``default`` 且不消费。"""
        r = self.try_take_position()
        return r.value if r.ok else default

    def take_duration(
        self,
        *,
        default: Optional[int] = None,
        required: bool = False,
        missing_msg: str = "缺少时长参数",
        invalid_msg: str = "无效时长: {token}（示例: 30s / 10m / 2h / 7d）",
    ) -> Optional[int]:
        """下一 token 是时长则消费并返回秒数。

        - 默认（``required=False``）：缺失或非法都返回 ``default`` 且不消费；
        - ``required=True``：缺失或非法都抛 :class:`ArgParseError`
          （等价于 ``expect_duration(...)``）。
        """
        if required:
            return self.expect_duration(
                missing_msg=missing_msg,
                invalid_msg=invalid_msg,
            )
        r = self.try_take_duration()
        return r.value if r.ok else default

    # ------------------------------------------------------------------
    # 必选语义（严格，必选位置参数用这组）
    # ------------------------------------------------------------------

    def expect_bool(
        self,
        *,
        label: str = "布尔参数",
        missing_msg: Optional[str] = None,
        invalid_msg: Optional[str] = None,
    ) -> bool:
        return self._expect(
            self.try_take_bool(),
            label=label,
            missing_msg=missing_msg,
            invalid_msg=invalid_msg,
            invalid_hint="（应 true/false）",
        )

    def expect_int(
        self,
        *,
        allow_negative: bool = True,
        label: str = "整数",
        missing_msg: Optional[str] = None,
        invalid_msg: Optional[str] = None,
    ) -> int:
        return self._expect(
            self.try_take_int(allow_negative=allow_negative),
            label=label,
            missing_msg=missing_msg,
            invalid_msg=invalid_msg,
            invalid_hint="（应为整数）" if allow_negative else "（应为非负整数）",
        )

    def expect_position(
        self,
        *,
        label: str = "位置",
        missing_msg: Optional[str] = None,
        invalid_msg: Optional[str] = None,
    ) -> int:
        return self._expect(
            self.try_take_position(),
            label=label,
            missing_msg=missing_msg,
            invalid_msg=invalid_msg,
            invalid_hint="（应为 ≥1 的正整数）",
        )

    def expect_duration(
        self,
        *,
        label: str = "时长",
        missing_msg: Optional[str] = None,
        invalid_msg: Optional[str] = None,
    ) -> int:
        return self._expect(
            self.try_take_duration(),
            label=label,
            missing_msg=missing_msg,
            invalid_msg=invalid_msg,
            invalid_hint="（示例: 30s / 10m / 2h / 7d / 1h30m）",
        )

    def _expect(
        self,
        r: TakeResult[T],
        *,
        label: str,
        missing_msg: Optional[str] = None,
        invalid_msg: Optional[str] = None,
        invalid_hint: str = "",
    ) -> T:
        if r.missing:
            raise ArgParseError(missing_msg or f"缺少{label}")
        if r.invalid:
            if invalid_msg:
                raise ArgParseError(invalid_msg.format(token=r.raw))
            raise ArgParseError(f"无效{label}: {r.raw}{invalid_hint}")
        assert r.value is not None  # OK 时必填；仅作类型收窄
        return r.value

    # ------------------------------------------------------------------
    # 链尾兜底
    # ------------------------------------------------------------------

    def finish(self, *, allow_extra: bool = False) -> List[str]:
        """消费并返回剩余 token。

        - ``allow_extra=False``（默认）：有剩余则抛错，用于抓「解析错位 / 非法 token」；
        - ``allow_extra=True``：把剩余交给调用方（如上下文解析、透传）。

        链尾必须落到 ``finish()`` / ``rest_join()`` / ``split_context()`` 之一，
        这是整个解析流的铁律——不允许游标悬在中间直接 return。
        """
        rest = self._tokens[self._index :]
        self._index = len(self._tokens)
        if rest and not allow_extra:
            raise ArgParseError(f"多余的参数: {' '.join(rest)}")
        return rest

    # ------------------------------------------------------------------
    # 上下文（key=value）
    # ------------------------------------------------------------------

    def split_context(self) -> Tuple[Dict[str, str], List[str]]:
        """把剩余 token 拆成 ``(context, 未识别列表)``；会消费全部剩余 token。"""
        ctx, rest = self.parse_context(self._tokens[self._index :])
        self._index = len(self._tokens)
        return ctx, rest

    # ------------------------------------------------------------------
    # 静态：纯解析（不依赖实例，可任意复用）
    # ------------------------------------------------------------------

    @staticmethod
    def parse_bool(token: str) -> Optional[bool]:
        """``true/t/yes/y/1/allow`` → True；``false/f/no/n/0/deny`` → False。"""
        lowered = token.strip().lower()
        if lowered in _BOOL_TRUE:
            return True
        if lowered in _BOOL_FALSE:
            return False
        return None

    @staticmethod
    def parse_int(token: str, *, allow_negative: bool = True) -> Optional[int]:
        """严格整数解析；非整数返回 None（不抛错）。

        只接受形如 ``123`` / ``-123`` 的 token（不允许多个负号、不认 ``+`` 前缀）。
        """
        text = token.strip()
        if not text:
            return None
        sign = 1
        if text[0] == "-":
            if not allow_negative:
                return None
            sign = -1
            text = text[1:]
        if not text.isdigit():
            return None
        return sign * int(text)

    @staticmethod
    def parse_position(token: str) -> Optional[int]:
        """1-based 位置 → 0-based 索引；非正整数返回 None。

        ``0`` / 负数 / 非整数一律视为非法（返回 None），不会被误当成"没写"。
        """
        value = CommandArgs.parse_int(token, allow_negative=False)
        if value is None or value < 1:
            return None
        return value - 1

    @staticmethod
    def parse_duration(text: str) -> Optional[int]:
        """``1d2h30m`` → 秒；纯数字视为秒；支持 s/m/h/d/w 与中文单位；非法返回 None。

        中文单位（解析前归一成字母单位）：``半``=0.5、``秒``=s、``分/分钟``=m、
        ``小时/时``=h、``天/日``=d、``周/星期``=w。例如 ``1小时30分``、``半小时``、
        ``1小时半``、``2天`` 均可解析；不含任何单位的中文文本返回 None。

        整数秒语义下 ``半秒``（0.5 秒）视为非法，返回 None。
        """
        text = text.strip().lower()
        if not text:
            return None
        if text.isdigit():
            return int(text)
        text = CommandArgs._normalize_cn_duration(text)
        total = 0
        number = ""
        for ch in text:
            if ch.isdigit():
                number += ch
                continue
            unit = _DURATION_UNITS.get(ch)
            if unit is None or not number:
                return None
            total += int(number) * unit
            number = ""
        if number:  # 结尾裸数字视为秒
            total += int(number)
        return total or None

    #: 中文数字（解析时长用；「十」按 10 / 几十几 处理）
    _CN_DIGITS: Dict[str, int] = {
        "一": 1,
        "两": 2,
        "二": 2,
        "三": 3,
        "四": 4,
        "五": 5,
        "六": 6,
        "七": 7,
        "八": 8,
        "九": 9,
    }

    #: 中文单位 → 字母单位（长键在前，避免「分钟」被「分」截断）
    _CN_UNIT_MAP: Tuple[Tuple[str, str], ...] = (
        ("小时", "h"),
        ("分钟", "m"),
        ("星期", "w"),
        ("秒", "s"),
        ("分", "m"),
        ("时", "h"),
        ("天", "d"),
        ("日", "d"),
        ("周", "w"),
    )

    #: 「X单位半」特例（长词在前，必须在单位归一之前替换）
    _CN_HALF_MAP: Tuple[Tuple[str, str], ...] = (
        ("小时半", "h30m"),
        ("分钟半", "m30s"),
        ("分半", "m30s"),
        ("时半", "h30m"),
    )

    @staticmethod
    def _cn_num_to_arabic(text: str) -> str:
        """「十分钟」→「10分钟」，「十五」→「15」，「二十五」→「25」。"""

        def _conv(run: str) -> str:
            if "十" in run:
                left, _, right = run.partition("十")
                left_num = CommandArgs._CN_DIGITS.get(left, 1) if left else 1
                right_num = CommandArgs._CN_DIGITS.get(right, 0) if right else 0
                return str(left_num * 10 + right_num)
            return "".join(str(CommandArgs._CN_DIGITS[c]) for c in run)

        return re.sub(
            r"[一两二三四五六七八九十]{1,3}",
            lambda m: _conv(m.group()),
            text,
        )

    @staticmethod
    def _normalize_cn_duration(text: str) -> str:
        """把中文时长归一成 ``1h30m`` 形态；无法归一的原文返回。

        顺序很关键：

        1. 中文数字 → 阿拉伯数字（"一小时半" → "1小时半"）；
        2. 去量词（"三个小时" → "三小时"）；
        3. 「X单位半」长词特例（必须在单位归一之前，否则 "小时半" 会被
           拆成 "小" + "时半"，或 "时半" 先于 "小时" 匹配）；
        4. 单位归一（长词在前：小时 → h 先于 时 → h）；
        5. 剩余「半」→ 0.5；
        6. 0.5X → 秒数（parse_duration 不支持小数）。

        第 6 步对 ``0.5s``（半秒）**不做截断**——整数秒语义下 0.5 秒非法，
        保留 ``"0.5s"`` 让 ``parse_duration`` 在遇到 ``.`` 时返回 None。
        """
        if not any("\u4e00" <= ch <= "\u9fff" for ch in text):
            return text
        text = CommandArgs._cn_num_to_arabic(text)
        text = text.replace("个", "")
        for cn, en in CommandArgs._CN_HALF_MAP:
            text = text.replace(cn, en)
        for cn, en in CommandArgs._CN_UNIT_MAP:
            text = text.replace(cn, en)
        text = text.replace("半", "0.5")
        if "0.5" in text:

            def _half(match: "re.Match[str]") -> str:
                unit = match.group(1)
                if unit == "s":
                    # 0.5 秒非法：保留 "0.5s"，让 parse_duration 遇 '.' 返回 None
                    # （而不是 int(0.5)=0 的隐式截断 → "0" → total or None 的巧合路径）
                    return "0.5s"
                seconds = {"m": 30, "h": 1800, "d": 43200, "w": 302400}[unit]
                return str(seconds)

            text = re.sub(r"0\.5([smhdw])", _half, text)
        return text

    @staticmethod
    def parse_context(tokens: Iterable[str]) -> Tuple[Dict[str, str], List[str]]:
        """分离 ``key=value`` 上下文与未识别 token。"""
        ctx: Dict[str, str] = {}
        rest: List[str] = []
        for token in tokens:
            if "=" in token and not token.startswith("="):
                key, _, value = token.partition("=")
                if key:
                    ctx[key] = value
                    continue
            rest.append(token)
        return ctx, rest

    @staticmethod
    def normalize_context(context: Mapping[str, Any]) -> Dict[str, List[str]]:
        """与 ``Node.normalize_context`` 对齐的归一化（用于 clear 过滤）。"""
        normalized: Dict[str, List[str]] = {}
        for key, value in context.items():
            if isinstance(value, bool):
                rendered = "true" if value else "false"
            else:
                rendered = str(value)
            if rendered:
                normalized[key] = [rendered]
        return normalized

    # ------------------------------------------------------------------
    # 静态：格式化
    # ------------------------------------------------------------------

    @staticmethod
    def fmt_duration(seconds: int) -> str:
        """秒 → 最大可整除单位（``7200`` → ``2h``）。"""
        for unit, size in (
            ("w", 604800),
            ("d", 86400),
            ("h", 3600),
            ("m", 60),
            ("s", 1),
        ):
            if seconds % size == 0:
                return f"{seconds // size}{unit}"
        return f"{seconds}s"

    @staticmethod
    def fmt_remain(seconds: int) -> str:
        """剩余时长的近似展示（取最大可用单位，带 ``~`` 前缀）。"""
        for unit, size in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60)):
            if seconds >= size:
                return f"~{seconds // size}{unit}"
        return f"{seconds}s"

    @staticmethod
    def fmt_context(context: Mapping[str, Any]) -> str:
        """节点上下文 → ``" ctx={k=v, ...}"``；空上下文返回空串。"""
        if not context:
            return ""
        parts: List[str] = []
        for key, value in context.items():
            if isinstance(value, (list, tuple, set)):
                rendered = ",".join(str(item) for item in value)
            else:
                rendered = str(value)
            parts.append(f"{key}={rendered}")
        return " ctx={" + ", ".join(parts) + "}"

    # ------------------------------------------------------------------
    # 静态：verbose 过滤器
    # ------------------------------------------------------------------

    @staticmethod
    def match_verbose_filter(expr: str, user_id: str, node: str) -> bool:
        """``!term`` 取反；``|`` 分隔为"或"；term 按节点/用户前缀匹配。"""
        for term in expr.split("|"):
            term = term.strip()
            if not term:
                continue
            negate = term.startswith("!")
            if negate:
                term = term[1:].strip()
            hit = node.startswith(term) or user_id.startswith(term)
            if negate:
                hit = not hit
            if hit:
                return True
        return False


# ======================================================================
# 模块级别名：插件作者不必接触 CommandArgs 类即可使用这些解析器
# ======================================================================

parse_bool = CommandArgs.parse_bool
parse_int = CommandArgs.parse_int
parse_position = CommandArgs.parse_position
parse_duration = CommandArgs.parse_duration
parse_context = CommandArgs.parse_context
normalize_context = CommandArgs.normalize_context
fmt_duration = CommandArgs.fmt_duration
fmt_remain = CommandArgs.fmt_remain
fmt_context = CommandArgs.fmt_context
