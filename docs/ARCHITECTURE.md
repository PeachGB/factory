# Architecture: factory-graph as a service and a desktop app

The contract for the implementers. `PLAN.md` wins over `BRIEF.md`, which wins over this file; `DESIGN.md` still
holds except where section 0.2 amends it. If this file is silent, do the simplest thing that keeps the invariants, and say so
in your report. Change this file only through the lead.

Notation: `T?` nullable, `T[]` list, `{a, b?}` object with optional `b`. "Service" is the `serve` process, "worker"
is the process that runs one ticket. Times are UTC ISO-8601 strings with microseconds, as in `queue._now()`.

## 0. Overview

```
 webview (React) --invoke/Channel--> Tauri Rust bridge --unix socket, JSON-RPC--> service (factory-graph serve)
                                                                                    | scheduler, API, git for merge/diff/try
                                                    queue.db (WAL) <--- rows ---+   | spawns, one per ticket
                                                    checkpoints.db              |   v
                                                    config dir (documents)      +-- worker (run --ticket ID --supervised)
                                                                                      | LangGraph, harnesses, keys
                                                                                      +-- claude / bwrap / git children
```

### 0.1 Decisions

| # | Decision | Why |
|---|---|---|
| A1 | The database is the only channel between worker and service. The service polls `PRAGMA data_version` every 200 ms. | Survives any crash, works for the CLI too, no second IPC. |
| A2 | A parallel group is **one LangGraph node** that runs its members in daemon threads; no `Send`, no fan-out edges. | Measured: with native branches a SIGTERM only surfaced after the slowest branch ended (4.0 s of 4 s, against 0.5 s). One node also needs no reducers, takes one snapshot before and after, and writes one feedback. Recovery comes from harness rule 3. |
| A3 | The pipeline compiles onto the existing node functions. The old graph ships as the document `classic`. | Old checkpoints and the existing graph tests keep running on the same names. |
| A4 | The service never calls a model and never holds a key. Chat and preflight run in job processes. | One less place for keys; a hung model cannot block the API. |
| A5 | A merge is a ticket of kind `merge` with a `devops` pipeline. | Reuses queue, worker, events, ask, recovery and UI. |
| A6 | No new ticket state for waiting: "Waiting for approval" is `needs_you` with `question.kind = "approval"`. The subdivision feature later adds the terminal `split` state (`docs/SUBDIVIDE.md`). | No table rebuild for approval; the split state's v2 rebuild is in 1.5, CLI keeps working. |
| A7 | Documents are JSON files; TOML stays hand-written. UI settings go to `settings.json`, never to `config.toml`. | No TOML writer in the stdlib, and rewriting would lose the user's comments. |
| A8 | The service refuses `[sandbox] mode = "off"`. | An unsandboxed command runs as the user, could open the socket and approve its own work. The CLI still allows it. |
| A9 | Tokens only, no money. | No price source; the subscription has no per-call price. |

### 0.2 Amendments to DESIGN.md invariants

- **1. No false done.** `done` comes from three outcomes, each with a fresh check by the worker: `integrated` +
  `is_integrated(ws, sha)` (for kind `merge` the adapter in 6.4 checks the proposal ref); `reported` + a valid stored
  `Report` + worktree unchanged from its base (kind `research` only). **No false split:** `split` only after
  `queue.verify_children` confirms in the database that every recorded child exists and names the parent
  (`docs/SUBDIVIDE.md` is the design of record).
- **2. What was reviewed is what lands** also covers the user's approval: it is bound to a tree like a verdict.
- **8.** Nothing is ever pushed or fetched. The user's branch and files change in exactly one place: `merge.apply`,
  after the user's click, fast-forward only.
- **New 10.** No process that an agent controls can reach the API socket, a key or the config directory.

### 0.3 Paths

| Path | Content |
|---|---|
| `$XDG_CONFIG_HOME/factory-graph/` (0700) | `config.toml` (user), `settings.json` (UI), `env` (0600, key fallback), `projects/<id>.json`, `agents/<id>.json`, `pipelines/<id>.json`, `skills/<id>/SKILL.md` |
| `$XDG_STATE_HOME/factory-graph/` (0700) | as today, plus `integration/<project_id>/`, `try/<ticket_id>/`, `backups/`, `logs/worker-<ticket_id>.log` |
| `$XDG_RUNTIME_DIR/factory-graph/` (0700) | `api.sock` (0600), `mcp-<random>/s` |

`extra_ro_paths` (config and project) must also be rejected when equal to, inside or containing the config dir, the state dir
or `$XDG_RUNTIME_DIR`: connecting to a socket works through a read-only bind. Today only "equal or containing" home, state and `/`
is checked (`config.py:_validate_extra_ro_paths`, `sandbox.py:_validate_extra_paths`).

## 1. Service

### 1.1 Process

`factory-graph serve [--socket PATH] [--harness NAME]`, asyncio in the main thread. Start order:

1. Exclusive non-blocking `flock` on `<state>/locks/service.lock`. Busy: print the reason, exit 4. This is the single
   instance rule. `factory-graph run` without `--supervised` takes the same lock **shared**, so a manual worker and the service exclude each other.
2. Load config. Refuse `sandbox.mode = "off"` (exit 1). Remove every configured key name from `os.environ`.
   Prepend `~/.local/bin` to PATH when it exists and is missing.
3. Migrate `queue.db` (1.5). Mark jobs in state `running` as `failed` with error `interrupted`.
4. Unlink a stale socket (safe: we hold the lock), bind under umask 0177, listen.
5. Start scheduler, event pump, retention.

SIGTERM: stop accepting, SIGTERM the workers and jobs, wait 15 s, SIGKILL the rest, unlink the socket, exit 0.

All blocking work (git, files, SQLite over 50 ms) runs in `asyncio.to_thread`. **Children are spawned only from the main
thread**: PDEATHSIG fires when the creating *thread* ends.

`factory-graph service install|uninstall|status` manages the user unit `factory-graph.service`. `status` resolves the unit systemd would use from `FragmentPath`, falling back to a plain file lookup in `~/.config/systemd/user/factory-graph.service` then `/usr/lib/systemd/user/factory-graph.service` when systemd does not answer. `install` writes `~/.config/systemd/user/factory-graph.service` and refuses when the packaged unit exists; `uninstall` refuses for the packaged unit and errors when no unit is installed.

```ini
[Unit]
Description=factory-graph service
StartLimitIntervalSec=300
StartLimitBurst=5
[Service]
Type=exec
ExecStart=/absolute/path/to/factory-graph serve
Restart=on-failure
RestartSec=5
KillMode=mixed
TimeoutStopSec=30
UMask=0077
NoNewPrivileges=yes
[Install]
WantedBy=default.target
```

No `EnvironmentFile=`: it would put keys in the environment every child inherits. The Arch package ships the same unit in `/usr/lib/systemd/user`. Exit codes stay unchanged (`serve` still exits 1 for config/schema errors and 4 for a busy lock). The start limit stops `Restart=on-failure` after five failed starts in 300 s: with `RestartSec=5` and up to 8 s of startup, five attempts take about 65 s, well inside the window.

### 1.2 Scheduler

A pass runs every second and after each database change. For each project without a live worker, while live workers <
`service.max_parallel` (default 2), it starts the first row of:

```sql
SELECT id FROM tickets
WHERE project_id = :project
  AND (state = 'running'                      -- its worker died; flock decides in claim()
       OR (state = 'queued' AND (not_before IS NULL OR not_before <= :now)
           AND (start = 'now' OR (start = 'auto' AND :mode = 'auto'))))
ORDER BY state = 'running' DESC,
         CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, created_at, rowid
LIMIT 1;
```

- A paused project starts nothing; its running ticket goes on. Projects are served round-robin.
- `tickets.start`: `auto` follows the project mode; `now` = the user started it, and it stays through questions, waits and crashes;
  `hold` = the user interrupted or paused it. `start`, `retry` and a change with `now` set `now`; `interrupt` sets `hold`; any terminal state resets to `auto`.
- Tickets without a project (added with the CLI for an unknown repo) are not scheduled. `project.list` reports their repos; adding the
  project adopts them.
- **Backoff.** A worker that exits non-zero without having claimed is retried after 5 s, 30 s, 120 s. After the third time the project is paused
  with `pause_reason` and a notice.

### 1.3 Worker per ticket

`[sys.executable, "-m", "factory_graph.cli", "run", "--ticket", ID, "--supervised"]` (plus `--config`, `--state-dir`,
`--harness` when given to the service). stdin `/dev/null`; stdout and stderr go to `logs/worker-<id>.log` (truncated at start, 0600).
Environment: the service's own, already without keys. Started through `proc.supervised_argv(argv, death_signal=SIGTERM)`, so a dead
service lets workers release their ticket cleanly.

- Takes `flock` on `locks/project-<project_id>.lock` for its whole life, then `queue.claim(ticket_id)`. Either busy: exit 3.
  The project lock enforces "one ticket at a time per project" even when a worker outlives a service.
- Exit codes: 0 outcome recorded or released, 1 failed before claiming, 3 nothing to claim.
- `claim(ticket_id: str | None = None)`: the current behaviour, restricted to that id when given. A `Claim` must be used with `with`: only `__exit__` frees its lock. Without an id it also skips `start = 'hold'`. With `stop_on_crash=True`, hitting `crash_claims` records the failure and returns `CRASH_STOP` instead of claiming another ticket; the worker secures that worktree and calls `claim` again.

**Interrupt.** The service sets `start` (`hold`, or `now` for an immediate change), then sends SIGTERM. The existing `_Terminated` path
secures the worktree and releases the ticket. After 15 s: SIGKILL; the ticket stays `running` with a free lock and the next claim recovers it,
counting one crash. **A supervised worker that claims a ticket with `start = 'hold'` only secures the worktree and releases it to `queued`**; otherwise the scheduler would undo the interrupt. The checkpoint is before the interrupted node, and the node's sessions continue under rule 3.

**Crash recovery.** Unchanged: `flock` is the liveness signal, `crashes` is bounded by `crash_claims`, a node re-runs with the same session ids.

A branch merge ticket is a `kind = 'merge'` ticket with a `branch_merges` row instead of `merges`; it runs the devops pipeline one branch at a time under `BranchMergeWorkspace` and never moves the destination (6.4).

### 1.4 Keys

`keys.py`:

```python
class KeyStore(Protocol):
    name: str                                  # "keyring" | "env-file"
    def available(self) -> bool: ...
    def get(self, key: str) -> str | None: ...
    def set(self, key: str, value: str) -> None: ...
    def clear(self, key: str) -> None: ...

def load_keys(names: Iterable[str], stores: Sequence[KeyStore]) -> dict[str, str]: ...
```

- `SecretToolStore` runs `secret-tool` (libsecret) with attributes `application=factory-graph key=<ENV_NAME>`. `store` gets the value
  on **stdin**; `lookup` returns it on stdout. 20 s timeout, because a locked keyring may prompt. `available()` checks the binary and that the session bus has or can activate `org.freedesktop.secrets`.
- `EnvFileStore` reads and writes `<config>/env`: `NAME=value` lines, no shell syntax. Refuses a file that is not 0600, not ours, or a link. Writes are atomic and keep other lines.
- **The worker or job process loads its own keys**: environment (CLI use only), keyring, env file; first hit wins; into `SecretStore.put(name, value)`.
  Nothing carries a key from the service to a worker, so nothing can leak it on the way.
- `key.set` writes to the keyring if available, else to the env file, and says which. The value passes through the service once; it is not kept, logged or put in an error.
  The name must be the `api_key_env` of a configured provider; the value is 8 to 4096 printable ASCII characters without spaces.
- Children of a worker (claude, bwrap, git) keep their allowlisted environments. Keys never reach them.

### 1.5 queue.db schema and migration

`db.py` owns opening, `PRAGMA user_version` and migrations. Version 0 is the original schema; `SCHEMA_VERSION = 2`. Migration: under
`state_init_lock`, copy with `Connection.backup` to `backups/queue-v<from>-<timestamp>.db` (`queue-v0-...` for v0→v1,
`queue-v1-...` for v1→v2), then one `BEGIN IMMEDIATE` transaction with the script and `PRAGMA user_version = N`.
A fresh database chains v0 + v1 + v2 in one transaction. A higher version than known: refuse with "this state was written
by a newer version". No down migration; the backup is the rollback (stop the service, restore the backup over `queue.db`,
remove `-wal`/`-shm`). The named-column inserts of the previous version still work on the new tables.
`idx_events_crash` (partial on `events(seq, kind, ticket_id)` for `needs_secure` and `crash_secured`) is not in that migration script: `_ensure_crash_index` creates it on every open, including fresh and already migrated files. Failure to create it is ignored because it only adds speed; the next open tries again.

```sql
-- v1
ALTER TABLE tickets ADD COLUMN project_id TEXT;
ALTER TABLE tickets ADD COLUMN kind TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ('work', 'research', 'merge'));
ALTER TABLE tickets ADD COLUMN template TEXT NOT NULL DEFAULT 'free'
    CHECK (template IN ('free', 'feature', 'bug', 'refactor', 'research'));
ALTER TABLE tickets ADD COLUMN fields_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE tickets ADD COLUMN assumptions_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE tickets ADD COLUMN start TEXT NOT NULL DEFAULT 'auto' CHECK (start IN ('auto', 'now', 'hold'));
ALTER TABLE tickets ADD COLUMN pipeline_hash TEXT;
ALTER TABLE tickets ADD COLUMN stage TEXT;
ALTER TABLE tickets ADD COLUMN client_key TEXT;
CREATE UNIQUE INDEX idx_tickets_client_key ON tickets(client_key) WHERE client_key IS NOT NULL;
CREATE INDEX idx_tickets_project ON tickets(project_id, state);

CREATE TABLE events_v1 (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    project_id TEXT,
    ticket_id TEXT,
    run_id INTEGER,
    kind TEXT NOT NULL,
    data TEXT NOT NULL
) STRICT;
INSERT INTO events_v1(at, ticket_id, kind, data) SELECT at, ticket_id, kind, data FROM events ORDER BY rowid;
DROP TABLE events;
ALTER TABLE events_v1 RENAME TO events;
CREATE INDEX idx_events_ticket ON events(ticket_id, seq);
CREATE INDEX idx_events_run ON events(run_id, seq) WHERE run_id IS NOT NULL;

CREATE TABLE runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    key TEXT NOT NULL UNIQUE,              -- session id of an agent run; <ticket>-g<gen>-<node>-<n> otherwise
    node TEXT NOT NULL,
    agent TEXT,                            -- agent id; NULL for engine nodes
    role TEXT,                             -- base role
    round INTEGER NOT NULL DEFAULT 0,
    tree TEXT,
    state TEXT NOT NULL CHECK (state IN ('running', 'ok', 'failed', 'limit', 'timeout', 'interrupted')),
    resumes INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    model TEXT,
    handovers_json TEXT NOT NULL DEFAULT '[]',
    output_json TEXT,                      -- validated Plan / Verdict / Report, or the checks result
    error TEXT
) STRICT;
CREATE INDEX idx_runs_ticket ON runs(ticket_id, id);

CREATE TABLE run_usage (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    model TEXT NOT NULL,                   -- provider/model
    calls INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, model)
) STRICT;

CREATE TABLE documents (                   -- immutable pipeline bundles, by content hash
    hash TEXT PRIMARY KEY,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL,
    text TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'applied', 'moved')),
    effect TEXT CHECK (effect IN ('added', 'reopened', 'new_ticket')),
    new_ticket_id TEXT,
    created_at TEXT NOT NULL,
    applied_at TEXT
) STRICT;
CREATE INDEX idx_changes_ticket ON changes(ticket_id, state);

CREATE TABLE project_state (
    project_id TEXT PRIMARY KEY,
    paused INTEGER NOT NULL DEFAULT 0,
    pause_reason TEXT
) STRICT;

CREATE TABLE jobs (
    id TEXT PRIMARY KEY,                   -- j- + 8 hex
    kind TEXT NOT NULL CHECK (kind IN ('chat', 'preflight')),
    project_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
    input_json TEXT NOT NULL,
    result_json TEXT,
    error TEXT,
    usage_json TEXT,
    created_at TEXT NOT NULL,
    ended_at TEXT
) STRICT;

CREATE TABLE threads (
    id TEXT PRIMARY KEY,                   -- c- + 8 hex
    project_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    model TEXT                            -- provider/model chosen for this chat; NULL means the chat role default
) STRICT;
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL REFERENCES threads(id),
    author TEXT NOT NULL CHECK (author IN ('user', 'factory')),
    text TEXT NOT NULL,
    job_id TEXT,
    created_at TEXT NOT NULL
) STRICT;
CREATE INDEX idx_messages_thread ON messages(thread_id, id);
CREATE TABLE proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL REFERENCES messages(id),
    kind TEXT NOT NULL,
    params_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'confirmed', 'dismissed')),
    result_json TEXT
) STRICT;

CREATE TABLE merges (
    ticket_id TEXT PRIMARY KEY,            -- the ticket of kind 'merge'
    project_id TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    target_sha TEXT NOT NULL,              -- tips when prepared
    integration_sha TEXT NOT NULL,
    merge_sha TEXT,
    state TEXT NOT NULL DEFAULT 'preparing'
        CHECK (state IN ('preparing', 'ready', 'merged', 'stale', 'discarded')),
    updated_at TEXT NOT NULL
) STRICT;
PRAGMA user_version = 1;
```

v1 → v2 (`docs/SUBDIVIDE.md` §3.1) rebuilds `tickets` because the state CHECK gains `split`; `phase` rides along. No
table references `tickets` by foreign key, so the rebuild is safe:

```sql
-- v2: terminal state 'split' and the subdivide phase
CREATE TABLE tickets_v2 (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    repo TEXT,
    project_id TEXT,
    priority TEXT NOT NULL DEFAULT 'normal'
        CHECK (priority IN ('high', 'normal', 'low')),
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'running', 'needs_you', 'failed', 'done', 'cancelled', 'split')),
    kind TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ('work', 'research', 'merge')),
    template TEXT NOT NULL DEFAULT 'free'
        CHECK (template IN ('free', 'feature', 'bug', 'refactor', 'research')),
    fields_json TEXT NOT NULL DEFAULT '{}',
    assumptions_json TEXT NOT NULL DEFAULT '[]',
    checks_json TEXT NOT NULL DEFAULT '[]',
    parent_id TEXT,
    depth INTEGER NOT NULL DEFAULT 0,
    dedupe_key TEXT,
    client_key TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    question_json TEXT,
    answer_json TEXT,
    error TEXT,
    result_json TEXT,
    generation INTEGER NOT NULL DEFAULT 0,
    crashes INTEGER NOT NULL DEFAULT 0,
    waits INTEGER NOT NULL DEFAULT 0,
    not_before TEXT,
    retry_requested INTEGER NOT NULL DEFAULT 0,
    start TEXT NOT NULL DEFAULT 'auto' CHECK (start IN ('auto', 'now', 'hold')),
    pipeline_hash TEXT,
    stage TEXT,
    phase TEXT NOT NULL DEFAULT 'work' CHECK (phase IN ('work', 'subdivide'))
) STRICT;
INSERT INTO tickets_v2(
    id, title, details, repo, project_id, priority, state, kind, template,
    fields_json, assumptions_json, checks_json, parent_id, depth, dedupe_key,
    client_key, created_at, updated_at, attempts, cancel_requested,
    question_json, answer_json, error, result_json, generation, crashes,
    waits, not_before, retry_requested, start, pipeline_hash, stage
) SELECT
    id, title, details, repo, project_id, priority, state, kind, template,
    fields_json, assumptions_json, checks_json, parent_id, depth, dedupe_key,
    client_key, created_at, updated_at, attempts, cancel_requested,
    question_json, answer_json, error, result_json, generation, crashes,
    waits, not_before, retry_requested, start, pipeline_hash, stage
FROM tickets;
DROP TABLE tickets;
ALTER TABLE tickets_v2 RENAME TO tickets;
CREATE UNIQUE INDEX idx_tickets_parent_dedupe ON tickets(parent_id, dedupe_key)
    WHERE parent_id IS NOT NULL AND dedupe_key IS NOT NULL;
CREATE UNIQUE INDEX idx_tickets_client_key ON tickets(client_key) WHERE client_key IS NOT NULL;
CREATE INDEX idx_tickets_project ON tickets(project_id, state);
CREATE INDEX idx_tickets_children ON tickets(parent_id, state) WHERE parent_id IS NOT NULL;
PRAGMA user_version = 2;
```

