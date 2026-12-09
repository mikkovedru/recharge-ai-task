# Recurring GitHub Actions CI failures before v1.2

> Follow-up to [2026-11-17_github-actions-platform-and-desktop-failures.md](2026-11-17_github-actions-platform-and-desktop-failures.md). That earlier investigation resolved the pre-v1.0 CI failures; this document covers the recurring CI failures observed between 2026-11-30 and 2026-12-08 ahead of v1.2.

## Problem investigated

Every push to `master` between 2026-11-30 and 2026-12-08 failed both the `CI` workflow and the `Release` workflow (which calls `ci.yml` as its prerequisite `checks` job before running `build-linux` and `build-windows`).

- `test (ubuntu-24.04, 3.10)` and `test (ubuntu-24.04, 3.12)` passed on all four pushes (`46445698225`, `47266593708`, `47791463364`, `47963993769`).
- `test (windows-2022, 3.10)` and `test (windows-2022, 3.12)` failed on all four pushes (28 failures on `9f3ffa3`).
- `wayland` (`Test Linux GTK interface under X11`) failed on all four pushes (7 failures on `9f3ffa3`), blocking the subsequent native Wayland step and all release build jobs.

## Why CI kept failing

Development and local verification run on Linux (Mint/Cinnamon) without running Windows tests or Ubuntu/Adwaita Xvfb checks on every commit. Two distinct classes of regressions accumulated after v1.1:

1. **POSIX-only assumptions in new features and tests (28 Windows failures)** — Antigravity, Codex desktop router, queued new chats, and project context tests introduced Unix shebang scripts, direct `fcntl` imports, unclosed `sqlite3.connect()` handles, POSIX path separator assumptions (`:` and `/`), and Linux-only platform checks (`sys.platform == "linux"`, `socket.AF_UNIX`).
2. **GTK UI test drift and Ubuntu/Adwaita Xvfb differences (7 Linux GTK failures)** — UI commits (`e0a7c86` and `1b34ec2`) changed readiness rules, status text, editor child layout (`editor_notice` + `Gtk.Notebook`), and window minimum dimensions without updating older GTK tests; additionally, Ubuntu 24.04 lacks `Mint-X` (falling back to `Adwaita`), exposing CSS transition races (`gtk-enable-animations`), clipped scrolled-window edge sampling, and `gtk-double-click-time` coalescing.

## Confirmed root causes and fixes

### Windows CI (28 failures)

| Root cause | Affected tests / code | Fix |
| --- | --- | --- |
| Windows cannot execute `#!` Python shebang scripts via `CreateProcess` (`WinError 193`) | `test_antigravity.py` (4), `test_codex_creation.py` (2), `test_new_chat.py` (3) | Added an `autouse` Windows-only fixture in `tests/conftest.py` (`windows_python_shebang_runner`) that subclasses `subprocess.Popen` to run `#!` Python test scripts via `sys.executable`. Preserves exact argv (including embedded newlines), real pipes, timeouts, and process termination. |
| `file_uri_to_path` returned forward-slash `C:/...` paths on Windows | `recharge_ai_task/antigravity.py`, `test_antigravity.py` (1), `test_projects.py` (1) | Normalized Windows drive paths with `os.path.normpath` when `os.name == "nt"`. |
| `project_label` used `Path("/")` on Windows, producing `"\\"` instead of `"/"` | `recharge_ai_task/project_context.py`, `test_project_context.py` (1) | Used `PurePosixPath(cwd)` when `cwd` has no backslash or Windows drive letter. |
| Unconditional `import fcntl` in presence-lock tests | `test_antigravity.py` (3) | Added `_hold_presence_lock()` helper: uses real `fcntl.flock` on POSIX and monkeypatches `antigravity.is_presence_locked` on `win32`. |
| `with sqlite3.connect(...)` does not close connections, locking `.db` files on Windows (`WinError 32`) | `test_antigravity.py` (1) | Wrapped SQLite access in `contextlib.closing` (`_sqlite()` helper and explicit `db.close()` in generated script). |
| Hardcoded POSIX separators (`:` in `PYTHONPATH`, `"/ipc/ipc.sock"`) | `test_new_chat.py` (4), `test_desktop_router.py` (2) | Used `os.pathsep` and `Path(target.instance) / "ipc" / "ipc.sock"`. |
| Linux-only branches exercised on Windows without setting platform or absolute Windows path | `test_new_chat.py` (1), `test_recipient_readiness.py` (1), `test_router_delivery_integration.py` (2), `test_target_status.py` (2) | Set `sys.platform = "linux"` in Linux-specific unit tests, used `tmp_path` for absolute `instance`, and skipped `stale_socket=True` when `socket.AF_UNIX` is unavailable. |

