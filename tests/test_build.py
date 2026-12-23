"""Exercise replay and release verification using real temporary Git objects."""

import contextlib
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build  # noqa: E402


class BuildTests(unittest.TestCase):
    """Keep the downstream build exact and reject partial or changed assets."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "upstream"
        self.repo.mkdir()
        self.git("init", "-q", "--initial-branch=main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.repo / "Cargo.toml").write_text('[package]\nversion = "0.9.5"\n')
        base = self.commit("one\n")
        first = self.commit("two\n")
        second = self.commit("three\n")
        self.plan = build.load_plan(Path(__file__).resolve().parents[1] / "build.lock")
        # Pin the fixture baseline so the suite passes on a candidate
        # branch whose build.lock already carries the next upstream pin.
        self.plan["version"] = "0.9.5"
        self.plan["upstream"] = {"tag": "v0.9.5", "commit": base}
        self.plan["patches"] = [{"commit": first, "pr": 5457}, {"commit": second, "pr": 5457}]
        self.plan["local_patches"] = []
        self.plan["publisher"] = "cgraf78"
        self.plan["release"] = "v0.9.5-pr5457.2"

    def git(self, *args):
        # This scratch fixture deliberately contains no compilable Cargo project.
        command = ["git", "-C", self.repo, "-c", "core.hooksPath=/dev/null", *args]
        return subprocess.check_output(command, text=True).strip()

    def commit(self, contents):
        (self.repo / "fixture").write_text(contents)
        self.git("add", ".")
        self.git("commit", "-qm", contents.strip())
        return self.git("rev-parse", "HEAD")

    def test_exact_ordered_replay(self):
        dest = self.root / "prepared"
        tree = build.prepare(self.plan, dest, self.repo.as_uri())
        self.assertEqual((dest / "fixture").read_text(), "three\n")
        self.assertEqual(tree, self.git("rev-parse", "HEAD^{tree}"))

    def test_replay_conflict_does_not_publish(self):
        self.plan["patches"].reverse()
        dest = self.root / "prepared"
        with self.assertRaises(build.BuildError):
            build.prepare(self.plan, dest, self.repo.as_uri())
        self.assertFalse(dest.exists())

    def test_empty_candidate_base_does_not_replay_as_release(self):
        dest = self.root / "prepared"
        with self.assertRaisesRegex(build.BuildError, "candidate base must be a full Git commit"):
            build.prepare(self.plan, dest, self.repo.as_uri(), base="")
        self.assertFalse(dest.exists())

    def test_candidate_conflict_is_distinct_from_fetch_failure(self):
        dest = self.root / "prepared"
        candidate = self.commit("unrelated change\n")
        with patch.object(build, "ROOT", self.root), self.assertRaises(build.ReplayConflict):
            build.prepare(self.plan, dest, self.repo.as_uri(), base=candidate)
        self.assertFalse(dest.exists())
        with patch.object(build, "ROOT", self.root), self.assertRaises(build.GitFailure) as failure:
            build.prepare(self.plan, dest, self.repo.as_uri(), base="f" * 40)
        self.assertNotIsInstance(failure.exception, build.ReplayConflict)
        self.assertFalse(dest.exists())

    def test_prepare_cli_reserves_drift_status_for_candidate_conflicts(self):
        cases = [
            ([], build.ReplayConflict("conflict"), 1),
            (["--candidate-base", "a" * 40], build.ReplayConflict("conflict"), 3),
            (["--candidate-base", "a" * 40], build.GitFailure("fetch failed", 1), 1),
        ]
        for options, error, expected in cases:
            with (
                self.subTest(options=options, error=error),
                patch.object(sys, "argv", ["build.py", "prepare", "source", *options]),
                patch.object(build, "prepare", side_effect=error),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(build.main(), expected)

    def test_malformed_delta_is_not_a_replay_conflict(self):
        with self.assertRaises(build.GitFailure) as failure:
            build.apply_delta(self.repo, b"not a git patch\n", "invalid fixture")
        self.assertEqual(failure.exception.status, 128)

    def test_existing_destination_is_not_touched(self):
        with self.assertRaises(build.BuildError):
            build.prepare(self.plan, self.repo, self.repo.as_uri())
        self.assertEqual((self.repo / "fixture").read_text(), "three\n")

    def local_patch(self, name, contents):
        before = self.git("rev-parse", "HEAD")
        after = self.commit(contents)
        patch_file = self.root / "patches" / name
        patch_file.parent.mkdir(exist_ok=True)
        patch_file.write_bytes(build.git(self.repo, "diff", "--binary", before, after))
        self.plan["local_patches"].append({"file": name, "sha256": build.digest(patch_file)})
        return patch_file

    def test_local_patches_replay_in_order_after_upstream_patches(self):
        self.local_patch("herdr-build-label.patch", "branded\n")
        self.local_patch("herdr-command-copy.patch", "copy\n")
        dest = self.root / "prepared"
        with patch.object(build, "ROOT", self.root):
            tree = build.prepare(self.plan, dest, self.repo.as_uri())
        self.assertEqual((dest / "fixture").read_text(), "copy\n")
        self.assertEqual(tree, self.git("rev-parse", "HEAD^{tree}"))

    def development_fixture(self):
        """One common change and one hunk made obsolete on development HEAD."""
        self.plan["upstream"]["commit"] = self.plan["patches"][-1]["commit"]
        self.plan["patches"] = []
        (self.repo / "shared").write_text("shared feature\n")
        stable = self.local_patch("herdr-copy.patch", "release copy\n")
        self.git("checkout", "--detach", self.plan["upstream"]["commit"])
        candidate = self.commit("new upstream context\n")
        after = self.commit("development copy\n")
        override = self.root / "patches/development" / stable.name
        override.parent.mkdir()
        override.write_bytes(build.git(self.repo, "diff", "--binary", candidate, after))
        recipe = {
            "schema": 1,
            "verified_on": candidate,
            "overrides": [
                {
                    "file": stable.name,
                    "sha256": build.digest(override),
                    "release_sha256": build.digest(stable),
                    "replaces": ["fixture"],
                }
            ],
        }
        return candidate, override, recipe

    def test_development_override_retains_shared_hunks_and_release_tree(self):
        candidate, _, recipe = self.development_fixture()
        (self.root / "development.lock").write_text(json.dumps(recipe))
        with patch.object(build, "ROOT", self.root):
            build.prepare(self.plan, self.root / "pinned", self.repo.as_uri())
            build.prepare(self.plan, self.root / "candidate", self.repo.as_uri(), base=candidate)
        self.assertEqual((self.root / "pinned/fixture").read_text(), "release copy\n")
        self.assertEqual((self.root / "candidate/fixture").read_text(), "development copy\n")
        self.assertEqual((self.root / "candidate/shared").read_text(), "shared feature\n")

    def test_release_never_reads_development_metadata(self):
        self.development_fixture()
        (self.root / "development.lock").write_text("invalid")
        dest = self.root / "prepared"
        with patch.object(build, "ROOT", self.root):
            build.prepare(self.plan, dest, self.repo.as_uri())
        self.assertEqual((dest / "fixture").read_text(), "release copy\n")

    def test_development_override_cannot_replace_unrelated_paths(self):
        candidate, _, recipe = self.development_fixture()
        recipe["overrides"][0]["replaces"] = ["shared"]
        (self.root / "development.lock").write_text(json.dumps(recipe))
        dest = self.root / "prepared"
        with (
            patch.object(build, "ROOT", self.root),
            self.assertRaisesRegex(build.BuildError, "outside its replacement paths"),
        ):
            build.prepare(self.plan, dest, self.repo.as_uri(), base=candidate)
        self.assertFalse(dest.exists())

    def test_development_override_rejects_changed_patch(self):
        candidate, override, recipe = self.development_fixture()
        override.write_bytes(override.read_bytes() + b"\n")
        (self.root / "development.lock").write_text(json.dumps(recipe))
        with (
            patch.object(build, "ROOT", self.root),
            self.assertRaisesRegex(build.BuildError, "does not match the locked SHA-256"),
        ):
            build.prepare(self.plan, self.root / "prepared", self.repo.as_uri(), base=candidate)

    def test_development_override_rename_cannot_delete_an_unlisted_source(self):
        _, override, recipe = self.development_fixture()
        # Git's apply --numstat reports only the destination for a rename.
        # The index reveals that this delta also deletes the source.
        override.write_text(
            "diff --git a/fixture b/shared\nsimilarity index 100%\n"
            "rename from fixture\nrename to shared\n"
        )
        candidate = self.plan["upstream"]["commit"]
        recipe["verified_on"] = candidate
        recipe["overrides"][0].update(replaces=["shared"], sha256=build.digest(override))
        (self.root / "development.lock").write_text(json.dumps(recipe))
        dest = self.root / "prepared"
        with (
            patch.object(build, "ROOT", self.root),
            self.assertRaisesRegex(build.BuildError, "outside its replacement paths"),
        ):
            build.prepare(self.plan, dest, self.repo.as_uri(), base=candidate)
        self.assertFalse(dest.exists())

    def test_development_override_rejects_changed_release_patch(self):
        candidate, _, recipe = self.development_fixture()
        recipe["overrides"][0]["release_sha256"] = "0" * 64
        (self.root / "development.lock").write_text(json.dumps(recipe))
        with (
            patch.object(build, "ROOT", self.root),
            self.assertRaisesRegex(build.BuildError, "release patch no longer matches"),
        ):
            build.prepare(self.plan, self.root / "prepared", self.repo.as_uri(), base=candidate)

    def test_tampered_local_patch_does_not_publish(self):
        self.local_patch("herdr-build-label.patch", "branded\n")
        patch_file = self.local_patch("herdr-command-copy.patch", "copy\n")
        patch_file.write_bytes(patch_file.read_bytes() + b"\n")
        dest = self.root / "prepared"
        with patch.object(build, "ROOT", self.root), self.assertRaises(build.BuildError):
            build.prepare(self.plan, dest, self.repo.as_uri())
        self.assertFalse(dest.exists())

    def test_local_conflict_does_not_publish_partial_source(self):
        self.local_patch("herdr-build-label.patch", "branded\n")
        self.local_patch("herdr-command-copy.patch", "copy\n")
        self.plan["local_patches"].reverse()
        dest = self.root / "prepared"
        with patch.object(build, "ROOT", self.root), self.assertRaises(build.BuildError):
            build.prepare(self.plan, dest, self.repo.as_uri())
        self.assertFalse(dest.exists())

    def test_symlink_cannot_supply_local_patch(self):
        patch_file = self.local_patch("herdr-build-label.patch", "branded\n")
        outside = self.root / "outside.patch"
        patch_file.rename(outside)
        patch_file.symlink_to(outside)
        dest = self.root / "prepared"
        with patch.object(build, "ROOT", self.root), self.assertRaises(build.BuildError):
            build.prepare(self.plan, dest, self.repo.as_uri())
        self.assertFalse(dest.exists())

    def test_local_patches_cannot_escape_patch_directory(self):
        recipe = self.root / "bad.lock"
        self.plan["local_patches"] = [{"file": "../herdr-copy.patch", "sha256": "a" * 64}]
        recipe.write_text(json.dumps(self.plan))
        with self.assertRaises(build.BuildError):
            build.load_plan(recipe)

    def test_local_patch_filenames_must_be_unique(self):
        recipe = self.root / "bad.lock"
        delta = {"file": "herdr-copy.patch", "sha256": "a" * 64}
        self.plan["local_patches"] = [delta, delta]
        recipe.write_text(json.dumps(self.plan))
        with self.assertRaises(build.BuildError):
            build.load_plan(recipe)

    def test_publisher_must_be_one_label_component(self):
        recipe = self.root / "bad.lock"
        recipe.write_text(json.dumps({**self.plan, "publisher": "bad.owner"}))
        with self.assertRaises(build.BuildError):
            build.load_plan(recipe)

    def test_reject_unpinned_patch(self):
        path = self.root / "bad.lock"
        self.plan["patches"][0]["commit"] = "refs/pull/5457/head"
        path.write_text(json.dumps(self.plan))
        with self.assertRaises(build.BuildError):
            build.load_plan(path)

    def test_tag_is_bound_to_the_verified_commit(self):
        name = self.plan["release"]
        self.git("tag", "-am", "release fixture", name)
        ref = f"refs/tags/{name}"
        build.require_tag(self.repo, self.repo.as_uri(), ref, self.git("rev-parse", "HEAD"))
        with self.assertRaises(build.BuildError):
            build.require_tag(self.repo, self.repo.as_uri(), ref, self.plan["upstream"]["commit"])

    def stage(self):
        dist = self.root / "dist"
        dist.mkdir()
        for platform in build.TARGETS:
            name = f"herdr-{platform}"
            body = name.encode()
            (dist / name).write_bytes(body)
            digest = hashlib.sha256(body).hexdigest()
            (dist / f"metadata-{platform}.json").write_text(
                json.dumps(
                    {
                        "sha256": digest,
                        "tree": self.git("rev-parse", "HEAD^{tree}"),
                    }
                )
            )
        return dist

    def test_manifest_verifies_four_distinct_binary_assets(self):
        dist = self.stage()
        build.manifest(self.plan, dist)
        proof = json.loads((dist / "snapshot.lock").read_text())
        self.assertEqual(len(proof["assets"]), 4)
        self.assertEqual(proof["upstream"], self.plan["upstream"])
        self.assertEqual(proof["version"], "0.9.5")
        self.assertEqual(proof["reported_version"], "0.9.5+cgraf78.pr5457.2")
        self.assertEqual(len((dist / "SHA256SUMS").read_text().splitlines()), 4)

    def test_tampered_asset_does_not_generate_manifest(self):
        dist = self.stage()
        (dist / "herdr-linux-x86_64").write_bytes(b"changed")
        with self.assertRaises(build.BuildError):
            build.manifest(self.plan, dist)
        self.assertFalse((dist / "snapshot.lock").exists())

    def test_require_exact_draft_asset_digests(self):
        dist = self.stage()
        build.manifest(self.plan, dist)
        (dist / "LICENSES.tar.gz").write_bytes(b"notices")
        filenames = [
            *(f"herdr-{p}" for p in build.TARGETS),
            "snapshot.lock",
            "SHA256SUMS",
            "LICENSES.tar.gz",
        ]
        release = {
            "isDraft": True,
            "isPrerelease": True,
            "tagName": self.plan["release"],
            "assets": [
                {"name": name, "digest": "sha256:" + build.digest(dist / name)}
                for name in filenames
            ],
        }
        build.verify_upload(self.plan, dist, release)
        release["isPrerelease"] = False
        with self.assertRaises(build.BuildError):
            build.verify_upload(self.plan, dist, release)
        release["isPrerelease"] = True
        release["assets"][0]["digest"] = "sha256:" + "a" * 64
        with self.assertRaises(build.BuildError):
            build.verify_upload(self.plan, dist, release)
        release["assets"][0]["digest"] = "sha256:" + build.digest(
            dist / release["assets"][0]["name"]
        )
        with self.assertRaises(build.BuildError):
            build.verify_upload(self.plan, dist, release, published=True)
        release["isDraft"] = False
        with self.assertRaises(build.BuildError):
            build.verify_upload(self.plan, dist, release, published=True)
        release["isImmutable"] = True
        build.verify_upload(self.plan, dist, release, published=True)


if __name__ == "__main__":
    unittest.main()
