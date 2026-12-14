# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz harness: what reaches the runner log and the step summary.

The contract checked, in the code's own words:

- ``scripts.gha.annotate`` and ``group`` write one workflow command,
  its data escaped so that "a multi-line message" cannot "leak its
  tail into the log as plain text"; unescaped, the data is the message.
- ``scripts.gha.log``: "a plain log line that cannot carry a workflow
  command": "Line breaks and other control characters are therefore
  shown as visible escapes, as are lone surrogates, which a UTF-8
  stream cannot carry." Control characters here are Unicode's: Cc,
  and the line and paragraph separators, Zl and Zp. The runner reads
  a line as a command when, past the whitespace .NET's TrimStart
  skips, it starts with '::', or when it holds the older '##['
  anywhere; a message's leading '::' and each '##[' in it have their
  first character shown as a \\xNN escape.
- ``scripts.gha.markdown_cell``: "'|' would end the cell, a line break
  the table, and '<' could open HTML; each is escaped, as are the
  other control characters." The escapes decode back to the text.

Every line is written to a strict UTF-8 stream, as the runner reads
it. The first input byte picks the target; the rest is the text.

Run: python fuzz/fuzz_gha.py [libFuzzer options] [corpus ...]
"""

from __future__ import annotations

import contextlib
import io
import sys
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fuzz._harness import arguments, require, text_of  # noqa: E402
from scripts import gha  # noqa: E402

CONTROL = frozenset({"Cc", "Zl", "Zp", "Cs"})
ESCAPED = {"\n": "n", "\r": "r"}
DECODED = {"n": "\n", "r": "\r", "\\": "\\", "|": "|"}
ENTITIES = {"&amp;": "&", "&lt;": "<", "&gt;": ">"}
HEX = frozenset("0123456789abcdef")
MARKERS = ("::", "##[")
# The runner's legacy parser finds this one anywhere in a line.
LEGACY = "##["


def captured(write: Callable[[], None]) -> str:
    """What ``write`` prints, through a strict UTF-8 stream."""
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="utf-8", errors="strict", newline="\n")
    with contextlib.redirect_stdout(stream):
        write()
    stream.flush()
    return raw.getvalue().decode("utf-8")


def _control(char: str) -> bool:
    return unicodedata.category(char) in CONTROL


def _runner_space(char: str) -> bool:
    # .NET's Char.IsWhiteSpace, which the runner's TrimStart uses.
    return unicodedata.category(char) in ("Zs", "Zl", "Zp") or char in "\t\n\v\f\r\x85"


def runs_command(line: str) -> bool:
    """Whether the runner would read ``line`` as a workflow command."""
    if LEGACY in line:
        return True
    index = 0
    while index < len(line) and _runner_space(line[index]):
        index += 1
    return line.startswith(MARKERS, index)


def _hex_escape(text: str, start: int, width: int) -> str | None:
    digits = text[start : start + width]
    if len(digits) != width or not set(digits) <= HEX:
        return None
    return chr(int(digits, 16))


def unescape_data(data: str) -> str:
    """A workflow command's data, its %25, %0D and %0A decoded."""
    out: list[str] = []
    index = 0
    while index < len(data):
        code = data[index : index + 3]
        if code in ("%25", "%0D", "%0A"):
            out.append({"%25": "%", "%0D": "\r", "%0A": "\n"}[code])
            index += 3
        else:
            if data[index] == "%":
                raise AssertionError(f"unescaped '%' in {data!r}")
            out.append(data[index])
            index += 1
    return "".join(out)


def judge_command(kind: str, message: str, output: str) -> None:
    """``output`` is what annotate or group printed for ``message``."""
    prefix = f"::{kind}::"
    require(output.startswith(prefix), f"{kind} printed {output!r}")
    require(output.endswith("\n"), f"{kind} output not one line: {output!r}")
    data = output[len(prefix) : -1]
    require("\n" not in data and "\r" not in data, f"{kind} data breaks: {data!r}")
    expected = "".join(
        f"\\u{ord(char):04x}" if unicodedata.category(char) == "Cs" else char
        for char in message
    )
    require(unescape_data(data) == expected, f"{kind} data {data!r} lost {message!r}")


def judge_log(message: str, output: str) -> None:
    """``output`` is what log printed for ``message``."""
    require(output.endswith("\n"), f"log output not one line: {output!r}")
    line = output[:-1]
    require(len(line.splitlines()) <= 1, f"log line breaks: {line!r}")
    require(not runs_command(line), f"log line runs a command: {line!r}")
    # Leading whitespace that is not a control reaches the line as is.
    lead = next(
        (
            at
            for at, char in enumerate(message)
            if not _runner_space(char) or _control(char)
        ),
        len(message),
    )
    marked = message.startswith(MARKERS, lead)
    index = 0
    for position, char in enumerate(message):
        if (marked and position == lead) or message.startswith(LEGACY, position):
            escape = f"\\x{ord(char):02x}"
            if line[index : index + 4] != escape:
                raise AssertionError(f"log kept marker in {line!r}")
            index += 4
            continue
        if not _control(char):
            require(line[index : index + 1] == char, f"log changed {char!r}")
            index += 1
            continue
        require(line[index : index + 1] == "\\", f"log let {char!r} through")
        if char in ESCAPED:
            require(line[index + 1 : index + 2] == ESCAPED[char], f"{char!r} escape")
            index += 2
            continue
        kind = line[index + 1 : index + 2]
        width = {"x": 2, "u": 4}.get(kind, 0)
        decoded = _hex_escape(line, index + 2, width) if width else None
        if decoded != char:
            raise AssertionError(f"log escaped {char!r} as {line[index:]!r}")
        index += 2 + width
    require(index == len(line), f"log added {line[index:]!r}")


