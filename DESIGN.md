# factory-graph: design

A standalone software factory. It takes tickets from its own queue, plans, builds, checks and
reviews them with model-driven roles, and integrates accepted work into a local branch. LangGraph
orchestrates; everything else is in this package.

Runtime requirements: Python 3.11+, `git` 2.44+, and `bwrap` (bubblewrap) to let agents run commands.
`claude` is optional. It never calls hc, herdr, opencode or anything from the repository it was born in.

## Modules and ownership

| Module | Contents | Imports allowed |
|---|---|---|
| `contracts.py` | types and ports (done; change only through the lead) | pydantic |
| `config.py` + `defaults.toml` | declarative roles, models, providers, limits | contracts |
| `secrets.py` | API keys out of the environment, `redact()` | – |
| `queue.py` | SQLite ticket queue, claims | contracts |
| `gitflow.py` | `Workspace` implementation | contracts, proc |
| `proc.py` | run an argv: exec, clean env, PDEATHSIG, group kill, bounded output | – |
| `sandbox.py` | bubblewrap command runner (`Checks`) | contracts, proc |
| `harness/files.py` | path-confined file access | contracts |
| `harness/tools.py` | tool schemas and dispatch per `Access` | contracts, sandbox, files |
| `harness/models.py` | `ModelClient` protocol, Anthropic and OpenAI-compatible clients | contracts, secrets |
| `harness/native.py` | the agent loop | the four above |
| `harness/claude_code.py` | runs the installed `claude` binary headless with our ToolBox over MCP | contracts, secrets |
| `harness/mcp_server.py` | MCP JSON-RPC server over a Unix socket for a `ToolBox` | contracts, `harness/native.py` |
| `harness/mcp_relay.py` | stdlib-only stdio <-> Unix socket relay | – |
| `harness/fallback.py` | `FallbackHarness` | contracts |
| `harness/fake.py` | scripted `FakeHarness` | contracts |
| `harness/registry.py` | name -> factory | contracts, config |
| `graph.py` | nodes and routing | contracts, langgraph |
| `app.py` | the only place that wires implementations | everything |
| `worker.py` | claim, run/resume a graph, record the outcome | queue, app |
| `cli.py` | argparse CLI | worker, queue, app |
| `prompts/*.md` | `contract.md` + one file per role | – |

## Invariants (tests must exist for each)

1. **No false done.** A ticket becomes `done` only from `outcome == "integrated"` *and* a fresh
   `Workspace.is_integrated(ws, sha)` for the sha that `integrate` returned. A ticket without changes is
   a question to the user, not a success. Every other path, including exceptions, ends in another state.
2. **What was reviewed is what lands.** Verdicts are bound to `Workspace.snapshot()`. `commit()`
   refuses a different tree. Any change after review invalidates every verdict. One exception: a clean
   merge of a reviewed commit with the integration tip needs no new review *if* at least one configured
   check passed on the merged tree.
3. **Only a valid accept accepts.** `Verdict` is strict; a missing/invalid verdict, a harness
   failure or an accept that lists blocker/major findings is never an accept.
4. **No self review.** build is never the reviewer, the reviewer gets a fresh session without the
   builder's transcript, and the config is rejected if `review` can write.
5. **One ticket, one worker; one ticket, one worktree.** Also after a crash.
6. **Access is enforced by code, not by prompts.**
7. **Keys** never reach a child process environment, a prompt, a log, a session file or a checkpoint.
8. **Nothing is ever pushed**, and the user's checked-out branch and files are never touched.
9. Every loop is bounded.

## Config

`defaults.toml` ships in the package. The user file is `--config`, else `$FACTORY_GRAPH_CONFIG`,
else `$XDG_CONFIG_HOME/factory-graph/config.toml`; it is deep-merged over the defaults. Unknown keys
are errors. **Nothing is read from the target repository**: a repo could redirect a provider's URL or
switch the sandbox off. State lives in `--state-dir`, else `$FACTORY_GRAPH_STATE`, else
`$XDG_STATE_HOME/factory-graph` (created 0700): `queue.db`, `checkpoints.db`, `sessions/`, `locks/`,
`worktrees/`.

