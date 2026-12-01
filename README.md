# Herdr builds

This is a build recipe for exceptional Herdr snapshots, not a source fork.
Official stable Herdr is the normal install. Try stock configuration, a
supported adapter, or a suitable official preview first. Carry a patch only
when there is no viable route to the required behavior without one. Record
why the patch is needed and when it can be removed.

The first build carries only the two non-merge commits from
[herdrdev/herdr#5457](https://github.com/herdrdev/herdr/pull/5457) over upstream
`v0.9.5` to test native link handoff. It does not include any personal changes.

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
runs Herdr's link regressions and tests the actual packaged executable on
Linux and macOS, both x86-64 and arm64, using disposable named PTY sessions.

The scheduled **Upstream health** workflow checks the pinned recipe and tries a
separate replay on upstream HEAD. A failed candidate replay calls for review. It
does not invalidate an existing release. The schedule never changes patches,
publishes a release, or moves the fleet pin.

## Publish and choose a build

Keep immutable releases enabled. After `Tests / Required` is green on the
intended `main` commit, create and push the exact tag printed by
`python3 scripts/build.py plan | jq -r .release`. The release workflow rebuilds
all four targets, attests the outputs, and checks server-side digests before
publishing the draft as an immutable prerelease. Never replace a published tag
or asset. If an upload is interrupted, inspect its draft before retrying.

The release contains the four stock-format binaries, `SHA256SUMS`, upstream
and vendored terminal notices, and `snapshot.lock`. The manifest records the
recipe, resulting Git tree, targets, embedded version, and binary checksums.
The release tag distinguishes it from official Herdr without patching the
version string.

Publishing does not install anything. Before selecting a snapshot for Dotfiles,
test the packaged client and server over the real WezTerm → `ds` → Eternal
Terminal route in a disposable named session. Check plain, wrapped, and labeled
links and ordinary tab and pane mouse controls. Generate the tracked consumer pin
from the verified manifest in a separate change. Keep Shdeps as the installer and
select the previous lock to roll back. Do not stop live sessions to test a build.
