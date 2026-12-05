# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""The fuzz harnesses, without the fuzzer: seeds replayed, oracles checked.

Each harness's seeds go through its check, as libFuzzer would run them,
so this suite holds the findings fixed. Each oracle is also shown a
wrong answer it must reject, so a judge that accepts everything fails.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import unittest
from collections.abc import Callable
from pathlib import Path

from fuzz import fuzz_gha, fuzz_images, fuzz_refs
from fuzz._harness import arguments, same, text_of
from tests.support import ROOT

HARNESSES = (fuzz_images, fuzz_refs, fuzz_gha)


class SeedTest(unittest.TestCase):
    """Every seed keeps the contract on the code as it is."""

    def test_seeds_pass(self) -> None:
        for harness in HARNESSES:
            for seed in harness.SEEDS:
                with self.subTest(harness=harness.__name__, seed=seed[:40]):
                    harness.check(seed)

    def test_the_seed_directory_is_added_unless_a_file_is_named(self) -> None:
        argv = arguments(["fuzz.py", "-runs=0"], [b"\x00a", b"\x01b"])
        self.assertEqual(argv[:2], ["fuzz.py", "-runs=0"])
        seeds = sorted(path.read_bytes() for path in Path(argv[2]).iterdir())
        self.assertEqual(seeds, [b"\x00a", b"\x01b"])
        named = ["fuzz.py", str(ROOT / "README.md")]
        self.assertEqual(arguments(named, [b"x"]), named)

    def test_text_keeps_surrogates_reachable(self) -> None:
        self.assertEqual(text_of(b"\xed\xa0\x80"), "\ud800")
        self.assertEqual(text_of(b"a\xff"), "a\udcff")

    def test_only_the_harnesses_import_the_fuzzer(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git is not installed")
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if listed.returncode:
            self.skipTest("not a git checkout")
        needle = "import " + "atheris"
        found = {
            name
            for name in listed.stdout.split("\0")
            if name
            if needle in (ROOT / name).read_text(encoding="utf-8")
        }
        expected = {f"fuzz/{h.__name__.rpartition('.')[2]}.py" for h in HARNESSES}
        self.assertEqual(found, expected)


class NegativeControlTest(unittest.TestCase):
    """Each oracle rejects an answer that breaks the contract."""

    def refused(self, judge: Callable[[], None]) -> None:
        with self.assertRaises(AssertionError):
            judge()

    def test_images(self) -> None:
        good = '[{"name": "a", "context": "."}]'
        self.refused(
            lambda: fuzz_images.judge_images(fuzz_images.expected_images(good), None)
        )
        bad = '[{"name": "A", "context": "."}]'
        entries = [{"name": "A", "context": "."}]
        self.refused(
            lambda: fuzz_images.judge_images(fuzz_images.expected_images(bad), entries)
        )
        changed = [{"name": "b", "context": "."}]
        self.refused(
            lambda: fuzz_images.judge_images(fuzz_images.expected_images(good), changed)
        )

    def test_flags(self) -> None:
        self.refused(lambda: fuzz_images.judge_flags(["-qtx:1"], ["-qtx:1"]))
        self.refused(lambda: fuzz_images.judge_flags(["-q"], None))
        self.refused(lambda: fuzz_images.judge_flags(["-q"], ["-D"]))

    def test_cache(self) -> None:
        self.refused(lambda: fuzz_images.judge_cache(["--cache-to=x"], False))
        self.refused(lambda: fuzz_images.judge_cache(["--cache-tox"], True))

    def test_references(self) -> None:
        self.refused(lambda: fuzz_refs.judge_reference("a:v", False))
        self.refused(lambda: fuzz_refs.judge_reference("A:v", True))
        self.refused(
            lambda: fuzz_refs.judge_reference("onap/" + "a" * 251 + ":v", True)
        )
        self.refused(lambda: fuzz_refs.judge_prefix("bad..example", True, True))
        self.refused(lambda: fuzz_refs.judge_prefix("ghcr.io", True, False))

    def test_lists(self) -> None:
        self.refused(lambda: fuzz_refs.judge_split("a b", ["a b"]))
        self.refused(lambda: fuzz_refs.judge_declared(" ", []))
        self.refused(lambda: fuzz_refs.judge_declared("a:1 a:1", ["a:1", "a:1"]))
        self.refused(lambda: fuzz_refs.judge_declared("b:1 a:1", ["a:1", "b:1"]))

    def test_names(self) -> None:
        self.refused(
            lambda: fuzz_refs.judge_names("docker.io/library/x", "library/x", "x")
        )
        self.refused(lambda: fuzz_refs.judge_names("docker.io/x", "x", "x"))
        fuzz_refs.judge_names("docker.io/x", "x", "library/x")

    def test_commands(self) -> None:
        self.refused(
            lambda: fuzz_gha.judge_command("warning", "a\nb", "::warning::a\nb\n")
        )
        self.refused(
            lambda: fuzz_gha.judge_command("warning", "a%0A", "::warning::a%0A\n")
        )
        self.refused(lambda: fuzz_gha.judge_command("group", "\ud800", "::group::?\n"))

    def test_log(self) -> None:
        self.refused(lambda: fuzz_gha.judge_log("a\x85b", "a\x85b\n"))
        self.refused(lambda: fuzz_gha.judge_log("a\nb", "a\nb\n"))
        self.refused(lambda: fuzz_gha.judge_log("\ud800", "\\ud801\n"))
        self.refused(lambda: fuzz_gha.judge_log("ab", "a\n"))
        self.refused(lambda: fuzz_gha.judge_log("::error::x", "::error::x\n"))
        self.refused(lambda: fuzz_gha.judge_log(" ##[error]x", " ##[error]x\n"))
        self.refused(lambda: fuzz_gha.judge_log("a::b", "\\x61::b\n"))
        self.refused(lambda: fuzz_gha.judge_log("a ##[e]x", "a ##[e]x\n"))
        self.refused(lambda: fuzz_gha.judge_log("##[##[e]", "\\x23#[##[e]\n"))
        self.refused(lambda: fuzz_gha.judge_log("a #[e]", "a \\x23[e]\n"))

    def test_cell(self) -> None:
        self.refused(lambda: fuzz_gha.judge_cell("a|b", "a|b"))
        self.refused(lambda: fuzz_gha.judge_cell("<b>", "<b>"))
        self.refused(lambda: fuzz_gha.judge_cell("a\nb", "a\\nc"))
        self.refused(lambda: fuzz_gha.judge_cell("&", "&"))

    def test_same(self) -> None:
        self.assertFalse(same([True], [1]))
        self.assertFalse(same({"a": 1, "b": 2}, {"b": 2, "a": 1}))
        deep: list[object] = []
        for _ in range(sys.getrecursionlimit() * 2):
            deep = [deep]
        self.assertTrue(same(deep, deep))


if __name__ == "__main__":
    unittest.main()