```toml
[providers.claude-code]     # default for lead, architect, review, security: the user's own Claude login
harness = "claude-code"      # which harness runs this provider's models; "native" when omitted
# binary = "claude"

[providers.anthropic]        # alternative: API key, billed per token. Not in any default chain, so a
kind = "anthropic"           # subscription limit never starts billing an API key by surprise
api_key_env = "ANTHROPIC_API_KEY"
# credentials = "sdk"  # instead of api_key_env: let the SDK find an `ant auth login` profile

[providers.opencode-go]
kind = "openai"
base_url = "https://opencode.ai/inference/go/openai/v1"
api_key_env = "OPENCODE_API_KEY"
session_header = "x-opencode-session"   # required by OpenCode Go
# supports_reasoning_effort = true       # send the role's effort; off by default, some endpoints reject it
# request_timeout_s = 600                # one request with its retries; native providers only

[harness]
max_handovers = 2
limit_cooldown_s = 600      # also how long a ticket waits when every provider is down
watch_after_s = 300         # a command of a writing role that runs longer is looked at by a reading one; 0: never

[harnesses]                 # name -> "module:factory"; a new harness is one module + one line
native = "factory_graph.harness.native:create"
claude-code = "factory_graph.harness.claude_code:create"

[roles.lead]                # one table per role
models = ["claude-code/opus", "opencode-go/glm-5.3"]   # first is primary, rest fallbacks
effort = "high"             # optional; timeout_s and max_turns optional too
access = "read"

[sandbox]
mode = "required"           # or "off": explicit, unsafe, commands run as you
network = false
extra_ro_paths = []         # toolchains outside /usr, e.g. "~/.cargo/bin"
command_timeout_s = 600     # the project's checks; a project may set its own
agent_command_timeout_s = 900  # one command of an agent, when that is shorter than the limit above
max_output_chars = 30000

[limits]
build_rounds = 3
conflict_rounds = 2
followups_per_ticket = 5
followup_depth = 1
max_diff_chars = 200000     # a larger diff needs the user's consent before review
crash_claims = 3            # a ticket whose worker died this many times in a row fails
limit_waits = 24            # times a ticket waits for providers before asking the user

[git]
integration_branch = "dev"

[repos."/abs/path"]         # per target repo, trusted because it is in the user's file
checks = ["make test"]
network = false
extra_ro_paths = []
```

Default roles. Access is fixed as below; config may only lower it.

| role | models | access | output |
|---|---|---|---|
| lead | claude-code/opus, opencode-go/glm-5.3 | read | plan |
| architect | same | read | report |
| review | same | read | verdict |
| security | claude-code/opus, opencode-go/step-5 | read | verdict |
| build | opencode-go/deepseek-v4.1-flash | write | report |
| release | opencode-go/deepseek-v4.1-flash | read | report |
| qa | opencode-go/glm-5.3 | verify | verdict |
| product | opencode-go/glm-5.3 | read | report |
| design | opencode-go/qwen3.7-plus | read | report |

## Queue (`queue.py`)

SQLite, WAL, `busy_timeout`, `STRICT` tables, 0600 file. `tickets(id, title, details, repo, priority,
state, checks_json, parent_id, depth, dedupe_key, created_at, updated_at, attempts, cancel_requested,
question_json, answer_json, error, result_json, generation, crashes, waits, not_before, retry_requested)` and append-only `events(ticket_id, at, kind, data)`.
Ids are short and unique: `t-` + 8 hex.

States: `queued running needs_you failed done cancelled`. All changes go through one
`_transition(id, from_states, to_state, **fields)` that is a guarded `UPDATE ... WHERE state IN (...)`
and raises `StateError` when no row matched.

- **Claim.** `claim()` returns a `Claim` context (ticket + held lock) or None; with `stop_on_crash=True` it returns the `CRASH_STOP` sentinel after recording the crash-limit failure instead of scanning on. In one
  `BEGIN IMMEDIATE`: take candidates by priority (high, normal, low) then creation order, and for each
  try a non-blocking `flock` on `locks/<id>.lock`; the first that locks becomes `running`. Candidates
  are `queued` tickets whose `not_before` has passed and `running` ones whose lock is free (their worker
  died: `crashes += 1`; past `crash_claims` it becomes `failed` and the search goes on. Any recorded
  outcome resets `crashes`). The lock is held
  until the claim closes, so the kernel releases it on any crash: no heartbeats, and a suspended
  laptop cannot lose a ticket. Lock fds are not inheritable. The lock file is never deleted.
- **Finish.** `claim.done(result)`, `claim.needs_you(question)`, `claim.failed(error)`,
  `claim.release(reason, delay_s=0, waited=False)` (back to queued, e.g. Ctrl-C, or with a delay and
  `waits += 1` while providers are down; other outcomes reset `waits`), `claim.cancelled()`. Only valid while the
  lock is held. Leaving the context without one of them records `failed("worker error")`.
- `answer(id, text)`: only from `needs_you`; stores `{interrupt_id, text}` and queues the ticket.
- `retry(id)`: from `failed` or `cancelled`; queues it and it resumes from its checkpoint. When that
  graph had already finished, the worker calls `claim.new_generation()`: `thread_id` and session ids
  contain the generation, so a finished run is never replayed.
- `cancel(id)`: `queued`/`needs_you`/`failed` become `cancelled`; `running` sets `cancel_requested`,
  which the worker honours between graph steps.
