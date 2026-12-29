"""Verify mechanical drift rebase and development-override validation."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "rebase_drift", Path(__file__).resolve().parents[1] / "scripts" / "rebase-drift.py"
)
rebase_drift = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rebase_drift)


class DriftRebaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.recipe = self.root / "recipe"
        (self.recipe / "patches").mkdir(parents=True)
        self.upstream = self.root / "upstream"
        self.create_repo(self.upstream)
        (self.upstream / "a.txt").write_text("l1\nl2\nl3\nl4\nl5\nl6\nl7\nl8\nl9\n", encoding="utf-8")
        (self.upstream / "b.txt").write_text("alpha\nbeta\n", encoding="utf-8")
        self.commit(self.upstream, "pinned base")
        self.pinned = self.git(self.upstream, "rev-parse", "HEAD")
        # Local patch: change one line in each file.
        (self.upstream / "a.txt").write_text("l1\nl2\nl3\nl4\nL5\nl6\nl7\nl8\nl9\n", encoding="utf-8")
        (self.upstream / "b.txt").write_text("alpha\nBETA\n", encoding="utf-8")
        delta = build.git(self.upstream, "diff", "--binary")
        self.git(self.upstream, "checkout", "--", ".")
        (self.recipe / "patches" / "herdr-fixture.patch").write_bytes(delta)
        self.plan = {
            "upstream": {"commit": self.pinned},
            "local_patches": [
                {
                    "file": "herdr-fixture.patch",
                    "sha256": hashlib.sha256(delta).hexdigest(),
                }
            ],
        }
        (self.recipe / "build.lock").write_text(json.dumps(self.plan), encoding="utf-8")

    def git(self, repo, *args):
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
            text=True,
        ).strip()

    def create_repo(self, path):
        path.mkdir(parents=True)
        self.git(path, "init", "-q", "--initial-branch=main")
        self.git(path, "config", "user.name", "Fixture")
        self.git(path, "config", "user.email", "fixture@example.invalid")

    def commit(self, repo, message):
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-qm", message)
        return self.git(repo, "rev-parse", "HEAD")

    def run_rebase(self, candidate):
        with (
            patch.object(rebase_drift, "ROOT", self.recipe),
            patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": "file"}),
        ):
            return rebase_drift.rebase(self.plan, candidate, self.upstream.as_uri())

    def test_clean_cherry_pick_writes_minimal_override(self):
        # Upstream changes context around the a.txt hunk only: the exact
        # release patch no longer applies there, b.txt still does.
        (self.upstream / "a.txt").write_text("l1\nL2\nl3\nl4\nl5\nl6\nl7\nl8\nl9\n", encoding="utf-8")
        candidate = self.commit(self.upstream, "candidate context change")
        result = self.run_rebase(candidate)
        self.assertTrue(result["overrides_changed"])
        self.assertEqual(
            result["overrides"],
            [{"file": "herdr-fixture.patch", "replaces": ["a.txt"]}],
        )
        lock = json.loads((self.recipe / "development.lock").read_text(encoding="utf-8"))
        self.assertEqual(lock["verified_on"], candidate)
        self.assertEqual(
            lock["overrides"][0]["release_sha256"],
            self.plan["local_patches"][0]["sha256"],
        )
        # Idempotent: a second run changes nothing.
        again = self.run_rebase(candidate)
        self.assertFalse(again["changed"])
        self.assertFalse(again["overrides_changed"])

    def test_conflicting_cherry_pick_writes_nothing(self):
        (self.upstream / "a.txt").write_text("l1\nl2\nl3\nl4\nupstream-l5\nl6\nl7\nl8\nl9\n", encoding="utf-8")
        candidate = self.commit(self.upstream, "candidate conflicts")
        with self.assertRaises(rebase_drift.Conflict):
            self.run_rebase(candidate)
        self.assertFalse((self.recipe / "development.lock").exists())

    def test_absorbed_patch_writes_empty_override(self):
        (self.upstream / "a.txt").write_text("l1\nl2\nl3\nl4\nL5\nl6\nl7\nl8\nl9\n", encoding="utf-8")
        (self.upstream / "b.txt").write_text("alpha\nBETA\n", encoding="utf-8")
        candidate = self.commit(self.upstream, "candidate absorbs patch")
        result = self.run_rebase(candidate)
        self.assertEqual(
            result["overrides"],
            [{"file": "herdr-fixture.patch", "replaces": ["a.txt", "b.txt"]}],
        )
        override = self.recipe / "patches" / "development" / "herdr-fixture.patch"
        self.assertEqual(override.read_bytes(), b"")


    def make_upstream_patch(self):
        # An upstream PR delta: a commit off the pinned base that is not
        # in it, replayed before the local patches (herdr PR shape).
        (self.upstream / "c.txt").write_text("pr\n", encoding="utf-8")
        commit = self.commit(self.upstream, "upstream pr delta")
        self.git(self.upstream, "reset", "-q", "--hard", self.pinned)
        self.plan["patches"] = [{"commit": commit, "pr": 1}]
        return commit

    def test_upstream_patch_replays_before_local_rebase(self):
        self.make_upstream_patch()
        (self.upstream / "a.txt").write_text("l1\nL2\nl3\nl4\nl5\nl6\nl7\nl8\nl9\n", encoding="utf-8")
        candidate = self.commit(self.upstream, "candidate context change")
        result = self.run_rebase(candidate)
        self.assertEqual(
            result["overrides"],
            [{"file": "herdr-fixture.patch", "replaces": ["a.txt"]}],
        )

    def test_absorbed_upstream_patch_is_a_conflict(self):
        self.make_upstream_patch()
        # Candidate already contains the PR delta: it no longer applies,
        # which is judgment territory, not a mechanical rebase.
        (self.upstream / "c.txt").write_text("pr\n", encoding="utf-8")
        candidate = self.commit(self.upstream, "candidate absorbs pr")
        with self.assertRaises(rebase_drift.Conflict):
            self.run_rebase(candidate)
        self.assertFalse((self.recipe / "development.lock").exists())


    def test_hand_override_replaying_clean_is_not_drift(self):
        # Cherry-pick conflicts (upstream rewrote the patched line), but
        # a reviewed hand override already replays on the candidate:
        # no drift, overrides unchanged.
        (self.upstream / "a.txt").write_text("l1\nl2\nl3\nl4\nupstream-l5\nl6\nl7\nl8\nl9\n", encoding="utf-8")
        candidate = self.commit(self.upstream, "candidate conflicts")
        (self.upstream / "a.txt").write_text("l1\nl2\nl3\nl4\nL5\nl6\nl7\nl8\nl9\n", encoding="utf-8")
        override = build.git(self.upstream, "diff", "--binary")
        self.git(self.upstream, "checkout", "--", ".")
        dev = self.recipe / "patches" / "development"
        dev.mkdir(parents=True)
        (dev / "herdr-fixture.patch").write_bytes(override)
        (self.recipe / "development.lock").write_text(
            json.dumps({
                "schema": 1,
                "verified_on": self.pinned,
                "overrides": [{
                    "file": "herdr-fixture.patch",
                    "sha256": hashlib.sha256(override).hexdigest(),
                    "release_sha256": self.plan["local_patches"][0]["sha256"],
                    "replaces": ["a.txt"],
                }],
            }),
            encoding="utf-8",
        )
        self.plan["patches"] = []
        result = self.run_rebase(candidate)
        self.assertFalse(result["overrides_changed"])
        self.assertEqual(
            result["overrides"],
            [{"file": "herdr-fixture.patch", "replaces": ["a.txt"]}],
        )
        lock = json.loads((self.recipe / "development.lock").read_text(encoding="utf-8"))
        self.assertEqual(lock["verified_on"], candidate)


    def write_hand_override(self, override, replaces):
        dev = self.recipe / "patches" / "development"
        dev.mkdir(parents=True, exist_ok=True)
        (dev / "herdr-fixture.patch").write_bytes(override)
        (self.recipe / "development.lock").write_text(
            json.dumps({
                "schema": 1,
                "verified_on": self.pinned,
                "overrides": [{
                    "file": "herdr-fixture.patch",
                    "sha256": hashlib.sha256(override).hexdigest(),
                    "release_sha256": self.plan["local_patches"][0]["sha256"],
                    "replaces": replaces,
                }],
            }),
            encoding="utf-8",
        )
        self.plan["patches"] = []

    def test_prune_existing_override_when_clean(self):
        self.write_hand_override(b"stale\n", ["a.txt"])
        (self.upstream / "c.txt").write_text("new\n", encoding="utf-8")
        candidate = self.commit(self.upstream, "candidate unrelated")
        result = self.run_rebase(candidate)
        self.assertEqual(result["overrides"], [])
        self.assertTrue(result["overrides_changed"])
        self.assertFalse(
            (self.recipe / "patches" / "development" / "herdr-fixture.patch").exists()
        )

    def test_failing_hand_override_is_a_conflict(self):
        (self.upstream / "a.txt").write_text("l1\nl2\nl3\nl4\nupstream-l5\nl6\nl7\nl8\nl9\n", encoding="utf-8")
        candidate = self.commit(self.upstream, "candidate conflicts")
        self.write_hand_override(b"not a patch\n", ["a.txt"])
        # Invalid override bytes are a recipe error, loud not drift.
        with self.assertRaises(rebase_drift.RebaseError):
            self.run_rebase(candidate)

    def test_hand_and_mechanical_overrides_compose(self):
        # Second local patch on c.txt; candidate conflicts the first
        # patch (hand override covers it) and moves context for the
        # second (mechanical override).
        (self.upstream / "c.txt").write_text("x1\nx2\nx3\nx4\nx5\nx6\nx7\nx8\nx9\n", encoding="utf-8")
        self.commit(self.upstream, "add c")
        self.pinned = self.git(self.upstream, "rev-parse", "HEAD")
        self.plan["upstream"]["commit"] = self.pinned
        (self.upstream / "c.txt").write_text("x1\nx2\nx3\nx4\nX5\nx6\nx7\nx8\nx9\n", encoding="utf-8")
        delta2 = build.git(self.upstream, "diff", "--binary")
        self.git(self.upstream, "checkout", "--", ".")
        (self.recipe / "patches" / "herdr-second.patch").write_bytes(delta2)
        self.plan["local_patches"].append(
            {"file": "herdr-second.patch", "sha256": hashlib.sha256(delta2).hexdigest()}
        )
        (self.upstream / "a.txt").write_text("l1\nl2\nl3\nl4\nupstream-l5\nl6\nl7\nl8\nl9\n", encoding="utf-8")
        (self.upstream / "c.txt").write_text("x1\nX2\nx3\nx4\nx5\nx6\nx7\nx8\nx9\n", encoding="utf-8")
        candidate = self.commit(self.upstream, "candidate drift")
        (self.upstream / "a.txt").write_text("l1\nl2\nl3\nl4\nL5\nl6\nl7\nl8\nl9\n", encoding="utf-8")
        override = build.git(self.upstream, "diff", "--binary", "--", "a.txt")
        self.git(self.upstream, "checkout", "--", ".")
        self.write_hand_override(override, ["a.txt"])
        result = self.run_rebase(candidate)
        self.assertEqual(
            result["overrides"],
            [
                {"file": "herdr-fixture.patch", "replaces": ["a.txt"]},
                {"file": "herdr-second.patch", "replaces": ["c.txt"]},
            ],
        )

    def test_clean_replay_needs_no_override(self):
        (self.upstream / "c.txt").write_text("new\n", encoding="utf-8")
        candidate = self.commit(self.upstream, "candidate unrelated")
        result = self.run_rebase(candidate)
        self.assertEqual(result["overrides"], [])
        lock = json.loads((self.recipe / "development.lock").read_text(encoding="utf-8"))
        self.assertEqual(lock["overrides"], [])
        self.assertEqual(lock["verified_on"], candidate)


class DevelopmentOverrideValidationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "patches" / "development").mkdir(parents=True)
        self.plan = {
            "local_patches": [{"file": "herdr-fixture.patch", "sha256": "a" * 64}]
        }

    def write_lock(self, overrides):
        (self.root / "development.lock").write_text(
            json.dumps(
                {"schema": 1, "verified_on": "b" * 40, "overrides": overrides}
            ),
            encoding="utf-8",
        )

    def overrides(self):
        with patch.object(build, "ROOT", self.root):
            return build.development_overrides(self.plan)

    def test_missing_lock_means_no_overrides(self):
        self.assertEqual(self.overrides(), {})

    def test_stale_release_tie_is_rejected(self):
        delta = b"fixture\n"
        (self.root / "patches" / "development" / "herdr-fixture.patch").write_bytes(delta)
        self.write_lock(
            [
                {
                    "file": "herdr-fixture.patch",
                    "sha256": hashlib.sha256(delta).hexdigest(),
                    "release_sha256": "c" * 64,
                    "replaces": ["a.txt"],
                }
            ]
        )
        with self.assertRaisesRegex(build.BuildError, "release patch no longer matches"):
            self.overrides()

    def test_empty_override_is_accepted(self):
        (self.root / "patches" / "development" / "herdr-fixture.patch").write_bytes(b"")
        self.write_lock(
            [
                {
                    "file": "herdr-fixture.patch",
                    "sha256": hashlib.sha256(b"").hexdigest(),
                    "release_sha256": "a" * 64,
                    "replaces": ["a.txt"],
                }
            ]
        )
        result = self.overrides()
        self.assertEqual(result["herdr-fixture.patch"].delta, b"")
        self.assertEqual(build.patch_paths(self.root, b""), set())


if __name__ == "__main__":
    unittest.main()
