# factory-graph

A software factory that runs on its own. You add tickets to its queue; it plans each one, builds it,
runs your checks, has it reviewed by a role that did not write it, and puts accepted work on a local
integration branch. When it needs a decision, the ticket waits and you answer from the command line.

LangGraph runs the workflow and saves every step, so a crash or a reboot continues where it stopped.
The queue, the agent loop, the sandbox and the git workflow are all in this package.

## Screenshots

![Project page with a running ticket, queued and finished tickets, and the chat panel](docs/screenshots/project.png)
*Project page: the queue on the left and the chat assistant on the right.*

![Running ticket page with its stage graph and the agent panel open](docs/screenshots/ticket.png)
*Running ticket with its stage graph and the active agent panel.*

![Pipeline editor showing the default Standard pipeline](docs/screenshots/pipeline.png)
*Pipeline editor with the default Standard pipeline.*

![Agents page listing the built-in agents](docs/screenshots/agents.png)
*Agents list with roles, descriptions and models.*

![Merge branches dialog with destination branch, branch list and merge order](docs/screenshots/merge.png)
*Merge branches dialog for choosing branches and their order.*

![Chat confirmation card proposing a new ticket with Create and Dismiss actions](docs/screenshots/chat.png)
*Chat confirmation card before creating a proposed ticket.*

## Requirements