- `set_priority`, `list`, `get`, `events`, `add(...)`.
- `add_followup(parent, key, title, details)`: implements `FollowUps`. Same repo and checks as the
  parent, low priority, `depth = parent.depth + 1`; idempotent on `(parent_id, key)`; ValueError past
  `followups_per_ticket` or `followup_depth`, so tickets cannot breed without end.

## Git workflow (`gitflow.py`)

The worktree content is written by a model, so every git call made *outside* the sandbox treats it as
hostile.

- All git runs through one helper: argv list, no shell, resolved once to an absolute `git` path found
  on the sanitized host PATH (`proc.host_path` keeps only absolute, non-empty entries; a missing git is a
  clear `WorkspaceError`), minimal environment (sanitized PATH, HOME, LANG, `GIT_TERMINAL_PROMPT=0`,
  `GIT_CONFIG_NOSYSTEM` not set, no inherited `GIT_*`), a timeout, and
  `-c core.hooksPath=/dev/null`, `-c hook.<event>.enabled=false` for every event in githooks(5) plus
  `post-index-change`, `-c core.fsmonitor=false -c safe.bareRepository=explicit
  -c submodule.recurse=false -c protocol.allow=never -c commit.gpgSign=false`,
  `-c rerere.enabled=false -c rerere.autoUpdate=false`. In the worktree it passes explicit
  `--git-dir=<repo>/.git/worktrees/<id>` and `--work-tree=<path>`, never discovering `.git` from the
  worktree.
- **Config hooks, filter and merge drivers** from the user's or repo's config would run worktree code on
  the host. For every git command (not only a subset), the helper lists `^(filter|merge|hook)\.` keys:
  each filter driver is overridden (`filter.X.clean=`, `.smudge=`, `.process=`, `.required=false`), each
  merge driver (`merge.X.driver=false`), and each configured hook by its own name
  (`hook.<name>.enabled=false`). `prepare` refuses a repo whose tracked attributes use a `filter`
  (Git LFS and similar), deciding with `git check-attr --source=<tree> --stdin -z filter` over the
  tree's paths (with `core.attributesFile` disabled, system attributes ignored and the check run
  against an empty private git dir sharing only the repository's objects, so `.git/info/attributes`
  cannot block a ticket) and keeping the clear error message naming the `.gitattributes` file that
  holds the rule. That private dir is checked and repaired under a per-format lock; a damaged copy is
  moved aside before rebuilding, and a failed check does not delete a healthy copy. Git children
  force `LC_ALL=C.UTF-8` so error classification does not depend on the user's locale.
- Every git child starts by exec with PDEATHSIG=KILL, so none outlives a killed worker. `prepare` removes
  a leftover `index.lock` in this ticket's own git dir (the caller holds the ticket lock).
- Before any such call, `_assert_safe(ws)`: the worktree's root `.git` is a regular file with the exact
  content recorded at creation, and no other entry named `.git` (any case; plus an entry with the inode
  the literal name `.git` resolves to on a casefold folder) exists below it. An agent could otherwise
  plant a nested repository whose config runs a program. A changed root `.git` raises `WorkspaceError`.
  The walk uses directory descriptors (`openat` with `O_NOFOLLOW | O_DIRECTORY`, `scandir(fd)`,
  `fchmod(fd)`, `renameat` with dir fds), so a swapped symlink is never followed and paths longer than
  PATH_MAX work. Depth beyond `min(1000, soft_nofile_limit // 2)` directories moves that whole
  subtree to quarantine as one entry and reports `WorktreeRepairable`, never leaving it unscanned.
  A nested `.git` is moved to
  `<state>/quarantine/<ticket>/<call>/<entry>/entry` (`secure`; one numbered call folder per call,
  numbered entry folders inside, mode 000 on each entry folder, and `log` next to `entry`). The log line
  is written before the move; a missing log is a reported event, never a rollback. If quarantine or the
  move cannot be created, the `.git` entry is renamed in place to a neutral
  `quarantined-entry-*` name (not `.git`), and the failure is visible. Every nested `.git` entry is
  moved individually; a containing folder is never quarantined whole for that reason. Work continues:
  moved files then count as ordinary files and show in the diff.
- The worker calls `secure` whenever it stops working on a ticket, because the user may run git there.
  It also calls `Workspace.secure_ticket(ticket_id)` from the stored record (without `prepare`) when
  `prepare` fails and for tickets whose crash limit `TicketQueue.claim()` reached. A crash-limit
  failure records a `needs_secure` event in the same transaction as `failed`; the worker secures those
  tickets under their ticket lock before claiming another one and clears the marker with
  `clear_crashed()` after securing, so the work survives a killed worker. `secure_ticket` validates the
  root `.git` like `secure`, after moving nested entries. If securing fails, the ticket keeps its state
  but its error (or its `question.context["warning"]`) gets the sentence
  `The worktree may not be safe for git: <reason>. Do not run git there.`
