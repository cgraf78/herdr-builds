#!/usr/bin/env python3
"""Rebase local patches onto an upstream candidate base as overrides.

When the Upstream health workflow finds patch drift on development HEAD,
this script attempts the mechanical rebase itself: it builds one commit
per local patch on the pinned upstream base, cherry-picks those commits
onto the candidate base, and records the result as development overrides
(development.lock plus patches/development/), leaving the exact release
patches and build.lock untouched. A patch that still applies cleanly in
sequence needs no override; a patch whose cherry-pick conflicts, touches
paths outside the release patch, or was absorbed upstream is a true
conflict that needs judgment.

Exit codes: 0 = override files written (possibly unchanged), 3 = true
conflict, no repository files modified, 1 = any other failure. The
health workflow turns exit 3 into the standing drift advisory; Argus
then resolves the conflict with judgment. Nothing here moves a release
pin or publishes anything.
"""

import argparse
import importlib.util
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = "https://github.com/herdrdev/herdr.git"
SHA = re.compile(r"[a-f0-9]{40}")
CONFLICT = 3


class RebaseError(Exception):
    """A failure that is not a patch conflict."""


class Conflict(Exception):
    """The mechanical rebase cannot resolve this drift."""


def git(cwd: Path, *args: str, stdin: bytes | None = None, check: bool = True):
    command = [
        "git",
        "-C",
        str(cwd),
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "user.name=drift-rebase",
        "-c",
        "user.email=drift-rebase@localhost",
        *args,
    ]
    result = subprocess.run(command, input=stdin, capture_output=True, check=False, timeout=300)
    if check and result.returncode:
        details = result.stderr.decode(errors="replace").strip()
        raise RebaseError(f"git {args[0]} failed: {details}")
    return result


def out(cwd: Path, *args: str, stdin: bytes | None = None) -> bytes:
    return git(cwd, *args, stdin=stdin).stdout


