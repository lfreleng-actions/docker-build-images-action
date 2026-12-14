# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Extra docker buildx flags: the build_flags input and per-image lists.

global-jjb passes a job's docker-build-args to docker build verbatim;
OpenDaylight relies on it for --network=host. build_flags carries the
same need, for every image, and an images entry's build_flags list
adds flags for that image alone, after the shared ones.

Flags the action itself decides are refused rather than passed on, so
a flag cannot silently contradict the mode: the tag set, where the
result goes, the platforms, the Dockerfile, the metadata file and the
builder. Each has an input or an entry field of its own. So are the
flags that turn a build into something else (a check, an outline, the
help text): they can exit 0 having produced no image, which would
then be reported as built.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from typing import TypeGuard, cast

from scripts.gha import ActionError

# Long flags the action owns, with the input or field that sets each.
_OWNED_LONG = {
    "--tag": "the mode and local_tag, repositories and tags",
    "--load": "mode",
    "--push": "mode",
    "--output": "mode",
    "--platform": "platforms",
    "--file": "the images entry's dockerfile",
    "--metadata-file": "mode: push",
    "--builder": "the buildx builder the action sets up",
}
# buildx's short aliases for owned flags; they may carry the value
# attached (-tname:tag).
_OWNED_SHORT = {"-t": "--tag", "-o": "--output", "-f": "--file"}
# buildx's boolean shorthands, -q (--quiet) and -D (--debug). Its flag
# parser reads a cluster such as -qtname:tag as -q -t name:tag, so an
# owned shorthand, or -h, can follow them.
_BOOLEAN_SHORT = "qD"
# Flags that run a frontend method instead of a build (--check is
# --call=check), or print help, and succeed without any image.
_NON_BUILDING = ("--call", "--check", "--help")


def _owner(flag: str) -> str | None:
    for long in _NON_BUILDING:
        if flag == long or flag.startswith(f"{long}="):
            return f"{long} does not build an image, and every build here must"
    for long, owner in _OWNED_LONG.items():
        if flag == long or flag.startswith(f"{long}="):
            return f"{long} is set by {owner}"
    if flag.startswith("--") or not flag.startswith("-"):
        return None
    for char in flag[1:]:
        if char == "h":
            return "-h (--help) does not build an image, and every build here must"
        owned = _OWNED_SHORT.get(f"-{char}")
        if owned:
            return f"-{char} ({owned}) is set by {_OWNED_LONG[owned]}"
        # Anything else ends the cluster: '=' or a value follows, or
        # buildx refuses the unknown shorthand itself.
        if char not in _BOOLEAN_SHORT:
            break
    return None


def _refuse_owned(flags: list[str], origin: str) -> list[str]:
    for flag in flags:
        reason = _owner(flag)
        if reason:
            raise ActionError(f"{origin} cannot pass {flag}: {reason}")
    return flags


def shared_flags(raw: str) -> list[str]:
    """The build_flags input, split as a shell would split it."""
    try:
        flags = shlex.split(raw)
    except ValueError as err:
        raise ActionError(f"build_flags could not be parsed: {err}") from err
    return _refuse_owned(flags, "build_flags")


def _string_list(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(
        isinstance(flag, str) for flag in cast(list[object], value)
    )


def image_flags(image: Mapping[str, object]) -> list[str]:
    """An entry's own build_flags: a list, one argument per element."""
    value = image.get("build_flags")
    # null and false are absent, as jq's // reads the other fields.
    if value is None or value is False:
        return []
    if not _string_list(value):
        raise ActionError(
            f"images entry '{image.get('name')}' has build_flags that is not a list of strings"
        )
    return _refuse_owned(value, f"images entry '{image.get('name')}' build_flags")


def exports_cache(flags: list[str] | tuple[str, ...]) -> bool:
    """Whether ``flags`` hold a ``--cache-to``, in either form."""
    return any(flag == "--cache-to" or flag.startswith("--cache-to=") for flag in flags)