def unescape_cell(cell: str) -> str:
    """markdown_cell's escapes, decoded left to right."""
    out: list[str] = []
    index = 0
    while index < len(cell):
        char = cell[index]
        if char == "&":
            entity = next((e for e in ENTITIES if cell.startswith(e, index)), None)
            if entity is None:
                raise AssertionError(f"bare '&' in {cell!r}")
            out.append(ENTITIES[entity])
            index += len(entity)
        elif char == "\\":
            kind = cell[index + 1 : index + 2]
            width = {"x": 2, "u": 4}.get(kind, 0)
            if width:
                decoded = _hex_escape(cell, index + 2, width)
                if decoded is None:
                    raise AssertionError(f"bad escape in {cell!r}")
                out.append(decoded)
                index += 2 + width
            else:
                if kind not in DECODED:
                    raise AssertionError(f"bad escape in {cell!r}")
                out.append(DECODED[kind])
                index += 2
        else:
            if char == "|":
                raise AssertionError(f"unescaped '|' in {cell!r}")
            if _control(char):
                raise AssertionError(f"control {char!r} in {cell!r}")
            out.append(char)
            index += 1
    return "".join(out)


def judge_cell(text: str, cell: str) -> None:
    """``cell`` is markdown_cell's answer for ``text``."""
    cell.encode("utf-8", "strict")
    require("<" not in cell and ">" not in cell, f"HTML possible in {cell!r}")
    require(len(cell.splitlines()) <= 1, f"cell breaks the table: {cell!r}")
    require(unescape_cell(cell) == text, f"markdown_cell({text!r}) gave {cell!r}")


def check(data: bytes) -> None:
    """Run one fuzz input; raises if the code breaks its contract."""
    selector, text = (data[0] % 4, text_of(data[1:])) if data else (0, "")
    if selector == 0:
        escaped = gha._escape_data(  # pyright: ignore[reportPrivateUsage] -- contract test
            text
        )
        require("\n" not in escaped and "\r" not in escaped, f"breaks: {escaped!r}")
        require(unescape_data(escaped) == text, f"_escape_data lost {text!r}")
    elif selector == 1:
        judge_command("warning", text, captured(lambda: gha.annotate("warning", text)))
        judge_command("group", text, captured(lambda: gha.group(text)))
    elif selector == 2:
        judge_log(text, captured(lambda: gha.log(text)))
    else:
        judge_cell(text, gha.markdown_cell(text))


SEEDS: tuple[bytes, ...] = (
    b"\x00",
    b"\x00100% done\r\nnext %0A line%25",
    b"\x01Built onap/base:1.0",
    b"\x01a\r\nb%c::error::x",
    # Found by this harness: a lone surrogate crashed the write.
    b"\x01name \xed\xa0\x80 here",
    b"\x01\xff\xfe",
    b"\x02plain \\n text",
    b"\x02a\nb\rc\x00\x1b[31m\x7f",
    # Found by this harness: C1 controls passed through unescaped.
    b"\x02\xc2\x80\xc2\x85\xc2\x9b",
    b"\x02\xe2\x80\xa8\xe2\x80\xa9",
    b"\x02\xed\xbf\xbf\x80",
    b"\x02\n::error::smuggled",
    # Found by antagonistic review: a leading marker ran as a command.
    b"\x02::error::injected",
    b"\x02 \xe3\x80\x80##[error]x",
    b"\x02\t::error::x",
    b"\x02a::b ##[c",
    # Found by Copilot review: '##[' later in a line ran as a command.
    b"\x02prefix ##[error]injected",
    b"\x02##[##[e]x ###[w] #\n#[",
    b"\x02::a ##[b",
    b"\x03a|b",
    b"\x03<img src=x>&amp;",
    b"\x03back\\slash\\|",
    b"\x03\n\r\t\xc2\x85\xe2\x80\xa8",
    b"\x03\xed\xa0\x80",
)


def main() -> None:
    """Fuzz from the seeds, or replay the files named."""
    # Atheris is run by hand, not a dependency: README.md's Development.
    import atheris  # aislop-ignore-line

    fuzzer: Any = atheris
    fuzzer.instrument_all()
    fuzzer.Setup(arguments(sys.argv, SEEDS), check)
    fuzzer.Fuzz()


if __name__ == "__main__":
    main()
