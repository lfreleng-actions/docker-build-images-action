# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""What the fuzz harnesses share: seeds, input decoding, Docker's grammar.

Nothing here comes from scripts/. The grammar checks restate Docker's
reference rules by hand, without the regular expressions the action
uses, so an oracle built on them does not share the code it checks.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from collections.abc import Iterable, Sequence
from typing import cast

LOWER_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")
ALNUM = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ") | LOWER_ALNUM
DIGITS = frozenset("0123456789")
HEX = frozenset("0123456789abcdefABCDEF")
TAG_FIRST = ALNUM | {"_"}
TAG_REST = TAG_FIRST | {".", "-"}
DOCKER_HUB = ("docker.io", "index.docker.io")


def require(condition: bool, message: str) -> None:
    """Raise AssertionError unless ``condition``; unlike assert, never stripped."""
    if not condition:
        raise AssertionError(message)


def arguments(argv: Sequence[str], seeds: Iterable[bytes]) -> list[str]:
    """argv for atheris.Setup: the seed directory follows any given.

    Unless an argument names an existing file, in which case libFuzzer
    runs those files once and the seeds are not needed.
    """
    if any(os.path.isfile(arg) for arg in argv[1:]):
        return list(argv)
    directory = tempfile.mkdtemp(prefix="fuzz-seeds-")
    atexit.register(shutil.rmtree, directory, True)
    for index, seed in enumerate(seeds):
        with open(os.path.join(directory, f"seed-{index:03d}"), "wb") as handle:
            handle.write(seed)
    return [*argv, directory]


def text_of(data: bytes) -> str:
    """Fuzz bytes as text, keeping lone surrogates reachable.

    UTF-8 with encoded surrogates passed through, so a seed can carry
    U+D800 itself; anything else invalid decodes as os.environ does on
    POSIX, to U+DC80 to U+DCFF.
    """
    try:
        return data.decode("utf-8", "surrogatepass")
    except UnicodeDecodeError:
        return data.decode("utf-8", "surrogateescape")


def same(left: object, right: object) -> bool:
    """Equal JSON values: same types, same order, iteratively.

    Iterative so that deeply nested input cannot raise RecursionError
    here, and type-strict so that True never equals 1.
    """
    stack: list[tuple[object, object]] = [(left, right)]
    while stack:
        a, b = stack.pop()
        if type(a) is not type(b):
            return False
        if isinstance(a, list) and isinstance(b, list):
            left_items = cast(list[object], a)
            right_items = cast(list[object], b)
            if len(left_items) != len(right_items):
                return False
            stack.extend(zip(left_items, right_items, strict=True))
        elif isinstance(a, dict) and isinstance(b, dict):
            left_mapping = cast(dict[object, object], a)
            right_mapping = cast(dict[object, object], b)
            if list(left_mapping) != list(right_mapping):
                return False
            stack.extend(
                (left_mapping[key], right_mapping[key]) for key in left_mapping
            )
        elif isinstance(a, float):
            if repr(a) != repr(b):
                return False
        elif a != b:
            return False
    return True


def docker_component(text: str) -> bool:
    """Docker's path component: lowercase alphanumeric runs joined by
    '.', '_', '__' or a run of '-'."""
    if not text or text[0] not in LOWER_ALNUM or text[-1] not in LOWER_ALNUM:
        return False
    start = -1
    for index, char in enumerate(text):
        if char in LOWER_ALNUM:
            if start >= 0:
                separator = text[start:index]
                if separator not in (".", "_", "__") and separator.strip("-"):
                    return False
                start = -1
        elif char in "._-":
            if start < 0:
                start = index
        else:
            return False
    return True


def docker_path(text: str) -> bool:
    """'/'-separated Docker path components, with no registry."""
    return all(docker_component(part) for part in text.split("/"))


def docker_tag(text: str) -> bool:
    """Docker's tag: a word character, then up to 127 of those, '.' or '-'."""
    return (
        0 < len(text) <= 128
        and text[0] in TAG_FIRST
        and all(char in TAG_REST for char in text[1:])
    )


def registry_like(component: str) -> bool:
    """Docker's test for a leading registry: '.', ':' or localhost."""
    return "." in component or ":" in component or component == "localhost"


def _label(text: str) -> bool:
    return (
        bool(text)
        and text[0] in ALNUM
        and text[-1] in ALNUM
        and all(char in ALNUM or char == "-" for char in text)
    )


def docker_registry(text: str) -> bool:
    """A domain of labels, or a bracketed IPv6 address, and a port."""
    if text.startswith("["):
        host, bracket, port_part = text[1:].partition("]")
        if not bracket or not host or any(char not in HEX | {":"} for char in host):
            return False
        if not port_part:
            return True
        colon, port = port_part[:1], port_part[1:]
    else:
        host, colon, port = text.partition(":")
        if not all(_label(label) for label in host.split(".")):
            return False
    if not colon:
        return True
    return colon == ":" and bool(port) and all(char in DIGITS for char in port)


def repository_path(name: str) -> str:
    """The part of a repository name Docker caps at 255 characters.

    Without the registry; a single Docker Hub component becomes
    library/<name>, with the domain implied or written out.
    """
    parts = name.split("/")
    if len(parts) == 1:
        return "library/" + name
    if not registry_like(parts[0]):
        return name
    if parts[0] in DOCKER_HUB and len(parts) == 2:
        return "library/" + parts[1]
    return "/".join(parts[1:])