### Linux GTK / Xvfb CI (7 failures)

| Test | Root cause | Fix |
| --- | --- | --- |
| `test_selected_off_buttons_keep_red_fill_across_themes` | Adwaita's 200ms CSS button transition on Ubuntu 24.04 left `get_background_color()` at `#b3261e` during `pump(w)` when unchecking `off`. | Disabled `gtk-enable-animations` in the test before sampling theme colors. |
| `test_passive_membership_removal_and_once_caption` | Commit `1b34ec2` updated the status message to include queued follow-ups. | Updated test assertion to match `"Enable Send message, Resume goal, or queue a follow-up"`. |
| `test_pointer_double_click_multiselect_trash_and_narrow_window` | Adding `Gtk.Notebook` in `RecipientPanel` pushed minimum width to 1033px on Ubuntu Adwaita (`> 1000px`), and `selection_help` + `list_toolbar` pushed height-for-min-width to 781px (`> 760px`). | Set `editor_scroller` horizontal policy to `AUTOMATIC` with `set_size_request(350, 120)`, tightened notebook/editor padding, and made `selection_help` `<small>` so `TargetPicker` fits inside `1000x760`. |
| `test_main_list_pointer_double_click_and_enter_toggle_membership` | Leaving the pointer parked over row 0 (`b`) after the first double-click let GTK's 500ms `GtkTooltipWindow` map directly over row 1 (`b`'s new row after removal). Calling `xdotool mousemove ... click ...` in one synchronous `subprocess.run()` blocked GTK's main loop so the tooltip never hid before `ButtonPress` arrived; both clicks hit `GtkTooltipWindow` and zero `button-press-event`s reached `w.table`. (An initial hypothesis of `gtk-double-click-time` coalescing in `0ca1e82` added `pump(w, .45)`, which actually guaranteed the 500ms tooltip appeared; row 0 and row 1 are 23px apart, beyond GTK's 5px `gtk-double-click-distance`.) | Move the pointer to `(10, 10)` and `pump(w, .05)` before moving to the target row, then `pump(w, .05)` before `xdotool click`, and remove the `pump(w, .45)` delay. |
| `test_recipient_action_toolbar_wraps_and_keeps_button_heights` | Commit `1b34ec2` inserted hidden `editor_notice` as `p.editor.get_children()[1]`, so `translate_coordinates` returned `None`. | Compared `p.actions` against the first visible sibling after `p.actions`. |
| `test_recipient_space_readiness_and_help_remain_usable` | Commit `e0a7c86` intentionally made `goal_status="Blocked"` skip automatic `Message` sends too; test fixture still expected `Blocked` to be automatically ready. | Updated fixture `c` to `goal_status="No goal"` (where Goal is passive while Message is automatically ready). |
| `test_target_health_borders_selection_and_passive_height` | Under Ubuntu's Adwaita fallback for `Mint-X`, the 4th row (`paused`) landed partially clipped at the bottom edge of `p.list_scroller`, sampling the scrolled window border. | Sample row border pixels only when the row's full vertical bounds lie inside `p.list_scroller` (`scroll_y + 4 <= y` and `y + h <= scroll_bottom - 4`). |

## Follow-up verification on GitHub Actions (2026-12-08 / 2026-12-09)

- Runs `48081209984` (CI) and `48081209847` (Release) on commit `0ca1e82` confirmed that all four `test` matrix jobs passed (`ubuntu-24.04` and `windows-2022` on Python 3.10 and 3.12), resolving all 28 Windows failures.
- In `wayland` (`Test Linux GTK interface under X11`), 1,339 of 1,340 tests passed (18 skipped); only `test_main_list_pointer_double_click_and_enter_toggle_membership` failed in both runs due to `GtkTooltipWindow` intercepting the second double-click (fixed in the follow-up commit).
- Those two runs also took 76–102 minutes because `us-west-2.ec2.archive.ubuntu.com` had transient `apt-get` mirror stalls (~95 minutes downloading packages while `pytest` itself ran in 6.6 minutes).

## Remaining limits and verification notes

- The final confirmation of the updated `test_main_list_pointer_double_click_and_enter_toggle_membership`, the native Wayland `weston` step, and the `build-linux`/`build-windows` release jobs requires pushing to GitHub Actions.
- GitHub Actions currently emits deprecation warnings for Node.js 20 in `actions/checkout@v4` and `actions/setup-python@v5` (forced onto Node 24 by runners). This does not fail builds today, but upgrading action versions should be tracked separately.
