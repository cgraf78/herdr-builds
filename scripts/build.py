#!/usr/bin/env python3
"""Replay a reviewed upstream source plan and verify its packaged release."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = "https://github.com/herdrdev/herdr.git"
TARGETS = {
    "linux-x86_64": ("x86_64-unknown-linux-musl", "ubuntu-24.04"),
    "linux-aarch64": ("aarch64-unknown-linux-musl", "ubuntu-24.04-arm"),
    "macos-x86_64": ("x86_64-apple-darwin", "macos-15-intel"),
    "macos-aarch64": ("aarch64-apple-darwin", "macos-15"),
}
SHA = re.compile(r"[a-f0-9]{40}")
SHA256 = re.compile(r"[a-f0-9]{64}")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
PUBLISHER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
LOCAL_PATCH = re.compile(r"herdr-[a-z0-9]+(?:-[a-z0-9]+)*\.patch")
GIT_PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
CANDIDATE_DRIFT = 3


class BuildError(Exception):
    """Expected failure in source or artifact validation."""


class GitFailure(BuildError):
    """A Git command failed with an observable exit status."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class ReplayConflict(BuildError):
    """A reviewed delta did not apply to the checked-out tree."""


@dataclass(frozen=True)
class DevelopmentOverride:
    """Replacement hunks for a reviewed subset of an existing release patch."""

    paths: tuple[str, ...]
    delta: bytes


def load_plan(path: Path) -> dict:
    """Read the one reviewed build recipe without accepting moving refs."""
    plan = json.loads(path.read_text(encoding="utf-8"))
    if plan["schema"] != 1:
        raise BuildError("unsupported build.lock schema")
    for key in ("version", "rust", "zig"):
        if not VERSION.fullmatch(plan[key]):
            raise BuildError(f"invalid {key} pin")
    if not PUBLISHER.fullmatch(plan["publisher"]):
        raise BuildError("publisher must be one GitHub-owner label component")
    if "display_patch_sha256" in plan:
        raise BuildError("move the display patch digest to local_patches")
    local_patches = plan.get("local_patches", [])
    seen = set()
    if not isinstance(local_patches, list):
        raise BuildError("local_patches must be an ordered list")
    for patch in local_patches:
        if (
            not isinstance(patch, dict)
            or patch.keys() != {"file", "sha256"}
            or not isinstance(patch["file"], str)
            or not LOCAL_PATCH.fullmatch(patch["file"])
            or not isinstance(patch["sha256"], str)
            or not SHA256.fullmatch(patch["sha256"])
        ):
            raise BuildError("local patches need a patch filename and full SHA-256")
        if patch["file"] in seen:
            raise BuildError(f"repeated local patch: {patch['file']}")
        seen.add(patch["file"])
    version = plan["version"]
    if plan["upstream"]["tag"] != f"v{version}" or not re.fullmatch(
        rf"v{re.escape(version)}-[a-z0-9]+(?:[.-][a-z0-9]+)*", plan["release"]
    ):
        raise BuildError("release tag and upstream version do not agree")
    commits = [plan["upstream"]["commit"], *(patch["commit"] for patch in plan["patches"])]
    if len(commits) != len(set(commits)) or any(not SHA.fullmatch(oid) for oid in commits):
        raise BuildError("source and patch pins must be distinct full Git commit IDs")
    for patch in plan["patches"]:
        if "pr" in patch and (type(patch["pr"]) is not int or patch["pr"] < 1):
            raise BuildError("upstream PR metadata must be a positive integer")
    return plan


def version_stamp(plan: dict) -> dict[str, str]:
    """Derive the display metadata without changing the upstream Cargo version."""
    version = plan["version"]
    revision = plan["release"].removeprefix(f"v{version}-")
    label = f"{plan['publisher']}.{revision}"
    return {"build_label": label, "reported_version": f"{version}+{label}"}


def git(cwd: Path, *args: str, stdin: bytes | None = None) -> bytes:
    """Run Git in the invocation's scratch checkout without hooks or custom diff drivers."""
    command = ["git", "-C", str(cwd), "-c", "core.hooksPath=/dev/null", *args]
    result = subprocess.run(command, input=stdin, capture_output=True, check=False, timeout=300)
    if result.returncode:
        details = result.stderr.decode(errors="replace").strip()
        raise GitFailure(f"git {args[0]} failed: {details}", result.returncode)
    return result.stdout