- `diff`: merge-base(HEAD, integration tip) -> *snapshot tree*, so untracked files are included, with
  `--text --no-ext-diff --no-textconv --ignore-submodules=none --no-renames` (`-diff` attributes would
  otherwise hide code from the reviewer). While a merge is pending, compare with the integration tip.
  `files` comes from `--name-only -z` and is never truncated.
- `export`: temporary index + `--attr-source=<tree> checkout-index` into
  `<state>/exports/export-<id>` (with a sibling lock file held for the export's lifetime). Attributes
  come from the tree, never from (possibly ignored) files in the worktree. On exit owner access is
  restored before deleting; a deletion failure is logged and never replaces the check result or an
  exception, and deep trees are removed without holding a descriptor per level. Locks are revalidated
  against their path after `flock`, so cleanup cannot delete a live export. At worker start leftover
  export folders are removed only when their lock can be acquired, so a live export is left alone.
- `prepare`: branch `factory/<ticket_id>` and worktree `<state>/worktrees/<ticket_id>`, from the
  integration branch if it exists, else from the repo's default branch (origin/HEAD's local or remote
  branch, main, master, trunk, current HEAD). Existing and registered: return it unchanged. Half
  created (branch without worktree, stale registration): repair. A directory not registered as this
  repo's worktree: `WorkspaceError`, never deleted.
- `snapshot`: `git add -A` into a *temporary index* (`GIT_INDEX_FILE` in the state dir, seeded from the
  real one *with its mtime*, or git would trust racy stat data) and `write-tree`. A path git refuses
  (unreadable file, Windows-alias name such as `.git `, symlinked `.gitmodules`, ...) raises
  `WorktreeRepairable` naming the path. During an unresolved merge, a conflicted file is opened through
  descriptors without following links and read in bounded blocks; one still holding conflict markers
  (`<<<<<<< `/`>>>>>>> ` lines) raises `WorktreeRepairable`.
- `commit`: detaches plain gitlink entries from the real index, then `add -A`, `write-tree` must equal
  `expected_tree`, then commit (concludes a pending merge). Already committed (clean, HEAD tree equal)
  returns HEAD. Identity: the user's git config; without one,
  `factory-graph <factory-graph@localhost>`.
- `merge_integration`: `up_to_date` when the integration branch is an ancestor of HEAD; otherwise
  `--attr-source=<empty tree> merge --no-edit --no-ff` (a committed `merge=union` must not hide a conflict). An already pending merge is reported again as `conflict`.
  No pending merge but a snapshot other than HEAD means an interrupted merge (or hand edits): the snapshot is
  saved as a commit under `refs/factory-graph/discarded/`, then the worktree is reset to HEAD.
- `abort_merge`: the worker calls it when a retry starts a new generation; it saves the state in the same
  place first. HEAD keeps the reviewed commit. Unreadable conflicted files get owner read access back;
  paths git skipped on the first add get owner read access and the tree is built again so their saved
  edits enter the discard ref. Clean is still skipped when anything was left out, the paths are returned
  to the worker and recorded as an `abort_left_out` event.
- `integrate`: requires a clean worktree and no pending merge. In this order: HEAD already in the
  integration branch (the user ran the command, or a crash hid our own update): `integrated`. The
  integration branch not an ancestor of HEAD: `moved`. Checked out in any worktree: `blocked` with the
  exact command for the user (moving that ref under their feet would corrupt their view). Else
  `git update-ref refs/heads/<b> <head> <old>`; a lost race is `moved`. If the branch is missing it is
  created with old = 40 zeros.
- `is_integrated(ws, sha)`: only asks whether sha is an ancestor of the integration ref.
- `cleanup`: only when `is_integrated(ws, sha)` and the branch tip is sha or already gone; `git worktree remove` + `branch -D`; missing pieces are fine.
- No code path runs a git `push`, `fetch` or `pull` subcommand; a test greps for standalone uses
  (hook event names such as `pre-push` are only config overrides).

## Command sandbox (`sandbox.py`)

`SandboxRunner.run(command, cwd, access, timeout)` runs `/bin/sh -c <command>` as an argv under bwrap,
`shell=False` on our side. The command text comes from a model or from the user's config; the sandbox,
not parsing, is what contains it.

