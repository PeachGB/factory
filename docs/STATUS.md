# Status

Read this first when resuming. Plan: `docs/PLAN.md`. Contract and decisions: `docs/ARCHITECTURE.md` (section 13), `docs/BRIEF.md`,
`docs/UX.md`. Work happens in `~/dev/worktrees/factory-graph/<slug>`, integrated into `dev` with `factory-commit`; `main` is not
touched, nothing is pushed. Reviewer reports and the agent launch script are in `~/dev/worktrees/factory-graph/.handoff/`.

The work stopped on 2026-12-27 because the Claude usage limit was reached, in the middle of stages 2 to 6.

## Done and verified

| What | Where | How it was verified |
|---|---|---|
| One real ticket, plan to integrated (stage 1) | dev | Lead and review on Haiku, build on DeepSeek, tiny repo, 43 s |
| Native harness with real OpenCode Go models | dev | 4 tiny real calls: deepseek-v4.1-flash, glm-5.3, qwen3.7-plus, step-5 |
| Engine that runs any valid pipeline (groups, approval, escalation, changes, research, merge) | dev f5f6f86 | Full suite green before the merge with dev, `tests/test_engine.py`; no independent review |
| Desktop app shell and screens | dev | tsc, vitest 8/8, screenshots, real Tauri window (`ui/e2e/native.sh`), against a mock only; no independent review |
| Claude Code harness for write and verify roles | `claude-write`, not in dev | Security review round 3: ACCEPT; one real Haiku builder run |

## In progress, one worktree each

- `claude-write` (branch `factory/claude-write`): accepted; dev is merged in. Two reviewer nits were fixed afterwards and are
  **uncommitted** (`proc.py`, `mcp_server.py`, `sandbox.py`, `tests/test_proc.py`). The full suite over them had not finished.
  Next: run the suite, `factory-commit`, `factory-worktree done claude-write`.
- `gitws-fixes`: agent `fix-gitws` (hc t171) is fixing the `GitWorkspace` secure/quarantine findings, uncommitted.
  Next: `rev-gitws` (hc t16y, idle) verifies, then `factory-commit`.
- `wp17-chat` (ef48118, WIP): templates, chat, jobs, all API handlers (none missing), `core.py`, service, scheduler, document
  store, supervised workers, integration worktree, trials, merges, CLI `serve`, `service`, `job`, `run --ticket`.
  - It carries a provisional copy of the `gitws-fixes` version of `gitflow.py`, merged by hand with new methods
    (`prepared`, `_landing`, `_diff_trees`, `drop_unchanged`, `landing_base`). Merge the final version again.
  - Green on their own: chat, templates, service, scheduler tests.
  - `tests/test_flow.py` runs the real service, workers, git and sandbox with the `demo` harness. Its first test failed because
    the test sent `doc.id` to `project.add`; that is fixed in the test but **not rerun**. The other five tests never ran.
- `wp22-docs`, `wp8-service`: finished, copied into `wp17-chat`. Their authors report a green suite. Remove both once that lands.
- `rev-engine`: the engine review was stopped before a verdict. Its task is `.handoff/t-rev-engine.txt`.

## Not verified

- Anything of the app against the real service.
- Integration worktree, trials, merges, settings, keys and import through the API.
- How a provider words a reached usage limit.

## Next

1. The three branches above into `dev`, in that order, with `tests/test_flow.py` and the whole suite green.
2. Handler tests: settings, keys, documents, import; every row of ARCHITECTURE 6.5 for merges.
3. The app against `factory-graph --harness demo serve`, with screenshots; regenerate the UI types after schema changes
   (`python -m factory_graph.api.schema --gen ui`); check the CSP of the built app.
4. Independent review: engine, UI, queue and run log, all of `wp17-chat`. Security review: socket API, config import, keys,
   rendering of model text, merges.
5. Arch package. Claude text and usage as progress events.

## Notes

- The OpenCode Go key is in `~/.config/factory-graph/env`; load it only for a test run, never print it.
- No system package was needed so far. Optional: a Secret Service provider (none on this session's bus) and libnotify.
- A project file that cannot be read is skipped by `project.list`, so the project disappears from the app without a reason.