def applies(src: Path, delta: bytes, *extra: str) -> bool:
    result = git(
        src, "apply", "--check", "--index", "--whitespace=nowarn", *extra, "-",
        stdin=delta, check=False,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    details = result.stderr.decode(errors="replace").strip()
    raise RebaseError(f"git apply --check failed: {details}")


def apply(src: Path, delta: bytes, *extra: str) -> None:
    git(src, "apply", "--index", "--whitespace=nowarn", *extra, "-", stdin=delta)


def commit_tree(src: Path, message: str) -> str:
    git(src, "commit", "-q", "--allow-empty", "-m", message)
    return out(src, "rev-parse", "HEAD").decode().strip()


def checkout(src: Path, ref: str) -> None:
    # Reset first so a conflicted cherry-pick index cannot block the move.
    git(src, "reset", "-q", "--hard", ref, check=False)
    git(src, "checkout", "-q", "-f", "--detach", ref)
    git(src, "reset", "-q", "--hard", ref)


def patch_paths(src: Path, delta: bytes) -> set[str]:
    output = out(src, "apply", "--numstat", "-z", "-", stdin=delta)
    paths = set()
    for record in output.rstrip(b"\0").split(b"\0"):
        fields = record.split(b"\t", 2)
        if len(fields) != 3 or not fields[2]:
            raise Conflict("patch does not use ordinary Git paths")
        paths.add(fields[2].decode("utf-8"))
    return paths


def read_locked_patch(name: str, sha256: str) -> bytes:
    path = ROOT / "patches" / name
    if path.is_symlink() or not path.is_file():
        raise RebaseError(f"missing regular local patch: {name}")
    delta = path.read_bytes()
    if hashlib.sha256(delta).hexdigest() != sha256:
        raise RebaseError(f"local patch {name} does not match the locked SHA-256")
    return delta


def upstream_delta(src: Path, commit: str) -> bytes:
    parents = out(src, "show", "-s", "--format=%P", commit).decode().split()
    if len(parents) != 1:
        raise RebaseError(f"upstream patch {commit} must have exactly one parent")
    return out(src, "diff", "--binary", "--no-ext-diff", "--no-textconv", parents[0], commit)


def rebase(plan: dict, candidate: str, remote: str) -> dict:
    """Compute override files for candidate; write them only on success.

    A cherry-pick conflict is not drift when the existing reviewed
    overrides already replay cleanly on the candidate: hand-resolved
    overrides (herdr's command-copy) conflict as cherry-picks by
    construction, and the advisory must not stand over a candidate
    that prepares clean. Only when the existing overrides also fail
    is it a true conflict for judgment fixup.
    """
    try:
        return _rebase(plan, candidate, remote)
    except Conflict:
        existing = existing_overrides_replay(plan, candidate, remote)
        if existing is None:
            raise
        return write_overrides(
            candidate, existing, [p["file"] for p in plan.get("local_patches", [])]
        )


def existing_override_entries() -> dict:
    """Reviewed development overrides by patch name, if readable."""
    lock_path = ROOT / "development.lock"
    if not lock_path.is_file():
        return {}
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        return {
            entry["file"]: {
                "file": entry["file"],
                "sha256": entry["sha256"],
                "release_sha256": entry["release_sha256"],
                "replaces": entry["replaces"],
                "_delta": (ROOT / "patches" / "development" / entry["file"]).read_bytes(),
            }
            for entry in lock["overrides"]
        }
    except Exception:
        return {}


def existing_overrides_replay(plan: dict, candidate: str, remote: str):
    """Existing override entries if they replay cleanly on candidate."""
    entries = existing_override_entries()
    if not entries:
        return None
    spec = importlib.util.spec_from_file_location(
        "drift_build", Path(__file__).resolve().parent / "build.py"
    )
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    build.ROOT = ROOT
    try:
        with tempfile.TemporaryDirectory(prefix="drift-verify-") as temporary:
            build.prepare(plan, Path(temporary) / "candidate", remote, candidate)
    except build.ReplayConflict:
        # True non-replay: the conflict stands.
        return None
    except build.BuildError as error:
        # Recipe/fetch failures fail loudly, never as drift.
        raise RebaseError(str(error)) from error
    return list(entries.values())


def _rebase(plan: dict, candidate: str, remote: str) -> dict:
    pinned = plan["upstream"]["commit"]
    upstream_patches = [patch["commit"] for patch in plan.get("patches", [])]
    local = [(p["file"], read_locked_patch(p["file"], p["sha256"]), p["sha256"])
             for p in plan.get("local_patches", [])]

    with tempfile.TemporaryDirectory(prefix="drift-rebase-") as temporary:
        src = Path(temporary) / "src"
        src.mkdir()
        git(src, "init", "-q", "--template=")
        git(src, "remote", "add", "origin", remote)
        # Depth 2 on upstream patch commits keeps each parent available for
        # delta extraction; pinned and candidate need only their own trees
        # plus the constructed patch commits' parents.
        git(src, "fetch", "-q", "--no-tags", "--depth=1", "origin", pinned, candidate)
        if upstream_patches:
            git(src, "fetch", "-q", "--no-tags", "--depth=2", "origin", *upstream_patches)

        # Pinned side: one commit per local patch, in lock order.
        checkout(src, pinned)
        for commit in upstream_patches:
            apply(src, upstream_delta(src, commit))
            commit_tree(src, f"upstream patch {commit}")
        pinned_commits = []
        for name, delta, _ in local:
            apply(src, delta)
            pinned_commits.append(commit_tree(src, f"local patch {name}"))

        # Candidate side: upstream deltas first, then each local patch.
        checkout(src, candidate)
        for commit in upstream_patches:
            delta = upstream_delta(src, commit)
            if not applies(src, delta):
                raise Conflict(f"upstream patch {commit} does not replay on candidate")
            apply(src, delta)
            commit_tree(src, f"upstream patch {commit}")

        overrides = []
        for (name, delta, release_sha), pinned_commit in zip(local, pinned_commits):
            before = out(src, "rev-parse", "HEAD").decode().strip()
            pick = git(src, "cherry-pick", "--no-commit", pinned_commit, check=False)
            if pick.returncode:
                git(src, "cherry-pick", "--abort", check=False)
                checkout(src, before)
                # A reviewed hand override for this patch may already
                # replay here; keep it and compose with mechanical
                # overrides for the remaining patches.
                entry = existing_override_entries().get(name)
                if entry is not None and entry["release_sha256"] == release_sha:
                    exclude = tuple(f"--exclude={path}" for path in entry["replaces"])
                    try:
                        hand_applies = applies(src, delta, *exclude)
                        if hand_applies:
                            apply(src, delta, *exclude)
                            hand_applies = not entry["_delta"] or applies(
                                src, entry["_delta"]
                            )
                    except RebaseError:
                        hand_applies = False
                    if hand_applies:
                        if entry["_delta"]:
                            apply(src, entry["_delta"])
                        commit_tree(src, f"local patch {name} hand override")
                        overrides.append(entry)
                        continue
                    checkout(src, before)
                raise Conflict(f"local patch {name} conflicts on candidate")
            git(src, "add", "-A")
            after = commit_tree(src, f"local patch {name} rebased")
            after_tree = out(src, "rev-parse", f"{after}^{{tree}}").decode().strip()
            checkout(src, before)
            differing = set()
            if applies(src, delta):
                apply(src, delta)
                applied = commit_tree(src, f"local patch {name}")
                if out(src, "rev-parse", f"{applied}^{{tree}}").decode().strip() == after_tree:
                    continue
                # Applies cleanly but lands a different tree than the
                # cherry-pick (e.g. duplicate absorbed addition): an
                # override must replace the differing paths.
                differing = set(
                    out(src, "diff", "--name-only", "--no-renames", "-z", applied, after)
                    .decode().split("\0")[:-1]
                )
                checkout(src, before)
            release_paths = patch_paths(src, delta)
            if out(src, "rev-parse", f"{after}^{{tree}}") == out(
                src, "rev-parse", f"{before}^{{tree}}"
            ):
                # Upstream absorbed the patch: an empty override replacing
                # every release path keeps candidate replay exact until
                # the patch is dropped at the next stable pin move.
                overrides.append({
                    "file": name,
                    "sha256": hashlib.sha256(b"").hexdigest(),
                    "release_sha256": release_sha,
                    "replaces": sorted(release_paths),
                    "_delta": b"",
                })
                checkout(src, after)
                continue
            rebased_paths = set(
                out(src, "diff", "--name-only", "--no-renames", "-z", before, after)
                .decode().split("\0")[:-1]
            )
            if not rebased_paths <= release_paths:
                raise Conflict(f"rebased {name} touches paths outside the release patch")
            # Minimal replaced set: paths whose per-file release diff no
            # longer applies on the candidate tree.
            checkout(src, before)
            replaced = {
                path for path in release_paths
                if not applies(src, delta, f"--include={path}")
            } | (differing & release_paths)
            if differing and not differing <= release_paths:
                raise Conflict(f"rebased {name} differs outside the release patch")
            while True:
                checkout(src, before)
                exclude = tuple(f"--exclude={path}" for path in sorted(replaced))
                if applies(src, delta, *exclude):
                    apply(src, delta, *exclude)
                    break
                grown = replaced | rebased_paths
                if grown == replaced:
                    replaced = set(release_paths)
                    checkout(src, before)
                    apply(src, delta, *(f"--exclude={p}" for p in sorted(replaced)))
                    break
                replaced = grown
            base_tree = out(src, "write-tree").decode().strip()
            override = out(
                src, "diff", "--binary", "--no-ext-diff", "--no-textconv",
                base_tree, after, "--", *sorted(replaced),
            )
            # An empty override is partial absorption: upstream supplies
            # the replaced paths' behavior and no hunk is needed.
            # Verify the override reconstructs the cherry-picked tree.
            if override:
                apply(src, override)
            if out(src, "write-tree").decode().strip() != after_tree:
                raise Conflict(f"override for {name} does not reconstruct the rebase")
            if not replaced:
                raise Conflict(f"rebased {name} produced an empty replaced set")
            overrides.append({
                "file": name,
                "sha256": hashlib.sha256(override).hexdigest(),
                "release_sha256": release_sha,
                "replaces": sorted(replaced),
                "_delta": override,
            })
            checkout(src, after)

    return write_overrides(candidate, overrides, [name for name, _, _ in local])


def write_overrides(candidate: str, overrides: list, local_names: list) -> dict:
    dev_dir = ROOT / "patches" / "development"
    if dev_dir.exists():
        unknown = sorted(
            entry.name for entry in dev_dir.iterdir()
            if entry.name not in local_names
        )
        if unknown:
            raise RebaseError(f"unlisted files in patches/development: {unknown}")
    lock = {
        "schema": 1,
        "verified_on": candidate,
        "overrides": [
            {key: entry[key] for key in ("file", "sha256", "release_sha256", "replaces")}
            for entry in overrides
        ],
    }
    changed = False
    lock_path = ROOT / "development.lock"
    previous = None
    if lock_path.exists():
        try:
            previous = json.loads(lock_path.read_text(encoding="utf-8")).get("overrides")
        except ValueError:
            previous = None
    overrides_changed = previous != lock["overrides"]
    lock_text = json.dumps(lock, indent=2) + "\n"
    if not lock_path.exists() or lock_path.read_text(encoding="utf-8") != lock_text:
        lock_path.write_text(lock_text, encoding="utf-8")
        changed = True
    wanted = {entry["file"]: entry["_delta"] for entry in overrides}
    for name in local_names:
        path = dev_dir / name
        if name in wanted:
            dev_dir.mkdir(parents=True, exist_ok=True)
            if not path.exists() or path.read_bytes() != wanted[name]:
                path.write_bytes(wanted[name])
                changed = True
        elif path.exists():
            path.unlink()
            changed = True
    return {
        "candidate": candidate,
        "changed": changed,
        "overrides_changed": overrides_changed,
        "overrides": [
            {"file": entry["file"], "replaces": entry["replaces"]} for entry in overrides
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-base", required=True)
    parser.add_argument("--upstream", default=UPSTREAM)
    args = parser.parse_args()
    if not SHA.fullmatch(args.candidate_base):
        print("candidate base must be a full Git commit ID", file=sys.stderr)
        return 1
    try:
        plan = json.loads((ROOT / "build.lock").read_text(encoding="utf-8"))
        result = rebase(plan, args.candidate_base, args.upstream)
    except Conflict as error:
        print(f"drift conflict: {error}", file=sys.stderr)
        return CONFLICT
    except (RebaseError, OSError, ValueError, KeyError) as error:
        print(f"drift rebase failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
