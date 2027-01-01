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
| Merge the user's own local branches, and the new merge step of every ticket | `merge-branches/sec-3.md`, `merge-branches/rev-3.md`, both round 7 | General and security reviews with reproductions; thousands of random merges compared with plain git; QA in Chromium with the demo harness |
| MCP server for chats outside the app: requests that the user confirms | `mcp/sec-1.md`, `mcp/rev-1.md` | General and security reviews; QA with an installed copy, real Claude Code and Codex clients with throwaway configurations |
| Model lists from each provider, the agent panel, and the model under each agent's name | `models/sec-1.md`, `models/rev-1.md` | General and security reviews; browser scripts with fake providers (`ui/e2e/models.mjs`, `agent-panel.mjs`); real lists from OpenCode Go and Claude Code |
| Create agents and pipelines from zero, and set the default from the editor | `creators/rev-1.md` | General review with the demo service in Chromium; `ui/e2e/creators.mjs`; the blank work and research pipelines ran to the end with the demo harness |
| More actions in the project's chat: cards with facts and warnings, and buttons that open a screen | `chat-all/sec-1.md`, `chat-all/sec-2.md`, `chat-all/rev-1.md` | General and security reviews; `ui/e2e/chat.mjs`; every kind went from a real proposal to its effect in Chromium with the demo service |
| Remaining usage of the account in the Usage tab (OpenCode Go and Claude) | `quota/sec-1.md`, `quota/rev-1.md` | General and security reviews with a fake server and a fake `claude`; `ui/e2e/quota.mjs`; one real read of each report by the service |
| Stops that explain themselves, with one button that applies the fix | `auto-fix/sec-2.md`, `auto-fix/rev-2.md` | General and security reviews; `tests/test_rescue.py` with the real sandbox and git; `ui/e2e/stops.mjs`; this repository with `make test` in an isolated service, diagnosed by glm-5.3 |
| Subdivision of complex tickets, turn-limit continuations, and the intake complexity estimate | Final review ACCEPT (`rev-final`, finding F1 — the split-depth guard never fired for real children — fixed in `a838f81` and re-accepted; one LOW and two INFO findings closed as no-action) | Demo-harness e2e (`tests/test_graph_split.py`), the full suite, `ui/e2e/split.mjs` in Chromium, the milestone runs incl. system Python 3.14, and the reviewer's through-the-queue reproduction |

QA clicked these for real in the native window: add project, "Probar", merge apply, import apply, save an agent, and more than 20
desktop notifications (dunst). Its report is `~/.cache/factory-graph-qa/report.md`. Screens changed after c21b9ec (chat proposals,
import preview, service start) were checked in Chromium; of those, only the start button was also clicked in the packaged app.

With real models, on an early version of the engine and from the command line: one ticket from plan to integrated (lead and review
on Haiku, build on deepseek-v4.1-flash), and one small call each to deepseek-v4.1-flash, glm-5.3, qwen3.7-plus and step-5 through
OpenCode Go. Claude Code as builder was one single role call, not a ticket.

One branch merge with real models, by the user on their own project (28 Dec 2026): two branches into `main`, from start to merged. Every
step ended well: the resolver (deepseek-v4.1-flash through OpenCode Go) ran twice, then checks, tester, reviewer and the merge. Nobody here
reviewed how good its resolution was.

## Never tested

- A work ticket with real models on the current engine, service and app: they all ran with the demo harness. Start with a small ticket
  in a throwaway repository.
- A work ticket with real models through a real split end to end: pending the smoke; the split flow has run with
  the demo harness, the suite and Chromium, not with real models.