`Ticket` gains the matching fields with defaults, so existing constructors and tests hold.

**Queue API for splits.** `STATES` gains `split`; `Ticket` gains `phase: str = "work"` (in `_FIELD_COLUMNS` and
`_row_to_ticket`). `TicketQueue(..., subtickets_per_split=4, split_depth=2)` receives `config.limits` from the worker,
supervisor and service. New methods:
- `add_subticket(parent, key, title, details) -> id`: one per `(parent_id, dedupe_key)`, `BEGIN IMMEDIATE`,
  `created` event `{parent_id, key, priority:"high"}`. HIGH priority, kind `work`, template `free`, empty fields and
  assumptions, inherits repo, checks, project and `start` (`now` stays `now`, else `auto`); `depth = parent.depth + 1`;
  `ValueError` past `split_depth` or when the parent already has `subtickets_per_split` children with `dedupe_key
  LIKE 'split:%'`. Follow-up counts exclude `split:` keys, change tickets exclude both, and each cap counts only its
  own namespace.
- `verify_children(ticket_id, ids) -> set[str]`: one `SELECT id FROM tickets WHERE id IN (...) AND parent_id = ?`.
- `Claim.request_split(reason)`: `running → queued`, `phase='subdivide'`, `generation += 1`, `pipeline_hash = NULL`,
  `result = {"status": "split_requested", "reason": reason}`, `split_requested` event `{reason, generation}`; keeps
  `start`; a `cancel_requested` flip cancels, as on every return to `queued`; guarded so a retry repeats it once.
- `Claim.split(result)`: `running → split`, `result`, `error = None`, `start = 'auto'`, `split` event
  `{children, reason}`.

`split` is terminal. Allow-lists refuse by default: `retry`/`answer` (`BAD_STATE`), `cancel`, `start`/`interrupt`,
`ticket.update`; the scheduler queries only `queued`/`running`. `retention.py` includes `split` in the terminal set and
also deletes a `split` ticket's session files, handovers and checkpoint thread (like `done`); `notify.py` emits
`ticket_split`; `chat.py`'s "last finished" stays `done` only.

`_ensure_branch_merges_table` creates `branch_merges` on every open, fresh or migrated, with `conn.execute` and `CREATE TABLE IF NOT EXISTS`; it is not in the migration script above and does not bump `user_version`. A no-op open takes no write lock. A ticket of kind `merge` has a row here instead of in `merges`; older code ignores the table, finds a merge ticket with no `merges` row and stops it in `needs_you`.

    CREATE TABLE IF NOT EXISTS branch_merges (
        ticket_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
        target_branch TEXT NOT NULL, target_sha TEXT NOT NULL,   -- the tip seen; after `finished`, the tip inside merge_sha
        start_sha TEXT NOT NULL,                                 -- where the ticket's worktree starts
        sources_json TEXT NOT NULL,                              -- [{"name": ..., "sha": ..., "inside": ...}] in the user's order
        merge_sha TEXT,
        state TEXT NOT NULL DEFAULT 'preparing' CHECK (state IN ('preparing','ready','merged','stale','discarded')),
        updated_at TEXT NOT NULL
    ) STRICT

`_ensure_requests_table` creates `requests` on every open, just before `_ensure_crash_index`, also with `CREATE TABLE IF NOT EXISTS` and no version bump, plus `idx_requests_project`. An older version ignores the table, so pending requests stay after a rollback; a confirmed request is an ordinary ticket or change. No engine code reads `requests`. `_widen_requests_kind` follows it: when the stored table still has the two-kind `CHECK`, it rebuilds the table in one transaction (same columns, wider `CHECK`, rows copied, `idx_requests_project` recreated) and still does not bump `user_version`, because an older version never writes kind `checks` and keeps reading the rows.

    CREATE TABLE IF NOT EXISTS requests (
        id TEXT PRIMARY KEY,                 -- r- and 8 hex digits
        kind TEXT NOT NULL CHECK (kind IN ('ticket', 'change', 'checks')),
        project_id TEXT NOT NULL,
        ticket_id TEXT,                      -- change: its target. ticket: the ticket made by the confirm
        change_id INTEGER,
        title TEXT NOT NULL,                 -- change: title of the target when it was filed
        body_json TEXT NOT NULL,             -- {"template", "fields"}, {"text"} or {"checks", "base_checks"}
        client TEXT NOT NULL,                -- self-declared name, display only
        digest TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'confirmed', 'discarded')),
        created_at TEXT NOT NULL,
        decided_at TEXT
    ) STRICT;
    CREATE INDEX IF NOT EXISTS idx_requests_project ON requests(project_id, state)

## 2. Run records and events

### 2.1 How a harness reports progress

In `contracts.py`:

```python
@dataclass(frozen=True)
class Progress:
    session_id: str
    kind: Literal["tool", "text", "usage", "model"]
    data: Mapping[str, Any]

# HarnessDeps, last field, so existing constructors keep working:
    progress: Callable[[Progress], None] = _no_progress
```

- `tool` comes from **`_ToolBox.call`** only, once per finished call. Native and Claude share the dispatcher, so every provider reports the same way.
  Data: `{name, args, ok, note?, result, ms}`. `args` of `write_file` and `edit_file` carry sizes, not contents.
- `text` `{text}` and `usage` `{model, input_tokens, output_tokens, cache_read_tokens}` come from the harness, per model reply (Claude: `usage` once, from the final result).
- `model` `{model}` comes from `FallbackHarness.run`, which emits it with `ref.model` (without the provider) just before every `harness.run`. It covers first choice, fallback, escalation and resume. `App._chain` passes `progress=self._progress` to both primary and escalated harnesses.
- Harness rule 4, new: *progress is advisory*. The callback never raises or blocks; a harness must behave the same without it. Rules 1 to 3 do not change, and a harness that
  reports nothing is valid: the engine still writes the run record from `RoleResult`.
- `FallbackHarness` renames sessions to `<id>.h1`; the recorder maps with `session_id.partition(".h")[0]`. Node and ticket ids contain no dot.

### 2.2 Recorder (`runlog.py`)

```python
class Recorder:
    def run_started(self, *, key, ticket_id, generation, node, agent, role, round, tree) -> int   # upsert: resumes += 1
    def run_finished(self, key, *, state, model, handovers, output, error, usage) -> None
    def progress(self, event: Progress) -> None            # HarnessDeps.progress
    def event(self, kind: str, data: dict, *, ticket_id=None, project_id=None, run_id=None) -> None
    def flush(self) -> None
    def close(self) -> None
```

`GraphDeps` gains `recorder: RecorderPort = NullRecorder()`. `_run_role` calls `run_started` and `run_finished`; the node wrapper does the same for engine nodes and emits `stage`.
A SQLite error in the recorder is logged and swallowed: losing a log line must not fail a ticket. Buffered for at most 250 ms or 50 events, one transaction per flush,
`PRAGMA synchronous = NORMAL` on this connection. Run records flush immediately. When a worker releases or a claim recovers a ticket, its `running` runs become `interrupted`.
If the harness sent no `usage`, `run_finished` stores `RoleResult.usage`.
**Repairs without a press.** `ProjectDoc.on_stop` is `ask` (default) or `fix`. With `fix`, `Stops.settle` (each pass of the scheduler, under the lock of the presses) gives each stopped ticket to `autofix.decide`, which returns a step or the reason to ask. Steps: `look` (diagnose once more when nobody found the reason), `fix` (the card, by the same code as `ticket.fix`; or `retry` when there is no proposal), `stronger` (state key `stronger`: the writers use their escalation chain until the ticket ends) and `split` (back to the lead, only when the worktree has no change, because subtickets start from the integration branch). `context.auto` of a stop, written by the diagnosis node, has the tree and which of the last two are possible. The same kind, cause, changes and tree as an earlier `fix` means that it moved nothing. Never by itself: `checks`, `path`, a `prepare` with files the ticket changed, any kind outside `ON_REQUEST`, and a run that `watch.py` stopped for the user. Each step is an `auto_fix` event written in the transaction of the answer; `queue.repairs` counts from the last answer of the user (`answered` without `auto`), so the counts survive a restart. `Ticket.repairs` shows them, `Ticket.asks` says why the user is asked, and the notice of a stop is written only when the service does not go on with it.

**Plans.** A ticket of kind and template `plan` runs the built-in pipeline `plan` (kind `plan`): agents that report, one agent of role `splitter` (`planner`), an `approval`, and `split`. `pipeline._plan_shape` lets no other path reach the queue. The question of the approval has the list in `context.plan` (`reason`, `checks`, `tickets`); a rejection goes back to the planner with the text and its earlier list. `ticket.approve` first gives `plan.checks` to a project that has none. The tickets are subtickets (`split:` keys) with the priority of the plan and their own limit. In the database a plan is a `research` ticket with `plan = 1`, a column that is added without a new schema version, so an older version still opens the file. There is no precheck: nothing is built.

**A new project.** `project.create {location, folder, name, mode, target_branch, checks}` makes the repository (`projects.NewRepo`: no hooks, templates or signing; one empty commit) and adds it. The folder has to be missing or empty. When a step fails, what this call made is removed and nothing else.

**Order of subtickets.** `queue.next_for` passes over a `split:` ticket while an earlier one of the same parent, or a part of it, has not ended (`done`, `cancelled` or, with all its parts ended, `split`); other tickets go on. `Ticket.waits_for` says which one. This is for splits too: before, a part could start while the one before waited for the user.

**A builder that finds the ticket too big.** `Report.too_big` (`why`, `parts`) of an agent that writes code sends the ticket back to the lead (`redirect` to the entry of the flow), who reads it as the opinion of that agent, not as guidance of the user, and splits or plans again. Only in a `work` pipeline that starts with the lead, once per ticket (state key `too_big`), and only when the worktree has no change, because subtickets start from the integration branch; in any other case the report goes on as usual. It spends no build round. At the last split depth the lead is told to plan it as one ticket.

**Follow-ups that say the same.** `add_followup` adds the text to a follow-up of the same project that nobody started when at least 0.6 of the words of both titles are the same, instead of making another ticket.

A `tree` progress event sets `runs.tree` of a running run and writes no event: the toolbox of a WRITE role sends it between two calls, at most every 5 s, after a command or a file tool. `ticket.diff` of a running ticket reads that tree, because the service never runs git in a worktree an agent is using. While a single command runs, the diff is the one from before it; with a repository inside the worktree it waits until the agent asks for `git_diff` or ends.

`watch.py` looks at a WRITE role that seems stuck, natively or through claude. Rules in code decide when: a command that has run for `[harness] watch_after_s` (300; 0 turns it off), network errors that keep coming for 45 s while the sandbox has no network, or a first compaction without a changed worktree (native only). The network case ends the command without a model. For the others the read-only role that also diagnoses runs with output `advice` (`submit_advice`: `wait`, `cut` or `ask`, with `summary` and `guidance`), in an empty folder, because the command is still writing in the worktree; the task text has the command, the end of its output, the last effects and the diff of the last recorded tree, all redacted. `cut` kills the process of that command and the agent reads why. `ask` also ends the run as FAILED, so the graph's own diagnosis and question follow. Limits: two looks per run of a role and one per cause, 240 s and 6 turns each; without a valid answer nothing happens and the fixed limits still apply. A look is a run with node `diagnose`, and is `interrupted` when the command ended first. The counts live in memory: a worker that starts again starts from zero.

For a `model` progress event, `Recorder.progress` updates `runs.model` and enqueues `run_model {model}` only while the run state is `running`; a late event after finish or interrupt changes nothing. `run_started` clears the model on a resumed run, and `run_finished` remains the final word.

### 2.3 Event kinds

| kind | data | run |
|---|---|---|
| existing ticket kinds (`created`, `claimed`, `needs_you`, `answered`, `released`, `done`, `failed`, ...) | unchanged | |
| `stage` | `{node, round}` | yes |
| `run_started`, `run_finished` | the `Run` record of section 3 | yes |
| `run_model` | `{model}`: the model a fallback chain is about to run | yes |
| `tool`, `text`, `usage` | as 2.1 | yes |
| `checks` | `{passed, exit_code, timed_out, commands, output}` | yes |
| `change` | `{id, state, effect?, new_ticket_id?}` | |
| `project`, `document`, `settings` | `{id?, action}`: tells clients to reload; external requests use the existing `project` kind with action `request` or `request_decided` | |
| `job` | `{id, kind, state}` | |
| `chat` | `{thread_id, message_id}` | |
| `merge` | `{ticket_id, state}` | |
| `try` | `{state, exit_code?, output?}` | |
| `notice` | `{level: "info"\|"attention"\|"error", code, params}`; codes in 3.12 | |
| `split_requested` | `{reason, generation}`: work generation G handed the ticket to the subdivide pipeline | |
| `split` | `{children, reason}`: parent closed as split after children verified | |
| `turn_continued` | `{role, session_id, continuation}`: engine relaunched the same session after `Status.TURNS` | |

**Caps** (after redaction, before insert): `text` 4 KiB; tool `args` 2 KiB, `result` 4 KiB head and tail; `checks.output` and `try.output` 16 KiB; any `data` 64 KiB, else `{"truncated": true}`.
Per run 2000 `tool` + `text` events, then one `text` event "[log limit reached]". Session files keep the full history.

External requests add no event kind: their `project` events use `{id: project_id, action: "request" | "request_decided"}`, which an older version accepts.

**Redaction**: `SecretStore.redact_obj`, then `utf8_safe`, in the recorder, whatever the caller did.

