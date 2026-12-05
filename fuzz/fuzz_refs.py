# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz harness: image references, repository prefixes and lists.

The contract checked, in the code's own words:

- ``scripts.refs.validate_reference``: "Raise ActionError unless
  declared is a usable name:tag", with Docker's grammar: path
  components, a leading registry ("a leading component with a '.' or
  ':', or named localhost"), a tag, no digest, not ``sha256:<hex>``
  and a repository path within "Docker's limit of 255". Judged both
  ways against fuzz/_harness.py's own reading of that grammar.
- ``scripts.settings.valid_repository``: "an optional registry, then
  path components"; "A registry alone is a prefix too, since the image
  name follows it", so a valid prefix with a name and tag after it is
  a valid reference, up to the length limit.
- ``scripts.refs.split_list``: "Comma- or whitespace-separated items,
  empties dropped", whitespace being the C locale's [:space:].
- ``scripts.refs.declared_images``: every item validated, "in order",
  none twice, and a value with no items refused.
- ``scripts.refs.familiar`` and ``repository_path``, against Docker's
  normalisation: Docker Hub's domains dropped, library/ for a single
  component, the registry excluded from the path.

The first input byte picks the target; the rest is the text.

Run: python fuzz/fuzz_refs.py [libFuzzer options] [corpus ...]
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fuzz._harness import (  # noqa: E402
    DOCKER_HUB,
    arguments,
    docker_component,
    docker_registry,
    docker_tag,
    registry_like,
    repository_path,
    require,
    text_of,
)
from scripts import refs  # noqa: E402
from scripts.gha import ActionError  # noqa: E402
from scripts.settings import valid_repository  # noqa: E402

MAX_PATH = 255
SEPARATORS = ",\t\n\x0b\x0c\r "


def name_holds(name: str) -> bool:
    """A repository name in Docker's grammar, at any length."""
    parts = name.split("/")
    if len(parts) > 1 and registry_like(parts[0]):
        if not docker_registry(parts[0]):
            return False
        parts = parts[1:]
    return all(docker_component(part) for part in parts)


def reference_holds(text: str, limit: bool = True) -> bool:
    """A name:tag the contract accepts; ``limit`` adds the 255 cap."""
    body, colon, tag = text.rpartition(":")
    if not colon or "/" in tag or not docker_tag(tag):
        return False
    if body == "sha256" or not name_holds(body):
        return False
    return not limit or len(repository_path(body)) <= MAX_PATH


def prefix_holds(prefix: str) -> bool:
    """A repository prefix: a registry alone, or a name before the image."""
    parts = prefix.split("/")
    if registry_like(parts[0]):
        if not docker_registry(parts[0]):
            return False
        parts = parts[1:]
    return all(docker_component(part) for part in parts)


def accepted(text: str) -> bool:
    try:
        refs.validate_reference(text)
    except ActionError:
        return False
    return True


def judge_reference(text: str, result: bool) -> None:
    """``result`` is whether validate_reference accepted ``text``."""
    expected = reference_holds(text)
    require(result is expected, f"validate_reference({text!r}): {result}")


def judge_prefix(prefix: str, result: bool, then: bool | None) -> None:
    """``result`` is valid_repository(prefix); ``then`` whether
    validate_reference accepted prefix + '/a:v', when it was valid."""
    require(result is prefix_holds(prefix), f"valid_repository({prefix!r}): {result}")
    if result:
        reference = f"{prefix}/a:v"
        require(
            reference_holds(reference, limit=False),
            f"valid prefix {prefix!r} makes an invalid reference",
        )
        expected = len(repository_path(f"{prefix}/a")) <= MAX_PATH
        require(then is expected, f"validate_reference({reference!r}): {then}")


def items_of(raw: str) -> list[str]:
    """The items between runs of separators, scanned by hand."""
    items: list[str] = []
    current: list[str] = []
    for char in raw:
        if char in SEPARATORS:
            if current:
                items.append("".join(current))
                current = []
        else:
            current.append(char)
    if current:
        items.append("".join(current))
    return items


def judge_split(raw: str, result: list[str]) -> None:
    require(result == items_of(raw), f"split_list({raw!r}) gave {result!r}")


def judge_declared(raw: str, result: list[str] | None) -> None:
    """``result`` is declared_images' answer; None if refused."""
    items = items_of(raw)
    refuse = (
        (bool(raw) and not items)
        or len(set(items)) != len(items)
        or not all(reference_holds(item) for item in items)
    )
    if refuse:
        require(result is None, f"declared_images accepted {raw!r}")
    else:
        require(result == items, f"declared_images({raw!r}) gave {result!r}")


def expected_familiar(name: str) -> str:
    """Docker's FamiliarName: Docker Hub's domain and library/ dropped."""
    first, slash, rest = name.partition("/")
    if slash and registry_like(first):
        if first not in DOCKER_HUB:
            return name
        name = rest
    namespace, slash, image = name.partition("/")
    if namespace == "library" and slash and "/" not in image:
        return image
    return name


def judge_names(name: str, familiar: str, path: str) -> None:
    require(familiar == expected_familiar(name), f"familiar({name!r}): {familiar!r}")
    require(path == repository_path(name), f"repository_path({name!r}): {path!r}")


def check(data: bytes) -> None:
    """Run one fuzz input; raises if the code breaks its contract."""
    selector, text = (data[0] % 5, text_of(data[1:])) if data else (0, "")
    if selector == 0:
        judge_reference(text, accepted(text))
    elif selector == 1:
        valid = valid_repository(text)
        judge_prefix(text, valid, accepted(f"{text}/a:v") if valid else None)
    elif selector == 2:
        judge_split(text, refs.split_list(text))
    elif selector == 3:
        try:
            declared: list[str] | None = refs.declared_images(text)
        except ActionError:
            declared = None
        judge_declared(text, declared)
    else:
        judge_names(text, refs.familiar(text), refs.repository_path(text))


def _long(prefix: str, total: int, suffix: str = ":v") -> bytes:
    # A reference whose repository path (without registry) is ``total``.
    return (prefix + "a" * (total - len(prefix)) + suffix).encode()


SEEDS: tuple[bytes, ...] = (
    b"\x00onap/base:1.0",
    b"\x00ghcr.io/onap/base:latest",
    b"\x00localhost:5000/team/app:v1",
    b"\x00[::1]:5000/a:v",
    b"\x00[::1]/a:v",
    b"\x00a:_v",
    b"\x00sha256:abc",
    b"\x00UPPER/x:v1",
    b"\x00a_b.c/x:v1",
    b"\x00bad-.example/x:v",
    b"\x00a//b:v",
    b"\x00a/:v",
    b"\x00a@sha256:00:v",
    b"\x00a:v\n",
    b"\x00x\xc3\xa9:v",
    b"\x00" + _long("library/", 255)[len("library/") :],
    b"\x00" + _long("", 248),
    b"\x00" + _long("docker.io/", 258),
    b"\x00" + _long("ghcr.io/", 263),
    b"\x00" + _long("ghcr.io/", 264),
    b"\x00" + _long("onap/", 255),
    b"\x00" + _long("onap/", 256),
    b"\x00a:" + b"v" * 128,
    b"\x00a:" + b"v" * 129,
    b"\x01ghcr.io",
    b"\x01ghcr.io/onap",
    b"\x01docker.io",
    b"\x01localhost",
    b"\x01[::1]:5000",
    b"\x01bad..example",
    b"\x01onap/",
    b"\x01",
    b"\x01" + b"a" * 252,
    b"\x01ghcr.io/" + b"a" * 252,
    b"\x02a, b\tc\n\x0b\x0cd\re  ,,",
    b"\x02a\xc2\xa0b\xe2\x80\x83c",
    b"\x03onap/a:1 onap/b:1",
    b"\x03onap/a:1,onap/a:1",
    b"\x03 , ",
    b"\x03",
    b"\x03onap/a:1 BAD:1",
    b"\x04docker.io/library/x",
    b"\x04index.docker.io/onap/x",
    b"\x04library/a/b",
    b"\x04docker.io/docker.io/x",
    b"\x04localhost/library/x",
    b"\x04docker.io",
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
