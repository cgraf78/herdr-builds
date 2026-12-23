#!/usr/bin/env python3
"""Decide whether a new upstream stable Herdr release needs publishing.

This mirrors the tmux-builds auto-release policy: a daily schedule checks
the latest official upstream stable release, publishes a downstream build
when no published downstream release covers it, and otherwise does
nothing. Preview and development builds never trigger a release. The
decision is pure data in, data out; the workflow owns every API call and
every write, so the policy is unit-testable without a live repository.
"""

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)")
UPSTREAM_TAG = re.compile(r"v([0-9]+\.[0-9]+\.[0-9]+)")
# Downstream tags look like v0.9.5-pr5457.4: upstream version, a suffix
# naming the carried delta, and a downstream revision.
DOWNSTREAM_TAG = re.compile(r"v([0-9]+\.[0-9]+\.[0-9]+)-([a-z0-9]+(?:[.-][a-z0-9]+)*)")
EXPECTED_ASSETS = {
    "herdr-linux-x86_64",
    "herdr-linux-aarch64",
    "herdr-macos-x86_64",
    "herdr-macos-aarch64",
    "snapshot.lock",
    "SHA256SUMS",
    "LICENSES.tar.gz",
}
SHA = re.compile(r"[a-f0-9]{40}")


class PolicyError(Exception):
    """The release state is inconsistent; fail visibly, publish nothing."""


def parse_version(version: str) -> tuple[int, int, int]:
    match = VERSION.fullmatch(version)
    if not match:
        raise PolicyError(f"invalid version: {version!r}")
    return tuple(int(part) for part in match.groups())


def downstream_version(tag: str) -> str | None:
    """Return the upstream version a downstream release tag carries."""
    match = DOWNSTREAM_TAG.fullmatch(tag) or UPSTREAM_TAG.fullmatch(tag)
    return match.group(1) if match else None


def release_tag_for(plan: dict, version: str) -> str:
    """Derive the first downstream revision tag for a new upstream base.

    The suffix naming the carried delta comes from the current locked
    release (v0.9.5-pr5457.4 -> pr5457), never from a hardcoded string, so
    dropping or changing the delta in build.lock renames future releases
    automatically. A new upstream base restarts the revision at 1.
    """
    current = DOWNSTREAM_TAG.fullmatch(plan["release"])
    if not current or current.group(1) != plan["version"]:
        raise PolicyError("locked release tag does not match the locked version")
    suffix = current.group(2)
    base = re.sub(r"\.[0-9]+$", "", suffix)
    return f"v{version}-{base}.1"


def candidate_plan(plan: dict, upstream_tag: str, upstream_commit: str) -> dict:
    """Return the build.lock recipe for a new upstream stable release.

    Only the upstream pin and the derived release identity move. The
    carried PR commits, local patches, toolchains, and publisher are the
    reviewed recipe and carry over unchanged; if they no longer replay,
    the candidate build fails and nothing is published.
    """
    match = UPSTREAM_TAG.fullmatch(upstream_tag)
    if not match:
        raise PolicyError(f"upstream tag is not a stable release tag: {upstream_tag!r}")
    if not SHA.fullmatch(upstream_commit):
        raise PolicyError("upstream commit must be a full Git commit ID")
    version = match.group(1)
    candidate = json.loads(json.dumps(plan))
    candidate["version"] = version
    candidate["release"] = release_tag_for(plan, version)
    candidate["upstream"] = {"tag": upstream_tag, "commit": upstream_commit}
    return candidate