`bwrap --unshare-all --unshare-user --disable-userns --die-with-parent --new-session --clearenv --cap-drop ALL`,
plus: read-only `/usr`, `/etc`, and `/bin /sbin /lib /lib64` as on the host (symlink or bind); `/proc`,
`/dev`, tmpfs `/tmp` and `$HOME`(=`/tmp/home`); `extra_ro_paths` read-only; the worktree at its own path
(rw bind for WRITE; for VERIFY `--overlay-src X --tmp-overlay X` when this bwrap supports it, else a
read-only bind); then `--ro-bind` of the worktree's `.git` file over itself. `--share-net` only when
network is on, together with a read-only bind of the resolved target of `/etc/resolv.conf`. Children are
started by exec (never fork-only) with PDEATHSIG=KILL. `git` does not work inside: the worktree's `.git`
points into the hidden repo (say so in the tool description and README). In VERIFY each command starts
fresh, so writes do not persist between commands (say so too). Environment: PATH, HOME, LANG, TERM=dumb, CI=1, PYTHONDONTWRITEBYTECODE=1 only. stdin is
`/dev/null`. Home, the state dir, the main repo (and its `.git/config`, which may hold a token),
`/run`, `/var`, other tickets' worktrees and sockets are not visible. `extra_ro_paths` that equal or
contain `$HOME`, the state dir or `/` are rejected.

Output is read incrementally into a bounded head+tail buffer, redacted. Timeout kills the process group
(the PID namespace takes the rest). Missing bwrap or a failing self-test with `mode="required"` returns
`CommandResult(exit_code=None, error=...)`: it never falls back to running unsandboxed. `mode="off"`
runs the same argv without bwrap, with the same clean environment, process group, limits; for
VERIFY it then refuses, because it cannot discard writes.

Access READ always refuses.

## File tools (`harness/files.py`)

`Root(path)` holds a directory fd. Every operation takes a relative path (absolute only if inside the
root), rejects NUL, `..` components and any component equal to `.git` (case-insensitive), and walks
components with `openat(O_NOFOLLOW | O_DIRECTORY)`; the last opens with `O_NOFOLLOW | O_NONBLOCK` and
must be a regular file with one link (`st_nlink == 1` for writes). Symlinks are never followed; the
error says so. Writes go to a temp file in the same directory fd + `renameat`, keeping the mode. Reads
cap at 256 KiB per call with offset/limit; binary files are reported, not returned. Search is a Python
walk (no `rg` needed), skipping `.git`, symlinks and files over 2 MiB, with a time and result cap; the
regex runs with a per-file line-length cap (document that a pathological regex is bounded by the role
timeout, not by the tool, unless run in a killable subprocess: do run it in one).

## Tools by access

- READ: `read_file`, `list_dir`, `search`, `git_diff(path?)` (from `deps.diff`: always the full file list, says when truncated)
- VERIFY: + `run_command`
- WRITE: + `write_file`, `edit_file` (exact unique replacement), `delete_file`
- all: exactly one finishing tool, `submit_plan`,
  `submit_verdict` or `submit_report`, whose schema is the pydantic model's.

A tool not in the role's set is not advertised *and* is refused by the dispatcher. Arguments are
validated with strict pydantic models before anything runs. Tool errors go back to the model as error
results; they never end the loop. Every result is redacted and size-capped.

## Native harness (`harness/native.py`)

`ModelClient.complete(system, messages, tools, model, max_tokens, session_id, timeout_s) -> Reply(raw, text,
tool_calls, stop, usage)`, where `stop` is `end | tool_use | length | refusal`, raising
`ModelUnavailable(reason)` (429, 402, spend limits, 401/403, 5xx, connection, no key), `ModelRejected`
(other 4xx) or `ContextTooLong`. `raw` is the provider's assistant message as plain JSON and is sent back
unmodified: Anthropic thinking blocks are bound to their conversation, and DeepSeek requires
`reasoning_content` on every later request that has tools. **History is append-only.**

Loop: call; persist; if `stop == tool_use` run calls in order and append all results in one message; if a
finishing tool validates, return OK; `length`: do not run possibly truncated calls, answer each with an
error result; `end` without finishing: remind, at most 2 times, then FAILED; `refusal`: FAILED. Limits:
`max_turns`, wall clock (TIMEOUT). An invalid finishing call gets the validation error back, at most 3
times, then FAILED.

Session file `<state>/sessions/<session_id>.json` (0600, atomic replace, redacted) after every step.
Same id again: a finished session returns its stored result without a model call; an unfinished one
continues. A tool call without a recorded result gets "interrupted: outcome unknown, inspect the state"
instead of being run again. Provider or model changed: start a new segment (below), never replay another
provider's raw messages.

When the last request's input tokens pass `compact_after_tokens` (150k), or on `ContextTooLong`, start a
new segment in the same session: original task + a mechanical handoff (files written, commands run with
exit codes, last texts, the files and searches already read, the latest results cut short) + "check git_diff
first; do not redo finished work". Reads are kept apart from the notes, once each, and both lists have a limit.
No history is edited.

A role with write access that has not changed the worktree since its session started is told to start
implementing at its first two compactions, and fails with "no progress" at the third. The worktree decides, by its
tree id: a command can write too. When the tree cannot be told (unresolved conflict, a repository inside the
worktree, a session from an older version) nobody is stopped.

One request gets at most `request_timeout_s` (600), retries included, and never more than the time the role has
left. When that limit passes first it is a LIMIT, not permanent, and the next model takes over; when the role's
time is over it is a TIMEOUT.

