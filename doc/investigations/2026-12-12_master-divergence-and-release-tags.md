# Master divergence and release tag selection

## Confirmed history

On 2026-12-12, local `master` was `1728004` while `origin/master` was `d9619b5`. Git reported ten local-only commits and nine remote-only commits. Fetching origin's master confirmed `d9619b5` was still its tip.

The local master reflog records a rebase onto `c981f27` at 10:06:57 +0200 on 2026-12-12, followed by further amendments and rebases. The rebase moved the `Prepare Recharge AI-task 1.2` commit from before eight already-pushed fixes to after them. All eight fixes therefore acquired new parent chains and commit IDs. `git range-diff af999c9^..origin/master af999c9^..1728004` confirms these eight patches are unchanged. The local release-preparation commit contains updated documentation, and local history also adds the Codex desktop compatibility fix.

This explains the non-fast-forward relationship: origin still contains the original parent chain. It does not show a lost remote-only feature. A normal push cannot replace that chain. The reflog proves the local rewrite, but does not identify which person or tool initiated it or why. No failed push transcript was available to establish the exact wording of any earlier error.

## Safe synchronization

Before rewriting origin, fetch its current master and compare both histories. Preserve remote-only work if present. When replacement is explicitly authorized, use `--force-with-lease=refs/heads/master:<verified-remote-sha>` and an explicit `master:master` refspec. The explicit lease rejects a concurrent remote update even if background fetches change a tracking reference. Do not merge obsolete copies of patch-equivalent commits merely to remove the divergence count.

Avoid rebasing or amending already-pushed commits during ordinary release preparation. Create subsequent release or correction commits unless history replacement is explicitly authorized.

## Existing tags and repository selection

Origin already has annotated `v1.2` pointing to `31389a4`, with a GitHub draft release and a successful tagged Release run. The local checkout lacked that tag. The owner explicitly requested replacing `v1.2` with the current master. Verify the existing remote tag object before replacement and use an explicit lease when pushing the replacement. Regenerate draft-release assets from the new target so that downloads and source agree. Check remote tags before choosing a version. Update runtime/package metadata, release-note renderer, download examples and release guide together when changing versions. See the [release guide](../../RELEASE.md).

In this checkout, an unqualified `gh run list` selects the original upstream repository, `Autumnpoem/codex-autocontinue`. Use `gh ... --repo mikkovedru/recharge-ai-task` explicitly for CI, releases and repository inspection. Otherwise an unrelated upstream failure can be mistaken for an origin failure. Origin's latest pre-task CI and Release runs on `d9619b5` both succeeded.

## Local verification environment

The restricted filesystem/network sandbox cannot create local D-Bus or IPC sockets. Test failures from those restrictions do not establish an application defect. Run IPC and desktop checks in an authorized environment that permits local sockets. Use a private D-Bus session and Xvfb display for GUI tests to avoid interacting with the user's desktop. CI still provides the Windows, Ubuntu and native Wayland verification described in the release guide.

The local machine has Metacity but no Openbox. Starting GUI tests after a failed `openbox` command leaves Xvfb without a window manager; `xdotool windowactivate` then fails because `_NET_ACTIVE_WINDOW` is unavailable. Use an installed window manager and wait for startup before running tests. GitHub CI explicitly installs Openbox.

## Windows CI failure after synchronization

The first synchronized-master CI run failed on Windows Python 3.12 with one failure and sixteen fixture errors, all in `tests/test_desktop_tools.py`. The new protocol tests create Unix-domain sockets, check POSIX directory modes and use `os.getuid`. The Windows runner has neither `socket.AF_UNIX` nor `os.getuid`. These tests exercise a Linux-only transport: production verifies `SO_PEERCRED` and process identity through `/proc`. Mark this module as Linux-only, consistent with its actual transport scope; retain the real socket, ownership, profile, exact-chat and no-replay checks on Linux. The remaining platform-independent test suite continues to run on Windows. The failure log is in [the initial synchronized CI job](https://github.com/mikkovedru/recharge-ai-task/actions/runs/49029158070/job/150808750364).

## GTK focus fixture after renderer activation

The first synchronized GTK/X11 CI job passed 1,465 tests but failed `test_missing_active_state_matches_exact_x11_bounds`. Production now requests `getAttributes` on the uniquely verified foreground frame to activate Chromium renderer accessibility. The synthetic frame in this older focus test omitted that method. Add the method to the fixture and assert it is called on the selected frame after exact X11 geometry matching. Existing tests continue to reject absent, hidden, ambiguous and focus-changed frames. This preserves the renderer-activation behavior rather than removing it to satisfy an incomplete fixture.

## Retained draft notes after tag replacement

The tagged [Release run on 4fa5b2d](https://github.com/mikkovedru/recharge-ai-task/actions/runs/49030118942) succeeded and replaced all eleven draft assets. Its action log reports creating a duplicate draft, selecting existing release `477491141` instead, and deleting the duplicate. The retained draft body still linked to old commit `31389a4`, even though the renderer used `4fa5b2d`. This is a confirmed metadata mismatch; a successful upload alone does not establish that an existing draft body was refreshed.

After asset upload, explicitly run `gh release edit` for the event tag with `--draft --notes-file build/release-notes.md`. Use the same rendered body as the upload action and the event repository via `GH_REPO`. This updates the retained draft and keeps it unpublished. The release workflow regression checks that note refresh follows asset upload and uses the same body, tag and repository.

The local Metacity layout run also requested a 1920-pixel client on a 1920-pixel display and received 1910 pixels. Repeating the provider layout checks on a 2560×1440 display passed all three tests; the full local GUI run then passed 1,468 tests. Give the local window manager room for decorations when reproducing tests that require an exact client size. GitHub Openbox checks passed at the workflow's existing 1920×1200 size.