def decide(plan: dict, upstream_latest: dict | None, downstream: list[dict]) -> dict:
    """Classify the daily check: none, new, or resume.

    ``upstream_latest`` is the GitHub "latest release" object for the
    upstream repository (already stable-only by API semantics) or None
    when upstream has no stable release. ``downstream`` is this
    repository's release list. Published downstream releases carry the
    prerelease flag by design, so coverage keys on draft state only.
    """
    locked = parse_version(plan["version"])
    published = [
        release
        for release in downstream
        if release.get("draft") is False and downstream_version(release.get("tag_name", ""))
    ]
    # Integrity is enforced only on releases that could count as coverage
    # (version at or beyond the lock). Ancient superseded releases are
    # history: a pre-immutable-era or smaller-asset-set release must not
    # block every future decide.
    for release in published:
        version = parse_version(downstream_version(release["tag_name"]))
        if version < locked:
            continue
        assets = {asset.get("name") for asset in release.get("assets", [])}
        if not EXPECTED_ASSETS <= assets:
            raise PolicyError(
                f"published downstream release {release['tag_name']} is missing "
                "expected assets; reconcile it manually"
            )
        if release.get("immutable") is not True or release.get("prerelease") is not True:
            raise PolicyError(
                f"published downstream release {release['tag_name']} is not an "
                "immutable prerelease; reconcile it manually"
            )
    covered = max(
        (parse_version(downstream_version(release["tag_name"])) for release in published),
        default=None,
    )

    upstream = None
    upstream_tag = None
    upstream_version = None
    if upstream_latest is not None and upstream_latest.get("draft") is False \
            and upstream_latest.get("prerelease") is False:
        match = UPSTREAM_TAG.fullmatch(upstream_latest.get("tag_name", ""))
        if not match:
            raise PolicyError(
                f"unexpected upstream stable release tag: {upstream_latest.get('tag_name')!r}"
            )
        upstream_tag = upstream_latest["tag_name"]
        upstream_version = match.group(1)
        upstream = parse_version(upstream_version)

    if covered is not None and covered >= locked and (upstream is None or covered >= upstream):
        return {"action": "none", "reason": "locked version already published downstream"}
    if covered is None or covered < locked:
        # The pin already moved but no published release covers it: an
        # interrupted auto-release (or a manual pin bump) left the locked
        # release unpublished. Resume the locked version first, even if
        # upstream has since shipped a newer stable or yanked its stable
        # releases, so the pin never strands without its release. The
        # workflow verifies auto-release provenance before publishing; a
        # manual pin bump stays behind the human publish gate.
        return {
            "action": "resume",
            "reason": f"{plan['release']} is locked but not published",
            "release_tag": plan["release"],
            "upstream_tag": plan["upstream"]["tag"],
            "upstream_version": plan["version"],
        }
    if upstream is None:
        return {"action": "none", "reason": "upstream has no stable release"}
    if upstream <= locked:
        return {
            "action": "none",
            "reason": f"upstream stable {upstream_tag} is not newer than the locked pin",
        }
    return {
        "action": "new",
        "reason": f"upstream stable {upstream_tag} is newer than the locked pin",
        "release_tag": release_tag_for(plan, upstream_version),
        "upstream_tag": upstream_tag,
        "upstream_version": upstream_version,
    }

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="command", required=True)
    decide_cmd = cmds.add_parser("decide")
    decide_cmd.add_argument("--upstream-json", type=Path, required=True)
    decide_cmd.add_argument("--downstream-json", type=Path, required=True)
    lock_cmd = cmds.add_parser("candidate-lock")
    lock_cmd.add_argument("--upstream-tag", required=True)
    lock_cmd.add_argument("--upstream-commit", required=True)
    lock_cmd.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        plan = json.loads((ROOT / "build.lock").read_text(encoding="utf-8"))
        if args.command == "decide":
            upstream = json.loads(args.upstream_json.read_text(encoding="utf-8"))
            downstream = json.loads(args.downstream_json.read_text(encoding="utf-8"))
            if not isinstance(downstream, list):
                raise PolicyError("downstream releases must be a JSON list")
            print(json.dumps(decide(plan, upstream, downstream), sort_keys=True))
        else:
            candidate = candidate_plan(plan, args.upstream_tag, args.upstream_commit)
            args.out.write_text(json.dumps(candidate, indent=2) + "\n", encoding="utf-8")
            print(json.dumps({"release_tag": candidate["release"]}, sort_keys=True))
    except (PolicyError, OSError, ValueError, KeyError, TypeError) as error:
        print(f"herdr-builds: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
