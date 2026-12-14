# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz harness: the images input and the build flags.

The contract checked, in the code's own words:

- ``scripts.settings.parse_images`` checks every entry "before
  anything builds", and ``scripts.build.main`` says "Every expected
  failure is an ActionError; anything else is a bug". An entry needs
  "string 'name' and 'context'" (IMAGES_ERROR); its name must be
  "lowercase alphanumeric runs joined by '.', '_', '__' or '-', in
  '/'-separated parts"; a context "starting with '-'" is refused;
  dockerfile and target are strings and build_args and depends_on
  lists of strings, where null and false are absent "as jq's // reads
  them". The entries come back as given.
- ``scripts.flags``: "Flags the action itself decides are refused
  rather than passed on" (tag, load, push, output, platform, file,
  metadata file, builder), "So are the flags that turn a build into
  something else" (--call, --check, help). buildx's own parser decides
  what a token sets, so the oracle models it: shorthands cluster, a
  boolean one (-q, -D, -h) lets the next letter start a flag, and a
  value-taking one (-t, -o, -f) takes the rest of the token. build_flags
  is "split as a shell would split it".
- ``scripts.flags.exports_cache``: "Whether flags hold a --cache-to,
  in either form."

The first input byte picks the target; the rest is the text.

Run: python fuzz/fuzz_images.py [libFuzzer options] [corpus ...]
"""

from __future__ import annotations

import json
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol, TypeGuard, cast

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fuzz._harness import arguments, docker_path, require, same, text_of  # noqa: E402
from scripts.flags import exports_cache, shared_flags  # noqa: E402
from scripts.gha import ActionError  # noqa: E402
from scripts.settings import Image, parse_images  # noqa: E402

ACCEPT, REFUSE, EITHER = "accept", "refuse", "either"
OWNED = frozenset(
    {
        "tag", "load", "push", "output", "platform", "file", "metadata-file",
        "builder", "call", "check", "help",
    }
)  # fmt: skip
# `docker buildx build --help` lists these shorthands; cobra adds -h.
# Each with its long name and whether it takes a value.
SHORTHANDS = {
    "D": ("debug", False),
    "q": ("quiet", False),
    "h": ("help", False),
    "f": ("file", True),
    "o": ("output", True),
    "t": ("tag", True),
}


class _Atheris(Protocol):
    def instrument_all(self) -> None: ...

    def Setup(
        self, args: list[str], test_one_input: Callable[[bytes], None]
    ) -> None: ...

    def Fuzz(self) -> None: ...


def flags_set(token: str) -> list[str]:
    """The long names buildx's flag parser sets from one token alone."""
    if token in ("-", "--") or not token.startswith("-"):
        return []
    if token.startswith("--"):
        return [token[2:].partition("=")[0]]
    names: list[str] = []
    for index in range(1, len(token)):
        known = SHORTHANDS.get(token[index])
        if known is None:
            break  # the parser refuses an unknown shorthand
        name, takes_value = known
        names.append(name)
        if takes_value or token[index + 1 : index + 2] == "=":
            break
    return names


def _plain(token: str) -> bool:
    # Parsed without error and setting nothing owned: an argument, a
    # long flag, or a cluster of -q and -D alone.
    if not token.startswith("-") or token.startswith("--") or token == "-":
        return True
    return all(char in "qD" for char in token[1:])


def flags_verdict(tokens: list[str]) -> str:
    """REFUSE if any token sets an owned flag; ACCEPT if all are plain.

    Anything else is a token buildx itself would refuse, so either
    verdict keeps the contract.
    """
    if any(name in OWNED for token in tokens for name in flags_set(token)):
        return REFUSE
    if all(_plain(token) for token in tokens):
        return ACCEPT
    return EITHER


def judge_flags(tokens: list[str], result: list[str] | None) -> None:
    """``result`` is shared_flags' answer for ``tokens``; None if refused."""
    verdict = flags_verdict(tokens)
    if verdict == REFUSE:
        require(result is None, f"owned flag accepted: {tokens!r}")
    elif verdict == ACCEPT:
        require(result is not None, f"plain flags refused: {tokens!r}")
    if result is not None:
        require(
            type(result) is list and all(type(t) is str for t in result),
            f"flags not a list of strings: {result!r}",
        )
        require(result == tokens, f"flags {tokens!r} came back as {result!r}")


def _absent(value: object) -> bool:
    return value is None or value is False


def _strings(value: object) -> TypeGuard[list[str]]:
    return type(value) is list and all(
        type(item) is str for item in cast(list[object], value)
    )


def _entry_verdict(entry: object) -> str:
    if type(entry) is not dict:
        return REFUSE
    image = cast(dict[str, object], entry)
    name, context = image.get("name"), image.get("context")
    if type(name) is not str or type(context) is not str:
        return REFUSE
    if not docker_path(name) or context.startswith("-"):
        return REFUSE
    for key in ("dockerfile", "target"):
        value = image.get(key)
        if not (_absent(value) or type(value) is str):
            return REFUSE
    for key in ("build_args", "depends_on"):
        value = image.get(key)
        if not (_absent(value) or _strings(value)):
            return REFUSE
    flags = image.get("build_flags")
    if _absent(flags):
        return ACCEPT
    if not _strings(flags):
        return REFUSE
    return flags_verdict(flags)


