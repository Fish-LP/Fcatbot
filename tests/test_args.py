"""命令参数解析：流式 ``CommandArgs`` 与通用 ``unixargs``。"""

from __future__ import annotations

import pytest

from fcatbot.kernel.args import CommandArgs, fmt_duration, parse_bool, parse_duration
from fcatbot.utils.unixargs import ArgParseError, UnixParser, parse_unix

# ---------------------------------------------------------------------------
# CommandArgs
# ---------------------------------------------------------------------------


def test_streaming_consumption_and_rest() -> None:
    args = CommandArgs(["a", "b", "c", "d"])
    assert args.peek() == "a" and not args.is_empty()
    assert args.next() == "a"
    assert args.remaining() == ["b", "c", "d"] and args.index == 1
    assert args.rest_join("-") == "b-c-d"
    assert args.is_empty()
    assert args.next() is None
    with pytest.raises(ArgParseError):
        CommandArgs([]).require("name")


def test_typed_takers() -> None:
    args = CommandArgs(["true", "-3", "10s", "3天"])
    assert args.take_bool() is True
    assert args.take_int() == -3
    assert args.take_duration() == 10
    assert args.take_duration() == 3 * 86400
    assert CommandArgs(["x"]).take_int() is None
    assert CommandArgs(["x"]).take_bool() is None
    assert CommandArgs(["5"]).take_bool(default=True) is True


def test_split_context_and_parse_context() -> None:
    context, rest = CommandArgs(["k=v", "x", "k2=v2"]).split_context()
    assert context == {"k": "v", "k2": "v2"} and rest == ["x"]
    assert CommandArgs(["a=b=c"]).parse_context(["a=b=c"]) == ({"a": "b=c"}, [])
    assert CommandArgs([]).normalize_context({"a": "b", "flag": True, "empty": ""}) == {
        "a": ["b"],
        "flag": ["true"],
    }


def test_duration_helpers() -> None:
    assert parse_duration("1d2h30m") == 93600 + 1800
    assert parse_duration("45") == 45
    assert parse_duration("abc") is None
    assert fmt_duration(7200) == "2h" and fmt_duration(95) == "95s"
    assert (
        parse_bool("yes") is True
        and parse_bool("no") is False
        and parse_bool("off") is None
    )


# ---------------------------------------------------------------------------
# unixargs
# ---------------------------------------------------------------------------


def test_parse_unix_buckets() -> None:
    result = parse_unix(
        ["-vv", "--out", "x.txt", "-o2", "pos", "--", "--literal", "-z"],
        bool_options=["-v", "--verbose"],
        value_options=["-o", "--out"],
        optional_value_options=["-O"],
    )
    assert result.flags == {"-v": 2}
    assert result.options == {"--out": ["x.txt"], "-o": ["2"]}
    assert result.positionals == ["pos", "--literal", "-z"]
    assert result.extra == []


def test_parse_unix_unknown_and_strict() -> None:
    assert parse_unix(["-q"]).extra == ["-q"]
    with pytest.raises(ArgParseError):
        parse_unix(["-q"], allow_unknown=False)
    assert (
        parse_unix(
            ["pos", "-v"], bool_options=["-v"], stop_at_first_positional=True
        ).flags
        == {}
    )


def test_unix_parser_chain() -> None:
    parser = (
        UnixParser()
        .flag("-v", "--verbose")
        .option("-o", "--output", required=True)
        .optional("-O")
    )
    result = parser.parse(["--output", "a", "-O3", "rest"])
    assert (result.verbose, result.output, result.O) == (False, "a", "3")
    assert result.get("missing", "d") == "d"
    assert result.positionals == ["rest"]
    with pytest.raises(ArgParseError):
        parser.parse(["rest"])
