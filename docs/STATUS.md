# Status

Read this first when resuming. Plan: `docs/PLAN.md`. Contract and decisions: `docs/ARCHITECTURE.md` (section 13), `docs/BRIEF.md`,
`docs/UX.md`. Work happens in `~/dev/worktrees/factory-graph/<slug>`, integrated into `dev` with `factory-commit`. There is no
remote and nothing is pushed. Reviewer reports are in `~/dev/worktrees/factory-graph/.handoff/`, outside the repository.

State on 2026-12-27: stages 1 to 6 of the plan are built and reviewed. This is the first build, version 0.1.0.

## Done

Every part below ended with an independent ACCEPT. Most were rejected at least once first; the reports have each round.

| What | Final verdict | How it was verified |
|---|---|---|
| Engine for any valid pipeline (groups, approval, escalation, changes, research, merge) | `rev-engine-2.md` | Review with reproductions, suite |
| Claude Code harness for all roles, including build | `sec-claude.md` | Security review, one real Haiku builder run |
| Git workspace: secure, quarantine, abort, merges | `rev-gitws-2.md`, `sec-prerelease.md` | Fault injection, 51 awkward abort cases |
| Service, socket API, chat, jobs, queue, merges, import | `rev-wp17.md`, `sec-wp17.md`, `rev-handlers.md` | General and security reviews, handler tests |
| Desktop app | `rev-ui.md`, `rev-prerelease.md`; QA verdict YES at c21b9ec | Reviews in Chromium; QA drove every main flow in the native debug window, demo harness |
| Import preview | `sec-prerelease.md` | 1,600 random files: no change of route went unreported |
| Arch package and service start | `rev-arch.md` | Clean `makepkg`; run at its real `/usr` paths in a sandbox |

QA clicked these for real in the native window: add project, "Probar", merge apply, import apply, save an agent, and more than 20
desktop notifications (dunst). Its report is `~/.cache/factory-graph-qa/report.md`. Screens changed after c21b9ec (chat proposals,
import preview, service start) were checked in Chromium; of those, only the start button was also clicked in the packaged app.

With real models, on an early version of the engine and from the command line: one ticket from plan to integrated (lead and review
on Haiku, build on deepseek-v4.1-flash), and one small call each to deepseek-v4.1-flash, glm-5.3, qwen3.7-plus and step-5 through
OpenCode Go. Claude Code as builder was one single role call, not a ticket.

## Never tested

- A ticket with real models on the current engine, service and app: they all ran with the demo harness. Start with a small ticket
  in a throwaway repository.
- The release build of the app beyond the welcome screen, connecting and the start button.
- `pacman` install, upgrade, removal and rollback.
- The unit under a live systemd user manager: enable, start with the session, the restart limit, a masked unit.
- A real Secret Service keyring.
- How a provider words a reached usage limit.
- Heavy load, a dependency audit, git versions other than 2.56.1, and other file systems.

## Known limits, deferred on purpose

Import preview:
- A change of effort, turns, time limit or escalation of an agent shows only "reemplaza". Add a line per agent.
- The route entry does not say which edges changed, and reads as noise when only a limit changed. List the edges.
- `preview_hash` does not cover pipelines or agents outside the file, so a change to them between preview and import is missed.
- A new pipeline can be drawn with an approval that no ticket reaches; the dialog lists the approval and the condition that skips it.
- An id whose file was deleted by hand shows as "nuevo" even if a project still names it.

Git:
- Two unusual kinds of `.gitattributes` line are still accepted (N11). No filter could be made to run through them,
  but a later ticket that adds a file with that name is refused.
- Aborting a merge does not report a tracked file inside a folder of mode 000 as unsaved, and a file marked assume-unchanged makes
  each retry fail. Nothing was lost in either case.

App and service:
- From `docs/UX.md`: Ctrl+Tab between projects, right-click menu on tickets, a warning about a similar ticket, and "Tenés cambios
  sin guardar" are missing.
- Pressing start while the old service is still stopping can show an error for a moment.
- If the service is started without systemd and never connects, the error still suggests `journalctl`.
- A project file that cannot be read is skipped by `project.list`, so the project disappears from the app without a reason.
- The project page lists at most 200 tickets, with no way to reach the rest.
- A chat proposal decided in another client keeps its buttons if it is older than the newest 100 messages; pressing one gives a clear
  error.
- Some texts from the service are still in English ("abandoned by user").
- Every command of the installed package takes about 4.5 s to start.

## Next

1. The user's first real install and first real ticket; fix what they find.
2. License and upstream URL, needed before publishing: the package says `license=('unknown')` and has no `url`.
3. The deferred items above, import preview first.

## Notes

- Suite: `uv run --frozen pytest -q`. The package runs on the system Python 3.14, so run it there too:
  `uv run --frozen --no-managed-python --python /usr/bin/python3.14 pytest -q`, with its own `UV_PROJECT_ENVIRONMENT`.
- UI checks: `tsc`, `vitest`, `vite build`, and the scripts in `ui/e2e` (see ARCHITECTURE). `chat.mjs` is the only check that notices
  if a decided chat proposal gets its buttons back, and nothing runs it automatically.
- After a schema change: `python -m factory_graph.api.schema --gen ui`.
- The OpenCode Go key is in `~/.config/factory-graph/env`; load it only for a test run, never print it.