def expected_images(raw: str) -> tuple[str, object | None]:
    """The verdict on ``raw`` and, unless refused, the entries."""
    if not raw.strip():
        return ACCEPT, []
    try:
        data: object = json.loads(raw)
    except RecursionError:
        # Too deep for this interpreter here; parse_images, a frame
        # deeper, may differ by one level. Only ActionError may escape.
        return EITHER, None
    except ValueError:
        return REFUSE, None
    if type(data) is dict:
        include = cast(dict[str, object], data).get("include")
        if type(include) is not list:
            return REFUSE, None
        entries = cast(list[object], include)
    elif type(data) is list:
        entries = cast(list[object], data)
    else:
        return REFUSE, None
    verdict = ACCEPT
    for entry in entries:
        entry_verdict = _entry_verdict(entry)
        if entry_verdict == REFUSE:
            return REFUSE, None
        if entry_verdict == EITHER:
            verdict = EITHER
    return verdict, entries


def judge_images(
    expected: tuple[str, object | None],
    result: Sequence[Mapping[str, object]] | None,
) -> None:
    """``result`` is parse_images' answer; None if it raised ActionError."""
    verdict, data = expected
    if verdict == REFUSE:
        require(result is None, "parse_images accepted input it must refuse")
        return
    if verdict == ACCEPT:
        require(result is not None, "parse_images refused input it must accept")
    if result is not None and data is not None:
        require(same(result, data), "parse_images returned other entries than given")


def judge_cache(tokens: list[str], result: bool) -> None:
    """``result`` is exports_cache's answer for ``tokens``."""
    expected = False
    for token in tokens:
        name, _, _ = token.partition("=")
        if name == "--cache-to":
            expected = True
    require(result is expected, f"exports_cache({tokens!r}) gave {result!r}")


def check(data: bytes) -> None:
    """Run one fuzz input; raises if the code breaks its contract."""
    selector, text = (data[0] % 3, text_of(data[1:])) if data else (0, "")
    if selector == 0:
        try:
            images: list[Image] | None = parse_images(text)
        except ActionError:
            images = None
        judge_images(expected_images(text), images)
    elif selector == 1:
        # As given, against the shell split the input documents...
        try:
            tokens: list[str] | None = shlex.split(text)
        except ValueError:
            tokens = None
        try:
            flags: list[str] | None = shared_flags(text)
        except ActionError:
            flags = None
        if tokens is None:
            require(flags is None, f"unparsable build_flags accepted: {text!r}")
        else:
            judge_flags(tokens, flags)
        # ...and planted: NUL-separated tokens, shell-quoted.
        planted = text.split("\x00")
        try:
            flags = shared_flags(shlex.join(planted))
        except ActionError:
            flags = None
        judge_flags(planted, flags)
    else:
        planted = text.split("\x00")
        judge_cache(planted, exports_cache(tuple(planted)))


def _entries(*entries: dict[str, object]) -> bytes:
    return b"\x00" + json.dumps(list(entries)).encode()


SEEDS: tuple[bytes, ...] = (
    b"\x00",
    b"\x00  \n",
    b"\x00{",
    b'\x00["a"]',
    b'\x00{"include": [{"name": "a", "context": "."}]}',
    b'\x00{"include": {"name": "a"}}',
    _entries(
        {
            "name": "onap/base-image",
            "context": "base",
            "dockerfile": "base/Dockerfile",
            "target": "final",
            "build_args": ["A=1"],
            "depends_on": [],
            "build_flags": ["--network=host", "-q", "--label", "a b"],
            "extra": [1.5, True, None, {"k": 0}],
        },
        {"name": "a__b.c-d--e", "context": "x", "build_flags": False},
    ),
    _entries({"name": "x", "context": "y", "dockerfile": None, "target": False}),
    _entries({"name": "x", "context": "y", "target": 0}),
    _entries({"name": "x", "context": "y", "target": True}),
    _entries({"name": "x", "context": "-"}),
    _entries({"name": "Bad", "context": "y"}),
    _entries({"name": "a___b", "context": "y"}),
    _entries({"name": "a-", "context": "y"}),
    _entries({"name": "a//b", "context": "y"}),
    _entries({"name": "x", "context": "y", "build_args": "A=1"}),
    _entries({"name": "x", "context": "y", "build_flags": ["-qtimage:tag"]}),
    _entries({"name": "x", "context": "y", "build_flags": ["-hq"]}),
    _entries({"name": "x", "context": "y", "build_flags": ["--cache-to=type=gha"]}),
    _entries({"name": "x", "context": "y", "build_flags": ["-qx", "-q=t"]}),
    # Found by this harness: RecursionError on Python 3.11 to 3.13.
    b"\x00" + b"[" * 20000 + b"]" * 20000,
    b'\x00[{"name": "x", "context": "y", "z": ' + b"[" * 20000 + b"]" * 20000 + b"}]",
    # A lone surrogate, which the refusal carries to the annotation.
    b'\x00[{"name": "\\ud800", "context": "y"}]',
    b"\x01--network=host --label 'org.x=a b'",
    b"\x01-q -D -qD -q=false",
    b"\x01--tag=x:1",
    b"\x01-qtimage:tag",
    b"\x01-Dqoout -hq -h=true",
    b"\x01--call outline --check --help",
    b"\x01--label 'open",
    b"\x01--label\x00a b\x00-q\x00-",
    b"\x01--metadata-file\x00m.json\x00--builder=b\x00--platform=linux/arm64",
    b"\x02--cache-to=type=local,dest=d\x00-q",
    b"\x02--cache-from=x\x00--cache-tox",
    b"\x02--cache-to",
)


def main() -> None:
    """Fuzz from the seeds, or replay the files named."""
    # Atheris is run by hand, not a dependency: README.md's Development.
    import atheris  # aislop-ignore-line

    fuzzer = cast(_Atheris, atheris)
    fuzzer.instrument_all()
    fuzzer.Setup(arguments(sys.argv, SEEDS), check)
    fuzzer.Fuzz()


if __name__ == "__main__":
    main()
