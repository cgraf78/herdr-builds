"""Exercise replay and release verification using real temporary Git objects."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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
        self.plan["upstream"]["commit"] = base
        self.plan["patches"] = [{"commit": first, "pr": 5457}, {"commit": second, "pr": 5457}]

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

    def test_existing_destination_is_not_touched(self):
        with self.assertRaises(build.BuildError):
            build.prepare(self.plan, self.repo, self.repo.as_uri())
        self.assertEqual((self.repo / "fixture").read_text(), "three\n")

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


if __name__ == "__main__":
    unittest.main()