- The exact `error_max_turns` subtype observed live from Claude Code: the string was verified against the
  installed 2.1.358 binary and pinned in the test, but no real turn-limit transcript was observed (the probe hit
  the account's weekly limit).
- The release build of the app beyond the welcome screen, connecting and the start button.
- `pacman` install, upgrade, removal and rollback.
- The unit under a live systemd user manager: enable, start with the session, the restart limit, a masked unit.
- A real Secret Service keyring.
- How a provider words a reached usage limit.
- Heavy load, a dependency audit, git versions other than 2.56.1, and other file systems.
- More than that one branch merge with real models, and the quality of a conflict they resolve. Our own tests of it used the demo harness and
  Chromium, not the native window.
- The project chat was tested with real models (glm-5.3 and Claude Haiku, 28 Dec 2026) up to a ticket created and a change requested
  from its buttons, in Chromium. With glm-5.3, nine more requests, by the service's API: pause, merge two branches, change the
  settings and remove the project (all confirmed), four that only open a screen, and a file that tries to steer it, which it refused. Not
  tested: what the agents then do with them, the new cards with a real model in the window, the other new actions, and the native window.
- The model list of the Anthropic API with a real key, and the model list and agent panel in the native window.
- Account usage in the window with a real account: the service read both real reports once (OpenCode Go and Claude Code 2.1.358, 28 Dec 2026,
  no model called), the window only fakes. Claude's report is experimental and may break with an update of its command; then the app shows
  "No disponible para este proveedor".
- The model shown under an agent when a real provider reaches its limit: only with the demo harness.
- The agent that looks at a stuck one (`watch.py`) ran with real models on 31 Dec 2026, in a throwaway project with the wait lowered to 20 s:
  Opus chose cut, wait and ask as expected, once each, and two Sonnet builders went on after a cut and reported the check as not passed.
  Not tested: a native builder (OpenCode Go was at its monthly limit), a look at a full context, the question that follows an `ask`, and
  the limits for requests and for runs that only read, which only have tests with fakes. No independent review yet.
- The MCP server with a real model that calls its tools, with OpenCode as the client, and its cards in the native window.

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

Merges, and merging the user's own branches. Nothing here loses work without notice, except where it says so:
- Uncommitted changes in files that the merge touches are joined with it. If the machine loses power in the instant between the index and
  the files, and the merge renames or deletes files, the next click can say that the same lines changed, or leave a deleted file behind as
  untracked; a file that was being written in that instant can be left cut, and the next click takes that for a change of the user's. The
  changes are under `refs/factory-graph/uncommitted/`; nothing deletes those refs, and `git push --mirror` would publish them. Files with
  a `filter=` attribute, such as Git LFS, are not joined: the merge says that git could not do it.
- If a write fails in the same instant in which an editor has emptied a file to save it, that save can be lost. If the merge had written a
  file of more than 64 MB, nothing is put back: the error names the ref with the changes. Putting back takes one git call for each file:
  1,000 new files took 66 s, with the index locked.
- If git is killed by its 120 s limit right after it wrote its index, the files are not put back and the error does not say it. The changes
  are in the ref. After a failed write, a submodule that the merge adds leaves an empty folder that the next click calls the user's, a file
  marked assume-unchanged stays as git left it, and an empty folder of the user's where the merge adds files is removed.
- Killed in the middle, the service leaves `.git/index.lock`, and the next click says that a git operation is half done: delete that file.
- With a sparse checkout, new files of the merge outside it show as deleted until `git sparse-checkout reapply`. A file added with
  `git add -N` that the merge adds too, or one marked assume-unchanged or skip-worktree that it changes, stops the click and not the card.
- Edits after DevOps started joining open another ticket, without the limit of 5, and the earlier one stays open. When one of them lands,
  the others say merged too, though their result was not used. With `autocrlf=input` a joined file ends with LF.
- When DevOps joined the changes and what was staged does not fit by itself, nothing stays staged. Changes joined by DevOps with a real
  model were never tried.
- With a file stored with CRLF and marked as text in HEAD, a ticket that changed nothing may be refused.
- When a binary file marked as text stops a merge, the message names the file but does not say that `-text` in `.gitattributes`
  solves it. A repository that already has a binary file with CRLF under an explicit `* text` cannot merge until it gets `-text`.
- A binary file without any NUL byte, marked `text` by name, can be stored with its line endings changed, without notice.
- An encoding (`working-tree-encoding`) changed in `.gitattributes` with no merge pending, or a file edited but left in the old
  encoding during a conflict, can store wrong text without notice. A conflict left half way by an older version in such a repository
  too: abandon it and merge again.
- A right answer can be sent back until the round limit when the destination stores raw UTF-16 or latin1, the branch adds the encoding,
  and the resolver keeps the destination's `.gitattributes`. If the resolver drops an `eol` line, the files are stored with the other
  line endings; the diff shows it.
- A file stored with an expanded `$Id$` and the `ident` attribute stops the merge, and so does `core.symlinks=false` with a UTF-16
  pattern that matches a link.
- If the branch being merged is deleted or moved and `git gc` removes its commit while a conflict is open, the ticket stops; abort
  works. A ref per ticket would keep the commit.
- Aborting a merge with a submodule moved on both sides fails.
- After a SIGKILL, `index-*`, `merge-*.git` and `written-*` stay in the state directory's `gitflow/tmp`. Nothing cleans it.
- Ignored files saved before a merge have no size limit.
- Switching the destination branch in the last instant of apply is not caught.
- Creating a branch merge is refused after 20 s, which a very deep history without a commit-graph can reach; the message says how to
  write one. Renew and apply have no time limit. Two slow projects can take the three places for reading.
- A FIFO in the repository makes preparing the worktree fail after up to 120 s.
- A user's ref called exactly `refs/factory-graph`, `refs/factory-graph/pins` or `refs/factory-graph/merge` breaks creation or the result.
- The user's own `merge.*` settings and merge drivers do not count.
- Large merges are slower than before: 20,000 files took 2.5 s, against 0.9 s.

Requests from outside chats (MCP). None of these starts anything without the user's confirm:
- After a project is removed and added again, the same request within 24 hours is answered as discarded by the user, who never decided it.
- A request filed at the moment its project is removed can stay pending for a later project with the same id.
- The card of a change shows the title of its ticket, not its id: two tickets with one title look the same.
- A field with only Unicode spaces passes and does not count for the 20,000 characters; the socket's 1 MiB line is the cap.
- Text with Windows line endings shows `\u000d` at the end of each line in the card.
- `claude mcp list` checks the server only in a folder that Claude Code trusts.
- No test fails if one of these guards is removed: `now=False` when a change is confirmed, the card text made by `templates.render`,
  a target cancelled before the confirm, `notify` forced to false, the owner check of the socket path. All five are in the code.

App and service:
- From `docs/UX.md`: Ctrl+Tab between projects, right-click menu on tickets, a warning about a similar ticket, and "Tenés cambios
  sin guardar" are missing.
- Pressing start while the old service is still stopping can show an error for a moment.
- If the service is started without systemd and never connects, the error still suggests `journalctl`.
- A project file that cannot be read is skipped by `project.list`, so the project disappears from the app without a reason.
- The project page lists at most 200 tickets, with no way to reach the rest.
- A chat proposal decided in another client keeps its buttons if it is older than the newest 100 messages; pressing one gives a clear
  error.
- After a save conflict the pipeline editor says to open it again to see the current version, but that brings the draft back: the
  current version appears with "Descartar", and it is the one read when the editor was opened. Saving over a newer one is refused.
- If two providers of one agent offer a model with the same name, the hover text can name the wrong one of the two.
- What is typed for a ticket's question is kept until the window closes, not after. After cancel and retry, or in a
  repeated "no provider available" question, the old unsent text can show again; it is never sent by itself.
- Ids are cut at 32 characters, so two long names can collide: the message says that the name is taken and does not show the id. Nothing
  is overwritten. A pipeline named like a built-in one gets a longer, general message.
- A new blank pipeline opens with about 20 notes, almost all about agents it does not use; the useful one is easy to miss.
- Starting from an existing pipeline does not copy how its pieces were arranged.
- A blank merge pipeline was run only without a conflict that needs solving: the demo agent does not solve one.
- Account usage: after a failed read, the earlier numbers stay with their reading time, however old. A personal Claude skill named "usage"
  might replace the built-in report and spend some of the account; not tried.
- Stops with a fix: only uv, pnpm, npm, cargo and go projects have a command to download dependencies; others get an explanation. It needs
  bubblewrap with overlays (0.11). The downloads have no size limit. "Probar" does not use them yet. A ticket that changes how the project is built
  or the settings of its package manager gets no such button. Any edit of `package.json` or `pyproject.toml` needs a new press if the checks
  then miss the packages.
- The card of a stop: the agent's explanation does not mark hidden characters (the list of changes does), a very long check scrolls inside
  its box, and only the first 20 files are listed.
- A check that starts failing for a reason of the machine after it ran here once (a program was uninstalled, the disk is full) is treated as
  a failure of the code until the round limit.
- Downloads made for a ticket that adds an install script do not run it (that is on purpose), and are used again after the ticket lands, until
  a package file changes or 14 days without use.
- The check for archives among the lock files misses unusual ways to write a tar checksum. No pnpm tried (9, 10 and 12) installs an archive
  written only in text, so nothing gets through today; `auto-fix/rev-2.md` has a stricter version.
- A ticket with checks of its own (only from the command line) forgets the ones a press replaced if it fails and is started again.
- Text typed at the stop "commit refused" reaches no agent; the button's instruction does. Several queued tickets of a project that stop for
  the same reason each repeat the early run of the checks (the diagnosis is shared while the integration branch does not move).
- Checks changed by hand to some that already fail before the ticket: the tickets that were stopped stop once more, as if an agent had
  proposed them. Any text makes them go on. A new ticket does not stop.
- `config.toml` edited by hand while the service runs: the workers read the new sandbox folders and time limit, the service the old ones
  until it restarts. If a folder was added, a download asked meanwhile is asked again after each press. Restart the service after the edit.
- A ticket that starts again and whose only leftovers are files that git ignores still shares its diagnosis with the others.
- The early run of the checks adds their time to the first ticket after each change of the checks, the settings or the lock files.
- In the pipeline editor the red return lines are drawn over their own labels.
- Claude Code reports `opus` and not a version, so an agent set to `opus` shows "Opus" without a number.
- A model list request has no upper limit in time if the provider sends its answer very slowly, or endless "100 Continue" answers: then
  it keeps one processor core busy until the provider closes or the service restarts. Only a provider that the user added can do it.
- Smaller points of the model lists (`models/sec-1.md`): if a provider's address and key are both replaced within the instant between
  reading one and the other, the new key goes to the old address; the HTTP library would log a provider's status line at log level
  INFO, which the service does not use; a very long list (270,000 names) costs a few seconds of processor before it is cut at 2,000.
- Chat: with more than 500 branches it can say that an older one does not exist; some git errors show its model the folder of the
  repository; a badly malformed proposal loses the whole answer.
- The reviews and approvals that a new pipeline loses are read when the card is prepared: if you edit that pipeline before pressing the
  button, the card does not show the new loss. Removing a project with a running ticket, or changing the integration branch with tickets half
  done, is refused with a general message.
- Text being written in the chat box is lost when leaving the project page.
- With two windows open, a card decided in one shows in the other the text edited there, not the one that was sent.
- Chat cards: a project name with line breaks can look like one more row; two names in Hebrew or Arabic are drawn in the opposite order;
  letters that look alike are not marked (nor in the rest of the app); a change to a merge ticket does not say that it makes a new one.
- `read_file` cuts a file into pages before hiding stored keys, so part of a key saved in the repository can reach a model's provider. The
  ticket texts in each chat message are cut at 1,500 characters before hiding keys, with the same effect for a key right at the cut.
- The card that takes the chat back to its default model names only the first model of the chat agent, not the next one, which can be from
  another provider.
- If a change confirmed in the chat ends up in a new ticket, the chat still names the old one; the new one is in its ticket list.
- The chat reads every change that a ticket has waiting, with no limit on how many.
- Some texts from the service are still in English ("abandoned by user").
- Every command takes about 1 s to start (2.6 s before the AI libraries waited for their first use, 1 Jan 2027, measured here).
- The test-suite speedup is parallel runs, not shorter waits: the 40 s waits in `tests/test_flow.py` are genuinely
  tight and stay unscaled. `FACTORY_TEST_WAIT_SCALE` is an opt-in (default 1.0) covering only five short waits and
  stays off for acceptance runs.

Checks of this repository inside the factory's sandbox:
- Tests that start a sandbox of their own cannot run there, and `test_cancel_job_kills_the_child_model_process` fails one time in
  four there and never outside (36 runs each); the reason is not known. The checks of the project leave them out: run `make test` outside.

Plans of an app:
- The chat cannot create a project; the window can.
- Outside agents (MCP) cannot ask for a plan.
- A project cannot choose another pipeline for its plans; the agents of the built-in one can be edited.
- The tickets run strictly one after another, also those that do not need each other.
- An accepted list cannot be edited as a whole: its tickets are changed or cancelled one by one.

A ticket that is too big:
- A builder that notices it with much already written goes on: nothing hands written code over to subtickets.

Repairs without a press (`autofix.py`):
- The token limit is looked at when a ticket stops, not while an agent works, and counts `input_tokens` as each harness reports them:
  the native one includes what came from the cache, Claude's does not.
- A ticket that adds a package always asks, even for a well-known one.
- The chat cannot change `on_stop`.
- `workspace_error`, `merge_stuck` and `integrate_error` get one look and one new try; no agent can repair a repository.

Stuck agents:
- The diff of a running ticket does not show what a command writes until that command ends, and is not refreshed while a repository
  exists inside the worktree.
- A look counts per worker: after a restart a run can be looked at twice more. An abandoned look ends alone, so it can cost up to 240 s of a
  model after the command ended.
- A claude role that only reads is not looked at or stopped by its context, which claude manages itself; only its commands are.
- `request_timeout_s` counts the whole answer: a very long one from a slow model can pass 600 s. Raise it for that provider.
- Changing a provider in the app rebuilds its entry without `request_timeout_s` or `max_output_tokens`.

## Next

1. The user's first real install and first real ticket; fix what they find.
2. License and upstream URL, needed before publishing: the package says `license=('unknown')` and has no `url`.
3. The deferred items above, import preview first.

## Notes

- Suite: `make test`, or `uv run --frozen pytest -n 10`: about 8 min on 12 threads (1 Jan 2027). `--dist worksteal` is the default
  in `pyproject.toml`: without it one process keeps a queue of slow tests while the others wait (18 min with the same 10). The
  package runs on the system Python 3.14, so run it there too:
  `uv run --frozen --no-managed-python --python /usr/bin/python3.14 pytest -q`, with its own `UV_PROJECT_ENVIRONMENT`.
- `tests/test_flow.py` waits 40 s for each step, which is genuinely tight and stays unscaled; `FACTORY_TEST_WAIT_SCALE`
  (default 1.0) is an opt-in for five short waits only, off for acceptance runs.
- UI checks: `tsc`, `vitest`, `vite build`, and the scripts in `ui/e2e` (see ARCHITECTURE). `chat.mjs` is the only check that notices
  if a decided chat proposal gets its buttons back, and nothing runs it automatically.
- After a schema change: `python -m factory_graph.api.schema --gen ui`.
- The OpenCode Go key is in `~/.config/factory-graph/env`; load it only for a test run, never print it.