def require_tag(repo: Path, remote: str, ref: str, expected: str) -> None:
    """Verify the remote tag, peeling it when it is an annotated Git tag."""
    peeled = f"{ref}^{{}}"
    rows = git(repo, "ls-remote", "--exit-code", remote, ref, peeled).decode().splitlines()
    refs = {name: oid for oid, name in (row.split("\t", 1) for row in rows)}
    if refs.get(peeled, refs.get(ref)) != expected:
        raise BuildError(f"remote {ref} is not at the verified recipe commit {expected}")


def apply_delta(src: Path, delta: bytes, label: str, *, exclude: tuple[str, ...] = ()) -> None:
    """Separate non-applicability from fatal Git or publication errors."""
    args = ("--index", "--whitespace=nowarn", *(f"--exclude={path}" for path in exclude), "-")
    try:
        git(src, "apply", "--check", *args, stdin=delta)
    except GitFailure as error:
        if error.status == 1:
            raise ReplayConflict(f"{label} cannot be replayed: {error}") from error
        raise
    git(src, "apply", *args, stdin=delta)


def read_patch(path: Path, sha256: str) -> bytes:
    """Read a regular patch and require every byte to match its recipe."""
    if path.is_symlink() or not path.is_file():
        raise BuildError(f"missing regular local patch: {path.name}")
    delta = path.read_bytes()
    if hashlib.sha256(delta).hexdigest() != sha256:
        raise BuildError(f"local patch {path.name} does not match the locked SHA-256")
    return delta


def development_overrides(plan: dict) -> dict[str, DevelopmentOverride]:
    """Read optional compatibility hunks that are never part of a release plan."""
    path = ROOT / "development.lock"
    if not path.exists() and not path.is_symlink():
        return {}
    if path.is_symlink() or not path.is_file():
        raise BuildError("development.lock must be a regular file")
    lock = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(lock, dict)
        or lock.keys() != {"schema", "verified_on", "overrides"}
        or lock["schema"] != 1
        or not isinstance(lock["verified_on"], str)
        or not SHA.fullmatch(lock["verified_on"])
        or not isinstance(lock["overrides"], list)
    ):
        raise BuildError("invalid development.lock schema")
    release_patches = {patch["file"]: patch["sha256"] for patch in plan.get("local_patches", [])}
    overrides = {}
    for entry in lock["overrides"]:
        if (
            not isinstance(entry, dict)
            or entry.keys() != {"file", "sha256", "release_sha256", "replaces"}
            or not isinstance(entry["file"], str)
            or entry["file"] not in release_patches
            or entry["file"] in overrides
            or not isinstance(entry["sha256"], str)
            or not SHA256.fullmatch(entry["sha256"])
            or not isinstance(entry["replaces"], list)
            or not entry["replaces"]
        ):
            raise BuildError("invalid development patch override")
        name = entry["file"]
        if entry["release_sha256"] != release_patches[name]:
            raise BuildError(f"development override for {name}: release patch no longer matches")
        paths = entry["replaces"]
        if any(
            not isinstance(value, str)
            or not GIT_PATH.fullmatch(value)
            or {".", ".."}.intersection(value.split("/"))
            for value in paths
        ) or len(paths) != len(set(paths)):
            raise BuildError(f"development override for {name} needs unique literal Git paths")
        delta = read_patch(ROOT / "patches" / "development" / name, entry["sha256"])
        overrides[name] = DevelopmentOverride(tuple(paths), delta)
    return overrides


def patch_paths(src: Path, delta: bytes) -> set[str]:
    """Read the destinations in Git's NUL-terminated patch summary."""
    if not delta:
        # An empty override means upstream now supplies the replaced
        # paths' behavior; it edits nothing itself.
        return set()
    output = git(src, "apply", "--numstat", "-z", "-", stdin=delta)
    paths = set()
    for record in output.rstrip(b"\0").split(b"\0"):
        fields = record.split(b"\t", 2)
        if len(fields) != 3 or not fields[2]:
            raise BuildError("development overrides require ordinary Git patch paths")
        paths.add(fields[2].decode("utf-8"))
    return paths