Anthropic client: `messages.stream(...)`+`get_final_message()`, `max_tokens=64000`, adaptive thinking,
`output_config.effort`, top-level `cache_control` ephemeral, `eager_input_streaming` on each tool.
No `tool_choice` forcing, no sampling parameters. OpenAI-compatible client: `chat.completions.create`
non-streaming, `max_tokens`, user agent `factory-graph/<version>`, session header when configured.
Exceptions are classified by type/status, never by message text.

## Claude Code harness (`harness/claude_code.py`)

Default for lead, architect, review and security; it supports every role up to `Access.WRITE`.
It runs the installed, unmodified `claude` binary in print mode under the user's own Claude login.
The package never opens, copies, stores or forwards Claude credentials, and never starts a login.

- **No built-in tools.** The process gets only our `ToolBox` (`harness/tools.py`), through a stdio MCP
  server that is a dumb relay (`harness/mcp_relay.py`) to a Unix socket served by us (`harness/mcp_server.py`).
  The relay has no logic or secrets. The socket lives in a per-run private directory
  `$XDG_RUNTIME_DIR/factory-graph/mcp-<random>/` (0700, fallback tempfile), with socket `s`, `mcp.json`,
  the system prompt file and an empty `cwd` subdirectory. The server checks `SO_PEERCRED` uid, accepts
  one connection at a time, bounds a line at 4 MiB (oversized or invalid JSON closes the connection),
  serialises calls with a lock, and ignores unknown MCP methods such as `server/discover` with `-32601`.
  Access is enforced by the same dispatcher as the native harness; finishing tools are not advertised
  over MCP because Claude finishes with structured output. Tool results are capped at 30 000 characters
  and every answer is made UTF-8 safe; any exception per message becomes an error reply and never kills
  the server. The listener closes as soon as it accepts one same-uid connection. Closing the server ends the
  command that is running and waits for its call, so nothing changes the worktree after the role. Losing the
  connection turns a good result into a failure when we ended it, or when claude did more than 5 s before the result.
- **Ready gate.** `initialize` echoes a known protocol version or answers `2025-11-25`; `notifications`
  (no id) get nothing; `ping` returns `{}`; `tools/call` waits up to 10 s for `ready` (set only after a
  valid `system/init`) before calling the ToolBox, so no tool can run before validation. `close()` refuses
  any call that has not yet started and joins a running call without a timeout before the ToolBox root
  closes, the session is stored, and `run()` returns. A lost server thread or dropped connection before
  `result` fails the run.
- **Empty cwd.** The `claude` process runs in that empty directory, not the worktree, so repository
  `CLAUDE.md`, `.claude` settings and `.mcp.json` are never loaded. The temp dir and ToolBox root fd are
  closed on every path; `proc.run` kills the process group, so the relay and `claude` never outlive us.
- Command (argv, prompt on stdin, cwd = empty private directory, own process group, output cap 10 MiB):
  `claude -p --output-format stream-json --verbose --model M [--effort E] --restricted --strict-mcp-config
  --mcp-config FILE --tools "" --allowedTools mcp__factory__a,mcp__factory__b,... --permission-mode
  dontAsk --permission-prompts none --disable-slash-commands --no-chrome --no-session-persistence
  --max-turns N --append-system-prompt-file F --json-schema S`.
  The mcp-config file (0600) names `factory` as the only server with `env: {}`, `alwaysLoad: true`,
  `timeout` = `timeout_s * 1000`, and runs the relay with `python -I -S`. A binary that rejects a flag is
  unavailable (LIMIT); the call is never retried with fewer flags.
- **Stream validation.** stdout is newline-delimited JSON (`stream-json`). The first `system/init` event
  must list exactly `StructuredOutput` plus our `mcp__factory__*` names, exactly one `mcp_servers` entry
  `factory` with status `connected`, no `mcp_server_errors`, and `permissionMode == "dontAsk"`. It must
  arrive before the first `assistant` event. Anything else, a stream line the parser cannot read, a line
  over 10 MiB, any callback exception, or a later `*tool_use` block with a name outside that set stops
  the run immediately through `proc.StopRun`: the process group is killed and the result is FAILED.
  Memory keeps only init validation state, the last assistant text and the last `result`.
- The prompt keeps the task and the changed-file list (the diff is a tool now, not pasted). For an
  interrupted WRITE run the prompt carries the native handoff style: recorded work notes JSON-encoded
  inside an `untrusted-notes-...` tag, an unfinished `about to` marked `outcome unknown`, and
  "check git_diff first; do not redo finished work". Notes and excerpts are redacted before cutting.
