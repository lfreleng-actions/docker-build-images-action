# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Action inputs: parsing and the rules that tie them together."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Literal, NotRequired, TypedDict, TypeGuard, cast

from scripts import gha
from scripts.flags import exports_cache, image_flags, shared_flags
from scripts.gha import ActionError
from scripts.refs import (
    COMPONENT,
    MAX_PATH,
    PATH,
    REGISTRY,
    is_registry,
    repository_path,
    split_list,
)

MODES = ("load", "push")
CACHES = ("none", "gha")
# Events that build a pull request's code with a cache token scoped to
# the base branch, whose cache trusted builds read.
UNTRUSTED_EVENTS = ("pull_request_target",)
# Docker's grammar for a tag.
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
# A cache scope prefix: safe inside buildx's CSV --cache-* values.
_SCOPE = re.compile(r"[A-Za-z0-9._/-]+")


def untrusted_event() -> str:
    """This run's event when it is one of UNTRUSTED_EVENTS, else empty."""
    event = gha.env("GITHUB_EVENT_NAME")
    return event if event in UNTRUSTED_EVENTS else ""


def valid_repository(prefix: str) -> bool:
    """A repository prefix: an optional registry, then path components.

    The same grammar build_command_images entries meet (scripts/refs.py):
    a registry is dot-separated labels, each starting and ending
    alphanumeric, with an optional port; so bad-.example, bad..example
    and example. are refused before anything builds or pushes. A
    registry alone is a prefix too, since the image name follows it.
    """
    parts = prefix.split("/")
    if is_registry(parts[0]):
        if not REGISTRY.fullmatch(parts[0]):
            return False
        parts = parts[1:]
    return all(COMPONENT.fullmatch(part) for part in parts)


IMAGES_ERROR = (
    "images must be a JSON array of image entries, each with string 'name' and "
    "'context', as docker-build-matrix-action's images_json output, or its "
    "matrix output"
)


class Image(TypedDict):
    """A validated image entry, preserving its optional input fields."""

    name: str
    context: str
    dockerfile: NotRequired[str | None | Literal[False]]
    target: NotRequired[str | None | Literal[False]]
    build_args: NotRequired[list[str] | None | Literal[False]]
    depends_on: NotRequired[list[str] | None | Literal[False]]
    build_flags: NotRequired[list[str] | None | Literal[False]]


def _object(value: object) -> TypeGuard[dict[str, object]]:
    if not isinstance(value, dict):
        return False
    return all(isinstance(key, str) for key in cast(dict[object, object], value))


def _absent(value: object) -> bool:
    # jq's // falls through on null and false only; the lanes read these
    # fields that way, so the same values count as absent here.
    return value is None or value is False