def prepare(plan: dict, dest: Path, remote: str = UPSTREAM, base: str | None = None) -> str:
    """Replay reviewed upstream deltas, then the exact locked local patches."""
    host_base = plan["upstream"]["commit"] if base is None else base
    if not SHA.fullmatch(host_base):
        raise BuildError("candidate base must be a full Git commit ID")
    if dest.exists() or dest.is_symlink():
        raise BuildError(f"source destination already exists: {dest}")
    local_deltas = []
    for patch in plan.get("local_patches", []):
        name = patch["file"]
        local_deltas.append((name, read_patch(ROOT / "patches" / name, patch["sha256"])))
    overrides = development_overrides(plan) if base is not None else {}
    patches = [patch["commit"] for patch in plan["patches"]]
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="herdr-source-", dir=dest.parent) as temporary:
        src = Path(temporary) / "src"
        src.mkdir()
        git(src, "init", "-q", "--template=")
        # The immediate parent is needed to extract each patch's exact delta.
        git(src, "fetch", "--no-tags", "--depth=2", remote, host_base, *patches)
        git(src, "checkout", "-q", "--detach", host_base)
        for patch in patches:
            parents = git(src, "show", "-s", "--format=%P", patch).decode().split()
            if len(parents) != 1:
                raise BuildError(f"patch {patch} must have exactly one parent")
            delta = git(
                src, "diff", "--binary", "--no-ext-diff", "--no-textconv", parents[0], patch
            )
            apply_delta(src, delta, f"patch {patch} on {host_base}")
        for name, delta in local_deltas:
            label = f"local patch {name} on {host_base}"
            if override := overrides.get(name):
                replaced = set(override.paths)
                if not replaced <= patch_paths(src, delta):
                    raise BuildError(
                        f"development override for {name} lists unpatched release paths"
                    )
                if not patch_paths(src, override.delta) <= replaced:
                    raise BuildError(
                        f"development override for {name} has edits outside its replacement paths"
                    )
                apply_delta(src, delta, label, exclude=override.paths)
                before = git(src, "write-tree").decode().strip()
                if override.delta:
                    apply_delta(
                        src, override.delta, f"development override for {name} on {host_base}"
                    )
                # The patch summary only shows the destination of a rename.
                # Inspect the staged delta without rename detection so a
                # replacement cannot also delete an unlisted source file.
                changed = git(src, "diff", "--cached", "--name-only", "--no-renames", "-z", before)
                if not set(changed.decode().split("\0")[:-1]) <= replaced:
                    raise BuildError(
                        f"development override for {name} has edits outside its replacement paths"
                    )
            else:
                apply_delta(src, delta, label)
        if base is None:
            cargo = tomllib.loads((src / "Cargo.toml").read_text(encoding="utf-8"))
            if cargo["package"]["version"] != plan["version"]:
                raise BuildError("resolved source does not report the locked Cargo version")
        tree = git(src, "write-tree").decode().strip()
        src.rename(dest)
    return tree