- Environment is an allowlist: HOME, filtered PATH (absolute non-empty entries only), LANG, LC_*, TERM,
  TMPDIR, USER, LOGNAME, SHELL, XDG_*, CLAUDE_CONFIG_DIR, proxy and CA variables. The binary is resolved
  once per run to an absolute path with `shutil.which` on that filtered PATH. We set
  `ENABLE_TOOL_SEARCH=false`, `MAX_MCP_OUTPUT_TOKENS=60000` and
  `CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS=0`. Every other variable is dropped, in particular
  ANTHROPIC_* and CLAUDE_CODE_USE_*: with `-p`, Claude Code always prefers ANTHROPIC_API_KEY when it is
  set, which would silently move billing from the subscription to the key. CLAUDE_CODE_OAUTH_TOKEN is a
  credential, so it is not forwarded either; use the normal `claude` login.
- Before the first run, `claude auth status` (JSON) must say `loggedIn` and `authMethod == "claude.ai"`.
  Otherwise the provider is LIMIT ("not signed in with a Claude subscription") and the fallback runs.
  Only those two fields are read; the rest holds personal data and is never logged.
- Result: the last `result` event has the same fields the native harness reads (`is_error`,
  `api_error_status`, `result`, `structured_output`, `usage`). Usage input sums `input_tokens +
  cache_creation_input_tokens`. `is_error` false, `subtype == "success"` and `structured_output` that
  validates against the role's model -> OK. Missing or invalid structured output, no result, or another
  subtype (for example max turns) -> FAILED. `is_error` with `api_error_status` 401, 402, 403, 404, 429
  or >= 500, a missing binary, unknown option, or an auth failure -> LIMIT (401/403/404 permanent); a
  known limit message is a second signal. If the process ends without result, the last
  `system/api_retry` error maps `rate_limit`, `overloaded`, `server_error` and `billing_error` to LIMIT,
  and `authentication_failed` to permanent LIMIT. Timeout kills the group -> TIMEOUT.
- Sessions and crashes: `sessions/<id>.json` stores `{"state": "running"|"finished", "notes": [...],
  "result": {...}|null}`; a file without `state` is an old finished result. A finished result returns
  without a new run. An interrupted READ or VERIFY run starts again. For WRITE, `running` is stored
  before starting; before a write/edit/delete/command effect a note `about to: ...` is persisted
  atomically and fsynced, then replaced by `ToolOutcome.note`; on resume the handoff marks unfinished
  `about to` entries outcome unknown. LIMIT and TIMEOUT are never stored as results.
- Capabilities: `enforces_access=True`, `sandboxed=True` (commands only run through our sandbox),
  `resume=True`, `usage=True`, `max_access=WRITE`.

## Fallback (`harness/fallback.py`)

`FallbackHarness(chain, max_handovers, cooldown)` implements `Harness`. It tries the role's models in
order; on `LIMIT` it marks that *provider* down for the cooldown (not when the failure is `permanent`: that is about one model or something the user is about to fix) and hands over to the next model with a
new session id (`<id>.h1`) and a takeover note: original task, why, the previous attempt's last text,
"the worktree may hold partial work; check git_diff". Only LIMIT hands over. All exhausted: LIMIT, with the
reason for every model; `permanent` only when waiting can help none of them (no key, no login, 401/403, 404).
A re-run after a crash continues the last handover session that exists rather than starting over.

## Graph (`graph.py`)

State is a `TypedDict` of JSON values only (strict msgpack is on; no custom classes in checkpoints).

```
prepare -> plan -> [product] -> [architect] -> [design] -> build -> checks -> [qa] -> [security]
        -> [release] -> review -> commit -> sync -> integrate -> finish
```

- `plan`: a `question` goes to `ask`, and the answer returns to `plan` as guidance.
- `checks`: `tree = snapshot`; no changed files -> `ask` ("nothing to land"), saying the checks did not run
  and carrying the builder's own explanation from its report (summary and risks, shortened; or a note that
  there is no report). The answer goes back to `build` with that explanation and grants one round. The
  configured commands run as one `set -e` script, each in its own subshell, in one sandbox with WRITE
  access, on `Workspace.export(ws, tree)`: what is tested is what would land, without ignored files. State
  keeps `checked_tree`. A failure is feedback to build: the command, exit code or time limit, and the head
  and tail of the output. A check that cannot start (no sandbox) goes to `ask`, never "passed". No checks
  configured is stated to the reviewer and in the result.
- `qa`, `security`, `review` produce verdicts for the current snapshot. Reject: findings become feedback,
  back to `build`. A rebuild re-runs all of them.
- Every entry to `build` does `round += 1` and is a *fresh* session that gets the plan, all feedback and
  "check git_diff first". Verdict session ids contain the tree they judge, so a stored accept can never
  be replayed for other code. The state keeps `{role: {tree, verdict}}`; `commit` first asserts that every
  required verdict is an accept for exactly `approved_tree`.