**Retention**: at service start and every 24 h, delete `tool`, `text`, `usage` and `try` events of tickets that have been terminal for `service.event_days` (default 30).
For `done` and `split` tickets of that age also delete session files, handover records and the checkpoint thread (a split parent's children carry the work). Never delete `runs`, `run_usage` or other events.

### 2.4 Cursor

- The cursor is `events.seq`, exclusive. SQLite has one writer at a time, so sequence order is commit order: a reader that saw N never later finds a new row below N. `AUTOINCREMENT` never reuses a number.
- Gaps are normal (retention, filters). Clients must not count on contiguity.
- `cursor: null` or absent means "from now". The answer to `subscribe` returns the starting cursor.
- UI rule: call `*.get`/`*.list`, which return `cursor`, then subscribe from it. All these reads happen in one read transaction with the cursor.
- The service keeps no per-client buffer. It reads the next batch (up to 200 events or 1 MiB) from the table only after the previous one has drained to the socket.

## 3. API

### 3.1 Transport

Unix stream socket; UTF-8 JSON-RPC 2.0, one object per line, no batches. Request line up to 1 MiB, else error and close. Response line up to 8 MiB. 16 connections, 32 requests in flight each.
On accept: `SO_PEERCRED` uid must equal ours, else close without an answer. Requests run concurrently; answers may be out of order.
First call must be `system.hello`; anything else gets `HELLO_REQUIRED`.

`system.hello` accepts an optional `external` string (up to 200 characters). If present on the first hello, the connection is external for its whole life: `notify` is forced to false, only `system.hello` and the five `external.*` methods are accepted, and every other method answers `UNKNOWN_METHOD`; an app connection also gets `UNKNOWN_METHOD` for `external.*`. The check runs after the unknown-method check and before parameter validation, so a new method is closed to external chats by default. A later hello without `external` does not change the connection.

`api/schema.py` is the **single source**: strict pydantic models and

```python
@dataclass(frozen=True)
class Method:
    params: type[BaseModel]; result: type[BaseModel]; errors: tuple[str, ...]; mutates: bool
METHODS: dict[str, Method]
```

`python -m factory_graph.api.schema` prints `{methods, events, errors, template_fields, $defs}` as JSON Schema. `make gen` writes `ui/src/api/schema.gen.json`,
`ui/src/api/types.gen.ts` (with `json-schema-to-typescript`) and `ui/src-tauri/methods.gen.json` (the Rust allowlist). All are committed; a test regenerates the JSON files and compares.

### 3.2 Errors

`{"code": int, "message": str, "data": {"kind": str, ...}}`. `message` is English, for logs. The UI builds its Spanish text from `kind` and the other fields of `data`.

| code | kind | data |
|---|---|---|
| -32700, -32600, -32601, -32603 | `PARSE`, `INVALID_REQUEST`, `UNKNOWN_METHOD`, `INTERNAL` | `INTERNAL` carries `{log_id}` only |
| -32602 | `INVALID_PARAMS` | `{issues: Issue[]}` |
| -32001 | `HELLO_REQUIRED` | |
| -32002 | `NOT_FOUND` | `{what, id}` |
| -32003 | `BAD_STATE` | `{state, allowed}` |
| -32004 | `CONFLICT` | `{hash}`: the document changed since it was read, or the merge's recorded sha from `merge.apply` or `branch_merge.apply` (ready, stale, merged or discarded) |
| -32005 | `INVALID_DOCUMENT` | `{issues: Issue[]}` |
| -32006 | `IN_USE` | `{by: str[]}` |
| -32007 | `REPO` | `{reason: "not_git"\|"no_commits"\|"lfs"\|"bare"\|"duplicate"\|"branch"}` |
| -32008 | `KEYS` | `{reason: "unknown_name"\|"bad_value"\|"store_failed"}` |
| -32009 | `MERGE` | `{reason, files?, path?, command?, branches?}`; reasons in 6.4 and 6.5; `branches` is `BranchRefusal[]` (`{name, reason}`) |
| -32010 | `PINNED` | `{paths}`: set in `config.toml` |
| -32011 | `LIMIT` | `{what}`: too many jobs, tries or connections |

`Issue = {path, code, message, node_id?, severity: "error"|"warning"}`.

Branch merges add the `MERGE` reasons `branches` (with `branches` data), `too_many` and `target_rewritten` (6.4, 6.5). A `BranchRefusal` reason is one of `encoding`, `name`, `symbolic`, `not_commit`, `missing`, `moved`, `integration`, `ticket`, `destination`, `duplicate`, `contained`, `unrelated`, `filters`.

### 3.3 Shared types

```
ProjectDoc   {schema:1, id, name, repo, mode:"manual"|"auto", checks:str[], network:bool?, extra_ro_paths:str[],
              integration_branch, target_branch:str?, pipeline:id, research_pipeline:id, devops_pipeline:id,
              subdivide_pipeline:id = "subdivide", try_command:str?, try_network:bool}
Project      {doc:ProjectDoc, hash, paused, pause_reason?, counts:{queued,running,needs_you,failed}, active_ticket?:id,
              merge:MergeStatus, issues:Issue[]}
TicketRow    {id, project_id?, title, kind, template, priority, state, phase:"work"|"subdivide", start, stage?,
              question_kind?, created_at, updated_at, parent_id?, not_before?, error?}
Ticket       TicketRow + {details, fields, assumptions:str[], plan_assumptions:str[], checks, question?:Question, result?,
              pipeline?:{hash, id, name}, changes:Change[], generation, attempts}
Question     {interrupt_id?, kind, question, context}
Change       {id, text, state, effect?, new_ticket_id?, created_at, applied_at?}
Run          {id, node, agent?, role?, round, tree?, state, resumes, started_at, ended_at?, model?, handovers:str[], output?, error?,
              usage:Usage[]}
Usage        {model, calls, input_tokens, output_tokens, cache_read_tokens}
Event        {seq, at, project_id?, ticket_id?, run_id?, kind, data}
DocRow       {id, name, hash, builtin:bool, modified:bool, issues:Issue[]}
Job          {id, kind, state, result?, error?}
MergeStatus  {ahead:int, behind:int, tickets:{id,title}[], current?:Merge}
Merge        {ticket_id, state, target_branch, target_sha, integration_sha, merge_sha?, blocked?:{reason, files?, path?, command?}}
```

### 3.4 System, settings, doctor

| Method | Params | Result | Errors |
|---|---|---|---|
| `system.hello` | `{client, version, notify:bool}` | `{api:1, version, pid, started_at, cursor}` | |
| `system.status` | `{}` | `{workers:{ticket_id,project_id,pid,started_at}[], jobs:int, socket, db_version, unscheduled_repos:str[]}` | |
| `system.doctor` | `{}` | `App.doctor_report()` + `{keyring:{available}, notify:{available}, service:{unit}}` | |
| `system.path` | `{kind:"repo"\|"integration"\|"try", id}` | `{path}`; the bridge calls it, never the webview | `NOT_FOUND` |
| `settings.get` | `{}` | `{values, defaults, pinned:str[], hash}` | |
| `settings.set` | `{changes:{path: value\|null}, base_hash}` | as `get` | `CONFLICT`, `INVALID_DOCUMENT`, `PINNED` |

Settable paths: `limits.*`, `harness.*`, `sandbox.{network, extra_ro_paths, command_timeout_s, max_output_chars}`, `service.*`, `default_pipelines.{work, research, merge, subdivide}`.
`sandbox.mode` is not settable over the API.

### 3.5 Projects

| Method | Params | Result | Errors |
|---|---|---|---|
| `project.probe` | `{path}` | `{repo, branches:str[], current_branch?, dirty:bool, suggested:ProjectDoc}` | `REPO` |
| `project.list` | `{}` | `{projects:Project[], unregistered:{repo, tickets}[], cursor}` | |
| `project.add` | `{doc: ProjectDoc without id}` | `Project` | `REPO`, `INVALID_DOCUMENT` |
| `project.update` | `{doc, base_hash}` | `Project` | `CONFLICT`, `INVALID_DOCUMENT`, `REPO`, `BAD_STATE` |
| `project.remove` | `{id}` | `{}` | `BAD_STATE` with a running ticket |
| `project.pause` | `{id, paused:bool}` | `Project` | |

`repo` cannot change after `add`. `integration_branch` can change only while no ticket of the project has a worktree. `target_branch` must differ from `integration_branch`.
Defaults: `integration_branch = "factory/integration"`, `target_branch` = the repo's default branch, mode `manual`, `subdivide_pipeline = "subdivide"` (like the other pipeline ids, resolved from `[default_pipelines]`; existing project documents validate unchanged). `remove` deletes the document and the integration worktree; branches and tickets stay.

### 3.6 Tickets

| Method | Params | Result | Errors |
|---|---|---|---|
| `ticket.list` | `{project_id?, states?:str[], limit<=200, before?:id}` | `{tickets:TicketRow[], cursor}` | |
| `ticket.get` | `{id}` | `{ticket:Ticket, runs:Run[], cursor}` | |
| `ticket.preflight` | `{project_id, template, title, fields}` | `{job_id}` → `Preflight` | `LIMIT`, `INVALID_PARAMS` |
| `ticket.create` | `{project_id, template, title, fields, priority, assumptions:str[], answers:{question,answer}[], start:bool, client_key?}` | `Ticket` | `INVALID_PARAMS` |
| `ticket.update` | `{id, title, fields, assumptions}` | `Ticket` | `BAD_STATE` unless `queued` with `attempts = 0` |
| `ticket.start` | `{id}` | `TicketRow` | `BAD_STATE` unless `queued` |
| `ticket.interrupt` | `{id}` | `TicketRow` | `BAD_STATE` unless `running` or `queued` |
| `ticket.change` | `{id, text, now:bool}` | `{change, predicted:"added"\|"reopened"\|"new_ticket", ticket_id}` | `BAD_STATE`; a `done`/`split` parent predicts `new_ticket` |
| `ticket.answer` | `{id, interrupt_id?, text}` | `TicketRow` | `BAD_STATE`, `CONFLICT` if another question is pending |
| `ticket.approve` | `{id, interrupt_id, tree}` | `TicketRow` | same; `CONFLICT` if `tree` is not the one waiting |
| `ticket.reject` | `{id, interrupt_id, tree, feedback}` (feedback required) | `TicketRow` | same |
| `ticket.cancel`, `ticket.retry` | `{id}` | `TicketRow` | `BAD_STATE` |
| `ticket.priority` | `{id, priority}` | `TicketRow` | `BAD_STATE` |
| `ticket.diff` | `{id, path?, offset, limit<=200000}` | `{files:str[], text, total, truncated, live:bool}` | `NOT_FOUND` |
| `ticket.try` | `{id, run:bool}` | `{path, running:bool}` | `BAD_STATE`, `LIMIT` |
| `ticket.try_stop` | `{id}` | `{}` | |
| `ticket.fix` | `{id, interrupt_id}` | `TicketRow` | applies what is left of the stored changes (6.2.1); `CONFLICT` when the question changed |
| `ticket.diagnose` | `{id, interrupt_id}` | `TicketRow` | an agent looks for the reason again |

Repeating `create` with the same `client_key` returns the first ticket. `cancel` of a running ticket also interrupts it. `diff` uses the worktree while it exists, else `result.diff.{base, head}`:
`IntegrationResult` gains `base: str | None = None`, the integration tip before the update. A change on a `done` or
`split` ticket is predicted and filed as `new_ticket`; a split parent landed nothing, so the change becomes an ordinary
ticket. A split parent's `result` carries `{status:"split", reason, children:[{id,title}]}`; `split` is terminal and
refuses `retry`, `answer`, `cancel`, `start`, `interrupt` and `ticket.update` with `BAD_STATE` (or its allow-list).

**Templates** (`templates.py`; required fields marked `*`; the title is always required). `render(template, fields, answers) -> str` produces `details` as Markdown with fixed English headings; the user's text is not changed.

| template | fields | kind |
|---|---|---|
| `feature` | `description*`, `acceptance[]`, `motivation`, `context` | work |
| `bug` | `description*`, `actual*`, `expected*`, `steps`, `acceptance[]`, `context` | work |
| `refactor` | `description*`, `target*`, `motivation*`, `acceptance[]`, `context` | work |
| `research` | `description*`, `question*`, `hypotheses[]`, `scope`, `motivation`, `context` | research |
| `free` | `description` | work (CLI and follow-ups) |

**Preflight.** `Preflight = {understood:str[], assumptions:str[], questions:{question, why, suggestion}[], complexity?:{level:"small"|"medium"|"large", why}}`, at most 8, 8 and 5 items.
`complexity` is optional (old stored preflights validate unchanged); `large` means several independent deliverables or
subsystems one build round-trip cannot land, and `why` must name the areas seen in the repository. The Review step
shows a suggestion card with `why` only for `large`; the only action stays create (offer, never force; `docs/SUBDIVIDE.md` §6).
It is stored in the job, not in a ticket: nothing exists until `create`.
For a question the user leaves to the factory, the UI sends its `suggestion` as an assumption. `Plan` gains `assumptions: list[str] = []`: the lead records small doubts there and goes on,
and sets `question` only for a decision that changes the outcome. Assumptions are part of the ticket text that every role sees.

### 3.7 Runs and events

| Method | Params | Result |
|---|---|---|
| `run.get` | `{id}` | `Run` |
| `event.list` | `{ticket_id?, project_id?, run_id?, kinds?, before?:seq, after?:seq, limit<=500}` | `{events:Event[], cursor}` |
| `event.subscribe` | `{cursor?:seq, ticket_id?, project_id?, kinds?}` | `{subscription:int, cursor}` |
| `event.unsubscribe` | `{subscription}` | `{}` |

Server notification: `{"method":"event.batch","params":{subscription, events, cursor}}`. `cursor` advances past filtered events too. At most 8 subscriptions per connection.

### 3.8 Pipelines, agents, skills, import

| Method | Params | Result | Errors |
|---|---|---|---|
| `pipeline.list` | `{}` | `{pipelines:(DocRow+{kind})[], defaults:{work, research, merge, subdivide}}` | |
| `pipeline.get` | `{id}` or `{hash}` (a ticket's version) | `{doc, hash, builtin, agents:{id:AgentDoc}, issues}` | `NOT_FOUND` |
| `pipeline.validate` | `{doc}` | `{issues}` | |
| `pipeline.save` | `{doc, base_hash?}` (null creates) | `{hash, issues}` | `CONFLICT`, `INVALID_DOCUMENT` |
| `pipeline.delete` | `{id}` | `{}` | `IN_USE` by a project or a default |
| `pipeline.set_default` | `{kind, id}` | `{}` | `INVALID_DOCUMENT` |
| `agent.list` / `get` / `save` / `delete` | same shapes, `AgentDoc` | | `delete`: `IN_USE` by a pipeline |
| `agent.instructions` | `{id, pipeline_hash?}` | `{text}` | `NOT_FOUND` |
| `skill.list` | `{}` | `{skills:{id, name, description, hash, origin}[]}` | |
| `skill.get` | `{id}` | `{id, text, hash, origin}` | |
| `skill.delete` | `{id}` | `{}` | `IN_USE` |
| `export.get` | `{kind:"pipeline"\|"agent", id}` | `{name, content}` | |
| `import.preview` | `{content}` (up to 1 MiB) | `ImportPreview` | `INVALID_DOCUMENT` |
| `import.apply` | `{content, preview_hash}` | `{saved:{kind,id}[]}` | `CONFLICT` |

Built-in documents have reserved ids and cannot be deleted; saving a built-in *agent* creates an override, and deleting the override restores it. Saving a built-in *pipeline* id is refused: save under a new id. `pipeline.set_default` accepts kind `subdivide`; `pipeline.list` returns its fourth `defaults` key; `project.probe` suggests `subdivide_pipeline` from `[default_pipelines]` and the pickers offer it like the other three.
`agent.save` re-validates every pipeline that uses the agent and refuses with `INVALID_DOCUMENT` if one would break.
`pipeline.get {hash}` returns each stored agent through `docs.live_agent`, so models, escalation, `escalate_after`, effort and limits are current while the pipeline, prompt, access and skills remain frozen. `agent.instructions` returns `docstore.instructions(agent, skills)`: the current agent and current skill texts without a hash, or the frozen agent and skill texts from the bundle with `pipeline_hash`. An unknown agent or hash is `NOT_FOUND`. `pipeline.get` and `agent.instructions` write nothing and emit no event; like `provider.models`, they are outside the `external.*` prefix and external connections receive `UNKNOWN_METHOD`.

Bundle: `{"factory_graph_bundle": 1, "pipelines": PipelineDoc[], "agents": AgentDoc[], "skills": {id, text}[]}`.
`ImportPreview = {preview_hash, items:{kind, id, action:"create"|"replace", name}[], access:{agent, from?, to}[], models:{agent, from:str[], to:str[], sends_code_to:str[]}[],
approvals, optionals, lost_controls:{pipeline, node, control:"approval"|"review"|"qa"|"security"}[],
condition_changes:{pipeline, node, kind:"condition"|"question", action:"added"|"removed"|"changed"|"bypassed"|"rewired", from?, to?, exit?, from_target?, to_target?}[],
route_changes:Id[], unreadable_pipelines:Id[],
prompt_changes, skill_changes:{agent, from:Id[], to:Id[]}[], escalations, providers, affected_agents, prompts:{agent, text}[], skills:{id, text}[], commands:[], network:[], issues}`.
`lost_controls` are controls that every path from checks to the terminal crossed (alone or only as a set; optional controls included) in the old version and no longer do, including controls of existing pipelines whose agent changed role. `condition_changes` lists changed, added and removed condition tests, changed condition exits with their old and new destinations, and question nodes removed, reworded or now bypassed. `route_changes` lists every replaced pipeline (or existing pipeline affected by an agent-only import) whose flow changed: kind, fixer, limits, nodes, edges with exits, or the role of an agent it uses. It is independent of the other lists. Agent prompt, access, skill selection and skill text changes are shown in `prompt_changes`, `access`, `skill_changes` and `skills`; they do not claim the route changed. `unreadable_pipelines` are replaced pipelines whose stored document could not be read. There is no agent `commands` field; `commands` and `network` are always empty **because the format cannot carry them**: checks, try command, network, paths and
providers live in the project and the TOML config. The UI says so. `preview_hash` covers the content and the current versions of everything it replaces, so `apply` fails if either changed.
A folder with `SKILL.md` is imported by the bridge, which reads that one file and wraps it in a bundle.

### 3.9 Providers and keys

| Method | Params | Result | Errors |
|---|---|---|---|
| `provider.list` | `{}` | `{providers:{id, harness, kind?, base_url?, api_key_env?, key:"present"\|"missing"\|"not_needed", key_store?, claude?:{binary_exists, signed_in}, pinned}[]}` | |
| `provider.models` | `{id, refresh?:bool=false}` | `{models:{id, detail?}[], source:"live"\|"fixed"\|"none", fetched_at?, truncated, problem?}` | `NOT_FOUND` |
| `provider.usage` | `{id, refresh?:bool=false}` | `{meters:{name:"session"\|"weekly"\|"monthly", percent:0..100, resets_at?:ISO\|null, limited:bool}[], fetched_at?, problem?}` | `NOT_FOUND` |
| `provider.save` | `{id, kind:"openai"\|"anthropic", base_url?, api_key_env, session_header?, supports_reasoning_effort?}` | provider | `PINNED`, `INVALID_DOCUMENT` |
| `provider.remove` | `{id}` | `{}` | `IN_USE`, `PINNED` |
| `key.set` | `{name, value}` | `{name, store}` | `KEYS` |
| `key.clear` | `{name}` | `{}` | `KEYS` |

There is no method that returns a key, a part of it or its length. `base_url` must be `https`, or `http` to a loopback host. `harness` and `binary` cannot be set here: they name code to run.
Changing the `base_url` of a provider that has a key also clears the key, so a stored key is never sent to a new address without the user typing it again.

**Model lists (`modellist.py`, `provider.models`).** Both `provider.models` and `provider.usage` share the bounded HTTP/CLI helpers, cache, single-flight jobs and invalidation in `providerfetch.py`. Only an unknown provider id is an RPC error (`NOT_FOUND`); every other outcome is a result with `source`, `fetched_at`, `truncated` and at most one `problem` word: `no_key`, `refused` (401, 403), `unreachable` (connection, 429, 5xx), `timeout`, `bad_reply` (redirect, size, encoding, shape), `not_offered` (404, 405, or a harness that is neither native nor claude-code) or `address` (fails `_safe_url`). A native failure without an earlier list is `source: "none"` with no models. A Claude Code failure is `source: "fixed"` with `opus, sonnet, haiku, fable, claude-opus-5-6, claude-sonnet-5-6, claude-haiku-5-5, claude-fable-5-2` and `problem` set; a failure after an earlier list in memory returns that list, its original `fetched_at` and the problem (`source` stays the earlier list's source).

- **Requests.** openai kind: `GET {base_url or https://api.openai.com/v1}/models` with `Authorization: Bearer`; items with a text `type` in `embedding`, `image`, `video`, `transcription`, `speech` or `decision` are left out, and absent/unknown types are listed. anthropic kind: `GET {base_url or https://api.anthropic.com}/v1/models?limit=1000`, `Authorization: Bearer`, `anthropic-version: 2026-10-21`; `has_more` sets `truncated`; with `credentials = "sdk"` it reads `ANTHROPIC_API_KEY`, then `ANTHROPIC_AUTH_TOKEN`, from `KeyRing.get`. claude-code: runs the configured binary or `claude` with `-p --input-format stream-json --output-format stream-json --verbose --restricted --strict-mcp-config --tools "" --no-session-persistence --disable-slash-commands --no-chrome`, one `control_request` initialize line on stdin and EOF, then reads `response.response.models[]`: each `value` except `default` (with `resolvedModel` as `detail`), then each distinct `resolvedModel` as a pinned id. A missing binary returns the fixed list with problem `unreachable`.
- **Cache, limits and concurrency.** One in-memory entry per provider for 10 minutes; `refresh` skips it. `provider.save`, `provider.remove`, `key.set` and `key.clear` clear the cache and raise a generation number; a reply that started before the change is returned to its callers but not stored. Failures are not cached. One fetch is in flight per provider; other callers wait for it. The handler is `async` and the fetch runs in a daemon thread; connect timeout 5 s, total 10 s checked for each chunk, handler waits at most 12 s, raw body at most 4 MiB, at most 2,000 models; the CLI call has 10 s and 1 MiB and uses `proc.run` with `_filtered_env()` and `cwd=state_dir`.
- **Security.** Only a configured provider is contacted, only by id (never an address from the caller). A native provider is contacted only with a stored key: no key means no request and no socket. `_safe_url` is checked again because a `config.toml` address never passed `provider.save`. Redirects are refused, including to the same host. Requests ask for `Accept-Encoding: identity`, read raw chunks, reject any `Content-Encoding`, cap the size and catch `ValueError`/`RecursionError` from JSON. Ids are 1 to 200 characters with no whitespace, control, direction or invisible characters (`external.hidden`), deduplicated; `detail` over 120 characters or with hidden characters becomes `null`; an item whose id or detail changes under `SecretStore({name: key}).redact` is omitted. Errors carry only the problem word; logs never contain the body, headers, exception text or key (an unexpected failure logs only provider id and exception class). The method writes nothing and emits no event. External (MCP) connections get `UNKNOWN_METHOD`, covered by the allowlist test.

**Account usage (`providerusage.py`, `provider.usage`).** Only an unknown provider id is an RPC error (`NOT_FOUND`); every other outcome returns `meters`, `fetched_at` and at most one `problem` (`not_offered`, `no_key`, `refused`, `unreachable`, `timeout`, `bad_reply`), with the same 10-minute cache, single-flight, `refresh`, invalidation on `provider.save`/`provider.remove`/`key.set`/`key.clear` and failure behavior as model lists (a failed refresh keeps the earlier meters and `fetched_at` with the new problem). Native providers offer this only when `base_url` is `https`, host `opencode.ai`, path starts `/inference/go/`; the request goes to the fixed `https://opencode.ai/inference/go/v1/usage` with `Authorization: Bearer` and requires the stored key. The answer's `usage.{rolling,weekly,monthly}` maps to `session`, `weekly`, `monthly`; `status` must be `ok` or `rate-limited` (`limited` is true only for `rate-limited`), `percent` is a finite number from 0 to 100, and `resetsAt` is an ISO date or null, returned normalized in UTC; any other shape, invalid value, redirect, size or encoding is `bad_reply`. `claude-code` runs the configured binary or `claude` with `-p /usage --output-format stream-json --verbose --restricted --strict-mcp-config --tools "" --no-session-persistence --no-chrome` (no `--disable-slash-commands`, no stdin), filtered environment, `cwd=state_dir`, 10 s and 1 MiB. It reads only the assistant event's `usage_report.rate_limits.limits[]`: `kind` `session` becomes `session`, `weekly_all` becomes `weekly`, other kinds are skipped, and `limited` is true when `percent >= 100`; a missing or null `usage_report`, another shape, an invalid value or a CLI that fails is `not_offered`, because the report is experimental. It never reads the Claude login or token, and no other field of either answer is logged, stored or returned. Any other native provider or harness is `not_offered` without any request. The method writes nothing, emits no event, and is denied to external MCP connections and to the chat's `app_read`.

### 3.10 Chat

| Method | Params | Result | Errors |
|---|---|---|---|
| `chat.threads` | `{project_id}` | `{threads:{id,title,created_at,last_at,model?,pending_job_id?,pending_job_state?}[]}` | |
| `chat.create` | `{project_id}` | thread | |
| `chat.archive` | `{thread_id}` | `{}` | |
| `chat.set_model` | `{thread_id, model?: "provider/model"}` | thread | `INVALID_PARAMS` for an unconfigured provider; `null` resets to the chat agent default |
| `language.get` | `{}` | `{language:"es"|"en"}` | stored in `language.json` under the config dir; falls back to `LC_ALL`/`LANG` |
| `language.set` | `{language:"es"|"en"}` | `{language}` | persists the language for notices and the desktop shell |
| `chat.messages` | `{thread_id, before?, limit<=100}` | `{messages:{id,author,text,created_at,proposals:Proposal[]}[], pending_job?, cursor}` | |
| `chat.send` | `{thread_id, text}` (up to 32 KiB) | `{message_id, job_id}` | `BAD_STATE` while a job of the thread runs |

Threads and their chosen model live in `threads` (migrated with a nullable `model` column), so history, archive state and model choice survive service and app restarts. The chat job runs with the thread's chosen model if set, otherwise the chat agent's models in order (the next one, which can be from another provider, only if the one before is not available), always under the chat role's `read` access and `REPLY` output.
| `job.get` / `job.cancel` | `{id}` | `Job` | |
| `proposal.confirm` | `{id, params?}` (only the text the user edited) | `{proposal, result}` | `BAD_STATE`, `CONFLICT` or `MERGE` if a pinned fact changed, and those of the target method |
| `proposal.dismiss` | `{id}` | `Proposal` | |

`Proposal = {id, kind, params, state, result?}`. `kind` is one of `ticket.create|change|start|cancel|retry|priority|interrupt|answer|reject`, `branch_merge.create|renew|discard`,
`merge.prepare|discard`, `project.update|pause|remove`, `chat.set_model`, or `open`. `proposals.py` has two steps:
- `prepare`, when the reply arrives: validates what the model sent, drops any fact it made up, and stores the facts that the service reads: branch commits, the question's
  `interrupt_id`, the result's `tree`, the current value of each project field (`from`), and under `seen` what the card shows. A proposal that is not valid is dropped, with the reason in the message.
- `ready`, on confirm: takes only the stored params and the one editable text (`title`, `text` or `feedback`), compares the pinned facts, and fails without writing if one changed. Then `confirm` calls the same handler as the API method.

`open` carries a screen from a fixed list and an id that exists. It changes nothing, and it cannot be confirmed or dismissed. Approving a result, accepting a merge, and everything that affects all projects or the app
(documents, limits, providers, keys, notifications, language, outside requests) are **not** proposable: the chat can only open their screen.

**Jobs** (`jobs.py`): `factory-graph job --id J --supervised`, at most 2 at a time, 600 s, 40 turns. One role run through the agent's `FallbackHarness`, no LangGraph. cwd is the project's integration worktree, access READ, empty diff.
Input for `chat`: the last 30 messages (up to 60 000 characters), the project's open tickets and the last 10 finished ones as JSON, plus a summary of the app's state for the project (`chatview.py`), all marked as data.
The chat job also gets one read-only tool, `app_read {what, id?, offset?}`: `branches`, `pipeline`, `agent`, `skill`, `ticket` or `diff`. No other role has it. Neither gives keys, provider addresses, the text of outside
requests or other projects; stored keys are hidden before the text is cut into pages.
Outputs: `Output.REPLY` = `{text, proposals:{kind, params_json:str}[0..5]}` with `submit_reply`; `Output.PREFLIGHT` with `submit_preflight`. A failed job is shown with "retry"; there is no automatic resume.

### 3.11 Merges

| Method | Params | Result | Errors |
|---|---|---|---|
| `merge.status` | `{project_id}` | `MergeStatus` (recomputed from git) | |
| `merge.prepare` | `{project_id}` | `Merge` | `MERGE`, `BAD_STATE` if one is being prepared |
| `merge.apply` | `{ticket_id, merge_sha}` | `Merge` | `MERGE`, `BAD_STATE`, `CONFLICT` if the sha differs |
| `merge.join` | `{ticket_id, merge_sha}` | `BranchMerge` (a new ticket) | `MERGE`, `BAD_STATE`, `CONFLICT` if the sha differs |
| `merge.discard` | `{ticket_id}` | `{}` | `BAD_STATE` |

Branch merges (6.4, 6.5) have their own methods, so `merge.*` results do not change. `merge.*` on a branch merge ticket behaves as if it had no `merges` row: `merge.apply` answers `NOT_FOUND` and `ticket.retry` refuses it, unless the branch merge row is `preparing`.

| Method | Params | Result | Errors |
|---|---|---|---|
| `branch.list` | `{project_id, target?}` | `BranchList` (recomputed from git) | `BAD_STATE` (repository missing or unusable), `LIMIT` with `what="branches"` |
| `branch_merge.list` | `{project_id}` | `{merges: BranchMerge[]}`: active ones, newest first | |
| `branch_merge.get` | `{ticket_id}` | `{merge: BranchMerge \| null}`: null for any other ticket | `BAD_STATE` (repository missing or unusable) |
| `branch_merge.create` | `{project_id, target: BranchTip, sources: BranchTip[1..10], client_key}` | `BranchMerge` | `MERGE`, `BAD_STATE` (repository missing or unusable), `CONFLICT` |
| `branch_merge.renew` | `{ticket_id}` | `BranchMerge` (a new ticket) | `MERGE`, `BAD_STATE` |
| `branch_merge.apply` | `{ticket_id, merge_sha}` | `BranchMerge` | `MERGE`, `BAD_STATE`, `CONFLICT` if the sha differs |
| `branch_merge.discard` | `{ticket_id}` | `{}` | `BAD_STATE` |

Types: `BranchTip = {name, sha}`; `BranchRow = {name, sha?, date?, subject, ahead?, behind?, checked_out?, dirty, source_reason?, target_reason?}`; `BranchList = {target: BranchTip | null, branches: BranchRow[], truncated}`; `BranchRefusal = {name, reason}`; `BranchMergeSource = {name, sha, state: "done"|"current"|"waiting"|null, now: "same"|"moved"|"gone"|null, inside: string | null}`; `BranchMerge = {ticket_id, state, ticket_state, target_branch, target_sha, merge_sha?, sources: BranchMergeSource[], blocked?, checked: bool}`. `checked` is always present; `state` and `now` are null only when it is false, because git was busy or slow and the view is from stored rows only; `blocked` is null then too, and there it does not mean ready to accept. `subject` is cut to 200 characters and `name` is shown with non-UTF-8 bytes as `\xNN`. `source_reason` and `target_reason` are null when the branch can be used; `ahead` and `behind` are null without a target. `client_key` is at most 64 characters and cannot start with `renew:`.

### 3.12 Notifications

`notice` codes: `ticket_done`, `ticket_needs_you`, `ticket_failed`, `ticket_split`, `providers_unavailable`, `project_paused`, `merge_ready`; params are ids, the title and the project name (`ticket_split` also carries `children`).
The bridge says `notify: true` in `hello` and shows them with `tauri-plugin-notification`. When no such client is connected the service runs `notify-send -a factory-graph -- TITLE BODY` if it exists. Off with `service.notify = false`.
On desktop the plugin has no actions, so a click does not open the ticket.

### 3.13 External chats and requests

External chats (3.1) get the five `external.*` methods; the app gets the three `request.*` methods. A call from an external chat never makes a ticket, a change or a checks change: it files a pending request (section 8.1).

| Method | Params | Result | Errors |
|---|---|---|---|
| `external.projects` | `{}` | `{projects: ExternalProject[]}`, at most 200 | |
| `external.create` | `{project_id, template: "feature"\|"bug"\|"refactor"\|"research", title, fields}` | `ExternalStatus` | `INVALID_PARAMS`, `NOT_FOUND`, `LIMIT` |
| `external.change` | `{id, text}` | `ExternalStatus` | `INVALID_PARAMS`, `NOT_FOUND`, `BAD_STATE`, `LIMIT` |
| `external.checks` | `{project_id, checks: string[]}` | `ExternalStatus` | `INVALID_PARAMS`, `NOT_FOUND`, `LIMIT`, `INVALID_DOCUMENT` |
| `external.status` | `{id}` (`r-...` or `t-...`) | `ExternalStatus` | `NOT_FOUND` |
| `request.list` | `{project_id, ticket_id?, states?}` | `{requests: Request[]}`, newest first, at most 100 | `NOT_FOUND` |
| `request.confirm` | `{id, start}` | `{ticket_id}` (a moved change gives the new ticket; null for checks) | `NOT_FOUND`, `BAD_STATE`, `INVALID_PARAMS`, `CONFLICT`, `INVALID_DOCUMENT` |
| `request.discard` | `{id}` | `{}` | `NOT_FOUND`, `BAD_STATE` |

`ExternalProject = {id, name}`; `RequestState = "pending"|"confirmed"|"discarded"`; `ExternalStatus = {request_id: Id|null, request_state: RequestState|null, kind: "ticket"|"change"|"checks"|null, project_id: Id, title: str, ticket_id: Id|null, new_ticket_id: Id|null, ticket_state: TicketState|null, waiting_for: "approval"|"answer"|null, repeated: bool}`; `Request = {id, kind, state, project_id, ticket_id?, title, template?, text, client, created_at, decided_at?, outcome?, checks?, checks_changed?}`, where `outcome` is `"applied"|"on_retry"|"after_answer"|"after_approval"|"new_ticket"|"cancelled"`; `checks` and `checks_changed` are set only for kind `checks`. `ProjectCounts.requests` is the project's count of pending requests.

- `external.create` checks the project exists, then `templates.validate`, invisible characters and blank runs on the title and every field, and 20,000 characters on `title` plus `templates.render(template, fields)`. Error codes are the template codes plus `invisible`, `blank` and `too_long`. Stored title is trimmed; `client` is `plain(hello.external, 80)` or `"unknown"`. `external.change` validates `text` the same way, refuses merge tickets of either kind, tickets without a project and tickets of a removed project (`NOT_FOUND`), and cancelled tickets (`BAD_STATE`, state `cancelled`).
- `external.checks` loads the project (`NOT_FOUND` when unknown; a broken project document is `INVALID_DOCUMENT`), trims every command, and runs the outside-request rules (`invisible` and `blank` on each command, `too_long` when the commands total over 20,000 characters) plus the project's own validation on a copy of the document with the candidate `checks`, so the P6 rule on `checks[i]` and any other project issue apply; the params allow at most 30 commands. Issues point at `checks.N` or `checks[i]`, error codes are those issues plus the project's own codes, and the handler declares `INVALID_PARAMS`, `NOT_FOUND`, `LIMIT` and `INVALID_DOCUMENT`. The body is `{"checks": trimmed, "base_checks": current checks at filing}`; both are in the digest, so the same commands against an unchanged project repeat the same request, while the same commands after the checks moved file a new one. It reads no other project setting and writes nothing.
- `create` runs in one immediate transaction: delete discarded requests older than 30 days; compute the digest of `[kind, project_id, ticket_id, title if kind is ticket else "", body]`; return a row with the same digest that is pending or created in the last 24 hours (`repeated = true`); check 20 pending requests of the project (`LIMIT` with `what="pending"`, before the rate limit) and 30 new rows in the last hour across projects (`LIMIT` with `what="rate"`); insert `r-` + 8 hex digits and emit `project` `request`. A repeat bypasses both limits, including a repeat of a discarded request. The client is not in the digest.
- `request.list` returns the stored text (`templates.render` for a ticket or the change text), the client and `outcome`; `outcome` is the table of 8.1 for changes and null for tickets. For a `checks` request it returns `checks` (the commands in full) and `checks_changed` (the project's current checks differ from the `base_checks` stored at filing), with `template` and `outcome` null and `text` the commands joined by newlines. `external.status` reveals only project id, title `plain(title, 200)`, request/ticket ids, states, `waiting_for`, `new_ticket_id` (from the change row when a change became a ticket) and `repeated`; `request_id` is null when asked for a ticket not made by a request; for kind `checks` it reports kind `checks` with `ticket_id`, `new_ticket_id`, `ticket_state` and `waiting_for` null. `external.*` replies never include repository paths, ticket details, questions, errors, plans or diffs.
- `request.confirm` on a ticket request calls `h_tickets.create` with priority `normal`, empty assumptions and answers, `client_key = None` and `start` from the param; on a change request it calls `h_tickets.change` with `now = false`. In the same transaction as the ticket or change insert, `also` calls `store.settle`: `UPDATE requests SET state = ?, ticket_id = COALESCE(?, ticket_id), change_id = ?, decided_at = ? WHERE id = ? AND state = 'pending'`; `rowcount != 1` raises `StateError` and rolls back, so eight concurrent confirms make one ticket. `settle` emits `project` `request_decided`. `request.discard` does the same with `discarded`. A second confirm, or confirm against discard, is `BAD_STATE`; `project.remove` discards the project's pending requests. Confirming a change on a done ticket still writes the change and the new ticket in two transactions, as `ticket.change` does. On a checks request `request.confirm` ignores `start` and returns `ticket_id = null`: it loads the project (`NOT_FOUND` when unknown), and if the current checks already equal the proposed list it only settles the request (a repeated confirm heals a partially applied request); if they differ from `base_checks` it raises `CONFLICT` without writing, so nothing is overwritten silently and the chat has to file it again; otherwise it validates the candidate and writes it through `h_projects.update` with the current `base_hash` (the project's validation, the write, the `updated` event, the integration refresh and the scheduler kick), then settles the request in a queue transaction (`StateError` -> `BAD_STATE`).

## 4. Pipeline as data

### 4.1 Document

```
PipelineDoc {schema:1, id, name, kind:"work"|"research"|"merge"|"subdivide", nodes:Node[], edges:Edge[], fixer:id?,
             limits:{build_rounds:1..10, conflict_rounds:0..5}, layout:{id:{x,y}}}
Node  = {id, type:"agent", agent, optional:bool, group:id?}
      | {id, type:"group", label}
      | {id, type:"checks"} | {id, type:"question", text} | {id, type:"approval"}
      | {id, type:"condition", test:{field, op, value}}
      | {id, type:"merge"} | {id, type:"integrate"} | {id, type:"report"} | {id, type:"split"}
Edge  = {from, on, to}
```

Ids match `[a-z][a-z0-9-]{0,31}`. At most 40 nodes. The entry is the only node without incoming edges. `layout` is not part of the hash.

| Node | Outcomes (`on`) | Notes |
|---|---|---|
| agent, output plan or report | `ok` | |
| agent, output verdict | `accept`, `reject` | |
| group | `accept`, `reject` | members carry `group` and have no edges |
| checks | `pass`, `fail` | runs the **project's** checks; no commands in the document |
| condition | `yes`, `no` | |
| question | `answered` | the answer goes to every later role as guidance |
| approval | `approved`, `rejected` | same gate as manual mode, also in automatic mode |
| merge (kind `merge` only, entry) | `clean`, `conflict` | |
| integrate (kinds `work`, `merge`) | `conflict` | id must be `integrate`; stands for commit, sync, integrate |
| report (kind `research`) | none | terminal |
| split (kind `subdivide`) | none | terminal; queues the subtickets through the port (`docs/SUBDIVIDE.md` §4) |

Condition tests: `template in [..]`, `priority in [..]`, `planned in [role..]`, `round gt n`, and after checks also `changed_files any_glob [..]` (`fnmatchcase`, `*` crosses `/`) and `diff_chars gt n`. One test per node; chain nodes for and/or.

`optional: true`: the node runs only when the plan lists its agent's base role. `fixer` is the write agent that gets everything the drawing does not show: conflict markers and other
`WorktreeRepairable` errors, an approval rejected at the implicit gate, and changes to a built ticket.

The editor's kind selector includes `subdivide`; its palette offers only the splitter agent piece and the `split`
piece, and `starterPipelines.json` has a blank subdivide pipeline (splitter + split) validated by `tests/test_creators.py`.

Failures, limits, invalid verdicts, round limits and the `ask` node are engine behaviour and are not drawn.

### 4.2 Validation (`pipeline.py`, pure, no I/O)

`validate(doc, agents) -> list[Issue]` and `compile(doc, agents) -> Compiled`. "W" is the set of agent nodes with write access. Each rule is a graph search and has a negative test.

| Rule | Statement | Gives |
|---|---|---|
| V1 | Strict schema; ids unique and not reserved (`prepare`, `commit`, `sync`, `ask`, `finish`, `lead`) | |
| V2 | One entry. `work`: an agent with base role `lead`, the only one. `merge`: the `merge` node. `subdivide`: an agent with base role `splitter`, the only agent node. One terminal, matching the kind (`integrate` for work/merge, `report` for research, `split` for subdivide) | |
| V3 | Every node has exactly the edges of its outcomes; targets exist; group members have none and are not targets; all nodes reachable; the terminal reachable from every node | no dead end |
| V4 | `work`, `merge`: exactly one `checks`; `fixer` in W, not optional. `research`: W empty, no `checks`, no cycle. `subdivide`: W empty, no `checks`, no `fixer`. No node in W is optional or in a group | |
| V5 | Without W the graph has no cycle | every loop spends a build round, and rounds are bounded |
| V6 | Without `checks`, no verdict, approval or terminal node is reachable from the entry or from W | checks run after every write, before every verdict |
| V7 | Let R be the non-optional nodes with base role `review`, and groups that contain one. Without R, the terminal is unreachable from `checks` | a review on every path |
| V8 | From the target of any `reject`, `rejected`, `fail` or `conflict` edge, the terminal is unreachable without W | a "no" always leads to new work |
| V9 | A group has 2 to 6 members, all agents with read or verify access and output verdict or report, at least one verdict | |
| V10 | Every agent exists and is valid; access <= base role; no agent is used both in W and for a verdict | no self review |
| V11 | Limits in range; tests use a field available at that point | |

Kind-specific exclusions for `subdivide`: no `approval`, `question`, `merge`, `integrate`, `report`, `condition` or
`group` node may appear (the palette is the splitter and the terminal; a question mid-split would interrupt for no
landable benefit and a condition has nothing to route). V5–V10 do not apply to `subdivide`: no W, no checks, no
verdicts, unreachable by construction. Each new rule has a negative test. `docs/SUBDIVIDE.md` §4.1 is the design of
record.

Warnings (not blocking): an agent with one model (no fallback), no `qa` or `security` node, an unused agent. Validation runs in `pipeline.save`, in `project.*` and again in the worker when the ticket starts. Invalid at start: the ticket is `failed` with the issues, nothing has run.

**Runtime guard.** The proof does not rest on validation. `_commit_node` raises, whatever the document says, unless for `approved_tree`:

1. it equals `checked_tree`, and the checks passed or none are configured;
2. every verdict node in `Compiled.must_accept` (those the terminal cannot be reached without), minus optional ones not planned, has an accept for exactly that tree;
3. no recorded verdict for that tree is anything but an accept;
4. at least one accept is from base role `review`, by an agent id not in `state["builders"]` (agents that ran with write access in this generation);
5. when approval is required, `state["approval"]["tree"]` is that tree.

`Workspace.commit(expected_tree)` then refuses any other tree. After a clean merge with the integration tip, invariant 2 applies as today.

### 4.3 Compiling to LangGraph

`build_graph(deps, checkpointer, pipeline: Compiled = CLASSIC)`. LangGraph nodes: `prepare`, one per document node that is not a group member, `approval`, `commit`, `sync`, `integrate`, `ask`, `finish`.
All edges are `add_conditional_edges` with one routing function and the full target map.

| Document | Existing function |
|---|---|
| agent `lead` | `_plan_node`; its state key stays `"lead"` |
| agent, report, not in W | `_report_node` before checks, `_report_via_task` after |
| agent, output `split` | `_splitter_node`; validates the count against `limits.subtickets_per_split` |
| agent in W | `_build_node(deps, state, key)` |
| agent, verdict | `_verdict_node` |
| checks, integrate | `_checks_node`; `_commit_node`, `_sync_node`, `_integrate_node` |
| merge | `_merge_node`: calls `_sync_node`, then forces `checks_mode = "review"`; `up_to_date` and `merged` give `clean` |
| split | `_split_node`: idempotent terminal that queues children through `deps.subtickets` |
| group, condition, question, approval | new: `_group_node`, `_condition_node`, `_question_node`, `_approval_node` |

For kind `subdivide`, `prepare` runs as usual (the worktree exists from generation G) and its `ok` edge routes
straight to the entry: the `precheck` node is not added. `ask`, `diagnose` and `finish` exist as in every graph;
GATE/`commit`/`sync`/`integrate` are added only for `work` and `merge`. The approval gate is unreachable by
construction (no `integrate` node), so manual mode never blocks a split and nothing lands. A user change during the
subdivide run folds into the ticket text at the entry (`_changed` → `_with_changes` redirects to the entry); it can
never reach a landing node.

The state is keyed by **node id** where it was keyed by role (`verdicts`, `reports`, `attempts`, `invalid`, `notes`, session ids). In `classic` they are the same strings. `RoleRequest.role` is the node key; `GraphDeps.roles`, `prompt_for`,
`harness_for` and `model_for` are looked up by it, and `App.graph_deps` maps key to agent.

Each document node returns `outcome` in its updates. The router:

```python
def route(state, node):
    if state.get("ask"): return "ask"
    if state.get("redirect"): return state["redirect"]              # section 8
    if state.get("split_requested"): return "finish"                # plan hand-off, before any document edge
    if state.get("worktree_repair"): return pipeline.fixer
    if state.get("outcome") == "again": return node                 # invalid verdict, first time
    return resolve(pipeline.edges[node, state["outcome"]], state)

def resolve(target, state):                                          # terminates: W is never skipped, and V5
    while (step := skipped_outcome(target, state)) is not None:
        target = pipeline.edges[target, step]
    return engine_entry(target, state)                               # "integrate" -> "approval" if required, else "commit"
```

`skipped_outcome`: an optional agent that is not planned; a verdict node with an accept for `state["tree"]`; a report node after checks that has a report for that tree; a group whose members are all skipped; an approval for that tree.
This is `_next_pre` and `_next_verifier` in general form. After `checks` in mode `merge` with configured checks the router goes to the engine's `integrate`, as today.

New `GraphState` keys, all read with `.get` so old checkpoints load: `outcome`, `redirect`, `changes`, `change_ids`, `builders`, `rejections`, `approval`, `answers`, `kind`, `template`, `priority`, `assumptions`, `reported_tree`, `depth`, `phase`, `split_reason`, `split_requested`, `split_output`, `split_children`, `continuations`.
`initial_state(...)` gains `depth=0`, `phase="work"`, `split_reason=None`. The router's engine map gains
`(flow.terminal, "split"): "finish"` and `("prepare", "ok")` routes to the entry for `subdivide` (else `precheck`).
`recursion_limit` becomes 2000 (40 nodes, 10 rounds). It is a safety net, not the bound.

Several nodes in W: each entry adds 1 to `round`; the limit is `build_rounds * len(W)`.

**Split decision and hand-off (`docs/SUBDIVIDE.md` §2).** `Plan` gains `split: SplitRequest(reason)`; the model validator
requires either a full plan (`acceptance_criteria`, `build_task`, `commit_message`) or a split plan (`summary` +
`split`, with no question/follow-ups and no build fields), never both. Old payloads validate and serialize byte-identically;
`_parse_output`'s extra `commit_message` check applies only when `split is None`. Atomicity of the hand-off is one guarded
`running → queued` update (`request_split`); a crash before it repeats from the finished checkpoint, a crash after it
lands in `phase='subdivide'` generation G+1 with a fresh thread/session id. The split reason reaches generation G+1
through `result_json` (`_initial_state` passes `depth`, `phase`, `split_reason` when `phase == "subdivide"`). `assign()`
resolves the pipeline by phase first (`subdivide` → `project.subdivide_pipeline`, else kind); `request_split` sets
`pipeline_hash = NULL`, so the first subdivide claim freezes a fresh bundle of the project's subdivide pipeline. A
project without one uses the built-in `subdivide`; an invalid pipeline fails the ticket with its issues, like any kind.
`limit_waits`/`ProvidersUnavailable`, interrupts, cancel and crash recovery work as on any ticket for generation G+1.

In `_plan_node`, after a valid plan: a split with `depth + 1 > deps.limits.split_depth` returns the standard ask with
kind `split_depth` (context `{depth, limit}`, `resume_to` = entry, plan stored for the record); the answer becomes
`plan_guidance` so the lead re-plans knowing splitting is off the table. Otherwise store the plan, set
`split_requested = {"reason": ...}` and return outcome `ok`; the router sends it to `finish` before any document edge.
`_finish_node` returns `{"status": "split_requested", "reason", "runs"...}` for that case, and for a split
`{"status": "split", "reason", "children":[...], "runs"...}`. `outcome()` gains, after `integrated`/`reported` and
before `failed`: `split_children` → `("split", None)`, `split_requested` → `("split_requested", reason)`.

**Subdivide run.** `_splitter_node` builds the task from the ticket text, the lead's reason, the per-split limit and
the depth, runs the read-only role once (with the continuation loop below), validates `Split` against
`limits.subtickets_per_split` even though the model caps at 8, and stores `split_output`; non-OK or invalid output
takes `_role_failed_updates`. `_split_node` is idempotent: already-set `split_children` returns the same outcome;
missing `split_output` asks retry; otherwise for each subticket in list order it calls `deps.subtickets.add(parent_id,
"split:<splitter session>#<index>", title, details)` where details compose the child's details, its acceptance
criteria and an origin line naming parent id/title and the split reason (cut at 1500 chars). The port raises
`ValueError` over a limit, which takes the retry ask with `resume_to` = entry. Parents never copy their full text
into children; the splitter restates what each child needs.

**Worker recording (`worker.py`).** `_record_finished` maps `("split_requested", reason)` to `claim.request_split` and
returns; `("split", None)` to `_record_split(claim, ws, values)`. `_record_split` requires a non-empty list of
`{id, title}` or fails "split without children"; runs `queue.verify_children(ticket_id, ids)` fresh against the
database and fails naming any missing/mismatched id (no false split); falls back to a result built from
`split_reason` if the finish result is absent; calls `claim.split(result)`; then `workspace.drop_unchanged(ws)` (the
parent worktree was only read). A cleanup refusal is a `cleanup_error` event and does not undo `split`.

Children are queued in creation order at HIGH priority, one project ticket at a time; `next_for` orders `running` first
then priority/created/rowid, and the integration tip is fast-forwarded before each child's worktree, so siblings run
strictly in list order from the latest tip. No dependency machinery is added: order expresses sequencing, a child
that needs unlanded work fails its own checks and asks, and a cancelled child does not stop siblings. A child may itself
split, bounded by `split_depth` (root 0 → children 1 → grandchildren 2 by default); `add_subticket` refuses depth
`> split_depth` as defence in depth.

**Turn-limit continuations (`docs/SUBDIVIDE.md` §5).** `Status.TURNS` reports `max_turns` with no valid finishing output
(not TIMEOUT, LIMIT or FAILED). `_execute` wraps the harness call: while the result is TURNS with no parsed output and
the session's count is below `deps.max_turn_continuations` (default 2), it emits `turn_continued` (`{role, session_id,
continuation}`), calls `recorder.run_started` again (so `runs.resumes` counts re-entries) and re-sends the same
`RoleRequest`/session id; the harness continues the session. The counter lives in `state["continuations"][session_id]`
and every agent node merges it through `_continuations_update`; it is keyed by session id, not role, so the retry
ask's fresh session (`attempts` bump) starts with a full budget. `_run_role` returns the count; `_group_node` merges
each member's counter; `_run_entry` includes `continuations` and `_append_run` replaces the entry with the same
session id (one row per session with its final count). A crash mid-continuation replays with the same session id and
a counter off by at most one; total is bounded by `max_turn_continuations + crash_claims`. `_RUN_STATE` maps a final
TURNS to `failed` (no schema change; `resumes` shows continuations); the node asks retry with "`<role>` hit the turn
limit: max turns exceeded (N turns, C continuations). Suggested answer: retry or abandon." A turn-limited run does
not count as a rejection, so escalation is not triggered. `GraphDeps.max_turn_continuations` is wired from the merged
config; `0` sends the first TURNS straight to the ask (with the three small deltas named in `docs/SUBDIVIDE.md` §13).
A retry ask on the plan node makes the answer `plan_guidance`, so a user can hint "try splitting it" with no new
machinery.

### 4.4 Groups

`_group_node`: `tree = snapshot()`, which must equal `state["tree"]`; start one **daemon thread** per member that is not skipped, with exactly the request a sequential node would build; the main thread waits on a queue, so
SIGTERM interrupts it at once; when all have ended, take the snapshot again. Then, first match wins:

1. A snapshot differs: `ask` kind `tree_changed`, naming all members that ran.
2. Any valid reject: outcome `reject`, **one** feedback entry that joins `_format_findings` of every rejecting member in document order; `rejections += 1`. Limits or failures of the others do not matter: they run again on the new tree.
3. Any LIMIT: raise `ProvidersUnavailable`, reasons joined, `permanent` if any of them is. The state is not saved, but finished members return their stored result when the node re-runs with the same session ids, without a model call.
4. Any FAILED or TIMEOUT: store the accepts, bump `attempts` of the failed members, `ask` kind `retry` with all of them. After the answer only they run.
5. An invalid verdict: store the accepts, count in `invalid`; first time outcome `again`, second time `ask`.
6. Otherwise outcome `accept`; `approved_tree` is set if a review member accepted.

The members share harness objects and the workspace. `GitWorkspace` keeps per-call state (`_scope_depth`, `_driver_cache`), so `_TrackingWorkspace` serialises every method with one `RLock`, held until an `export` closes. `follow_ups` are added by the main thread after the join.

### 4.5 Built-in documents (`src/factory_graph/builtin/pipelines/*.json`)

`default` (kind `work`):

```json
{"schema": 1, "id": "default", "name": "Default", "kind": "work", "fixer": "build",
 "limits": {"build_rounds": 3, "conflict_rounds": 2}, "layout": {},
 "nodes": [
  {"id": "plan", "type": "agent", "agent": "lead", "optional": false},
  {"id": "product", "type": "agent", "agent": "product", "optional": true},
  {"id": "architect", "type": "agent", "agent": "architect", "optional": true},
  {"id": "design", "type": "agent", "agent": "design", "optional": true},
  {"id": "build", "type": "agent", "agent": "build", "optional": false},
  {"id": "checks", "type": "checks"},
  {"id": "release", "type": "agent", "agent": "release", "optional": true},
  {"id": "verify", "type": "group", "label": "Verify"},
  {"id": "qa", "type": "agent", "agent": "qa", "optional": false, "group": "verify"},
  {"id": "security", "type": "agent", "agent": "security", "optional": false, "group": "verify"},
  {"id": "review", "type": "agent", "agent": "review", "optional": false, "group": "verify"},
  {"id": "integrate", "type": "integrate"}],
 "edges": [
  {"from": "plan", "on": "ok", "to": "product"}, {"from": "product", "on": "ok", "to": "architect"},
  {"from": "architect", "on": "ok", "to": "design"}, {"from": "design", "on": "ok", "to": "build"},
  {"from": "build", "on": "ok", "to": "checks"},
  {"from": "checks", "on": "pass", "to": "release"}, {"from": "checks", "on": "fail", "to": "build"},
  {"from": "release", "on": "ok", "to": "verify"},
  {"from": "verify", "on": "accept", "to": "integrate"}, {"from": "verify", "on": "reject", "to": "build"},
  {"from": "integrate", "on": "conflict", "to": "build"}]}
```

`release` runs before the group because the reviewer reads its report. QA and security always run here, as the plan asks; set `optional` to let the lead choose.

`classic` is the same without the group: `checks → qa → security → release → review → integrate`, each `reject → build`, `qa` and `security` optional. It is today's graph.

`devops` (kind `merge`):

```json
{"schema": 1, "id": "devops", "name": "DevOps", "kind": "merge", "fixer": "resolver",
 "limits": {"build_rounds": 3, "conflict_rounds": 2}, "layout": {},
 "nodes": [
  {"id": "merge", "type": "merge"},
  {"id": "resolver", "type": "agent", "agent": "resolver", "optional": false},
  {"id": "checks", "type": "checks"},
  {"id": "verify", "type": "group", "label": "Verify"},
  {"id": "tester", "type": "agent", "agent": "merge-tester", "optional": false, "group": "verify"},
  {"id": "reviewer", "type": "agent", "agent": "merge-reviewer", "optional": false, "group": "verify"},
  {"id": "integrate", "type": "integrate"}],
 "edges": [
  {"from": "merge", "on": "clean", "to": "checks"}, {"from": "merge", "on": "conflict", "to": "resolver"},
  {"from": "resolver", "on": "ok", "to": "checks"},
  {"from": "checks", "on": "pass", "to": "verify"}, {"from": "checks", "on": "fail", "to": "resolver"},
  {"from": "verify", "on": "accept", "to": "integrate"}, {"from": "verify", "on": "reject", "to": "resolver"},
  {"from": "integrate", "on": "conflict", "to": "resolver"}]}
```

`subdivide` (kind `subdivide`, `docs/SUBDIVIDE.md` §4.2):

```json
{"schema": 1, "id": "subdivide", "name": "Subdivisión", "kind": "subdivide",
 "limits": {"build_rounds": 1, "conflict_rounds": 0}, "layout": {},
 "nodes": [
  {"id": "split-plan", "type": "agent", "agent": "splitter", "optional": false},
  {"id": "split", "type": "split"}],
 "edges": [{"from": "split-plan", "on": "ok", "to": "split"}]}
```

`research`: `investigate` (agent `researcher`) → `report`. Terminal `report` checks that the snapshot equals the base tree and sets `reported_tree`; `outcome()` returns `("reported", tree)`. The worker then removes the worktree with
`Workspace.drop_unchanged(ws)`, which refuses if HEAD moved or anything changed. Agents have no network, so research covers the repository only.

### 4.6 Versions

- A **bundle** is `{"pipeline": doc without layout, "agents": {id: AgentDoc}, "skills": {id: text}}`, as canonical JSON (`sort_keys`, separators `,` `:`, `ensure_ascii=False`), hash = sha256 hex. Stored in `documents`, never updated.
- The worker resolves the project's pipeline at the ticket's **first claim**, validates it, stores the bundle and `tickets.pipeline_hash`. Later edits do not touch the ticket.
- Frozen by the bundle: pipeline, base roles, access, prompts, skills. **Read live** from the agent document: `models`, `escalation`, `escalate_after`, `effort`, `timeout_s`, `max_turns`, so a user can fix "no key" or "unknown model" and go on. If the agent is gone or its role changed, the frozen values are used.
- `pipeline.get {hash}` passes each stored agent through `docs.live_agent`, and `agent.instructions {id, pipeline_hash}` composes the frozen prompt and skills from the same bundle, so the API shows the same live model fields and frozen instructions that the worker uses.
- `pipeline_hash IS NULL` with an existing checkpoint: a ticket from before this version. It runs on `classic`.
- A retry that starts a new generation takes the current version.
- `request_split` sets `pipeline_hash = NULL` and bumps the generation; the first subdivide claim freezes a fresh
  bundle of the project's `subdivide_pipeline` (the built-in `subdivide` when unset). Assignment resolves by `phase`
  first, then by `kind`; a later subdivide retry starting over takes the current version under the same rule.

### 4.7 Escalation and fallback

- Fallback is `FallbackHarness` as today. A LIMIT marks the whole *provider* down, so a fallback only helps with a **different provider**. Defaults change to: `build` and `release` = `opencode-go/deepseek-v4.1-flash`, `claude-code/sonnet`; `qa` and `product` = `opencode-go/glm-5.3`, `claude-code/sonnet`; `design` = `opencode-go/qwen3.7-plus`, `claude-code/sonnet`.
- `state["rejections"]` counts rejections in a row by verifiers or by the user; failed checks do not count. An accept does not reset it, so two rejections by the user count too; a new generation starts at 0. At `escalate_after` (default 2) the write agent runs with the chain `escalation + models`.
  `GraphDeps` gains `escalated_harness_for: Callable[[str], Harness | None] = lambda key: None`. Default for `build`: `["claude-code/opus"]`.
- Each round is a fresh session, so changing the model needs no handover.
- `Status.TURNS` is not LIMIT: hitting turns is not the provider's fault, so `FallbackHarness` passes TURNS through
  without handing over to another model; the engine continuation loop handles it.
- Default `splitter` models are `claude-code/opus` then `opencode-go/glm-5.3`, effort `high`, access `read`,
  `max_turns = 300`, `timeout_s = 7200` (`[roles.splitter]`).

### 4.8 Existing tests

`tests/test_graph.py` and `test_graph_crash.py` run unchanged, because `build_graph` defaults to `classic`. In the same work package, tests that do not check the verifier order are parametrised over `[classic, default]`.
These differ on `default`, by design: `test_every_optional_role_runs_in_fixed_order`, `test_happy_path_only_roles_the_plan_picks` (QA and security always run), and the count of verifier runs in
`test_verifier_reject_sends_findings_to_fresh_build_and_reruns_all_verifiers`. They stay on `classic`, and `test_pipeline_default.py` covers the new order.

## 5. Agents as documents

```
AgentDoc {schema:1, id, name, description:str (0..120), role:<base role>, prompt:str?,
          models:"provider/model"[1..5], escalation:str[0..3], escalate_after:1..5, effort:"low"|"medium"|"high"|"xhigh"|"max"|null,
          access:"read"|"verify"|"write", timeout_s:60..14400, max_turns:1..500, skills:id[0..4]}
```

Older stored or exported documents may still carry `look` and `personality`; validation ignores `look` and maps `personality` to `description`.

- **Base role** fixes the output type and the highest access (`ROLE_OUTPUT`, `ROLE_DEFAULT_ACCESS`). `access` may only lower it; W agents must have `write`. New base roles: `chat` (read, `REPLY`) and `intake` (read, `PREFLIGHT`); they cannot be used in a pipeline. `splitter` (read, `SPLIT`) is usable only as the entry and only agent of a `subdivide` pipeline; it finishes with `submit_split` (`Split = {reason, subtickets[1..8]: {title, details, acceptance[1..20]}}`), and a `Split` over `limits.subtickets_per_split` is rejected by the engine even when the model allows 8.
- **Identity** (name, description) is only shown. It never enters the prompt, so text in a card cannot change the work. The UI draws an original illustrated robot head per role with a tiny role-glyph badge and its own colour; no image files, people or initials.
- **Instructions** sent = `contract.md` (always, not editable) + (`prompt` or the built-in `prompts/<role>.md`) + skills. `prompt` is Markdown up to 32 KiB, no variables: the task text is built by the engine.
- **Built-in agents** are in `agents/builtin.json`: the nine work roles, `splitter` (base `splitter`, prompt `prompts/splitter.md`), `researcher` (base `architect`), `resolver` (`build`), `merge-tester` (`qa`), `merge-reviewer` (`review`), `chat`, `intake`. Their models, effort, access and limits come from `[roles.<base role>]`. A file `agents/<id>.json` replaces the built-in one completely.

**Skills.** `skills/<id>/SKILL.md`: YAML front matter with `name` and `description` (only `key: value` lines are parsed; other keys are ignored), then Markdown, up to 64 KiB. Only this file is imported; scripts and references of the skill are not copied, and the preview says so.
The full text is appended to the instructions under a fixed heading that says it is guidance and cannot change access, scope or verdict rules. Total per agent up to 96 KiB. An imported skill is untrusted: the user sees its whole text before accepting. Access is enforced by code either way.

**What lives where**

| Place | Content |
|---|---|
| `config.toml` (+ `defaults.toml`) | providers, harnesses, `[harness]` (`max_handovers`, `limit_cooldown_s`, `max_turn_continuations = 2`, `watch_after_s = 300`), `[roles.*]` (defaults of built-in agents; includes `splitter` with `max_turns = 300`, `timeout_s = 7200`), `[sandbox]`, `[limits]` (incl. `subtickets_per_split = 4`, `split_depth = 2`), `[git]`, `[repos.*]` (CLI use, only for repos without a project), new `[service]` (`max_parallel = 2`, `event_days = 30`, `notify = true`) and `[default_pipelines]` (`work`, `research`, `merge`, `subdivide`) |
| `settings.json` | the same structure, only the paths of 3.4 and `providers.*` |
| documents | projects, agents, pipelines, skills |
| `queue.db` | everything that changes by itself: tickets, runs, paused flags, chat, merges |

New config keys (defaults): `[harness] max_turn_continuations = 2`; `[limits] subtickets_per_split = 4`, `split_depth = 2`; `[roles.splitter]` (`models = ["claude-code/opus", "opencode-go/glm-5.3"]`, `effort = "high"`, `access = "read"`, `max_turns = 300`, `timeout_s = 7200`); `[default_pipelines] subdivide = "subdivide"`. `HarnessConfig` gains `max_turn_continuations`; `Limits` and `LimitsLike` gain `subtickets_per_split` and `split_depth`; `GraphDeps` gains `max_turn_continuations: int = 2` and `subtickets: Subtickets = NullSubtickets()` (last field; `app.py` wires it to the queue like `follow_ups`).

Merge order: `defaults.toml` < `settings.json` < `config.toml`. A path present in `config.toml` is reported as `pinned` and is read-only in the UI. The merged result goes through `config._build_config`, so there is one validator.
`docstore.py` reads documents with `O_NOFOLLOW`, regular files only, up to 1 MiB, file name = id; writes them atomically with 0600; compares `base_hash` under a lock file. A broken file is listed with its issues and does not stop the service.

## 6. Integration, approval, try, merge

### 6.1 Branches and worktrees

- Tickets land on `integration_branch` with the existing compare-and-swap. `_Record` gains `integration_branch`, set at `prepare` and used by all methods, so one `GitWorkspace` serves several projects and an edit does not move a running ticket. `GitWorkspace(state_dir, integration_branch, branch_for: Callable[[Path], str] | None = None)`.
- The integration worktree `<state>/integration/<project_id>` is **detached** at the integration tip. Detached because `integrate` rightly refuses a branch that is checked out anywhere. It is what the user opens to see finished work and what chat and preflight read. It has no ignored files, so no local secrets.
- `integration.py: refresh(project)` runs after `claim.done`, after `merge.apply` and on `project.add`: save local edits under `refs/factory-graph/discarded/` (existing mechanism), then check out the new tip. Ignored files stay. An error becomes an event and never undoes `done`.
- `integration.py: follow_target(project)` runs before a new work ticket gets its worktree: if the integration tip is an ancestor of the target tip, fast-forward the integration branch to it. Otherwise agents would work on a base without the user's own commits. If the two diverged, do nothing; the next merge joins them.

### 6.2 Approval gate

Required when the project's mode is `manual` when the gate is reached (`GraphDeps.approval_required: Callable[[], bool] = lambda: False`), or when the document has an `approval` node. `_approval_node`: if `state["approval"]["tree"] == approved_tree == snapshot()`, outcome `approved`; else `ask` with
`{"kind": "approval", "context": {"tree", "files", "node"}}`. `ask` stays the only node with `interrupt()`.

The answer row becomes `{interrupt_id, text, decision?: "approve"|"reject"}`, and the worker resumes with `{"decision", "text"}` when `decision` is there. From the CLI, for this kind, `approve` approves, `abandon` abandons, and any other text rejects with that feedback.

- Approve: `approval = {"tree": <tree of the question>}`, back to `approval`, which checks the snapshot again. Changed: `checks`.
- Reject: feedback `The user rejected the result: ...`, verdicts and approval cleared, `rejections += 1`, `round_limit = max(round_limit, round + 1)` so the user's own request never dies at the limit; go to the `rejected` edge or the `fixer`.

### 6.2.1 Stops with a fix (`rescue.py`)

The graph has two engine nodes that no drawing shows. `precheck` (after `prepare`) runs the checks on the untouched code, unless
`deps/<project>/ok-<hash>` says that they already ran here with the same checks, network, folders, limit and lock files. `diagnose` runs
between a stop of `rescue.AUTOMATIC` and `ask`: one agent (the lead, or the first that only reads) with access `read` and the output
`Diagnosis`, at most 24 turns. It runs once per stop, because an answer never leads back to it, except `ticket.diagnose`.

`Rescue.cause` names a cause only while the checks were never seen to run here; after that a failure is about the code, and goes to the
builder. The exception is `same`: a failure identical to the one of the untouched code. Checks that an agent proposed must also pass on the
untouched code, or the ticket stops before any build (`proposed`). `Rescue.changes` turns the cause and the diagnosis into a closed list: `prepare`, `path`, `timeout`, `checks`, `guidance`, `close`. The question stores the list, and `ticket.fix {id,
interrupt_id}` applies what is stored: it takes nothing else from the client.
A change with a hidden secret in it is not offered.

Prepared dependencies live in `deps/<project>/<key>`; the key is the hash of the command and of every manifest. The command comes from
`rescue.RECIPES`, never from the repository or a model. It runs with network and a home folder of its own on the ticket's base commit, with
only the package lists of the ticket put over it (`_package_list`): the dependency sections of `package.json`, a `package-lock.json` without
`scripts`, `pyproject.toml` only when the build system, the entry points and `[tool]` are the base's, and lock files as they are, if they are text and no block
of them looks like the header of a tar archive. When the
ticket changed any other manifest (`.npmrc`, `pnpm-workspace.yaml`, `uv.toml`...) nothing is offered. After the installation the factory moves
`node_modules` only if no folder on the way became a link. Commands of checks and agents see the result as overlays whose writes are thrown away. With them
and no network, `UV_OFFLINE` and `CARGO_NET_OFFLINE` are set: uv would ask for its index again after some minutes. Folders
not used for 14 days are removed at the next preparation, and all of them with the project.

A stored stop never decides on its own what a press does (`stops.py`). `Stops.card` compares it with the project of now: a change whose
starting value is not the project's any more, a folder already added and a download already allowed are left out. `ticket.get` shows that
card (`outdated`, `now`) and `ticket.fix` applies it; the answer carries in `skip` what was left out, and the ticket takes the project's checks
instead. Before each scheduler pass `Stops.settle` sends on every `checks_blocked` or `check_unavailable` whose project changed, unless a
download or a folder is still waiting for the user, and never twice for the same reason until the next press. Stops at which an agent already worked (`round_limit`
and others) wait for the press.

`deps/<project>/allow-<key>` is the user's permission for one download, for every ticket with that key. It names the folders that the packages
could read when the user pressed, and does not count when there are more now. The download uses it up, also when it fails, and unused it ends
after a day. `deps/<project>/why-<hash>` is the diagnosis of a stop before any build, by base commit, checks, settings, lock files and cause (and
how the download failed), for a day (a failed one for 30 minutes). Its agent does not get the ticket's text and gives no `guidance`.

### 6.3 Try the result (`trial.py`)

`ticket.try` while the approval question is open exports `context.tree` with `Workspace.export` into `<state>/try/<ticket_id>/` (replaced each time, deleted with the ticket's worktree or after 7 days). It has no `.git`, so git there starts nothing.
With `run: true` the project's `try_command` runs in that copy under `SandboxRunner` with write access, network only if `try_network`, for at most 30 minutes; output goes to `try` events. One try per project. A server is reachable on localhost only with `try_network`. Programs with a window do not work in the sandbox:
the user opens the folder and runs them, and the UI says that this runs unreviewed-by-you code with their permissions.
`SandboxRunner` gains `argv(command, cwd, access) -> list[str]`, so the service can stream the process.

### 6.4 Merge tickets

**How a merge is made**, for the three kinds of ticket (`gitflow._merge_commit`): files and index must start at HEAD's; anything else is saved under the ticket's discarded ref and reset. Git computes the result apart with `git merge-tree --write-tree` in a temporary empty git directory of ours, over the same objects and with no attributes: no `.gitattributes`, `info/attributes`, user attributes, merge driver or `merge.*` setting (`conflictStyle`, renames, drivers) decides or marks a conflict. The `filter=` check runs on the resulting tree before any file is written. `git read-tree -m -u` runs with HEAD's attributes; those of the result apply because every file is written again when a `.gitattributes` changed. After every merge, clean or in conflict, the staged tree must be the tree git computed (changed files are read again whatever their times say), except that a file stored with CRLF that the attributes mark as text (`text`, `crlf` or `eol`; not `auto`) may be staged with LF. Content with a NUL byte is never text for this rule: a merge that would store a binary file without its CRs is refused and names the file, which needs `-text`. The staged tree is the one committed. The same rule applies before the merge, to HEAD, the files and the index. Otherwise the worktree goes back to HEAD and the ticket stops naming the files. A clean merge is committed with `commit-tree` and `update-ref`; a pending merge writes the stages, `ORIG_HEAD`, `AUTO_MERGE`, `MERGE_MSG`, `MERGE_MODE` and `MERGE_HEAD` last. Abort does not run `git merge --abort`: it takes `MERGE_HEAD` away first and works from the stages or files. Ignored files in the way of a file the merge adds are saved in the ticket's discarded ref, then written over; the detail of the merge gives how many were saved, the first names and the ref. Conflict markers in encoded files are read in pieces, so a large file does not fill the memory; markers are looked for in what git would stage, also in UTF-16 and other `working-tree-encoding` files. When a `.gitattributes` is itself in conflict and the two sides choose different encodings, every file it names is on disk in the encoding of the last line that matches; the resolver is told so, and to write those files again if it keeps another line. While a merge is pending, if any `.gitattributes` differs from the one the merge wrote with (`AUTO_MERGE`), git writes the files that would now be stored with other text once more, as the merge did, in a temporary folder with a temporary index. A file that still has those bytes was not written again: the ticket goes back to the resolver with the names, as with markers that remain, up to the same limit of rounds. Differences that are only CRLF or LF do not count, and a check that cannot be made stops the ticket. The tree of `AUTO_MERGE` has no ref, so `git gc` can delete it while the merge is pending; then the check computes the merge again from HEAD and `MERGE_HEAD`. Not covered: a role that changes an encoding in `.gitattributes` after a clean merge, or with no merge pending, and does not write the files again. A binary file without any NUL byte that the attributes mark as text explicitly is taken for text, so its CRLF can be stored as LF. Also not covered: no ref keeps the commit of `MERGE_HEAD`, except the sources of a branch ticket, which are pinned. If the user deletes or force-moves the branch and `git gc` deletes the commit while the merge is pending, snapshot, diff, commit and resume stop with a message that says so. The way out is to abandon the merge, or to restore the branch with that commit, and try again; abort still works, and the next merge takes the branch's tip of that moment. A conflict left half way by the version before in a repository with `working-tree-encoding` may have files without the encoding, so abandon it and merge again.

`merge.prepare`: integration tip `I`, target tip `T`. `I` an ancestor of `T`: error `nothing`. Otherwise insert a ticket (`kind = 'merge'`, priority high, `start = 'now'`) and a `merges` row. It takes its turn in the project like any ticket, so the integration branch cannot move meanwhile.

`mergeflow.MergeWorkspace` implements `Workspace` over `GitWorkspace`, so `graph.py` and `worker.py` need no merge code:

| Method | Meaning for a merge ticket |
|---|---|
| `prepare` | worktree and branch `factory/<ticket_id>` from `I`; the record's `integration_branch` is the **target** |
| `merge_integration`, `diff`, `commit` | inherited: merge `T` in, diff against `T`, conclude the merge |
| `integrate` | `T'` = current target tip. Not an ancestor of HEAD: `moved` (the engine syncs again, bounded). Else CAS `refs/factory-graph/merge/<ticket_id>` to HEAD and return `integrated`. **Does not touch the target.** |
| `is_integrated` | the proposal ref is that sha and it descends from `I` and `T'` |
| `cleanup` | removes worktree and branch; the ref keeps the commit |

State for this kind starts with a synthetic plan (summary, `commit_message = "Merge <target> into <integration>"`, no roles). The large-diff question is skipped: the parts were reviewed one by one.
`GitWorkspace.merge_integration` already commits a clean merge, and `commit` returns HEAD when the tree is HEAD's and no merge is pending, so a clean merge needs no special case; `commit_message` is used only after a conflict or a fix. After `claim.done` the worker sets `merges.state = 'ready'`, `merge_sha`, and emits `merge_ready`.

**Branch merge tickets.** A branch merge is a ticket (`kind = 'merge'`) with a `branch_merges` row instead of `merges`. `branch_merge.create` takes a destination `BranchTip` and 1 to 10 source `BranchTip`s under the project lock. A repeated `client_key` returns the project's existing row or `CONFLICT`; 5 active branch merges in the project give `MERGE/too_many`. Destination and sources are checked together and answer `MERGE/branches` with `branches: BranchRefusal[]` if any fails, using the first reason that applies, in this order:

| Reason | Applies to | Meaning |
|---|---|---|
| `duplicate` | source | the same name appears twice |
| `missing` | source, destination | it does not exist any more |
| `encoding` | source, destination | the name is not UTF-8 |
| `name` | source, destination | over 255 characters, starts with `-`, or is `HEAD` |
| `symbolic` | source, destination | an alias of another ref |
| `not_commit` | source, destination | it does not point to a commit |
| `integration` | source, destination | the project's integration branch |
| `ticket` | source, destination | a `factory/<id>` branch whose ticket exists |
| `moved` | source, destination | its tip differs from the sha the user chose |
| `destination` | source | it is the chosen destination |
| `contained` | source | it is already in the destination (`ahead == 0`) |
| `unrelated` | source | it shares no history with the destination |
| `filters` | source | it has filter attributes such as Git LFS |

A create has 20 s in total, including any wait for the project lock; ref writes are outside that limit, each with the general limit per git call. Past the 20 s the refusal is `MERGE/failed`, suggesting `git commit-graph write --reachable` when comparing history was slow, or saying the project was busy when the time went waiting for its lock. Two names for one commit or a source inside another source are allowed: `inside` is worked out once at create (the first earlier source of the list that already contains it, else null) and stored in `sources_json` with the source; the engine skips such a source as done. A checked-out source may be clean or dirty; uncommitted changes are not included. `client_key` longer than 64 characters or starting with `renew:` is refused. `branch.list` lists branches in two passes; a ref git cannot describe is still listed with its reason or without date and subject, so one bad branch never fails the list. Before the row exists, pins are written under `refs/factory-graph/pins/<ticket_id>/<sha>` for every source, `start_sha` and `target_sha`; while a create is in flight, before the ticket id exists, their owner is `new-<project_id>` instead. Then one transaction inserts the ticket (`kind = 'merge'`, priority high, `start = 'now'`, template `free`) and the row. A crash between pin and row leaves only an unused ref. Prepare removes a leftover lock only when no git is working on that ticket (and no git in the user's repository, including another linked worktree, if the lock is there) and the lock is still the same file one second later; a `git fsmonitor--daemon` does not count, a lock behind a symbolic link is not removed and prepare fails naming it, and without any lock prepare waits for nobody. Pins survive `gc --prune=now` after a source branch is deleted; each project sweeps only the pins and results of its own tickets. Title is `Merge de {n} ramas en <target>`; details and branch names reach roles as JSON data lines. `branch.list`, `branch_merge.get` and `branch_merge.create` answer `BAD_STATE` when the repository is missing or unusable.

`branchmerge.BranchMergeWorkspace` sets `stepwise = True` and runs the devops pipeline once per branch. `sync` answers `next` and routes to the entry while `merge_step()` names the next branch: the first source in the user's order whose pinned sha is not an ancestor of HEAD, then the destination's current tip if it is not in HEAD, then nothing. Each step calls `_merge_commit(..., commit=False)` and leaves the merge pending, clean or in conflict, for checks and review; HEAD moves only in the commit node behind `_guard_commit`, after checks and an independent review, so "the source's commit is an ancestor of HEAD" is the whole progress and there is no counter. Commit message is `Merge branch '<name>' into <target>` plus `Source-Commit: <sha>`; destination steps merge the new commits of the destination the same way. `checks_mode` is always `review`, also with no checks configured. While a merge is pending, the diff is HEAD against the worktree (exactly this step); otherwise it is the whole ticket. A new step resets rounds, limits, verdicts, feedback, reports, notes, approvals and trees, but keeps `attempts`, `builders`, `runs`, `follow_ups` and `answers`. The resolver's report reaches tester and reviewer. Conflict feedback names the kind per file (markers, binary, deleted side, renamed or deleted on both sides). Files without markers are listed first and never cut, so more than 200 of them stop the merge; the list is cut after 200 names (marker files fill the rest) and shows the total. Submodules moved on both sides, filter attributes, unrelated histories, a rewritten destination and more than 200 conflicting files without markers raise `MergeStepError` and a `merge_stuck` question. Every question of a branch merge carries `context.merge = {kind, index, total, branch, sha, files}`, with file names escaped by `shown()`. Large diffs ask consent as in work tickets. The destination advancing is another step (`kind = "destination"`); more than `SYNC_MOVED_MAX` destination steps ask `moved_limit`.

`integrate` stores the result under `refs/factory-graph/merge/<ticket_id>` and checks that every source and the destination tip are in HEAD; it does not touch the destination or the integration branch. After `claim.done`, `BranchDesk.finished` sets `merge_sha = result["sha"]`, `target_sha = result["diff"]["base"]`, `state = 'ready'` and emits the existing `merge` event; if the row was discarded meanwhile, it deletes the proposal ref instead. `branch_merge.get` and `branch_merge.list` never wait for the project lock and write nothing. At most 3 branch reads use git at once, and at most 2 of one project; when all are busy or the git call runs too long, the others answer with the stored row and `checked = false` (`state` and `now` null; `blocked` is null then too and does not mean ready to accept), and `branch.list` answers `LIMIT` with `what="branches"`. Stored states move as in `MergeDesk`: ticket cancelled -> `discarded`; ticket done while the row is `preparing` -> `finished()`; `merge_sha` in destination -> `merged`; destination tip in `merge_sha` -> `ready`; otherwise `stale`. While `preparing`, a source is `done` when its pinned sha is an ancestor of HEAD (`merge_sha` if present, else `refs/heads/factory/<ticket_id>`, else `start_sha`), the first other is `current`, the rest `waiting`; `now` compares the user's branch with the pinned sha (`same`, `moved`, `gone`). `blocked` is `target_moved` or `target_rewritten` when stale, and the checkout refusal when ready.

### 6.5 The user's click

`merge.apply`, serialised per project, all git through the safe helper (hooks, filters and drivers off):

1. `T` = target tip now. `merge_sha` is an ancestor of `T`: already merged, success. `T` is not an ancestor of `merge_sha`: state `stale`, reason `target_moved`; the UI offers `merge.prepare` again.
2. Target not checked out in any worktree: `update-ref refs/heads/<target> <merge_sha> <T>` (compare-and-swap). Lost race: go to 1, at most 3 times.
3. Target checked out at `P`: refuse with `in_progress` if `P` has a merge, rebase, cherry-pick or bisect in progress or an `index.lock`, or files with unresolved conflicts. Tracked files with uncommitted changes stay uncommitted, on top of the result: if the merge touches none of them, git keeps them by itself; if it does, see below, and `dirty` with the files when the same lines changed. Else
   `git merge --ff-only <merge_sha>` in `P`. Git itself refuses to overwrite untracked files; that becomes `untracked` with the files.
4. Read the ref again; only if it is `merge_sha`, state `merged`. Then fast-forward the integration branch to `merge_sha` if its tip is an ancestor, and `refresh`.

| `reason` | Extra data | Recovery |
|---|---|---|
| `nothing`, `no_target` | | |
| `target_moved` | | prepare again |
| `target_rewritten` | | prepare again (`branch_merge.renew`); the old result would bring removed commits back |
| `branches` | `branches: BranchRefusal[]` | fix the marked branches and try again |
| `too_many` | | finish or discard one of the 5 open branch merges |
| `dirty` | the same | `merge.join`: a ticket where DevOps joins both |
| `untracked`, `in_progress` | `files`, `path`, `command` = `git -C <P> merge --ff-only <merge_sha>` | the user cleans up and clicks again, or runs the command; `merge.status` then sees it and sets `merged` |
| `changes_gone` | `path` | bring the changes back, or accept the original merge |
| `failed` | git's message, at most 2,000 characters; `saved` if files may be half written | |

The checkout is never stashed, reset or forced. `blocked` in `MergeStatus` runs the checks of steps 1 and 3 without changing anything, so the UI can warn before the click; `kept` is how many files have uncommitted changes that would stay.

**Uncommitted changes in files that the merge touches** (`carry.py`). With `index.lock` taken by the service: a commit of the tracked files as they are, in the shape of a stash, is kept under `refs/factory-graph/uncommitted/<merge>/<n>` (`git stash apply <ref>` brings it back); `git merge-tree` joins it with `merge_sha`, and the same for what is staged; then the index, the files (`read-tree -u -m`, which refuses before writing if a file is not what was read) and last the branch, compare-and-swap. If a write fails, the files and the index are put back; if not even that works, the error has `saved`, the ref with the changes. Killed in between, the branch has not moved and, once the `index.lock` that stayed is deleted, the next click ends it. The preview for `blocked` writes its objects in a temporary folder. Files with a `filter=` attribute give `failed`.

**`merge.join {ticket_id, merge_sha}`**, for a ready merge of either kind that is `dirty`. A branch merge row whose only source is called `uncommitted changes` (no branch can have that name): `start_sha` = the ready `merge_sha`, the source = a commit of the files as they are. The ticket runs the merge pipeline with the check `true`, because the user's work can be half done and is not going to be committed. Its `apply` moves the branch to `start_sha` only, and puts its own result in the files, uncommitted. What the user edited since is joined again on top; if that clashes, `merge.join` on it starts another one. An ignored or untracked file where the result has one gives `untracked`. If the changes are not in the folder any more, or the branch is not checked out, the join gives `changes_gone` and does not land. If the destination moves, the join is `discarded`.

**Branch merge apply, renew and discard.** `branch_merge.apply` holds the project lock and uses the same checkout rules and `_advance` as `merge.apply`, reading the destination directly as a branch (it never creates the integration branch):

1. `merge_sha` must equal the row's (`CONFLICT` with the row's sha otherwise), and the state must be `ready`, `stale` or `merged` (`BAD_STATE` otherwise).
2. Destination exists and is not a symbolic ref (`no_target`), and is not the project's integration branch.
3. `merge_sha` already in the tip: `merged`. `target_sha` not in the tip: state `stale`, reason `target_rewritten`. Tip not in `merge_sha`: state `stale`, reason `target_moved`. Otherwise `_advance` like steps 2 and 3 above (compare-and-swap or `git merge --ff-only` in a clean checked-out worktree), at most 3 attempts then `failed`.
4. State `merged`; sweep pins. The factory integration branch is not advanced here; `follow_target` brings its tip before the next work ticket.

`branch_merge.apply` does not compare `project.target_branch` with the row's destination: the destination belongs to the merge. When the destination is checked out, the service reads HEAD of that checkout right before the fast-forward and again after it. If the user switches branch in the instant between the first read and git taking its lock, git moves the branch that is checked out then. The service reports it if the checkout is still on the other branch, and does not move that branch back; if the user already switched back, it is not noticed.

`branch_merge.renew` is only for a `stale` row (`BAD_STATE` otherwise). Under the project lock and in one transaction with `replaces=`: a new ticket and row with the same sources and `target_sha` = current destination tip; if the old `target_sha` is still in the tip, `start_sha` = old `merge_sha`, so only the destination's new commits are merged and reviewed; if the destination was rewritten, `start_sha` = the tip and every source is merged again; `client_key = "renew:" + old_ticket_id`; old row `discarded`, old proposal ref deleted, pins swept. If the destination already contains every source and did not keep the old target, it fails with `MERGE/nothing`. `branch_merge.discard` cancels and interrupts the ticket if it is open, then under the lock sets an active row to `discarded`, deletes the proposal ref and sweeps pins; other states answer `BAD_STATE`. `project.remove` discards the open branch merges of the project, cancels their tickets and deletes their pins and results; branches, commits and finished tickets stay.

## 7. Claude Code harness for all roles

### 7.1 Parts

- `harness/mcp_relay.py`: standard library only, started as `python -I -S mcp_relay.py SOCKET`. Connects, copies stdin to the socket and the socket to stdout, exits when either ends. No logic.
- `harness/mcp_server.py`: `ToolServer(toolbox, specs, ready: threading.Event)`, in our process, over the socket.
- `harness/claude_code.py`: process, stream parsing, sessions, status mapping.

Per run: private directory `$XDG_RUNTIME_DIR/factory-graph/mcp-<random>/` (0700; fallback `tempfile.mkdtemp`) with the socket `s`, `mcp.json`, the system prompt file and an **empty subdirectory `cwd`**. Not in the state dir: a Unix socket path is limited to 108 bytes.
The server checks `SO_PEERCRED`, accepts **one** connection and closes the listener. Everything is removed at the end.

```json
{"mcpServers": {"factory": {"type": "stdio", "command": "<sys.executable>", "args": ["-I", "-S", "<relay>", "<socket>"],
 "env": {}, "alwaysLoad": true, "timeout": 3600000}}}
```

`timeout` = `request.timeout_s * 1000`. It also raises Claude Code's idle limit for stdio servers (30 minutes by default). `alwaysLoad` because MCP tools are otherwise deferred behind tool search.

argv: `claude -p --output-format stream-json --verbose --model M [--effort E] --restricted --strict-mcp-config --mcp-config F --tools "" --allowedTools mcp__factory__* --permission-mode dontAsk --permission-prompts none --disable-slash-commands
--no-chrome --no-session-persistence --max-turns N --append-system-prompt-file F --json-schema S`; prompt on stdin.
Environment: the existing allowlist, plus `ENABLE_TOOL_SEARCH=false`, `MAX_MCP_OUTPUT_TOKENS=60000` and `CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS=0`, set by us.

The model finishes with `StructuredOutput` as today; `submit_*` tools are not offered here, and pydantic validates the result again. `git_diff` is a tool now, so the diff is no longer pasted into the prompt. `_ENVIRONMENT_NOTE` changes accordingly. The prompt lists the changed files. When the worktree has something for the agent to repair (`WorktreeRepairable`, such as the conflict of a merge), there is no list yet: the prompt says why and the run starts anyway.
`capabilities()`: `max_access=WRITE`, `sandboxed=True`. `config.py` drops its "claude-code requires read access" rule.

### 7.2 Protocol subset

Newline-delimited JSON-RPC. Recorded from 2.1.358:

| From Claude | We answer |
|---|---|
| `server/discover` (id is a string) | error -32601; it then falls back to `initialize` |
| `initialize` `{protocolVersion: "2025-11-25", ...}` | `{protocolVersion: <same if known, else "2025-11-25">, capabilities: {tools: {}}, serverInfo: {name: "factory", version}}` |
| notifications (no `id`) | nothing |
| `ping` | `{}` |
| `tools/list` | `ToolBox.specs()` without the finishing one: `{name, description, inputSchema}`; no cursor |
| `tools/call` `{name, arguments, _meta}` | wait for `ready` (10 s), `ToolBox.call`; `{content: [{type: "text", text}], isError}` |
| anything else | error -32601 |

Calls run one at a time, in order. A line over 4 MiB or invalid JSON closes the connection. Tool results are capped at 30 000 characters, under Claude Code's 50 000 limit for saving a result to a file.

### 7.3 Stream checks

`proc.stream(argv, *, env, cwd, timeout_s, stdin, on_line: Callable[[bytes], bool], max_line=10 MiB, max_output=64 MiB) -> ProcResult`: like `run`, but calls `on_line` for each stdout line; `False` kills the group.

On `system/init`, before `ready` is set, **all** must hold: `set(tools) == {"mcp__factory__" + spec.name ...} | {"StructuredOutput"}`; `mcp_servers` is exactly one entry, `factory`, `connected`; no `mcp_server_errors`; `permissionMode == "dontAsk"`.
Otherwise kill, FAILED, "claude started with unexpected tools" and the names. No tool call has run, because `ready` was not set. A missing server is FAILED too: a role without tools would only guess. `plugins` and `agents` list built-in entries and are not checked: without tools they do nothing.
Later, a `tool_use` with a name outside that set: kill, FAILED.

`assistant` text blocks become `text` progress. `thinking` blocks are dropped. Managed (administrator) settings still apply by design of Claude Code; `doctor` warns when `/etc/claude-code/` exists.

### 7.4 Sessions, crash and resume of a write role

`sessions/<id>.json` becomes `{"state": "running"|"finished", "notes": [...], "result": {...}|null, "turns_exhausted"?: true, "prior_usage"?: ...}`; a file without `state` is an old finished one.

1. Write `running` before starting `claude`.
2. Before a tool call with an effect (`write_file`, `edit_file`, `delete_file`, `run_command` with write access) append the note `about to: ...`; after it, replace it with `ToolOutcome.note`. Atomic, fsync, before the answer goes out.
3. Finished: store the result, as today (not for LIMIT, TIMEOUT or TURNS).
4. Same id again: `finished` returns the result. `running` means our process died, and `claude` died with it (PDEATHSIG). Start a new `claude` with the task plus the same handoff the native harness writes: recorded work, an unfinished `about to` marked "outcome unknown", "check git_diff first; do not redo finished work". A `running` session resumes with the handoff for every access level (not only WRITE). After a turn-limit stop the session file carries `turns_exhausted: true` (atomic, no result) and the handoff adds "the previous attempt hit the turn limit; be more selective"; each `claude` process gets its own `--max-turns` budget. Usage from all continued processes is accumulated (`prior_usage`) so the run row counts what the continuations spent.

That is rule 3 as the native harness keeps it across segments: effects are not repeated blindly, and there is never a second process on the worktree. Claude's own session files are not used: they would put the transcript in the user's home.

### 7.5 Failure mapping

| Seen | Status |
|---|---|
| binary missing, exit 125/127, unknown option | LIMIT, permanent |
| not a claude.ai login | LIMIT, permanent |
| `result.is_error` with `api_error_status` 401, 403, 404 | LIMIT, permanent |
| same with 402, 429, >= 500, or the known limit text | LIMIT |
| process ended without `result`; last `system/api_retry` error was `rate_limit`, `overloaded`, `server_error` or `billing_error` | LIMIT; `authentication_failed`: permanent |
| init check failed, unexpected tool, relay never connected | FAILED |
| `result.subtype == "error_max_turns"` (no valid `structured_output`) | TURNS; set `turns_exhausted` in the session |
| `result.subtype` other than `success`/`error_max_turns`, no valid `structured_output`, no `result` | FAILED |
| wall clock | TIMEOUT, group killed |

Usage from `result.usage`: input = `input_tokens + cache_creation_input_tokens`.

`Status.TURNS` is never stored as a session result (the same rule as LIMIT and TIMEOUT), so re-running the same
session id continues instead of replaying the failure. Native (`harness/native.py`) returns TURNS when
`state["turns"] >= request.max_turns`; on the next `run` for the same id, with no stored result, it starts a new
segment through the existing compaction/handoff machinery (`_start_segment(..., "turn limit continuation")`) and
resets `state["turns"] = 0`, so each continuation gets the full budget on a compacted context with no new request
field. The exact Claude Code subtype was verified against the installed 2.1.358 binary and pinned in the test
(`error_max_turns`); observing a real transcript is pending in `docs/STATUS.md`. `FallbackHarness` passes TURNS
through (only LIMIT hands over). The engine loop and session-scoped counter are in 4.3.

## 8. Changes to a running ticket

`ticket.change` writes a `changes` row. **The engine applies it at the start of the next node**, in one place, the node wrapper. "At the end of the stage" is that; "now" is the same after an interrupt.

```python
pending = deps.changes.pending(ticket_id)          # not in state["change_ids"]; default port returns ()
if pending and node not in ("ask", "finish"):
    if node in ("commit", "sync", "integrate") or (node == "checks" and state["checks_mode"] == "merge"):
        spin_off(pending)                          # new tickets; then run the node normally
    elif node in ("prepare", entry):  state = with_changes(state, pending)                   # run the node with them
    elif not state["round"]:          return redirect(state, pending, entry)                 # "added": plan again
    else:                             return redirect(state, pending, pipeline.fixer)        # "reopened"
```

- `redirect` does not run the node. It adds the texts to `state["changes"]` and `change_ids`, clears `verdicts`, `approval`, `approved_tree`, sets `checks_mode = "review"`, bumps `attempts` of the target (a new session: the old one never saw the change), and for `fixer` adds a feedback entry and `round_limit = max(round_limit, round + 1)`. Every path to `integrate` then goes through checks and verdicts again (V5 to V8).
- `_ticket_text` ends with `Changes requested by the user:`, so plan, build and every verifier judge against them.
- Rows are marked `applied` after the checkpoint exists: the worker compares `change_ids` with the table after each step and at start. A crash in between repeats only the marking.
- `spin_off` calls `queue.add_change_ticket(ticket_id, change_id, text)`: same project and priority, `parent_id` set, dedupe key `change:<id>`, not counted in `followups_per_ticket`, `start = 'now'` if the parent has it. The row becomes `moved`.

| Ticket when the user sends it | What happens |
|---|---|
| `queued`, never claimed | applied to the ticket at once, effect `added` |
| `queued`, `running`, or `failed`/`cancelled` and later retried | pending, applied as above; `predicted` comes from `stage` |
| `needs_you` | pending until the question is answered; at an approval the UI offers "reject with this text" instead |
| `done` or `split`, or `running` at commit or later | new ticket (a split parent landed nothing) |

`now: true` on a running ticket also sets `start = 'now'` and interrupts. A new generation starts with all earlier changes in its initial state. When a graph finishes with pending rows, the worker spins them off before closing the claim. A change to a `split` parent predicts and files a `new_ticket`, like a `done` one; the split parent is terminal and refuses `retry`, `answer`, `cancel`, `start`, `interrupt` and `ticket.update`.

### 8.1 External requests and changes

An external request is `pending`, then `confirmed` or `discarded`; both ends are final, and its text never changes, so what the user read is what gets created. `external.create` and `external.change` only insert pending rows; no engine code reads `requests`.

`request.confirm` on a ticket request inserts the ticket and changes the request to `confirmed` with its `ticket_id` in one transaction; on a change request it inserts the change and changes the request to `confirmed` with its `change_id` in one transaction. The `start` param of `request.confirm` sets `start = 'now'` for a new ticket when true; otherwise the project mode decides. A change uses `now = false`. A checks request keeps the same states: `external.checks` only inserts a pending row with the commands and the project's checks at filing, and `request.confirm` replaces the project's whole checks list only when the current list still equals that base, answers `CONFLICT` otherwise, settles without writing when the project already has the proposed commands, and leaves everything else in the project untouched; its `ticket_id` is null. `request.discard` only changes a pending request to `discarded`. A lost race, a second confirm or a confirm against a discard is `BAD_STATE`; `project.remove` discards pending requests of the project.

What the user sees before confirming a change (`outcome` in `request.list`):

| Target when the user confirms | `outcome` | Effect after confirming |
|---|---|---|
| `queued`, `running` before integrate | `applied` | added to the plan, or back to the fixer |
| `failed` | `on_retry` | stays pending until the user presses Retry; does not start |
| `needs_you`, question | `after_answer` | applied after the answer |
| `needs_you`, approval | `after_approval` | the approval on screen does not include it; if approved, the ticket takes it, is reopened and asks for approval again |
| `done` or `split`, or `running` at integrate | `new_ticket` | new ticket; in automatic mode it starts by itself, and the UI says so before the click |
| `cancelled` | `cancelled` | confirm refused with `BAD_STATE`; only discard |

The app shows a pending request as a card with the heading, origin line (client marked not verified), title, template, the whole text as plain text (never Markdown), the outcome line and confirm/discard buttons; the ticket page shows provenance for a confirmed ticket request. A checks request card shows every command in full as plain text next to the project's current checks, a line saying the commands will run on the project's tickets, a note when the list is empty, and, when the project's checks changed since filing, a warning with Confirm disabled (Discard still works); confirming saves the list as the project's checks and discarding leaves the project unchanged. `external.change` refuses `kind = 'merge'` of either kind, tickets without a project, tickets of a removed project (`NOT_FOUND`) and cancelled tickets (`BAD_STATE`).

## 9. Threat model of the new surfaces

Same user, other programs: out of scope, as in the README (they can read our memory). What matters is content written by a model, a repository or a stranger.

| Surface | Threat | Required mitigation |
|---|---|---|
| Preparing dependencies (`rescue.py`) | install code of a package sends the project's code out, or leaves something that later runs outside | one press per set of lock files; fixed commands; base commit plus the package lists, never a command or code of an agent; no keys, no home, no other folder; the result is only ever mounted inside the sandbox, read-only |
| Diagnosis of a stop | hostile repository text makes the agent propose something harmful | closed list of changes, each checked by the service; no way to turn on the network, no own command for it, no folder of its choice; the card shows the exact values; only the user applies them |
| Socket | other users | 0700 directory, 0600 socket, `SO_PEERCRED` |
| | a command of an agent connects and approves its own work | `/run` is not in the sandbox; paths rule of 0.3; service refuses `mode = "off"`; test: from a sandboxed command with network on, the socket cannot be reached |
| | huge or slow messages | caps of 3.1, 30 s write timeout |
| | a web page talks to it | no TCP port |
| Keys | read back, logged, sent elsewhere | 1.4; params of `key.set` are never logged; key cleared when `base_url` changes; test: a canary key set over the API appears in no file, log, event, argv or child environment |
| Import | more access, new commands, other providers | the format cannot carry commands, network, paths or providers; access capped by role; full text of prompts and skills in the preview; `preview_hash` |
| | hostile file | strict models, 1 MiB, JSON only, ids by pattern (no paths), built-in ids refused |
| Model lists | opening a screen contacts a provider; key sent to a chosen or redirected host; hostile reply; key echoed or logged; invisible text | only configured provider ids and stored keys, no key means no request; `_safe_url` rechecked; redirects refused; raw chunks with `Accept-Encoding: identity`, any `Content-Encoding` refused, 4 MiB and 2,000-model caps; parser errors caught; ids/details filtered for whitespace, control and invisible characters and key redaction; errors only carry the problem word, logs never carry body, headers, exception text or key; external connections get `UNKNOWN_METHOD` |
| Model text in the webview | script, remote image, look-alike UI | React text or `react-markdown` without raw HTML, `img` removed; lint rule against `dangerouslySetInnerHTML`; CSP below; bidi and control characters shown as escapes in diffs, commands and file names |
| | links | only `http`/`https`, no credentials in the URL; the UI shows the full address before `open_link` |
| | a question that asks for a key or password | text of a model is always framed as from the agent; keys are only typed in Settings |
| Webview taken over | calls the API as the user | CSP, no remote content, fixed command and method allowlists, no shell, file or HTTP plugin, paths resolved by the service from ids. Remaining risk: it could press the user's buttons |
| Chat | a repository tells the chat to propose something | proposals do nothing until confirmed, one press per card; the service, not the model, writes the facts on the card and compares them on confirm; warnings for changes that weaken a project; approving, accepting and whole-app changes are not proposable; buttons wait one second after the list moves |
| External chat | a prompt-injected chat files work, changes project settings, reads other work, floods the service or pretends to be another client | external connections get only `external.projects/create/change/checks/status`; every call files a pending request and nothing is created, started or changed until the user confirms in the app; the card shows the full text, and for checks every command in full next to the project's current checks, as plain text, with hidden/control characters, a lone surrogate and blank runs refused; check commands are saved only by the user's confirm, and a checks list that changed since filing warns on the card and is never overwritten silently (`CONFLICT`); replies carry only project ids/names, request/ticket ids, one-line titles up to 200, states and `waiting_for`, never paths, details, questions, errors, plans or diffs; limits of 20 pending per project and 30 new per hour, 20,000 characters (at most 30 commands for checks) and an idempotency digest; the client name is self-declared, stored plain and shown as not verified; the allowlist guards mistakes and tool-only chats, not a shell of the same user |
| Try command | new code runs before the user approves | sandbox, no network by default, time limit, copy without `.git`; clear warning for running by hand |
| Merge click | git in the user's checkout runs code of the merge | safe helper, `filter=` refused in the merged tree, no hooks; never forces, stashes or resets |
| Branches of the user | a hostile branch name, ref or commit makes git run code or stall the service, moves another ref or loses commits | listing refuses non-UTF-8, overlong, `HEAD`/`-`, aliases, non-commits, integration and ticket branches and lists a commit git cannot describe without date or subject; create checks destination and sources together (`branches` with name and reason), has 20 s for its git calls (`MERGE/failed` past them; ref writes are outside that limit and keep the general per-git-call limit), and pins each chosen sha under `refs/factory-graph/pins/<ticket_id>/<sha>` before the row (owner `new-<project_id>` while creating), with each project sweeping only its own pins and results; at most 3 branch reads use git at once, and at most 2 of one project: busier `branch_merge.*` reads answer from the stored row with `checked = false` instead of waiting for the project lock, and `branch.list` answers `LIMIT` with `what="branches"`; source refs are read-only and nothing is pushed; every git call overrides repository config, switching off hooks, filters, merge drivers, signature programs, default merge strategy and `branch.<name>.mergeOptions`; merges are computed apart with `git merge-tree` in a temporary git dir with no attributes and written with the result's `.gitattributes`, the staged tree is checked before anything is accepted, ignored files in the way are saved in the discarded ref, and submodules, filters, unrelated histories or a rewritten destination stop them; branch names and content are data in prompts and the UI; the destination moves only in `branch_merge.apply` with the checkout rules of 6.5. When the destination is checked out, the service reads HEAD of that checkout right before the fast-forward and again after it. If the user switches branch in the instant between the first read and git taking its lock, git moves the branch that is checked out then. The service reports it if the checkout is still on the other branch, and does not move that branch back; if the user already switched back, it is not noticed. Discard, merge and project removal sweep pins and proposal refs |
| Notifications | markup or option injection | `--` before the text; control characters removed, `& < >` escaped, 120 characters |
| Claude Code | gets a tool we did not give | exact match of the tool list, `ready` gate, empty cwd |
| Relay socket | another process takes the place of the relay | 0700 directory, uid check, one connection |
| Skills, prompts | talk a role out of its rules | contract first; access, verdict parsing and the commit guard are code |

**Tauri** (2.x; the 3.0 alphas are not used). `tauri.conf.json`:

```json
{"app": {"withGlobalTauri": false, "security": {"capabilities": ["main"],
 "csp": {"default-src": "'none'", "script-src": "'self'", "style-src": "'self'", "img-src": "'self'", "font-src": "'self'",
         "connect-src": "ipc: http://ipc.localhost", "base-uri": "'none'", "form-action": "'none'", "frame-ancestors": "'none'"}}}}
```

`freezePrototype` is not enabled: `@xyflow/react` pulls in `d3-color`, which assigns `constructor` on a fresh object at module load and throws a strict-mode `TypeError` when `Object.prototype` is frozen, leaving the built window blank. CSP, no remote content, the method allowlist and local-only assets are the primary hardening; prototype freezing was defense-in-depth that broke the node editor's bundle.

- In the built app Tauri adds nonces to `style-src`, so `<style>` elements added at run time are blocked. Use CSS files or CSS modules, no CSS-in-JS. Test the *built* app for this; the dev server does not show it.
- `build.rs` lists the commands with `AppManifest::commands`, because by default every registered command is open to every window. `capabilities/main.json` grants window `main` only the `allow-*` permissions of those commands.
- Commands: `rpc(method, params)` (method in `methods.gen.json`, minus `system.path` and `system.hello`), `subscribe(params, channel)` (`tauri::ipc::Channel`), `unsubscribe`, `open_folder(kind, id)`, `open_link(url)`, `pick_repo()`, `pick_import()`, `save_export(kind, id)`, `start_service()` (fixed argv `systemctl --user start factory-graph.service` when systemctl exists, 10 s limit). If start succeeds it is done. If start fails, it probes the manager with `systemctl --user show --property=Version --property=LoadState factory-graph.service` (5 s limit): no systemctl or a failed probe launches a detached `factory-graph serve`. When the manager answers, a unit exists if either the file lookup finds one or `LoadState` is not `not-found` (masked counts as existing); with a unit it returns `SERVICE_START` with `journalctl` and `reset-failed` (or `unmask` for a masked unit) and never detaches, while `LoadState=not-found` with no unit file launches the detached `factory-graph serve`. The window keeps the button in starting state and ignores clicks for at most 30 s from the click, until connected, failed or timed out; a late connection clears the error.
- Plugins, used from Rust only: `single-instance` (registered first; focuses the window), `notification`, `opener`, `dialog`.
- The bridge holds one connection, reconnects with backoff (0.5 s to 10 s) and resumes subscriptions from the last cursor.

**UI**: React 19, Vite, `@xyflow/react` 13. Version 13 is not 12: `onNodesChange` gets a changeset (`changes.applyTo(nodes)`), `applyNodeChanges` is gone, unitless `fitView` padding is pixels, `elevateEdgesOnSelect` defaults to true. Groups are parent nodes (`parentId`, `extent: 'parent'`).
The editor converts `PipelineDoc` to and from flow nodes in one pure, tested module; `PipelineDoc` is the state, React Flow is the view.

**UI tests without WebKit driver**: `transport.ts` has two implementations, Tauri and a dev one. The dev one talks to a Vite plugin (`ui/dev/bridge.ts`, `apply: "serve"`, so never in a build) that forwards to a socket. It binds 127.0.0.1, requires a random token header, needs `FACTORY_GRAPH_DEV_SOCKET`, and refuses the default socket path. This is not an API port of the product.
Chromium drives the real UI against a real service with `--harness demo`.

## 10. Modules, owners and work packages

### 10.1 Files (one owner each; "ext" = existing file, extended)

| File | Owner WP | Content |
|---|---|---|
| `contracts.py` ext | WP1 | all contract changes of this document, in one go |
| `config.py`, `defaults.toml` ext | WP1 | write for claude-code, fallbacks, escalation, `[service]`, `[default_pipelines]`, `chat`/`intake` roles, `settings.json` layer, path rule |
| `proc.py` ext | WP2 | `stream`, `supervised_argv` |
| `harness/claude_code.py` ext, `mcp_server.py`, `mcp_relay.py` | WP2 | section 7 |
| `sandbox.py` ext | WP3 | path rule, `argv()` |
| `db.py` new, `queue.py` ext | WP4 | schema, migration, `claim(id)`, `start`, answers with a decision, changes, change tickets |
| `runlog.py` new; `harness/tools.py`, `native.py` ext | WP5 | section 2; model progress and `run_model` |
| `rescue.py` new | after WP17 | why a ticket stopped and the changes that let it go on (6.2.1) |
| `harness/demo.py` new | WP5 | scripted harness that really edits files, with delays; `[reject]`, `[question]`, `[limit]`, `[slow]`, `[faster]`, `[already]`, `[nodiagnosis]` in the title choose the path |
| `api/schema.py`, `api/server.py` new | WP6 | 3.1 to 3.3, all models, transport, subscriptions |
| `keys.py` new, `secrets.py` ext | WP7 | 1.4; `KeyRing.get` for model lists |
| `service.py`, `scheduler.py`, `notify.py`, `unit.py` new | WP8 | 1.1 to 1.3, 3.12, retention |
| `worker.py`, `app.py`, `cli.py` ext | WP9 | supervised worker, recorder wiring, bundle loading, `RLock`, job entry; later stages through this owner |
| `docstore.py`, `projects.py`, `api/h_projects.py`, `api/h_tickets.py`, `api/h_system.py` new | WP10 | handlers for 3.4 to 3.7 |
| `graph.py` ext | WP11, 16, 19 | **one engineer, in sequence** |
| `gitflow.py`, `fake_workspace.py` ext, `integration.py`, `trial.py` new | WP12 | 6.1, 6.3 |
| `ui/src-tauri/**` | WP13 | bridge |
| `ui/src/{api,store,components}/**`, `ui/dev/**`, build setup | WP14 | foundation from UX.md 1 to 4 |
| `ui/src/screens/{shell,project,ticket,settings}/**` | WP15 | |
| `templates.py`, `jobs.py`, `chat.py`, `api/h_chat.py`, `prompts/{chat,intake}.md` | WP17 | |
| `ui/src/screens/{new-ticket,chat}/**` | WP18 | |
| `pipeline.py`, `pipelines/*.json` | WP19 | 4.1, 4.2, 4.5 |
| `mergeflow.py`, `api/h_merge.py`, `prompts/{resolver,merge-tester,merge-reviewer}.md` | WP20 | 6.4, 6.5 |
| `ui/src/screens/{pipeline,merge}/**` | WP21 | |
| `agents.py`, `agents/builtin.json`, `skills.py`, `bundle.py`, `api/h_docs.py`, `api/h_providers.py` | WP22 | section 5, 3.8, 3.9 |
| `ui/src/screens/agents/**`, import dialogs, provider screen | WP23 | |
| `packaging/arch/**` | WP24 | |
| `modellist.py` new, `core.py` ext; `keys.py`, `api/h_providers.py`, `api/h_docs.py`, `api/schema.py`, `contracts.py`, `harness/fallback.py`, `app.py`, `runlog.py` ext; `tests/test_modellist.py` new, `tests/test_api_schema.py` ext, `tests/test_external.py` ext; generated `ui/src/api/schema.gen.json`, `ui/src/api/types.gen.ts`, `ui/src-tauri/methods.gen.json` | S | feature 3 and 4 service: `provider.models`, `agent.instructions`, live models in `pipeline.get {hash}`, `model` progress and `run_model`, security rules of 3.8 and 3.9 |
| `ui/src/ui/ModelPicker.tsx` new, `ModelPicker.test.ts` new, `modelName.ts` new, `modelName.test.ts` new, `ui/src/app/place.ts` new, `place.test.ts` new, `screens/Agents.tsx` ext, `Agents.test.ts` new, `screens/Chat.tsx` ext, `Chat.test.ts` new, `screens/chatSession.ts` ext, `styles/ui.css` ext, `text/index.ts` ext, `text/index.test.ts` ext | U1 | feature 3 pickers, shared model short names, picker texts, provider-change clearing, drafts and return point |
| `ui/src/screens/creator.ts` new, `creator.test.ts` new, `ui/src/pipeline/starterPipelines.json` new, `tests/test_creators.py` new, `ui/e2e/creators.mjs` new | creators | Role choice and blank pipelines. The JSON is the only copy of the blank pipelines: the window sends it, and the Python test validates it. |
| `ui/src/pipeline/AgentPanel.tsx` new, `Board.tsx` ext, `Stages.tsx` ext, `layout.ts` ext, `layout.test.ts` ext, `board.css` ext, `stages.css` ext, `screens/Pipelines.tsx` ext, `screens/Ticket.tsx` ext, `screens/ticket/RunView.tsx` ext, `styles/app.css` ext, `app/shared.ts` ext, `api/client.ts` ext | U2 | feature 4 agent panel, model under each name, `run_model` reloads, draft restore and view return |
| `ui/e2e/models.mjs` new, `ui/e2e/agent-panel.mjs` new, `.handoff/models/shots/`, `.handoff/agent-panel/shots/` | D | browser checks and screenshots for features 3 and 4 |
| `external.py` new, `api/h_external.py` new, `tests/test_external.py` new | MCP-A | service requests table use, 3.13, 8.1 |
| `entry.py` new, `mcp_stdio.py` new, `cli.py` ext, `pyproject.toml` ext, `tests/test_mcp_stdio.py` new | MCP-B | stdio MCP process and tools |
| `ui/src/screens/Requests.tsx` new, `Requests.test.ts` new, `App.tsx` ext, `ProjectHome.tsx` ext, `Ticket.tsx` ext, `ui/src/text/index.ts` ext, `ui/e2e/requests.mjs` new | MCP-C | request cards, texts and browser check |
| `README.md` ext, `docs/ARCHITECTURE.md` ext, `docs/STATUS.md` ext | MCP-D, D | external chats documentation; features 3 and 4 model lists, picker, agent panel and run model documentation (`STATUS.md` belongs to the lead) |

Handlers register with `@handler("ticket.create")` in their own module; `server.py` imports the list. So no two packages edit one dispatch table. A change to a file of another owner is a request to that owner, not an edit.

### 10.2 Packages

`->` is "needs". Each package brings its tests; `make test` stays green and offline.

**Stage 1: a real ticket, write path, fallback**

| WP | Needs | Accepted when |
|---|---|---|
| WP1 contracts and config | | old config files load; build on `claude-code/*` is accepted; build and every other role has two providers; `settings.json` < `config.toml`; each forbidden path is refused |
| WP2 Claude harness | WP1 | with a stand-in `claude`: write, verify and read roles; extra tool, extra server or wrong mode in init is killed **before any tool call has an effect**; kill -9 of the worker in a write role, then resume with notes; each row of 7.5; a hostile `.claude/`, `.mcp.json`, `CLAUDE.md` in the repo change nothing. One small real run per access level with Haiku |
| WP3 sandbox | WP1 | path rule; `argv()` equals what `run()` uses |
| QA-1 | WP2, WP3 | one real ticket end to end (OpenCode Go builds, Claude reviews), and one with Claude as builder; security review of `secure`/quarantine and of the write path |

**Stage 2: records, events, service, API**

| WP | Needs | Accepted when |
|---|---|---|
| WP4 database and queue | WP1 | a real v0 file migrates with every row kept, twice is harmless, a newer version is refused; `test_queue.py` unchanged; claim by id; two processes cannot claim two tickets of one project |
| WP5 progress and runs | WP1, WP4 | the same scripted work on native and Claude gives the same `tool` events; caps; canary key absent; a broken recorder does not fail a ticket; a resumed run is one row with `resumes = 1` |
| WP6 API core | WP1 | every method has params, result and errors; generated files match; oversize, wrong uid, malformed and out-of-order cases; a slow reader does not grow service memory; reconnecting from a cursor misses and repeats nothing |
| WP7 keys | WP1 | fake `secret-tool`: value only on stdin; env file rules; canary test of section 9 |
| WP8 service | WP4, WP6, WP7 | second instance exits 4; 2 projects in parallel, 1 ticket each; pause, hold, manual mode; kill -9 of a worker and of the service lose nothing; crash loop pauses the project |
| WP9 worker and CLI | WP4, WP5 | supervised mode, exit codes, SIGTERM releases within 2 s in a role; `test_worker.py`, `test_cli.py` and `test_e2e.py` unchanged |
| WP10 handlers | WP5, WP6, WP8, WP9 | a script drives add project, create, start, watch, answer, diff over the socket with `--harness demo` |

**Stage 3: app**

| WP | Needs | Accepted when |
|---|---|---|
| WP11 graph: approval, escalation, recorder | WP5, WP9 | manual mode never commits without an approval of exactly that tree; editing the worktree after approval goes back to checks; reject reaches build; third build after two rejects uses the escalation chain; existing graph tests unchanged |
| WP12 integration and try | WP4, WP3 | detached worktree follows the tip; local edits are saved, not lost; `follow_target` in the three cases (behind, diverged, equal); try runs in the sandbox and stops |
| WP13 bridge | WP6 | unlisted method refused; reconnect resumes; second start focuses the first; no path accepted from the webview |
| WP14 UI foundation | WP6 | tokens, components, both themes; dev bridge refuses the default socket |
| WP15 main screens | WP13, WP14, WP10 | in Chromium against `--harness demo`: add a project, run a ticket live, answer, approve, reject; screenshots at 1100 and 1440 px; hostile text (HTML, links, bidi) is inert; the built Tauri app starts with no CSP error |

**Stage 4: templates, chat, preflight, changes**

| WP | Needs | Accepted when |
|---|---|---|
| WP16 graph: changes | WP11 | every row of section 8, plus: a crash between checkpoint and marking applies a change once; the interrupted build gets a new session with the change; a change after review invalidates the review |
| WP17 jobs, chat, preflight | WP9, WP10, WP12 | nothing is created without `confirm`; invalid proposals dropped; edited params validated again; limits and failures visible |
| WP18 screens | WP15, WP17 | write a ticket from the form with a gap and an assumption; the same from chat; change a running ticket both ways |

**Stage 5: pipeline as data, merge, editor**

| WP | Needs | Accepted when |
|---|---|---|
| WP19 pipeline and engine | WP16 | one negative test per rule V1 to V11; a property test: random valid documents with a random scripted harness never integrate without the guard's five conditions, and always end; existing graph tests pass on `classic`; a checkpoint made before the change resumes; section 4.4 case by case, with a kill in the middle of a group |
| WP20 merge | WP12, WP19 | every row of 6.5 on real repositories, target checked out and not; a conflict resolved, checked and reviewed; the target ref does not move before `apply`; grep: no push, fetch, pull, stash or `reset` on the user's checkout |
| WP21 screens | WP18, WP19, WP20 | draw a pipeline, see an issue on its node, save, use it in a ticket; an old ticket shows its own version; document to flow and back is the identity |

**Stage 6: agents, skills, packaging, review**

| WP | Needs | Accepted when |
|---|---|---|
| WP22 agents, skills, bundles, providers | WP19, WP7 | access above the role refused on save, on import and at start; preview shows every change; `CONFLICT` when something changed after the preview; live and frozen fields of 4.6 |
| WP23 screens | WP21, WP22 | edit, duplicate, import with preview; set a key and never see it again |
| WP24 package | WP13, WP8 | `makepkg` in a clean directory; the venv is built from `uv.lock` for the packaged Python minor version, with a matching `depends`; optional: `libsecret`, `libnotify` |
| SEC | all | review of section 9 against the code: socket, import, keys, model text, write path, merge |

**In parallel**: after WP1: WP2, WP3, WP4, WP6, WP7. Then WP5 with WP8, then WP9, then WP10. In stage 3: WP11, WP12, WP13, WP14 together, then WP15. In stage 4: WP16 with WP17. In stage 5: WP20 and WP21 after WP19. In stage 6: WP22 with WP24, then WP23.

### 10.3 Order of landing and rollback

Every stage leaves the CLI working. The only one-way step is the migration in WP4, which makes a backup. The switch of the default from `classic` to `default` is one line in `[default_pipelines]`, so it can be reverted without code.

## 11. Differences from UX.md

UX.md was written at the same time. Where they differ, this file wins; the screens need these changes:

1. **Merge (screen 8)** is per project, from the factory's branch into the *user's* branch, and carries all finished tickets. "Mergear a dev" and "tu checkout no se toca" are wrong: if the target is checked out and clean, its files are updated. "Rebase y mergear" is "Preparar de nuevo".
2. No money anywhere (A9): tokens and calls.
3. Checks inspector: no commands, timeout or network in a pipeline; show the project's, read-only. Approval has no timeout.
4. Condition fields are those of 4.1, not free text.
5. Approval opens the *try copy*, not the ticket's worktree.
6. Sandbox mode is shown, not edited (A8). No "Eliminar" for tickets and no drag to reorder: cancel and priority.
7. Settings pinned in `config.toml` are read-only with that explanation.
8. Import never adds check commands or raises access above the role; the examples should not show it.
9. Service screen: state, unit, socket and running workers. Stop and restart are not in the API: a stopped service could not start itself.

## 12. Evidence

Checked on this machine on 2026-12-26 (Python 3.12.13, LangGraph 1.3.6, checkpoint-sqlite 3.2.0, SQLite 3.53.1, Claude Code 2.1.358, bwrap 0.13.1):

- LangGraph parallel branches: when one raises, the others finish and keep their writes, and only the failed one re-runs. But a signal is only handled after all branches end (A2). A single node runs in the main thread.
- `PRAGMA data_version` changes when another connection commits.
- The migration script of 1.5 ran on a database made by today's `TicketQueue`; the unchanged `queue.py` then answered, added, claimed and finished tickets on it. The query of 1.2 runs on the result.
- `default` and `devops` as printed in 4.5 satisfy V2, V3 and V5 to V8 in a throwaway checker. `classic` and `research` are only described, not checked.
- A process in `bwrap --unshare-all` connected to a Unix socket through a read-only bind of its directory, and could not without the bind (0.3).
- One Haiku run with a two-tool stdio server and the flags of 7.1: `tools` = `StructuredOutput` and our two, `mcp_servers` = `factory`/`connected`; the messages of 7.2; `structured_output` in the `result` event of `stream-json`.
- `org.freedesktop.secrets` was not listed on this session's bus (only an activatable KDE compatibility name), so the env file fallback matters here.
- Test baseline: the full suite gave 1 failure, a 90 s timeout in `test_doctor_and_run_require_git_2_44`; `tests/test_cli.py` alone passed.

Documentation read: Tauri 2 [capabilities](https://v2.tauri.app/security/capabilities/), [CSP](https://v2.tauri.app/security/csp/), [single instance](https://v2.tauri.app/plugin/single-instance/),
[notification](https://v2.tauri.app/plugin/notification/); React Flow [migration to 13](https://reactflow.dev/learn/troubleshooting/migrate-to-v13), [sub flows](https://reactflow.dev/learn/layouting/sub-flows);
LangGraph [graph API](https://docs.langchain.com/oss/python/langgraph/graph-api), [interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts); Claude Code [MCP](https://code.claude.com/docs/en/mcp), [headless](https://code.claude.com/docs/en/headless), [environment variables](https://code.claude.com/docs/en/env-vars).

## 13. Decisions taken by the lead

| # | Question | Decision |
|---|---|---|
| Q1 | The target has nothing new, so the merge is a pure fast-forward of trees already checked and reviewed | Skip devops: `merge.prepare` makes the `merges` row `ready` at once with `merge_sha` = integration tip and no ticket (`merges.ticket_id` is then `m-` + 8 hex). `merge.apply` is the same |
| Q2 | QA and security on every ticket | Yes, as the plan says; a pipeline may set `optional` |
| Q3 | Fallback of build to `claude-code/sonnet` and escalation to `claude-code/opus` | Yes |
| Q4 | Do failed checks count towards "two rejections"? | No |
| Q5 | The service refuses `sandbox.mode = "off"` | Yes |

A WebKitWebDriver and an Xvfb unpacked in `~/dev/worktrees/factory-graph/.tools` drive the **built Tauri app** headless
(`TAURI_AUTOMATION=true`); `ui/e2e/` holds the script. Chromium covers the screens against the dev server. The Chromium
checks are `ui/e2e/editor.mjs BASE OUTDIR` (pipeline editor; run it twice on the same service), `ui/e2e/chat.mjs BASE STATE_DIR REPO`
(a decided proposal on an old chat message), `ui/e2e/mount.mjs` (the built bundle mounts) and `ui/e2e/tabs.mjs` (closing and
reopening project tabs, against the built bundle).

The security review of `gitflow.py` adds `Workspace.secure_ticket(ticket_id)` and `proc.host_path()`; see DESIGN.md.
