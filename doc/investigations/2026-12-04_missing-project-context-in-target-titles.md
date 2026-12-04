# Missing project context in target titles

## Observed cause

Read-only inspection on 2026-12-04 reproduced the reported asymmetry: one of four selected Codex chats had an explicit saved project name; three had neither a native `project_id` nor a legacy thread-project assignment. All four had working folders, each matching a uniquely named native project root. They were existing chat targets, not queued new-chat tasks. The title renderer used only `target.project_name` and the chat title, so only the first target received a prefix.

The native membership reader correctly avoids assigning a project merely because its root matches the chat's working folder. The display error was treating a missing membership name as a reason to omit all workspace context. A working folder and a named native project are distinct concepts, even when their paths match.

## Introducing change and diagnostic limit

Commit `3286ba2f5ee2ea758de695d283ff02a8474e8a50` (**2026-11-06**, “Show recipient issues and simplify action editing”) replaced a separate identity line (`project_name or cwd or kind`) with a title prefix containing only `project_name`. It removed the folder fallback. The explicit-membership metadata resolver originated earlier in `5dabe2139c2ea0cfc34549619c36c76bde27a65a` (**2026-10-09**, “Refine dashboard layout and show Codex project names”). The renderer change is already in `origin/master`; this fix is an independent commit rather than a history rewrite.

The display gap predates the new-chat queue changes. Current metadata proves why the affected targets differ now; it does not establish when those particular chats first lacked assignments or when the symptom first became visible. Existing recipient tests covered controls/layout but did not assert title context for chats with an empty native project name and a valid working folder.

## Display rule

Target captions use, in order: the explicit project name, a display-only workspace name from a uniquely matching saved root, the working folder's final component, or **Project unavailable**. The longest matching root wins for nested folders; an ambiguous closest root falls back to the folder rather than choosing a project arbitrarily. Roots are normalized so symlink aliases match. Migrated legacy/native records for the same project are deduplicated, native renames take precedence, and deleted migrated projects are not revived from stale desktop metadata.

Workspace context is stored separately as `workspace_name`; `project_name`, native membership, routing, target keys and signal policies are unchanged. Tooltips explain when the label comes from working-folder context. Reset-count confirmation uses the same caption and fresh target metadata. Caption rendering performs no metadata discovery; the small root catalog is read with the ordinary inventory refresh, and lookup is shared for equal working folders.

## Verification

`tests/test_project_context.py` covers explicit/missing/null metadata, folder and Windows-path labels, root paths, native/legacy migration, ambiguity, nested roots, symlinks, deleted metadata, malformed desktop JSON and discovery without membership changes. `tests/test_project_titles_ui.py` checks every row, markup escaping, title tooltips, reset confirmation, reversed discovery order, renamed workspace context and smaller windows. Existing picker/presentation tests verify the surrounding layout and behavior.

Related integration design: [Unified provider discovery and recovery](../architecture/2026-11-07_unified-provider-chats.md).