- Linux, Python 3.11+, [uv](https://docs.astral.sh/uv/), `git` 2.44 or newer
- `bwrap` ([bubblewrap](https://github.com/containers/bubblewrap)), which confines the commands agents run
- at least one way to reach a model (next section)

```sh
uv sync                       # creates .venv here; nothing is installed globally
uv run factory-graph doctor   # sandbox, git, which logins and keys are present
uv run factory-graph dry-run "Add a health endpoint"   # the whole workflow; no keys, no model calls
```

## Arch package

`packaging/arch/PKGBUILD` builds the service venv from `uv.lock` (system Python 3.14) and the release
Tauri app from committed `HEAD` only; uncommitted and untracked files are not packaged, and `makepkg`
warns when the checkout is dirty. There is no remote source: the repository has no upstream URL or
license yet, so `url` is unset and `license=('unknown')` until both are declared. Build output under
`packaging/arch` (`src/`, `pkg/`, `*.pkg.tar*`) is ignored by git.

If you previously ran `factory-graph service install` from a source checkout, remove that user unit before
installing the package: `~/.config/systemd/user/factory-graph.service` shadows the packaged unit.

```sh
uv run factory-graph service uninstall
```

First install, from the checkout:

```sh
cd packaging/arch
makepkg -C                               # needs uv, nodejs, pnpm, rust and pkgconf
sudo pacman -U factory-graph-0.1.0-1-x86_64.pkg.tar.zst
systemctl --user daemon-reload
systemctl --user enable --now factory-graph.service
```

The package installs `factory-graph`, the desktop app and its entry and icon, and the user unit in
`/usr/lib/systemd/user/factory-graph.service`. It does not enable or start the unit on install. It
depends on Python 3.14, bubblewrap, git 2.44+ and the GTK/WebKit runtime; `libsecret` (keyring) and
`libnotify` (notifications) are optional.

If the service does not start (including after reaching its start limit), see why with
`journalctl --user -u factory-graph.service`; before trying again, run
`systemctl --user reset-failed factory-graph.service`. If the unit is masked, run
`systemctl --user unmask factory-graph.service`.

Files under `/usr/lib/factory-graph` belong to the package. A hand edit to a Python file there is ignored
until that file is recompiled or the package is reinstalled.

Upgrade: stop before replacing files, build, install, reload, then start:

```sh
systemctl --user stop factory-graph.service
cd packaging/arch
makepkg -Cf
sudo pacman -U factory-graph-0.1.0-1-x86_64.pkg.tar.zst
systemctl --user daemon-reload
systemctl --user start factory-graph.service
```

Bump `pkgver` or `pkgrel` in `PKGBUILD` for a distinguishable upgrade package; `-f` overwrites the
archive when the version stays the same. `packaging/arch/update.sh` runs the upgrade steps above
from the checkout: it rebuilds committed `HEAD`, installs the package, and restarts the service only
if it was running.

Removal:

```sh
systemctl --user disable --now factory-graph.service
sudo pacman -R factory-graph
systemctl --user daemon-reload
```

Removal leaves config in `~/.config/factory-graph` (including an `env` key file), state in
`~/.local/state/factory-graph` (`queue.db`, checkpoints, backups, logs and worktrees), keyring entries
under `application=factory-graph` (`secret-tool clear application factory-graph key <ENV_NAME>` per key),
and `factory/*` branches in your project repositories. Delete those yourself for a clean removal.
`factory-graph service install` is for source installs, not the packaged unit.

Rollback: keep the previous package archive. Stop the service, install the old archive
(`sudo pacman -U /path/to/old.pkg.tar.zst`), run `systemctl --user daemon-reload`, then
`systemctl --user start factory-graph.service`. Between versions on schema 1 nothing is lost. Newer code
may migrate `queue.db`; older code refuses a newer schema, so rolling back past a migration requires the
backup made before it, with the service stopped:

```sh
install -m 600 ~/.local/state/factory-graph/backups/queue-v0-TIMESTAMP.db \
  ~/.local/state/factory-graph/queue.db
rm -f ~/.local/state/factory-graph/queue.db-wal ~/.local/state/factory-graph/queue.db-shm
```

Restoring the v0 backup drops everything written to `queue.db` since the migration: tickets, answers,
runs, events, chat, jobs and merge records. `checkpoints.db` is not in that backup, so it may not match
the restored tickets; commits and branches stay in the repositories. New installs have no backup: one is
made only when migrating from v0.

## Models

| Roles | First choice | Fallback |
| --- | --- | --- |
| lead, architect, review | your Claude login, through the `claude` command | `opencode-go/glm-5.3` |
| splitter | your Claude login, through the `claude` command | `opencode-go/glm-5.3` |
| security | your Claude login | `opencode-go/step-5` |
| build, release | `opencode-go/deepseek-v4.1-flash` | none |
| qa, product | `opencode-go/glm-5.3` | none |
| design | `opencode-go/qwen3.7-plus` | `opencode-go/glm-5.3` |

**OpenCode Go** needs its key in `OPENCODE_API_KEY`. The key is read from that variable only.

**Claude subscription.** If [Claude Code](https://code.claude.com/docs) is installed and you have signed
in with `claude`, those four roles use it. The package starts the unmodified `claude` command; it never
reads, copies or stores your Claude credentials, and signing in stays Claude Code's own job. It removes
`ANTHROPIC_API_KEY` and similar variables from that command, because Claude Code would otherwise bill the
key instead of your plan, and it checks before each run that the login is a subscription.

> Subscription mode is for your own personal use. If you distribute this, or run it for other people,
> use API keys. See <https://code.claude.com/docs/en/legal-and-compliance>.

**Without Claude Code, or at its limit,** the role moves to its fallback model with a note about the work
already done. `factory-graph status ID` shows which model did each step. If every model of a role is
unavailable, the ticket waits (`limit_cooldown_s`) and tries again; after `limit_waits` tries it asks you.
If waiting cannot help (no login, no key, unknown model) it asks at once: sign in and answer, or set the key,
restart the worker and answer. When a run reaches its turn limit, it continues in the same session with a handoff
up to `harness.max_turn_continuations` times (2 by default); `0` asks on the first turn limit.

An agent that writes is watched while it works. When one of its commands runs for more than 5 minutes, or it fills
its context without changing a file, another agent looks at what happened and chooses: wait, end that command and
tell the first agent what to do instead, or stop the ticket and ask you. It only reads, changes nothing, and looks at
most twice per run. A command that keeps retrying downloads without network is ended without asking anyone.

**A ticket that is too big** is split by the lead. The builder can say so too, once it has read the code and before it
changes a file: the ticket goes back to the lead, who splits it or plans it again. It happens once per ticket at most.

**A project from scratch.** "Add project" also creates one: a folder, a git repository and an empty first commit. If you
say there what you want to build, its plan starts at once and the project is automatic unless you choose manual.

**An app from its description.** A ticket of the type "Plan an app" turns a description into the tickets that build it, in
an empty project or in one that has code. The product agent sets what the first version does, the architect chooses the
technology and the structure (or follows what is there), and the planner writes the list, 20 tickets at most
(`limits.tickets_per_plan`). You read it once: accept it, or say what to change. Nothing exists before that. Then the
tickets run in order, and each one waits for the one before. A project without checks takes the ones of the plan. In a
manual project each ticket still asks for your OK before it is integrated.

**When a ticket gets stuck** an agent finds out why. In the project's settings, "When a ticket gets stuck" says what
follows: ask you (the default), or repair it. With the second one the factory applies the proposal by itself when it
allows nothing new: better instructions, more time for the checks (up to 2 h), the packages the project already
declares, or closing what was already done. If the ticket does not move, it goes on with the agent's stronger model,
then asks for smaller tickets. It asks you when only you can decide, to change the checks, to give access to a
folder, to install a package that the ticket added, after 3 repairs, or after `limits.auto_input_tokens`. Your answer
starts both counts again. The ticket keeps what happened, why, and what was done each time.

**Claude with an API key** is opt-in, so that a subscription limit never starts billing a key by surprise:

```toml
# ~/.config/factory-graph/config.toml
[roles.review]
models = ["anthropic/claude-opus-5-6", "opencode-go/glm-5.3"]
```

```sh
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

To use the `ant` login instead of a key, also set `credentials = "sdk"` under `[providers.anthropic]`.

### Choosing a model from the app

Model fields in **Agents** (models and escalation) and **Chat** are searchable pickers. Their lists come from the configured providers: openai-kind providers list `/models`, anthropic-kind providers list `/v1/models?limit=1000`, and Claude Code asks the installed `claude` command for its supported models. A list is kept in memory for 10 minutes; **Actualizar** / **Refresh** asks again, and saving or removing a provider or changing its key clears the cache.

Opening the dropdown asks that provider for its list: an API provider is contacted with its stored key, while Claude Code is asked through the local `claude` command. Opening Agents, Chat or Settings does not contact any provider, and an API provider with no stored key is never contacted.

For an API provider without a key, the picker says the key is missing and sends nothing. If the provider refuses the key, cannot be reached, times out, returns something that is not a model list, or its address is not safe, the picker shows the problem and still lets you type a model. If an earlier list was already fetched in this service session, it stays visible with its age and the problem. The **Actualizar** button retries.

For Claude Code, if the CLI fails or is not installed, the picker shows a fixed list instead: `opus`, `sonnet`, `haiku`, `fable`, `claude-opus-5-6`, `claude-sonnet-5-6`, `claude-haiku-5-5`, `claude-fable-5-2`, with a notice that the list is fixed.

To use a model that is not in the list, choose the provider and type its id in the search box (non-empty, no spaces). When the text is valid and not already listed, the last row is **Usar "…"** / **Use "…"**; choose it with a click or by moving to it and pressing Enter. A saved model missing from the provider's list stays selected in the first row and is never replaced on its own. Changing the provider empties the model; in Chat, going back to the chat agent's own provider selects its model again. In Agents, **Guardar** / **Save** stays disabled until every model row is complete.

### What is left of the account

A ticket's **Consumo** / **Usage** tab shows, for each provider its agents used, how much of the account's limits is used and when they reset. It works for
OpenCode Go (5 hours, week and month) and for a Claude subscription through the installed `claude` command (5 hours and week); other
providers say that it is not available. The limits belong to the account, not to the ticket. Opening the tab asks the provider; an answer
is kept for 10 minutes unless you press **Actualizar** / **Refresh**, and a failure is not kept. The app does not read Claude's login. Claude's report is experimental: if an
update changes it, the tab says that it is not available.

### Agent details and the model under each name

Selecting an agent in the pipeline editor, or a stage in a ticket, opens the agent panel. It shows the agent's icon and role, description, models in order (from the second one, "si no está disponible" / "if the previous one is unavailable"), escalation for write agents, effort, permissions with the role ceiling, skills (a missing skill keeps its id and says it no longer exists), the last run state, model, duration and output in a ticket, and a link to edit the agent or see its activity. Instructions are fetched only when you open **Instrucciones que recibe** / **Instructions it receives**. For a claimed ticket, models and effort are the agent's current values, while permissions, instructions and skills are the copies frozen when the ticket started; the panel says so.

Stage names in a ticket and agent names in the editor show a short model name underneath: the first configured model before the node runs, the model actually running as soon as a fallback, escalation or resume starts, and the final model when the run ends. Hover for the full `provider/model` reference. A Claude Code alias such as `claude-code/opus` shows **Opus** without a version, because the alias is what was requested; a pinned id such as `claude-code/claude-opus-5-6` shows **Opus 5.6**. If a run has no recorded model, the line stays empty rather than showing a configured model that did not run.

Going from a pipeline to **Editar en Agentes** / **Edit in Agents** and back keeps the unsaved draft, the selected node and the zoom; the back button returns to the pipeline or ticket. The draft is removed after saving or discarding it.

### Creating agents and pipelines

**Nuevo agente** / **New agent** in **Agents** opens the agent form empty. Choosing the role fills in its models, limits, permissions and instructions, taken from the built-in agent of that role; what you already edited stays. The role sets the most that an agent may do, and the form shows both that limit and what this agent will do. Nothing is saved until **Crear** / **Create**.

**Nueva pipeline** / **New pipeline** in **Pipelines** asks for a name, what it is for (work tickets, research or branch merges) and where to start: **En blanco** / **Blank**, the smallest pipeline that is valid for that purpose, or a copy of an existing one. It is saved and opens in the editor, where you add, connect and remove pieces; problems are listed as you go and lead to the piece. A work or merge pipeline always needs checks and a review. The default pipeline is used in projects added later: existing projects keep theirs until you change it in their settings.

## Use

```sh
factory-graph add "Reject empty names" --repo ~/code/app --check "make test" \
    --details "POST /users accepts an empty name. It must answer 422."
factory-graph run --drain            # work until the queue is empty; --once for one ticket; neither: keep running
factory-graph list
factory-graph status t-1a2b3c4d
factory-graph answer t-1a2b3c4d "Use 422, not 400"
factory-graph retry t-1a2b3c4d       # or cancel
factory-graph priority t-1a2b3c4d high
```

Prefix with `uv run`, or activate `.venv`. You can start several workers; each ticket is worked on by one.

- `add` uses the current directory when you leave out `--repo`. It also takes `--priority high|normal|low`
  and `--details-file FILE` (`-` reads standard input).
- `answer` and `retry` put the ticket back in the queue. A worker has to be running to pick it up.
- `status ID` says why a ticket waits or failed. `config` prints the settings in effect.
- `run --poll SECONDS` sets how often an idle worker looks for tickets.
- Exit codes: 0 fine, 1 error, 2 wrong usage, 3 when `run --once` or `--drain` ends with tickets that
  need you, failed, or wait for a provider.

States: `queued`, `running`, `needs_you`, `failed`, `done`, `cancelled`, `split`. `done` means the commit was found on
the integration branch, not that a model said so. `split` means the lead handed the ticket to the subdivide
pipeline; the children are ordinary high-priority tickets that run in list order.

When a ticket asks after too many rejections, your answer goes to the builder as guidance and allows more
rounds. Answering `abandon` ends the ticket as failed.

Always give a ticket checks (`--check`, or `checks` for the repository in your config). They run on an
exact copy of what would be committed, without ignored files, so they must install or find their own
dependencies. Each check starts in the root of that copy. Without checks, only the reviewer stands between the model and the branch.

Accepted work lands on `dev` (`[git] integration_branch`), which is created if missing. Nothing is
pushed, and your checkout is not touched. If `dev` is checked out somewhere, the ticket asks you to
run one `git merge --ff-only` command instead of moving the branch under you.

Each ticket gets a `factory/...` branch in your repository and a worktree in the state directory. Both are
removed when the ticket is done, and kept when it fails or waits, so you can look at the work. Prefer to
let the factory change it: before it merges, it resets unfinished edits there. What it discards is saved as a
commit under `refs/factory-graph/discarded/`; a `retry` that drops a pending merge does the same. They can also hold ignored files,
such as a `.env` or build output, that were in the ticket worktree where the merge had to write; the merge says how many and under
which ref. These refs hold unreviewed work, appear in `git log --all` and would go along with `git push --mirror`. To delete them all:

```sh
git for-each-ref --format='delete %(refname)' refs/factory-graph/discarded | git update-ref --stdin
```

Branch merges keep their result under `refs/factory-graph/merge/<ticket_id>` and their pinned commits under
`refs/factory-graph/pins/<ticket_id>/<sha>`; the service deletes pins it no longer needs. These refs also appear in
`git log --all` and would go along with `git push --mirror`. An open merge needs them: finish or discard every
merge first, then delete what is left:

```sh
git for-each-ref --format='delete %(refname)' refs/factory-graph/merge | git update-ref --stdin
git for-each-ref --format='delete %(refname)' refs/factory-graph/pins | git update-ref --stdin
```

## When a ticket stops

Before the first agent works on a ticket, the project's checks run once on the untouched code. No model is used, and the result is kept
until the checks, the project's settings or its lock files change. If they cannot run in the sandbox (missing dependencies, a missing
program, the time limit, tests that open their own sandbox), the ticket stops there instead of paying for builds that cannot help.

Whatever the reason, an agent that only reads looks into it once, and the ticket shows what happened, why, and exactly what would change.
**Arreglar y seguir** / **Fix it and go on** applies that and the ticket goes on by itself. It can only be one or more of these:

- Download the dependencies with a fixed command for the lock file it finds: `uv sync --frozen`, `pnpm install --frozen-lockfile`,
  `npm ci`, `cargo fetch --locked` or `go mod download`. Only this step has network. The code that packages run while they install can read
  the project's code and the extra folders the project allows, and use that network, including services on your computer. It cannot see your
  keys or other files. It runs on the code the ticket started from: a ticket can change which packages are installed, and the card says so,
  but no command it wrote is run. If it changed how the project is built or the settings of the package manager, this is not offered. Checks and
  agents then use the downloads without network and cannot change them. One press covers every ticket of the project with the same lock
  files; new lock files need a new press.
- Let the sandbox read the folder of a program that you have installed.
- Raise the time limit of the checks, up to 2 hours, for this project. It is also the limit of each command of the agents.
- Replace the checks. The card says what is no longer tested.
- Give an instruction to the agent that goes on, or close the ticket when the project already does what it asks.

One press is enough for all the tickets of the project that stopped at the checks: the others go on by themselves with the project's new
settings, also when you change those settings by hand (if the new checks already fail before the ticket, it asks you first). A ticket keeps waiting only if it needs a download or a folder that you have not allowed
yet. A stop before the first build is about the project, so its tickets share one diagnosis for a day.

The same happens at the round limit and when a build changes nothing. You can always answer something else: at the first stop, any text makes
the ticket go on anyway, which is what you want when the ticket is there to repair the checks. If the agent cannot find the reason, the card
says so and lets you try again.

## Merge your own branches

On the project page, **Merge branches** opens a dialog. Choose a destination branch and 1 to 10 local
branches; the default destination is the project's target branch. Search for branches, then put the chosen
ones in the order you want. Branches that cannot be used are disabled with the reason, and branches with
uncommitted changes are marked: only committed work is merged. Click **Create ticket**; the ticket runs at
high priority, merges the branches one at a time in a separate copy, resolves conflicts, runs the project
checks and reviews each branch. The destination and the source branches are not touched while it runs,
and nothing is pushed.

When all branches are merged, the ticket shows **Merge to <destination>**. Clicking it moves the
destination to that exact result, with the same rules as the project merge: fast-forward only. Your
uncommitted changes stay in your folder, uncommitted, on top of the result. If they touch the same lines as
the merge, **Let DevOps join them** makes a ticket that joins both in a copy; your files change only when you
accept it. Before changing files that you were editing, the app keeps a copy of your changes that
`git stash apply` can read, under `refs/factory-graph/uncommitted/`. It stops if an untracked file of yours is in
the way or a git operation is in progress there. If
the destination moved in the meantime, the merge is stale and **Prepare again** starts a new ticket with
the remaining commits; **Discard** cancels the ticket and deletes its result. The source branches are
never modified. A project can have up to 5 open branch merges, and one merge can include up to 10
branches.

## Ask for it in the project's chat

The chat on the project page can prepare almost everything the project page does. It only prepares: each action comes as a card that
shows what will happen, and nothing runs until you press its button. One press confirms one card.

- **Tickets:** create, start, pause, cancel, retry, change the priority, request a change, answer an agent's question, and return a result
  with comments.
- **Merges:** merge your own branches, prepare that merge again or discard it, and prepare or discard the factory's merge.
- **Project:** its settings, pause and resume, remove it from the app, and the model of the chat.

A card names the commits, shows each setting before and after, and warns when a change removes a control or opens something: automatic mode,
checks, commands, network, extra folders, or a pipeline with fewer reviews or approvals. If the branches to merge, the agent's question, the
result, a project setting on the card or the chat's model changed since the card was prepared, it does not run: ask again. The other cards show the state as it is now. After an answer arrives, the buttons wait one second, so that a click does not land on a card that just moved.

Some things the chat only opens, and you decide on their own screen: approving a result or accepting a merge (with the full diff), and whatever
affects all projects or the app: agents, pipelines, skills, limits, providers, notifications and language. Keys are typed only in **Ajustes** / **Settings**; do not
write one in the chat, because messages go to the model's provider.

To answer, the chat's model reads the repository and the app's state for that project: settings (including the extra folders), tickets with their plans, results
and diffs, branch names and their last commit titles, and how agents, skills and pipelines are set up. That goes to the provider of the chat's
model. If you chose no model for the chat, it uses the chat agent's list, and when the first one is not available the next one gets the conversation: by default
that is another provider. It is not given keys, provider addresses, the text of outside requests that you have not confirmed, or other projects. Stored keys are hidden in what it
reads, but a key saved inside the repository itself is not reliably hidden.

## Use it from other chats

`factory-graph mcp` runs a small stdio MCP server for chats outside the app. Register it in your
client; the service must be running.

```sh
claude mcp add --scope user factory-graph -- factory-graph mcp
codex mcp add factory-graph -- factory-graph mcp
opencode mcp add factory-graph --global -- factory-graph mcp
```

OpenCode was checked only in its documentation. Claude Code and Codex connected and listed the tools
with throwaway configs; no model has called a tool yet.

The tools are:

- `list_projects`: project ids and names.
- `create_ticket`: file a request for a new ticket from a template (`feature`, `bug`, `refactor` or
  `research`), with a title and its fields.
- `request_change`: file a change for an existing ticket id (`t-...`).
- `set_project_checks`: file a request that replaces the project's checks with a list of commands (at
  most 30 commands and 20,000 characters in total).
- `ticket_status`: read the state of a request (`r-...`) or a ticket (`t-...`) by id.

The tools only file a request. **Nothing is created and nothing runs until you confirm it in the
factory-graph app.** The app shows each request as a card with its whole text; confirm creates the
ticket or change (in manual mode you can also confirm and start), and discard throws it away. A checks
request shows every command in full next to the project's current checks and says they will run on the
project's tickets; confirming replaces the project's checks, and discarding changes nothing. If the
project's checks changed after the request was filed, the card warns you before you click and confirm
cannot be used: ask the chat to send the request again. A change
filed against a ticket follows the same rules as a change written in the app: it shows whether it will
be applied now, after a question or approval, on retry, or as a new ticket, and a cancelled ticket
cannot take a change. Confirmed text reaches the agents as your own request; the sandbox, reviews and
approval still apply.

Sending the same content again returns the same request, including from another chat, and is not
counted twice. A discarded request cannot be filed again for 24 hours. Limits: 20 waiting requests per
project, 30 new requests per hour across all projects, and 20,000 characters for the title plus the
rendered ticket text, for a change text, or for the commands of a checks request, which also takes at
most 30 commands. Invisible and control characters and long runs of blank
lines or spaces are refused. The client name is whatever the chat says it is, is stored as plain text,
shown as not verified, and is dropped from the request identity.

Your chat's provider sees what the model sends and reads back: project ids and names, request and ticket
ids, one-line titles up to 200 characters, states, whether a ticket waits for an answer or approval, and
the fixed error texts. It does not get repository paths, ticket details, questions, errors, plans,
reports, logs, diffs, commits, usage, settings or lists of tickets.

The allowlist and request flow are a guard against mistakes and tool-only chats, not a boundary between
programs of the same user. A chat that can run shell commands runs as you: it can open the service
socket without declaring itself external, run `factory-graph add`, or edit `queue.db`. The request card
is your chance to read what will be created; confirming without reading still runs the confirmed text,
and visible text can still be misleading. Hidden characters are refused, not bad ideas.

To unregister, run `claude mcp remove factory-graph` or `codex mcp remove factory-graph`, or delete the
`factory-graph` entry from your OpenCode configuration.

## Configuration

`src/factory_graph/defaults.toml` holds every setting. Override any of them in
`~/.config/factory-graph/config.toml` (or `--config`, `$FACTORY_GRAPH_CONFIG`). Unknown keys are errors.
Nothing is read from the repository being worked on. Queue, checkpoints, sessions and worktrees live in
`~/.local/state/factory-graph` (or `--state-dir`, `$FACTORY_GRAPH_STATE`).

```toml
[repos."/srv/code/app"]
checks = ["make test"]
network = true                       # off by default
extra_ro_paths = ["~/.cargo/bin"]    # tools outside /usr; put on PATH. Never a directory that holds tokens
```

The main limits and turn settings:

| Setting | Default | Meaning |
| --- | --- | --- |
| `limits.build_rounds` | 3 | rounds before a ticket asks, times the number of build roles |
| `limits.followups_per_ticket` | 5 | follow-ups a role may file |
| `limits.subtickets_per_split` | 4 | subtickets one split may queue |
| `limits.split_depth` | 2 | nested splits below the root (root 0 → children 1 → grandchildren 2) |
| `harness.max_turn_continuations` | 2 | handoff continuations for a run that hits its turn limit; `0` asks at once |
| `limits.tickets_per_plan` | 20 | tickets that a plan may make |
| `limits.auto_input_tokens` | 30000000 | input tokens a ticket may use before the factory asks instead of repairing it once more; looked at each time it stops; `0`: no limit |
| `harness.watch_after_s` | 300 | seconds one command of an agent that writes may run before another agent, which only reads, looks at it; `0` turns this off |
| `sandbox.agent_command_timeout_s` | 900 | seconds one command of an agent may take; the project's checks keep their own limit. Only in `config.toml` |
| `providers.NAME.request_timeout_s` | 600 | seconds one request to a native provider may take, retries included, before the next model takes over. Only in `config.toml` |

## How it works

```
prepare → plan → [product] → [architect] → [design] → build → checks → [qa] → [security] → [release]
        → review → commit → merge the integration branch → checks again → integrate
```

The lead picks the optional roles. A rejection or a failing check goes back to build with the findings,
and every verifier then runs again; after `build_rounds` it asks you. Verdicts belong to one exact file
tree, and only that tree can be committed. A verdict that cannot be parsed, or an "accept" that lists a
major finding, is never an accept. A merge conflict goes back to build and through review again.
Roles can propose follow-up tickets; they are queued with low priority, up to a limit.
If the lead judges a ticket too complex for one run, it hands the ticket to the project's subdivide pipeline
instead of failing: a read-only splitter queues high-priority subtickets in order, and the parent ends in `split`
once every child is confirmed in the queue.

`DESIGN.md` has the full rules and the reasons.

## Adding a harness

A harness runs one role on one task in one directory. Workflow steps know only this interface
(`contracts.py`):

```python
class Harness(Protocol):
    name: str
    def capabilities(self) -> Capabilities: ...
    def run(self, request: RoleRequest) -> RoleResult: ...
```

`RoleRequest` has the role's instructions, the task, the directory, the access (`read`, `verify`,
`write`), the expected output, a session id and the model. `RoleResult` has a status (`ok`, `failed`,
`limit`, `timeout`, `turns`), the text, the validated output and the usage. Three rules:

1. Return a status for model or tool trouble; do not raise. `limit` is the only status that moves the
   role to the next model.
2. Enforce `request.access` yourself and say so in `capabilities()`. A harness that does not is refused.
3. The same `session_id` again means "continue that run", never "start a second one".

Write one module with a factory, and name it in your config. No workflow code changes:

```python
# my_harness.py, importable from the environment factory-graph runs in
def create(provider, settings, deps):   # deps: state_dir, secret(), redact(), diff(), checks
    return MyHarness(deps)
```

```toml
[harnesses]
mine = "my_harness:create"

[providers.local]
harness = "mine"

[roles.qa]
models = ["local/some-model"]
```

Another OpenAI-compatible endpoint needs no code: add a `[providers.NAME]` with `kind = "openai"`,
`base_url` and `api_key_env`. A role's `effort` reaches such a provider only with
`supports_reasoning_effort = true`, because some reject the setting. `--harness NAME` limits a run to one harness: `native` means "without Claude
Code", `fake` makes no model calls.

## Security

What is enforced by code:

- File tools stay inside the ticket's worktree: no `..`, symlinks, hard-linked writes or `.git`.
- Reviewing roles have no write tools and no commands. QA's writes are thrown away.
- Commands run in bubblewrap: no home directory, no other repositories, no network by default, a clean
  environment, a time limit and an output limit. Without `bwrap` nothing runs, unless you set
  `[sandbox] mode = "off"`.
- API keys are never passed to a command or a harness process, and are redacted from logs, sessions and
  checkpoints.
- Git calls outside the sandbox ignore hook files, config-defined `hook.*` hooks, filters, merge drivers,
  `textconv` and `rerere`, because the files they touch were written by a model. They use only absolute
  PATH entries and a `git` resolved to an absolute path at startup, so a model cannot put a fake `git`
  earlier in PATH. Nothing is fetched or pushed.
- A `.git` that a model creates inside the worktree is moved to `quarantine/` in the state directory.
  Each `secure()` call gets one numbered folder, with each entry under its own numbered folder as
  `entry` (next to `log`) and mode 000 on that folder, so it is not a working repository and
  quarantining stays linear. To inspect it:
  `chmod 700 <state>/quarantine/<ticket>/<call>/<entry>`, then read `log` and `entry`; do not run git
  against it. If quarantine itself cannot be used, the `.git` entry is renamed in place to a neutral
  `quarantined-entry-*` name instead.
- If securing a worktree fails, the ticket keeps its state and its error (or its question's
  `context.warning`) says `The worktree may not be safe for git: <reason>. Do not run git there.`
  Exported sources for checks live under `<state>/exports/` with lock files; leftovers of killed workers
  are removed at worker start only when no live process owns them.

What this does **not** protect you from:

- **Claude Code runs outside our sandbox, as you.** The `claude` process gets no built-in tools: its roles
  reach the worktree only through our own file tools and sandboxed commands, served over MCP from an empty
  private working directory. The `claude` process itself still relies on its own `--restricted` confinement;
  its protection is Claude Code's.
- Bugs in the kernel or in bubblewrap.
- Heavy use of CPU, memory, disk or processes. Only time and output are limited.
- Anything readable in `/usr`, `/etc` and your `extra_ro_paths`.
- Your code being sent to the model providers you configure.
- With `network = true`: a command can send the worktree anywhere, and can reach services on this machine
  that listen on localhost or on abstract Unix sockets.
- Other programs running as you. They can read the worker's memory and its original environment, keys
  included, like those of any program you start.
- Text in a repository or ticket that talks a role into bad work within its access.
- A worktree whose worker is running or was killed. Look at it with git only after the ticket stops, and
  only from its root: a model can also lay out a directory as a bare repository.
- Secrets that you write directly into a custom provider's table. Use `api_key_env`.
- Bad code that the review misses and that you later run outside the sandbox. Read the branch before you
  merge it.
- With `mode = "off"`: everything. Commands can do whatever you can, including reading the worker's keys.

## Limitations

- Linux only. Repositories that use Git LFS or other `filter=` attributes are refused, decided by git's
  own `check-attr` rules.
- `git` does not work inside commands and checks: the main repository is hidden from them.
- If you add a `filter=` attribute to the integration branch while a ticket is in progress, build is told to
  remove it. Look for that in the ticket's diff.
- A factory merge into a branch of the user that has a file stored with CRLF and marked as text gets ready, but
  apply says that there are changes without a commit, because git shows that file as changed.
- `cancel` takes effect between steps, not in the middle of one.
- With Claude Code, the account's e-mail address is in the model's context; with
  `sandbox.network = true` a hostile repository or command could try to exfiltrate it, one more reason to
  leave network off.

## Tests and what they do not cover

`make test` runs everything: no network, no keys, no model calls. The harnesses are tested with fake model
clients and a stand-in `claude` command.

Tried with a real model: the Claude Code harness, on a subscription login, with a few small runs (Claude
Code 2.1.358, Haiku). It returned a valid rejection for a planted bug, could not read outside the worktree,
and a hostile repository's hooks and settings did not run. One whole ticket also went from plan to
integration with Haiku as lead and reviewer and a scripted builder: three justified rejections, a question,
an answer, an accept. On an early version of the engine, one ticket in a tiny repository was planned and
reviewed by Haiku and built by `opencode-go/deepseek-v4.1-flash`, and the native harness made one small call
each to that model, `glm-5.3`, `qwen3.7-plus` and `step-5`.

**Not tried with a real model:**

- a whole ticket on the current engine, service and desktop app;
- the native harness with the Anthropic API;
- `opencode-go/qwen3.7-plus` beyond that one call: the provider lists it only for its Messages API, and the
  default configuration calls it through chat completions;
- how either provider, or Claude Code, words a reached limit. An unrecognised message ends that role as
  failed and asks you, instead of moving to the fallback model.