def digest(path: Path) -> str:
    """Hash exact binary bytes without loading a complete binary into memory."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path: Path, value: dict) -> None:
    """Write a stable machine-readable artifact."""
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def record(src: Path, dist: Path, platform: str) -> None:
    """Record what this platform built for independent release verification."""
    binary = dist / f"herdr-{platform}"
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise BuildError(f"missing executable: {binary}")
    write_json(
        dist / f"metadata-{platform}.json",
        {
            "sha256": digest(binary),
            "tree": git(src, "write-tree").decode().strip(),
        },
    )


def manifest(plan: dict, dist: Path) -> None:
    """Require four verified binaries built from the same patched source tree."""
    assets = []
    trees = set()
    for platform, (target, _) in TARGETS.items():
        name = f"herdr-{platform}"
        data = json.loads((dist / f"metadata-{platform}.json").read_text(encoding="utf-8"))
        if not SHA.fullmatch(data["tree"]):
            raise BuildError(f"invalid source tree for {platform}")
        sha256 = digest(dist / name)
        if sha256 != data["sha256"]:
            raise BuildError(f"uploaded binary does not match its job checksum: {name}")
        trees.add(data["tree"])
        assets.append(
            {
                "platform": platform,
                "target": target,
                "name": name,
                "sha256": sha256,
                "version": plan["version"],
            }
        )
    if len(trees) != 1:
        raise BuildError("platform builds used different patched source trees")
    write_json(
        dist / "snapshot.lock",
        {**plan, **version_stamp(plan), "tree": trees.pop(), "assets": assets},
    )
    (dist / "SHA256SUMS").write_text(
        "".join(f"{row['sha256']}  {row['name']}\n" for row in assets), encoding="utf-8"
    )


def verify_upload(plan: dict, dist: Path, release: dict, *, published: bool = False) -> None:
    """Reject a release whose inventory or server-side checksums differ.

    A draft must match this exact package set byte for byte. A published
    release is verified by inventory and well-formed digests only:
    rebuilt binaries need not be byte-identical, so digest equality with
    a rebuild would false-fail an idempotent re-run. The stage workflow
    separately compares the published snapshot.lock recipe to the plan.
    """
    if (
        release["isDraft"] is not (not published)
        or release["isPrerelease"] is not True
        or release["tagName"] != plan["release"]
    ):
        state = "published" if published else "unpublished"
        raise BuildError(f"expected the reviewed release tag to be an {state} prerelease")
    names = [
        *(f"herdr-{platform}" for platform in TARGETS),
        "snapshot.lock",
        "SHA256SUMS",
        "LICENSES.tar.gz",
    ]
    actual = {row["name"]: row["digest"] for row in release["assets"]}
    if len(release["assets"]) != len(names) or set(actual) != set(names):
        raise BuildError("release assets differ from the verified package set inventory")
    if published:
        if release.get("isImmutable") is not True:
            raise BuildError("published release is not immutable")
        if any(
            not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
            for digest in actual.values()
        ):
            raise BuildError("published release asset digests are malformed")
        return
    expected = {name: f"sha256:{digest(dist / name)}" for name in names}
    if actual != expected:
        raise BuildError("draft release assets differ from the verified local package set")

def main() -> int:
    """Expose the same assembly and verification commands to CI and local builds."""
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="command", required=True)
    cmds.add_parser("plan")
    cmds.add_parser("check-tag")
    prep = cmds.add_parser("prepare")
    prep.add_argument("dest", type=Path)
    prep.add_argument("--candidate-base")
    metadata = cmds.add_parser("record")
    metadata.add_argument("src", type=Path)
    metadata.add_argument("dist", type=Path)
    metadata.add_argument("platform", choices=TARGETS)
    verify = cmds.add_parser("manifest")
    verify.add_argument("dist", type=Path)
    upload = cmds.add_parser("verify-upload")
    upload.add_argument("dist", type=Path)
    upload.add_argument("release", type=Path)
    upload.add_argument("--published", action="store_true")
    args = parser.parse_args()
    try:
        plan = load_plan(ROOT / "build.lock")
        if args.command == "plan":
            matrix = [
                {"platform": name, "target": target, "runner": runner}
                for name, (target, runner) in TARGETS.items()
            ]
            print(json.dumps({**plan, **version_stamp(plan), "matrix": {"include": matrix}}))
        elif args.command == "check-tag":
            head = git(ROOT, "rev-parse", "HEAD").decode().strip()
            require_tag(ROOT, "origin", f"refs/tags/{plan['release']}", head)
        elif args.command == "prepare":
            print(prepare(plan, args.dest.absolute(), base=args.candidate_base))
        elif args.command == "record":
            record(args.src, args.dist, args.platform)
        elif args.command == "manifest":
            manifest(plan, args.dist)
        else:
            release = json.loads(args.release.read_text(encoding="utf-8"))
            verify_upload(plan, args.dist, release, published=args.published)
    except ReplayConflict as error:
        print(f"herdr-builds: {error}", file=sys.stderr)
        return CANDIDATE_DRIFT if args.command == "prepare" and args.candidate_base else 1
    except (
        BuildError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.TimeoutExpired,
    ) as error:
        print(f"herdr-builds: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
