# Engineering brief: desktop app for the factory

Binding decisions by the lead. `docs/PLAN.md` is the user's plan and wins on conflict; `DESIGN.md` describes the
existing core and its invariants, which all still hold. The detailed contract is `docs/ARCHITECTURE.md`.

## Verified facts

- **Claude Code can write safely.** With `--restricted --strict-mcp-config --mcp-config F --tools ""
  --allowedTools mcp__factory__* --permission-mode dontAsk --permission-prompts none` (2.1.358) the model sees exactly
  `StructuredOutput` and our MCP tools. A hostile `.claude/settings.json` hook, `.mcp.json` and `CLAUDE.md` in the
  folder had no effect. `--output-format stream-json --verbose` reports the tool list in its `system/init` event.
- The native harness works with real OpenCode Go models: deepseek-v4.1-flash (write), glm-5.3 (verify),
  qwen3.7-plus and step-5 (read).
- Machine: Arch, Rust 1.100, Node 26, pnpm, webkit2gtk-4.1; Chromium and chromedriver; no Xvfb. Nothing may be
  installed system-wide.

## Decisions

1. **Claude Code harness, all roles.** The `claude` process gets no built-in tool, only our `ToolBox` (the same
   dispatcher the native harness uses) through a stdio MCP server that is a dumb relay to a Unix socket served by our
   process in a private temp dir. Its cwd is an empty private directory, not the worktree. If `system/init` lists any
   tool that is not ours or `StructuredOutput`, or an MCP server that is not ours, the run is killed: FAILED.
   So access is enforced by the same code for every provider. `max_access` becomes WRITE.
2. **One service process** (`factory-graph serve`, systemd user unit) owns the API and the scheduler. Each running
   ticket is a **separate worker process** (`run --ticket ID`), which the crash-safe design already supports. "Interrupt"
   stops that process; the ticket resumes from its checkpoint. At most one ticket at a time per project.
   The app can close; work goes on.
3. **API**: newline-delimited JSON-RPC 2.0 over a Unix socket in a 0700 directory under `$XDG_RUNTIME_DIR`, 0600,
   `SO_PEERCRED` uid check, bounded messages. No TCP port, ever. Live events are rows in an append-only table with a
   cursor; clients subscribe from a cursor, so a reconnect loses nothing. Workers write rows; the service pushes them.
4. **UI**: Tauri 2 + React + TypeScript + Vite, `@xyflow/react` for graphs. The Rust side is a small bridge to
   the socket with a fixed method allowlist, plus notifications and opening folders. The webview has a strict CSP, no remote
   content, no shell plugin. Model text is untrusted: rendered as text or through a sanitising Markdown subset, no raw HTML,
   no remote images, links only open after a click and only http(s).
5. **Pipeline as data.** JSON documents, immutable by content hash. A ticket stores the version it started with. The
   engine, not the document, guarantees: nothing integrates without an accepting review of exactly that tree by a
   reviewer that did not build it, checks ran on it, every loop is bounded, access never exceeds the role's. An invalid pipeline is
   rejected on save *and* on start. The default pipeline runs QA, security and review in parallel and returns one merged
   feedback. The existing graph tests must pass (adapted only where the default order itself changes, and saying why).
6. **Integration** goes to a factory-owned branch with a dedicated worktree per project in the state dir. The user's
   branch is only moved by the user's click, fast-forward only, after the **devops pipeline** (own agents: merge tester,
   conflict resolver, reviewer) has produced a checked, reviewed merge commit. Never push, never fetch.
7. **Manual mode**: a `waiting for approval` gate after review and before integration, enforced by the engine from
   the project's mode. The user can open a copy of the result, run it, then approve or reject with feedback.
8. **Fallback and escalation**: every role has a model chain. Two rejections in a row move build to its
   `escalation` model.
9. Agents (character cards), pipelines and projects are editable documents under the user's config dir, validated by the
   same strict code as `defaults.toml`. Importing one shows what it changes in permissions, commands and network
   before it is accepted.
10. UI copy in Spanish (voseo). Code, comments and docs in English.
