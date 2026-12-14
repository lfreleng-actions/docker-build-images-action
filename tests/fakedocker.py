# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""A scripted stand-in for the docker CLI, for offline tests.

Installed on PATH as ``docker``, it models what the build steps rely
on and nothing more: an image store of local tags, registry digests
recorded by pushes and pulls, and which store the daemon uses.

* classic store: locally built images carry no RepoDigests, pulled
  ones do (what GitHub-hosted runners use)
* containerd store: every image carries a digest, so the digest no
  longer tells a local build from a pull

A Dockerfile controls its own build: a line ``# FAKE: fail`` fails
it, and a ``FROM`` naming a ``:verify`` tag fails unless that tag is
already in the store, the way a same-repository chain fails when its
base was not built first. ``ARG`` defaults and ``--build-arg`` values
substitute into ``FROM`` first.

A push-by-digest ``--output`` stores a content-addressed manifest per
name and no tag; ``buildx imagetools inspect --raw`` serves it back.

The daemon's image events are recorded as a real daemon emits them:
``create`` then ``tag`` for a build or ``commit``, ``load`` alone for
``load``, ``pull`` for a pull and ``tag`` for a re-tag, each naming the
image ID that ``image inspect --format '{{.Id}}'`` prints, and
``volume create`` and ``volume rm`` record ``create`` and ``destroy``
volume events. ``events`` streams them until stopped, honouring
``--since`` and ``--filter``. As the daemon does, a client that
connects late is replayed only the latest events: 256, or
``events_history`` in the state. ``fail_events`` in the state makes
``events`` fail as it starts (``start``), after the first image event
it prints, one the command caused and never a marker volume's
(``mid``), or as it starts after writing more to stderr than a pipe
holds (``noisy``); a failing ``events`` records how many image events
it printed in the file ``lost_record`` names. ``events_delay`` holds the stream back that many
seconds before it connects, as a slow client start does, and
``fail_volume`` makes ``volume create`` fail. A Dockerfile line
``# FAKE: reuse <ref>`` makes a build resolve to the image ``<ref>``
already names, as a cache hit on an image already present does, so it
emits a ``tag`` and no ``create``. ``image ls --all --no-trunc
--format '{{.ID}}'`` lists every image ID. ``load -i <file>`` reads the tags to
load from a JSON list in the file, standing in for an image archive.

``buildx inspect`` names the builder's driver (``driver`` in the
state, docker by default), and ``info`` reports the store as the
DriverStatus docker prints. A build with a gha cache records the
token it would hand BuildKit: the flag's ``token=`` attribute, else
``ACTIONS_RUNTIME_TOKEN``, as buildx fills it. Every value a Dockerfile
could read through buildx is recorded as ``exposed``: a bare
``--build-arg NAME`` or a ``--secret`` with ``env=NAME`` from the
environment, and ``src=/proc/self/cmdline``, buildx's own arguments.

State lives in the JSON file ``$FAKEDOCKER_STATE``; every invocation
appends its argv to ``$FAKEDOCKER_LOG``, one JSON array per line.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

State = dict[str, Any]


def _load() -> State:
    path = Path(os.environ["FAKEDOCKER_STATE"])
    state: State = json.loads(path.read_text()) if path.exists() else {}
    state.setdefault("store", "classic")
    state.setdefault("images", {})
    state.setdefault("pushed", {})
    state.setdefault("refuse_rm", [])
    state.setdefault("counter", 0)
    return state


def _save(state: State) -> None:
    # Replaced whole, never rewritten in place: a running ``events``
    # reads the file while other invocations save it.
    path = Path(os.environ["FAKEDOCKER_STATE"])
    scratch = path.with_name(f"{path.name}.{os.getpid()}")
    scratch.write_text(json.dumps(state, indent=1))
    os.replace(scratch, path)


