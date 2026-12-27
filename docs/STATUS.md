# Status

Read this first when resuming. Plan: `docs/PLAN.md`. Decisions: `docs/BRIEF.md`. Work happens in
`~/dev/worktrees/factory-graph/<slug>`, integrated into `dev` with `factory-commit`; `main` is not touched, nothing is pushed.

## Done and verified

| What | How it was verified |
|---|---|
| Native harness with real OpenCode Go models | 4 tiny real calls: deepseek-v4.1-flash (write), glm-5.3 (verify), qwen3.7-plus, step-5 (read): all OK |
| Claude Code with only our MCP tools is possible | Haiku spike in a hostile folder: only our tools visible, no hook or foreign MCP server ran |

## In progress

- Stage 1: one real ticket end to end, security review of `GitWorkspace` secure/quarantine, fallback for build, Claude write path.
- `docs/ARCHITECTURE.md` (factory-architect), `docs/UX.md` (factory-design).

## Not verified

- How a provider words a reached usage limit.

## Next

Stages 2 to 6 of the plan.

## Notes

- The OpenCode Go key is in `~/.config/factory-graph/env`; load it only for a test run, never print it.
