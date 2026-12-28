# Herdr builds

This is a build recipe for exceptional Herdr snapshots, not a source fork.
Official stable Herdr is the normal install. Try stock configuration, a
supported adapter, or a suitable official preview first. Carry a patch only
when there is no viable route to the required behavior without one. Record
why the patch is needed and when it can be removed.

The first build carries only the two non-merge commits from
[herdrdev/herdr#5457](https://github.com/herdrdev/herdr/pull/5457) over upstream
`v0.9.5` for native link handoff. Revision 2 also enables an optional
CLI-only build label. Revision 3 adds optional copy actions. Herdr's stock
pane reader drops the prompt boundaries, and copying from pane output can
target the wrong frontend when multiple terminals are attached. The native
actions read the retained command blocks and write only to the requesting
terminal. They leave the protocol version and default keybindings unchanged.
Revision 4 gives those copies their own 4 MiB text limit. Revision 3 reused
the 192 KiB guard for clipboard writes from programs in a pane, so it refused
ordinary long command output. The 10,000-row search window still applies.

## Check a change

`build.lock` owns the upstream commit, toolchains, ordered patch commits,
and candidate release tag. Refresh the upstream pin and replay any remaining
patches onto a clean tree. Drop a patch once an official artifact contains its
fix. Do not merge a downstream source branch into a newer upstream tree or
track a moving PR head.

```sh
python3 -m unittest discover -s tests -v
python3 scripts/build.py plan
python3 scripts/build.py prepare .source
```

Use Python 3.11 or newer and Git. To compile locally, install the Rust and Zig
versions from `build.lock` and the matching Rust target. Linux musl builds need
the native musl linker. Run Cargo with `--locked` in `.source`. GitHub Actions
runs Herdr's link and command-copy regressions and tests the packaged executable on
Linux and macOS, both x86-64 and arm64, using disposable named PTY sessions.

The scheduled **Upstream health** workflow checks the pinned recipe and tries a
separate replay on development HEAD. A patch conflict is reported as a warning
and in the run summary, with the conflicting patch in the log. The warning
is also published using the generic `ci-advisory-v1` dashboard artifact. It calls for
review before adopting that commit, but does not invalidate an existing release.
Fetch, recipe validation, and pinned replay failures still fail the workflow.
To require a clean development replay, dispatch **Upstream health** with
`require_head_replay` enabled. The health schedule never changes patches,
publishes a release, or moves the fleet pin; it is the early warning that
the local patches stopped replaying on development HEAD.

### Keep a patch healthy without adopting development HEAD

`development.lock` records the exact upstream commit used by the required
development command-copy test. It also pins compatibility hunks for a limited
set of paths in an existing release patch. For a candidate, the builder reuses
every other hunk from the release patch and applies the development replacement
for the listed paths. Some listed paths no longer need a hunk because upstream
now derives the behavior elsewhere. This file is only read when preparing a
candidate. It does not change `build.lock` or enter a release manifest.

When **Upstream health** reports a new conflict, inspect upstream for a stock
replacement first. If the patch is still needed, use a scratch checkout of
the new upstream commit and replay the locked upstream PRs and local patches
in order. Preserve upstream behavior in any conflicts. Put only the changed
candidate hunks in `patches/development/` and update their SHA-256, replacement
path list, and `verified_on` in `development.lock`. Its `release_sha256` ties
the adaptation to the shared patch it was reviewed against. To check both:

```sh
python3 scripts/build.py prepare .source
python3 scripts/build.py prepare .candidate --candidate-base "$(jq -r .verified_on development.lock)"
```

The required development check builds the reviewed candidate, runs the
command-block and schema tests, and exercises clipboard copy in a private PTY.
The scheduled advisory still tries the moving HEAD. Neither check publishes
or installs anything. Remove an override once the regular patch applies to
both trees or the next deliberately chosen release no longer needs it.

## Publish and choose a build

The scheduled **Auto-release** workflow follows the tmux-builds policy: it
checks the latest official upstream stable release daily and, when no
published downstream release covers it, replays the locked recipe onto the
new base on a candidate branch, runs the full build matrix, and only then
fast-forwards `main` to the candidate lock, tags it, and publishes the
verified release. Preview and development builds never trigger it. A patch
conflict or any build failure publishes nothing and leaves the pin
unchanged; the failed scheduled run is the signal to rebase the patches,
and the next daily run retries. An interrupted run resumes from the locked
recipe or the existing tag instead of deriving a second candidate.
Publishing still does not move the Dotfiles fleet pin; adopting a release
is a separate, deliberate change. A locked-but-unpublished recipe resumes
only when it is auto-release provenance (the bot candidate commit or its
annotated tag); a manual pin bump or manual tag follows the publish
procedure below and the schedule leaves it alone. Immutable releases
must stay enabled: the workflow token may not be able to read that
setting, so publication verifies `isImmutable` immediately after and a
mutable published release fails the run and is refused as coverage by the
next decide. To exercise the candidate path without publishing, dispatch
**Auto-release** with `dry_run`: alone it builds the real candidate and
stops; with a `candidate_commit` it replays the exact release patches (no
development overrides, unlike the health candidate) onto that commit, and
`candidate_version` must match that tree's Cargo version. The candidate
branch is deleted afterwards and nothing is tagged or released. When a
stable cut makes the exact release patch conflict, promote the
`patches/development/` hunks into the release patch, update its
`local_patches[].sha256` in `build.lock`, and update `development.lock`
(`release_sha256`, `verified_on`, or remove the override entry) in the
same change, or the health workflow will fail on the
stale tie instead of reporting drift.

Manual revision releases stop at a draft, which is verified and then
published as described below. Keep immutable releases
enabled, protect `v*` tags against updates and deletions, and keep
`main` fast-forwardable by `github-actions[bot]` (no required-PR or
required-check ruleset without a bot bypass), or the auto-release
promote step fails visibly after every candidate build. After `Tests / Required` is green on the intended `main` commit,
create and push the tag printed by `python3 scripts/build.py plan | jq -r .release`.
The release workflow rebuilds all four targets, attests the outputs, and
verifies the hosted digests. It stops at a draft.

To publish, use your existing repository-admin `gh` login from the tagged
checkout. Check the immutable-release setting and the tag again. Verify the
draft inventory and checksums against the successful tag run's artifacts,
not bytes downloaded from the draft itself. For example, set `run` to that
successful **Release** run's ID and use:

```bash
(
  set -euo pipefail
  tag=$(python3 scripts/build.py plan | jq -er .release)
  repo=cgraf78/herdr-builds
  stage=$(mktemp -d)
  gh api "repos/$repo/immutable-releases" --jq .enabled | grep -Fx true
  python3 scripts/build.py check-tag
  gh run view "$run" --repo "$repo" --json workflowName,conclusion,headSha |
    jq -e --arg commit "$(git rev-parse HEAD)" \
      '.workflowName == "Release" and .conclusion == "success" and .headSha == $commit'
  gh run download "$run" --repo "$repo" --pattern 'herdr-*' --dir "$stage/jobs"
  gh run download "$run" --repo "$repo" --name verified-package-set --dir "$stage/dist"
  cp "$stage/jobs"/herdr-*/* "$stage/dist/"
  gh release view "$tag" --repo "$repo" --json tagName,isDraft,isPrerelease,assets > "$stage/draft.json"
  python3 scripts/build.py verify-upload "$stage/dist" "$stage/draft.json"
  gh release edit "$tag" --repo "$repo" --draft=false
  gh release view "$tag" --repo "$repo" --json isImmutable,isDraft,isPrerelease |
    jq -e '.isImmutable and .isPrerelease and (.isDraft | not)'
)
```

Never replace a published tag or asset. If an upload was interrupted, the
stage workflow deletes only a draft it can prove is an interrupted workflow
draft for the same commit (bot-authored, target matching the tag commit)
and recreates it; any other draft fails the run for human inspection.
Keep the same tag when rebuilding from the same commit.

The release contains the four stock-format binaries, `SHA256SUMS`, upstream
and vendored terminal notices, and `snapshot.lock`. The manifest records the
recipe, resulting Git tree, targets, upstream version, reported CLI version,
and binary checksums.

The CLI label is derived from the locked publisher and release revision.
For example, `herdr --version` prints `herdr 0.9.5+cgraf78.pr5457.2`, while
Herdr's structured version remains `0.9.5`. Updates and protocol behavior
are unchanged.
The generic label hook lives in `patches/herdr-build-label.patch`. Local
patches replay after the upstream PR commits, in `build.lock` order, and
each is pinned by SHA-256. Once selected upstream source supplies a local
patch's behavior, remove the patch and its lock entry. The native package
smoke test verifies both sides of the label contract.

Publishing does not install anything. Before selecting a snapshot for Dotfiles,
test the packaged client and server over the real WezTerm → `ds` → Eternal
Terminal route in a disposable named session. Check plain, wrapped, and labeled
links, ordinary tab and pane mouse controls, and clipboard delivery with two
clients. Generate the tracked consumer pin
from the verified manifest in a separate change. Keep Shdeps as the installer and
select the previous lock to roll back. Do not stop live sessions to test a build.