def _event(state: State, action: str, actor: str, kind: str = "image") -> None:
    state.setdefault("events", []).append(
        {"time": time.time(), "type": kind, "action": action, "actor": actor}
    )


def _hash(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def repository(ref: str) -> str:
    """A reference without its tag or digest."""
    if "@" in ref:
        return ref.split("@", 1)[0]
    if ref.rfind(":") > ref.rfind("/"):
        return ref[: ref.rfind(":")]
    return ref


def familiar(ref: str) -> str:
    """``ref`` as docker stores and prints it (reference.FamiliarName).

    Docker Hub's docker.io/ and index.docker.io/ prefixes are dropped,
    and library/ too for a single-component name; verified against a
    real daemon: docker.io/library/a/b stays library/a/b.
    """
    repo = repository(ref)
    suffix = ref[len(repo) :]
    for prefix in ("docker.io/", "index.docker.io/"):
        if repo.startswith(prefix):
            repo = repo[len(prefix) :]
            break
    if repo.startswith("library/") and repo.count("/") == 1:
        repo = repo[len("library/") :]
    return repo + suffix


def _find(state: State, ref: str) -> str | None:
    ref = familiar(ref)
    for image_id, image in state["images"].items():
        if ref in image["tags"] or ref in image["digests"]:
            return image_id
    return None


def _untag(state: State, ref: str) -> None:
    ref = familiar(ref)
    for image_id in list(state["images"]):
        image = state["images"][image_id]
        if ref in image["tags"]:
            image["tags"].remove(ref)
            if not image["tags"] and not image["digests"]:
                del state["images"][image_id]


def _new_image(state: State, tags: list[str], digests: list[str], origin: str) -> str:
    state["counter"] += 1
    image_id = _hash(origin, str(state["counter"]), *tags)[:12]
    for tag in tags:
        _untag(state, tag)
    state["images"][image_id] = {
        "tags": [familiar(tag) for tag in tags],
        "digests": [familiar(digest) for digest in digests],
        "origin": origin,
    }
    if origin == "pull":
        _event(state, "pull", familiar(tags[0]))
    elif origin == "load":
        _event(state, "load", f"sha256:{image_id}")
    else:
        _event(state, "create", f"sha256:{image_id}")
        for _ in tags:
            _event(state, "tag", f"sha256:{image_id}")
    return image_id


def _retag(state: State, image_id: str, ref: str) -> None:
    _untag(state, ref)
    state["images"][image_id]["tags"].append(familiar(ref))
    _event(state, "tag", f"sha256:{image_id}")


def _fail(message: str, code: int = 1) -> int:
    print(message, file=sys.stderr)
    return code


def lost_record(state_file: Path) -> Path:
    """Where a failing ``events`` records the image events it printed.

    Kept beside the state, not in it: ``events`` never saves the state,
    as the invocations it watches save theirs concurrently.
    """
    return state_file.with_name(f"{state_file.name}.events-lost")


def _lose(state_file: Path, image_events: int, message: str) -> int:
    lost_record(state_file).write_text(json.dumps({"image_events": image_events}))
    return _fail(message)


def _resolve_from(dockerfile: str, build_args: dict[str, str]) -> list[str]:
    variables: dict[str, str] = {}
    refs: list[str] = []
    for line in dockerfile.splitlines():
        words = line.split()
        if not words:
            continue
        if words[0].upper() == "ARG" and len(words) > 1:
            name, _, default = words[1].partition("=")
            variables[name] = build_args.get(name, default)
        elif words[0].upper() == "FROM" and len(words) > 1:
            ref = re.sub(
                r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?",
                lambda m: variables.get(m.group(1), ""),
                words[1],
            )
            refs.append(ref)
    return refs


def _buildx(state: State, args: list[str]) -> int:
    # As real buildx: help anywhere, even where a context is expected,
    # prints usage and exits 0 having built nothing.
    if "--help" in args or "-h" in args:
        print("Usage:  docker buildx build [OPTIONS] PATH | URL | -")
        return 0
    # The builder each build would use, for tests of builder selection.
    builders: list[str] = state.setdefault("builders", [])
    builders.append(os.environ.get("BUILDX_BUILDER", ""))
    tags: list[str] = []
    build_args: dict[str, str] = {}
    contexts: dict[str, str] = {}
    dockerfile = ""
    metadata = ""
    push = False
    output: dict[str, str] = {}
    positional: list[str] = []
    it = iter(args)
    for arg in it:
        if arg in ("-f", "--file"):
            dockerfile = next(it)
        elif arg in ("-o", "--output"):
            parsed = _output(next(it))
            if parsed is None:
                return _fail("ERROR: invalid value in --output")
            output = parsed
            push = output.get("push") == "true"
        elif arg in ("-t", "--tag"):
            tags.append(next(it))
        elif arg == "--build-arg":
            key, eq, value = next(it).partition("=")
            if not eq:
                # buildx fills a bare --build-arg from its environment.
                value = os.environ.get(key, "")
                state.setdefault("exposed", []).append(value)
            build_args[key] = value
        elif arg == "--secret" or arg.startswith("--secret="):
            spec = next(it) if arg == "--secret" else arg.split("=", 1)[1]
            for item in spec.split(","):
                if item.startswith("env="):
                    state.setdefault("exposed", []).append(os.environ.get(item[4:], ""))
                elif item == "src=/proc/self/cmdline":
                    # buildx reads a file secret in its own process.
                    state.setdefault("exposed", []).append(" ".join(sys.argv))
        elif arg == "--build-context" or arg.startswith("--build-context="):
            spec = next(it) if arg == "--build-context" else arg.split("=", 1)[1]
            name, _, source = spec.partition("=")
            contexts[name] = source
        elif arg in ("--target", "--platform"):
            next(it)
        elif arg in ("--cache-from", "--cache-to"):
            value = next(it)
            if value.startswith("type=gha"):
                attrs: dict[str, str] = {}
                for item in value.split(","):
                    key, _, attr = item.partition("=")
                    attrs[key] = attr
                state.setdefault("cache_tokens", []).append(
                    attrs.get("token") or os.environ.get("ACTIONS_RUNTIME_TOKEN", "")
                )
        elif arg == "--metadata-file":
            metadata = next(it)
        elif arg == "--push":
            push = True
        elif arg.startswith("-"):
            continue
        else:
            positional.append(arg)
    context = positional[-1] if positional else "."
    path = Path(dockerfile or os.path.join(context, "Dockerfile"))
    if not path.is_file():
        return _fail(f"ERROR: failed to read dockerfile: open {path}: no such file")
    text = path.read_text()
    if "# FAKE: fail" in text:
        return _fail("ERROR: process did not complete successfully: exit code: 1")
    for ref in _resolve_from(text, build_args):
        if not ref.endswith(":verify"):
            continue
        # A pushing build runs in the docker-container builder, which
        # cannot see the daemon's tags: a same-repository base resolves
        # only through a named build context, as real BuildKit does.
        if push:
            source = contexts.get(ref, "")
            if not source.startswith("docker-image://") or "@sha256:" not in source:
                return _fail(f"ERROR: pull access denied for {repository(ref)}")
        elif _find(state, ref) is None:
            return _fail(f"ERROR: pull access denied for {repository(ref)}")
    reuse = re.search(r"^# FAKE: reuse (\S+)$", text, re.MULTILINE)
    if reuse and not push and output.get("push-by-digest") != "true":
        image_id = _find(state, reuse.group(1))
        if image_id is None:
            return _fail(f"fakedocker: nothing to reuse for {reuse.group(1)}", 2)
        for tag in tags:
            _retag(state, image_id, tag)
        return 0
    if output.get("push-by-digest") == "true":
        return _push_by_digest(state, output, context, metadata)
    if push:
        digest = "sha256:" + _hash("manifest", *tags)
        for tag in tags:
            state["pushed"][tag] = digest
        if metadata:
            Path(metadata).write_text(json.dumps({"containerimage.digest": digest}))
        return 0
    digests = []
    if state["store"] == "containerd":
        digests = [f"{repository(t)}@sha256:{_hash('local', t)}" for t in tags]
    _new_image(state, tags, digests, "build")
    return 0


def _output(value: str) -> dict[str, str] | None:
    """An --output value, parsed as buildx parses it: one CSV record.

    A field without '=' is refused, as buildx refuses the unquoted
    second repository of name=a,b.
    """
    fields = next(csv.reader([value]))
    if any("=" not in item for item in fields):
        return None
    return dict(item.split("=", 1) for item in fields)


def _push_by_digest(
    state: State, output: dict[str, str], context: str, metadata: str
) -> int:
    """Push one manifest, untagged, to every name in the output.

    The manifest is content-addressed, so its digest is the hash of the
    bytes ``imagetools inspect --raw`` returns. A name listed in
    ``drop_manifests`` models a registry that does not serve it.
    """
    if output.get("type") != "image" or output.get("push") != "true":
        return _fail("fakedocker: push-by-digest needs type=image,push=true", 2)
    state["counter"] += 1
    names = output.get("name", "").split(",")
    manifest = json.dumps({"context": context, "build": state["counter"]})
    digest = "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()
    manifests = state.setdefault("manifests", {})
    for name in names:
        if name not in state.get("drop_manifests", []):
            manifests[f"{name}@{digest}"] = manifest
    if metadata:
        Path(metadata).write_text(json.dumps({"containerimage.digest": digest}))
    return 0


def _imagetools(state: State, args: list[str]) -> int:
    if args[:2] != ["inspect", "--raw"] or len(args) != 3:
        return _fail(f"fakedocker: unsupported imagetools {args!r}", 2)
    manifest = state.get("manifests", {}).get(args[2])
    if manifest is None:
        return _fail(f"ERROR: {args[2]}: not found")
    sys.stdout.write(manifest)
    return 0


def _inspect(state: State, args: list[str]) -> int:
    if state.get("fail_inspect"):
        return _fail("failed to connect to the docker API: connection refused")
    fmt = ""
    if args[:1] == ["--format"]:
        fmt, args = args[1], args[2:]
    image_id = _find(state, args[0]) if args else None
    if image_id is None:
        return _fail(f"Error: No such image: {args[0] if args else ''}")
    image = state["images"][image_id]
    if fmt == "{{.Id}}":
        print(f"sha256:{image_id}")
    elif fmt == "{{len .RepoDigests}}":
        print(len(image["digests"]))
    elif fmt == "{{range .RepoDigests}}{{println .}}{{end}}":
        sys.stdout.write("".join(f"{d}\n" for d in image["digests"]))
        print()
    elif fmt:
        return _fail(f"fakedocker: unsupported inspect format {fmt!r}", 2)
    else:
        print(
            json.dumps(
                [
                    {
                        "Id": image_id,
                        "RepoTags": image["tags"],
                        "RepoDigests": image["digests"],
                    }
                ]
            )
        )
    return 0


def _image_ls(state: State, args: list[str]) -> int:
    if state.get("fail_ls"):
        return _fail("Cannot connect to the Docker daemon")
    if args == ["--all", "--no-trunc", "--format", "{{.ID}}"]:
        for image_id in state["images"]:
            print(f"sha256:{image_id}")
        return 0
    if args != ["--format", "{{.Repository}}:{{.Tag}}"]:
        return _fail(f"fakedocker: unsupported image ls {args!r}", 2)
    for image in state["images"].values():
        tags = [t for t in image["tags"] if "@" not in t]
        if not tags:
            print("<none>:<none>")
        for tag in tags:
            print(tag if tag.rfind(":") > tag.rfind("/") else f"{tag}:latest")
    return 0


def _pull(state: State, args: list[str]) -> int:
    if state.get("fail_pull"):
        return _fail("Error response from daemon: manifest unknown")
    ref = [a for a in args if not a.startswith("--")][-1]
    if "--platform" in args:
        ref = args[-1]
    if "@" in ref:
        _new_image(state, [ref], [ref], "pull")
    else:
        _new_image(
            state, [ref], [f"{repository(ref)}@sha256:{_hash('pull', ref)}"], "pull"
        )
    return 0


def _load_archive(state: State, args: list[str]) -> int:
    path = ""
    it = iter(args)
    for arg in it:
        if arg in ("-i", "--input"):
            path = next(it)
    if not path:
        return _fail("fakedocker: load reads only from -i", 2)
    try:
        tags = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return _fail(f"Error: open {path}: no such file or directory")
    digests = []
    if state["store"] == "containerd":
        digests = [f"{repository(t)}@sha256:{_hash('load', t)}" for t in tags]
    _new_image(state, tags, digests, "load")
    for tag in tags:
        print(f"Loaded image: {familiar(tag)}")
    return 0


def _commit(state: State, args: list[str]) -> int:
    if len(args) != 2:
        return _fail(f"fakedocker: unsupported commit {args!r}", 2)
    digests = []
    if state["store"] == "containerd":
        digests = [f"{repository(args[1])}@sha256:{_hash('commit', args[1])}"]
    _new_image(state, [args[1]], digests, "commit")
    return 0


def _events(args: list[str]) -> int:
    """Stream the recorded events until stopped.

    Reads the state file afresh each pass and never saves it, so the
    invocations it watches keep theirs.
    """
    since = 0.0
    fmt = ""
    filters: list[str] = []
    it = iter(args)
    for arg in it:
        if arg == "--since":
            since = float(next(it))
        elif arg == "--format":
            fmt = next(it)
        elif arg == "--filter":
            filters.append(next(it))
        else:
            return _fail(f"fakedocker: unsupported events {args!r}", 2)
    kinds = {f.removeprefix("type=") for f in filters}
    if (
        fmt != "{{.Type}} {{.Action}} {{.Actor.ID}}"
        or any(not f.startswith("type=") for f in filters)
        or not kinds <= {"image", "volume"}
    ):
        return _fail(f"fakedocker: unsupported events {args!r}", 2)
    path = Path(os.environ["FAKEDOCKER_STATE"])
    state = json.loads(path.read_text())
    failure = state.get("fail_events")
    if failure == "start":
        return _lose(
            path,
            0,
            "permission denied while trying to connect to the docker API at "
            "unix:///var/run/docker.sock",
        )
    if failure == "noisy":
        sys.stderr.write("warning: retrying the connection\n" * 8192)
        return _lose(path, 0, "error during connect: connection reset by peer")
    time.sleep(float(state.get("events_delay", 0)))

    def recorded() -> list[dict[str, Any]]:
        try:
            return json.loads(path.read_text()).get("events", [])
        except (OSError, ValueError):
            return []

    history = int(state.get("events_history", 256))
    events = recorded()
    seen = len(events)
    pending = events[max(seen - history, 0) :]
    image_events = 0
    while True:
        for event in pending:
            if event["time"] < since or (kinds and event["type"] not in kinds):
                continue
            print(f"{event['type']} {event['action']} {event['actor']}", flush=True)
            if event["type"] == "image":
                image_events += 1
                if failure == "mid":
                    return _lose(
                        path, image_events, "error during connect: unexpected EOF"
                    )
        time.sleep(0.02)
        events = recorded()
        pending, seen = events[seen:], len(events)


def _volume(state: State, args: list[str]) -> int:
    if args[:1] == ["create"] and len(args) == 2:
        if state.get("fail_volume"):
            return _fail("Error response from daemon: volume plugin not available")
        state.setdefault("volumes", []).append(args[1])
        _event(state, "create", args[1], "volume")
        print(args[1])
        return 0
    if args[:1] == ["rm"] and len(args) == 2:
        if args[1] not in state.get("volumes", []):
            return _fail(f"Error response from daemon: get {args[1]}: no such volume")
        state["volumes"].remove(args[1])
        _event(state, "destroy", args[1], "volume")
        print(args[1])
        return 0
    return _fail(f"fakedocker: unsupported volume {args!r}", 2)


def _buildx_inspect(state: State) -> int:
    if state.get("fail_buildx_inspect"):
        return _fail("ERROR: no builder found")
    builder = os.environ.get("BUILDX_BUILDER") or "default"
    print(f"Name:          {builder}")
    print(f"Driver:        {state.get('driver', 'docker')}")
    return 0


def _info(state: State, args: list[str]) -> int:
    if args != ["--format", "{{json .DriverStatus}}"]:
        return _fail(f"fakedocker: unsupported info {args!r}", 2)
    status = [["Backing Filesystem", "extfs"]]
    if state["store"] == "containerd":
        status.append(["driver-type", "io.containerd.snapshotter.v1"])
    print(json.dumps(status))
    return 0


def main(argv: list[str]) -> int:
    with open(os.environ["FAKEDOCKER_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps(argv) + "\n")
    if argv[:1] == ["events"]:
        return _events(argv[1:])
    state = _load()
    try:
        return _dispatch(state, argv)
    finally:
        _save(state)


def _dispatch(state: State, argv: list[str]) -> int:
    if argv[:2] == ["buildx", "build"]:
        return _buildx(state, argv[2:])
    if argv[:2] == ["buildx", "imagetools"]:
        return _imagetools(state, argv[2:])
    if argv[:2] == ["buildx", "inspect"]:
        return _buildx_inspect(state)
    if argv[:1] == ["info"]:
        return _info(state, argv[1:])
    if argv[:1] == ["build"]:
        return _buildx(state, argv[1:])
    if argv[:2] == ["image", "inspect"]:
        return _inspect(state, argv[2:])
    if argv[:2] == ["image", "ls"]:
        return _image_ls(state, argv[2:])
    if argv[:2] == ["image", "rm"]:
        if argv[2] in state["refuse_rm"]:
            return _fail(f"Error: conflict: unable to remove {argv[2]}")
        if _find(state, argv[2]) is None:
            return _fail(f"Error: No such image: {argv[2]}")
        _untag(state, argv[2])
        return 0
    if argv[:1] == ["tag"]:
        if argv[2] in state.get("refuse_tag", []):
            return _fail(f"Error: refusing to tag {argv[2]}")
        source = _find(state, argv[1])
        if source is None:
            return _fail(f"Error: No such image: {argv[1]}")
        _retag(state, source, argv[2])
        return 0
    if argv[:1] == ["load"]:
        return _load_archive(state, argv[1:])
    if argv[:1] == ["volume"]:
        return _volume(state, argv[1:])
    if argv[:1] == ["commit"]:
        return _commit(state, argv[1:])
    if argv[:1] == ["push"]:
        image_id = _find(state, argv[1])
        if image_id is None:
            return _fail(f"An image does not exist locally with the tag: {argv[1]}")
        digest = "sha256:" + _hash("push", argv[1], image_id)
        state["images"][image_id]["digests"].append(
            familiar(f"{repository(argv[1])}@{digest}")
        )
        state["pushed"][argv[1]] = digest
        return 0
    if argv[:1] == ["pull"]:
        return _pull(state, argv[1:])
    if argv[:1] == ["save"]:
        # Recorded, not written: the legacy merge body saves to a fixed
        # /tmp path, and tests must not litter the host.
        if _find(state, argv[1]) is None:
            return _fail(f"Error: No such image: {argv[1]}")
        return 0
    return _fail(f"fakedocker: unsupported command {argv!r}", 2)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
