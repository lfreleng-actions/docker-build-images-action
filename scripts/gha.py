# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""GitHub Actions runner I/O: inputs, outputs, annotations and summary."""

from __future__ import annotations

import os
import secrets
from collections.abc import Mapping

_TRUE = frozenset({"true", "1", "yes", "on"})
_FALSE = frozenset({"false", "0", "no", "off"})
# The runner reads '::' as a workflow command at the start of a line,
# and the older '##[' anywhere in one.
_COMMAND_MARKER = "::"
_LEGACY_MARKER = "##["


class ActionError(Exception):
    """A failure reported as an error annotation before a non-zero exit."""


def _escape_data(value: str) -> str:
    # Workflow commands end at a newline, so a multi-line message would
    # otherwise leak its tail into the log as plain text.
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _encodable(value: str) -> str:
    # A lone surrogate, such as a JSON \ud800 escape decodes to, cannot
    # be written to a UTF-8 stream; print would raise instead.
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


def annotate(level: str, message: str) -> None:
    """Emit a workflow command annotation (error, warning or notice)."""
    print(f"::{level}::{_escape_data(_encodable(message))}", flush=True)


def group(title: str) -> None:
    """Open a collapsible log group."""
    print(f"::group::{_escape_data(_encodable(title))}", flush=True)


def endgroup() -> None:
    """Close the current log group."""
    print("::endgroup::", flush=True)


def log(message: str) -> None:
    """Print a plain log line that cannot carry a workflow command.

    The runner executes '::command::' at the start of any line, so a
    caller- or repository-controlled value holding a line break could
    smuggle one in. Line breaks and other control characters are
    therefore shown as visible escapes, as are lone surrogates, which
    a UTF-8 stream cannot carry. A command marker has its first
    character escaped too: '::' when the message starts with it, after
    any leading whitespace the runner skips, and the older '##['
    wherever it appears, since the runner looks for that one anywhere
    in a line.
    """
    line = "".join(_visible(char) for char in message)
    # The escape's one '#' follows '3', so it forms no new '##['.
    line = line.replace(_LEGACY_MARKER, "\\x23#[")
    body = line.lstrip()
    if body.startswith(_COMMAND_MARKER):
        start = len(line) - len(body)
        line = f"{line[:start]}\\x{ord(body[0]):02x}{body[1:]}"
    print(line, flush=True)


def _visible(char: str) -> str:
    if char == "\n":
        return "\\n"
    if char == "\r":
        return "\\r"
    # C0 and C1 controls, DEL, the Unicode line and paragraph
    # separators, and surrogates.
    if (
        char < " "
        or "\x7f" <= char <= "\x9f"
        or char in "\u2028\u2029"
        or "\ud800" <= char <= "\udfff"
    ):
        return f"\\x{ord(char):02x}" if ord(char) < 0x100 else f"\\u{ord(char):04x}"
    return char


def markdown_cell(text: str) -> str:
    """Text safe inside one Markdown table cell of the step summary.

    '|' would end the cell, a line break the table, and '<' could open
    HTML; each is escaped, as are the other control characters.
    """
    escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    escaped = escaped.replace("\\", "\\\\").replace("|", "\\|")
    return "".join(_visible(char) for char in escaped)


def env(name: str, default: str = "") -> str:
    """Read an environment variable, treating unset as the default."""
    return os.environ.get(name, default)


def env_bool(name: str, label: str, default: bool) -> bool:
    """Parse a boolean input, rejecting anything ambiguous."""
    raw = env(name).strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ActionError(f"{label} must be 'true' or 'false', got '{raw}'")


def set_outputs(values: Mapping[str, str]) -> None:
    """Append step outputs using the multi-line heredoc form.

    Each value gets a random delimiter, regenerated until absent from
    the value, so no value can inject further keys into GITHUB_OUTPUT.
    """
    path = env("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            delimiter = f"ghadelim_{secrets.token_hex(16)}"
            while delimiter in value:
                delimiter = f"ghadelim_{secrets.token_hex(16)}"
            handle.write(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")


def append_summary(text: str) -> None:
    """Append Markdown to the job step summary, when one is available."""
    path = env("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(text)