def _string_list(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(
        isinstance(item, str) for item in cast(list[object], value)
    )


def _entry_problem(entry: object) -> str | None:
    """Why an images entry cannot build, or None when it can.

    Checked for every entry before anything builds: an unchecked value
    would otherwise fail part-way through, after earlier images pushed.
    """
    if not _object(entry):
        return "is not an object"
    name = entry.get("name")
    context = entry.get("context")
    if not isinstance(name, str):
        return "needs a string 'name'"
    if not isinstance(context, str):
        return "needs a string 'context'"
    if not PATH.fullmatch(name):
        return (
            "has a 'name' that is not a valid Docker repository name (lowercase "
            "alphanumeric runs joined by '.', '_', '__' or '-', in '/'-separated parts)"
        )
    # The context is buildx's final, bare argument: '--help' there exits
    # 0 having built nothing, and '-' reads a Dockerfile from stdin.
    if context.startswith("-"):
        return "has a 'context' starting with '-', which buildx would read as a flag"
    for key in ("dockerfile", "target"):
        value = entry.get(key)
        if not (_absent(value) or isinstance(value, str)):
            return f"has a '{key}' that is not a string"
    for key in ("build_args", "depends_on"):
        value = entry.get(key)
        if not (_absent(value) or _string_list(value)):
            return f"has a '{key}' that is not a list of strings"
    return None


def parse_images(raw: str) -> list[Image]:
    """The image list: images_json's array, or the matrix's include."""
    if not raw.strip():
        return []
    try:
        data: object = json.loads(raw)
    # Python 3.11 to 3.13 raise RecursionError on deeply nested input.
    except (ValueError, RecursionError) as err:
        raise ActionError(IMAGES_ERROR) from err
    if _object(data):
        include = data.get("include")
        if isinstance(include, list):
            data = cast(list[object], include)
    if not isinstance(data, list):
        raise ActionError(IMAGES_ERROR)
    entries = cast(list[object], data)
    for index, entry in enumerate(entries):
        problem = _entry_problem(entry)
        if problem:
            name = _object(entry) and entry.get("name")
            label = name if isinstance(name, str) and name else f"#{index + 1}"
            raise ActionError(f"{IMAGES_ERROR}; entry {label} {problem}")
    images = cast(list[Image], entries)
    # Refuse a malformed or owned per-image flag before anything builds.
    for entry in images:
        image_flags(entry)
    return images


@dataclass(frozen=True)
class Settings:
    """The action inputs, parsed and validated."""

    path_prefix: str = "."
    images: list[Image] = field(default_factory=list)
    image_namespace: str = ""
    mode: str = "load"
    local_tag: str = "verify"
    build_command: str = ""
    build_command_images: str = ""
    permit_fail: bool = False
    skip_dependents: bool = False
    repositories: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    push_by_digest: bool = False
    platforms: tuple[str, ...] = ()
    summary: bool = True
    setup_buildx: bool = True
    build_flags: tuple[str, ...] = ()
    cache: str = "none"
    cache_write: bool = False
    cache_scope: str = ""

    @classmethod
    def from_env(cls) -> Settings:
        """Read and cross-check the INPUT_* variables."""
        env = gha.env
        mode = env("INPUT_MODE").strip() or "load"
        if mode not in MODES:
            raise ActionError(f"mode must be one of {', '.join(MODES)}; got '{mode}'")
        settings = cls(
            path_prefix=env("INPUT_PATH_PREFIX", ".") or ".",
            images=parse_images(env("INPUT_IMAGES")),
            image_namespace=env("INPUT_IMAGE_NAMESPACE"),
            mode=mode,
            local_tag=env("INPUT_LOCAL_TAG").strip() or "verify",
            build_command=env("INPUT_BUILD_COMMAND"),
            build_command_images=env("INPUT_BUILD_COMMAND_IMAGES"),
            permit_fail=gha.env_bool(
                "INPUT_BUILD_PERMIT_FAIL", "build_permit_fail", False
            ),
            skip_dependents=gha.env_bool(
                "INPUT_SKIP_DEPENDENTS", "skip_dependents", False
            ),
            repositories=tuple(split_list(env("INPUT_REPOSITORIES"))),
            tags=tuple(split_list(env("INPUT_TAGS"))),
            push_by_digest=gha.env_bool(
                "INPUT_PUSH_BY_DIGEST", "push_by_digest", False
            ),
            platforms=tuple(
                p.strip() for p in env("INPUT_PLATFORMS").split(",") if p.strip()
            ),
            summary=gha.env_bool("INPUT_SUMMARY", "summary", True),
            setup_buildx=gha.env_bool("INPUT_SETUP_BUILDX", "setup_buildx", True),
            build_flags=tuple(shared_flags(env("INPUT_BUILD_FLAGS"))),
            cache=env("INPUT_CACHE").strip() or "none",
            cache_write=gha.env_bool("INPUT_CACHE_WRITE", "cache_write", False),
            cache_scope=env("INPUT_CACHE_SCOPE").strip(),
        )
        settings.check()
        return settings

    def check(self) -> None:
        """Refuse combinations one mode or the other cannot honour."""
        if not _TAG.fullmatch(self.local_tag):
            raise ActionError(f"local_tag '{self.local_tag}' is not a valid Docker tag")
        if self.mode == "push":
            # A partial publication is never treated as success: push
            # mode stops at the first failure and fails the step, so
            # permitting failures would defeat it. Project tooling cannot
            # produce manifest lists or per-registry digests reliably
            # (docker-workflows build-test-release).
            for name, flag in (
                ("build_permit_fail", self.permit_fail),
                ("build_command", self.build_command),
                ("build_command_images", self.build_command_images),
                ("skip_dependents", self.skip_dependents),
            ):
                if flag:
                    raise ActionError(f"{name} is not available with mode: push")
            # One meaning per run: an untagged push carries no tags, and
            # a tag would be the very publication it exists to defer.
            if self.push_by_digest and self.tags:
                raise ActionError(
                    "tags cannot be set with push_by_digest: true, which pushes untagged"
                )
            if self.repositories and not self.tags and not self.push_by_digest:
                raise ActionError("mode: push with repositories needs at least one tag")
        else:
            for name, value in (
                ("repositories", self.repositories),
                ("tags", self.tags),
                ("platforms", self.platforms),
                ("push_by_digest", self.push_by_digest),
            ):
                if value:
                    raise ActionError(f"{name} applies to mode: push only")
        for tag in self.tags:
            if not _TAG.fullmatch(tag):
                raise ActionError(f"tags entry '{tag}' is not a valid Docker tag")
        for repository in self.repositories:
            if not valid_repository(repository):
                raise ActionError(
                    f"repositories entry '{repository}' is not a valid repository prefix "
                    "(such as ghcr.io/org or docker.io/onap)"
                )
        self._check_cache()
        self._check_lengths()

    def _check_cache(self) -> None:
        if self.cache not in CACHES:
            raise ActionError(
                f"cache must be one of {', '.join(CACHES)}; got '{self.cache}'"
            )
        if self.cache == "none":
            for name, value in (
                ("cache_write", self.cache_write),
                ("cache_scope", self.cache_scope),
            ):
                if value:
                    raise ActionError(f"{name} needs cache: gha")
            return
        if self.build_command:
            raise ActionError(
                "cache is not available with build_command, whose tooling runs its "
                "own builds"
            )
        if self.cache_scope and not _SCOPE.fullmatch(self.cache_scope):
            raise ActionError(
                f"cache_scope '{self.cache_scope}' may hold only letters, digits, "
                "'.', '_', '-' and '/'"
            )
        # The lanes decide when to write, but one combination is never
        # right. GitHub confines a pull_request run's cache writes to
        # that pull request, while pull_request_target writes to the
        # base branch's cache, which trusted builds then read.
        event = untrusted_event()
        if self.cache_write and event:
            raise ActionError(
                f"cache_write is refused on {event} events, which write to the base "
                "branch's cache from a pull request's code. Write it from trusted "
                "events, such as push"
            )
        # With cache: gha a --cache-to among the flags, perhaps from an
        # images entry the checkout supplied, would contradict
        # cache_write, which alone decides the cache export.
        sources = [("build_flags", self.build_flags)] + [
            (f"images entry '{image['name']}' build_flags", image_flags(image))
            for image in self.images
        ]
        for origin, flags in sources:
            if exports_cache(flags):
                raise ActionError(
                    f"{origin} cannot pass --cache-to with cache: gha; cache_write "
                    "alone sets the cache export"
                )

    def _check_lengths(self) -> None:
        # Before anything builds: in push mode an overlong later image
        # would otherwise fail after earlier ones had published. The bare
        # name is the local tag (or its alias) in both modes.
        if self.mode == "push":
            prefixes = ("", *self.repositories)
        else:
            prefixes = ("", self.image_namespace)
        for image in self.images:
            for prefix in prefixes:
                full = f"{prefix}/{image['name']}" if prefix else image["name"]
                path = repository_path(full)
                if len(path) > MAX_PATH:
                    raise ActionError(
                        f"images entry {image['name']} resolves to {full}, a "
                        f"{len(path)}-character repository path, over Docker's "
                        f"limit of {MAX_PATH}"
                    )