- A diff over `max_diff_chars` goes to `ask` before review; the reviewer always gets the full file list.
- An invalid verdict result re-runs that role once with a new session, then `ask`.
- After any VERIFY/READ role the snapshot must be unchanged, else `ask` (it means enforcement failed).
- `round > build_rounds`: `ask`. The answer is given to build and grants a new set of rounds.
- `commit`: `Workspace.commit(expected_tree=approved_tree)`; mismatch goes back to `checks`.
- `sync`: `merge_integration`. Unless `conflict`, route only on state, never on `merged`/`up_to_date` (a
  crash after the merge would turn one into the other): if `snapshot != checked_tree`, `checks` on the
  merged tree, then `integrate` when a configured check passed, or all verdicts again when there are no
  checks. `conflict`: `conflict_round += 1`, build resolves, then checks *and all
  verdicts* again; more than `conflict_rounds`: `ask`.
- `integrate`: `moved` returns to `sync` (at most 5 times, then `ask`); `blocked` goes to `ask`.
- `ask`: the only node with `interrupt()`, called once, with no side effects before it. Payload
  `{kind, question, context}`; `resume_to` in the state says where the answer goes. The answer `abandon`
  ends with outcome `failed`.
- LIMIT (every model of the role is down) raises `ProvidersUnavailable`; the checkpoint stays before the
  node and the worker releases the ticket with a delay and the reason, or, at once when permanent and otherwise
  after `limit_waits`, calls `claim.needs_you` with a question that has no interrupt id (any answer requeues). A LIMIT is never
  stored as a session's result.
- TIMEOUT / FAILED from a harness go to `ask` with "retry" as the suggested answer. Retrying
  uses a new session id (`attempt` counter), otherwise the stored failure would be returned.
- `follow_ups` in any valid output are queued by the graph with key `<session id>#<index>`; over the limit
  they are kept in the result as text. Roles never touch the queue.
- Session ids: `<ticket>-g<generation>-<role>-<round or tree12>-<attempt>`, computed from state only, so a crashed node re-runs
  with the same id.
- Compile with `SqliteSaver` (strict serde: `JsonPlusSerializer(allowed_msgpack_modules=[])` or the
  equivalent in the installed version), invoke with `durability="sync"`, `thread_id = <ticket>:<generation>`, an
  explicit `recursion_limit`. LangSmith tracing is forced off in-process: it would upload state.

## Worker (`worker.py`)

`run(once|drain|forever)`: claim, build the app for the ticket's repo, then
- no checkpoint: invoke with the initial state;
- pending interrupt whose id equals the stored answer's `interrupt_id`: `Command(resume={id: text})`;
- pending interrupt without a matching answer: back to `needs_you` (never re-ask the model);
- otherwise unfinished: `invoke(None)`; finished: just record the outcome.

It uses `stream` to print progress and to check `cancel_requested` between steps. Outcome mapping:
interrupt -> needs_you; `integrated` + `is_integrated(ws, sha)` -> done; anything else -> failed. SIGINT/SIGTERM
release the ticket to queued. Worktree cleanup happens after `claim.done`; an error there does not undo
`done` but is recorded as an event. A cancel is ignored once the state holds an integrated sha.

## CLI (`factory-graph`)

`add TITLE [--details TEXT|--details-file F|-] [--repo PATH] [--priority P] [--check CMD]...`,
`list [--state S] [--json]`, `status ID [--json]`, `priority ID high|normal|low`, `cancel ID`,
`retry ID`, `answer ID TEXT`, `run [--once|--drain] [--poll S]`, `dry-run TITLE` (whole graph with the
fake harness and an in-memory workspace; no keys, no git, no network), `doctor` (sandbox self-test, git,
which keys are *present*, role -> model table), `config`. Global `--config`, `--state-dir`,
`--harness NAME`. Exit codes: 0 ok, 1 error, 2 usage, 3 `run --once/--drain` left tickets waiting, needing you or
failed.

## Claude subscription terms (README must say so)

Subscription mode is for the user's own personal use of their own login. Anyone who distributes this or
runs it for others must use API keys instead (`[providers.anthropic]`):
https://code.claude.com/docs/en/legal-and-compliance

## What the confinement does not protect against (README must say so)

The `claude` process runs outside our sandbox, as the user; its file and command tools are our confined
ToolBox, but the process itself relies on Claude Code's own `--restricted` confinement; kernel or
bubblewrap bugs; resource exhaustion (CPU, RAM, disk, fork bombs; only time and output are
limited); anything readable under `/usr`, `/etc` and `extra_ro_paths`; repository content being sent to
the model provider; with network on, exfiltration of the worktree and access to
services listening on this machine's localhost and abstract sockets; malicious code that review does not
notice and that *you* later run outside the sandbox; prompt injection from repository or ticket text
steering a role within its access; with `sandbox.mode="off"`, everything your user can do, including
reading the worker's keys from `/proc`.
