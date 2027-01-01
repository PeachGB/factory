"""Command-line interface for factory-graph."""
from __future__ import annotations

import argparse
import dataclasses
import fcntl
import json
import os
import sys
import unicodedata
from pathlib import Path
from typing import Any

from . import app as app_module
from .app import App, dry_run, resolve_git_repo
from .config import Config, load, resolve_config_path, resolve_state_dir
from .queue import (
    PRIORITIES,
    STATES,
    Event,
    Ticket,
    TicketQueue,
)
from .worker import Worker


class CliError(Exception):
    pass


def _safe_text(value: Any, *, multiline: bool = False) -> str:
    text = str(value)
    text = text.encode("utf-8", errors="backslashreplace").decode("utf-8")
    out: list[str] = []
    for char in text:
        if char == "\n":
            out.append("\n" if multiline else " ")
        elif char == "\t":
            out.append(" ")
        elif unicodedata.category(char) in ("Cc", "Cf", "Cs"):
            out.append(" ")
        else:
            out.append(char)
    return "".join(out)


def _print_safe(text: Any, *, file: Any = None, multiline: bool = False) -> None:
    print(_safe_text(text, multiline=multiline), file=file)


def _print_field(label: str, value: Any, *, multiline: bool = False) -> None:
    text = _safe_text(value, multiline=multiline)
    first, _separator, rest = text.partition("\n")
    _print_safe(f"{label}: {first}")
    if rest:
        for line in rest.split("\n"):
            _print_safe(f"  {line}")


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        _print_safe(f"{self.prog}: error: {message}", file=sys.stderr)
        raise SystemExit(2)


def _positive_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a number") from exc
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def _add_global_options(parser: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    default: Any = argparse.SUPPRESS if suppress else None
    parser.add_argument("--config", default=default, help="user config file")
    parser.add_argument("--state-dir", dest="state_dir", default=default, help="state directory")
    parser.add_argument("--harness", default=default, help="force one harness for every role")


def _build_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(prog="factory-graph")
    _add_global_options(parser)
    subparsers = parser.add_subparsers(
        dest="command", required=True, parser_class=_SafeArgumentParser,
    )

    add_parser = subparsers.add_parser("add", help="add a ticket")
    _add_global_options(add_parser, suppress=True)
    add_parser.add_argument("title")
    details_group = add_parser.add_mutually_exclusive_group()
    details_group.add_argument("--details", default=None)
    details_group.add_argument("--details-file", dest="details_file", default=None)
    add_parser.add_argument("--repo", default=None)
    add_parser.add_argument("--priority", choices=PRIORITIES, default="normal")
    add_parser.add_argument("--check", dest="checks", action="append", default=[])

    list_parser = subparsers.add_parser("list", help="list tickets")
    _add_global_options(list_parser, suppress=True)
    list_parser.add_argument("--state", choices=STATES, default=None)
    list_parser.add_argument("--json", action="store_true")

    status_parser = subparsers.add_parser("status", help="show one ticket")
    _add_global_options(status_parser, suppress=True)
    status_parser.add_argument("id")
    status_parser.add_argument("--json", action="store_true")

    priority_parser = subparsers.add_parser("priority", help="set ticket priority")
    _add_global_options(priority_parser, suppress=True)
    priority_parser.add_argument("id")
    priority_parser.add_argument("priority", choices=PRIORITIES)

    cancel_parser = subparsers.add_parser("cancel", help="cancel a ticket")
    _add_global_options(cancel_parser, suppress=True)
    cancel_parser.add_argument("id")

    retry_parser = subparsers.add_parser("retry", help="retry a failed or cancelled ticket")
    _add_global_options(retry_parser, suppress=True)
    retry_parser.add_argument("id")

    answer_parser = subparsers.add_parser("answer", help="answer a needs_you ticket")
    _add_global_options(answer_parser, suppress=True)
    answer_parser.add_argument("id")
    answer_parser.add_argument("text")

    run_parser = subparsers.add_parser("run", help="run tickets")
    _add_global_options(run_parser, suppress=True)
    mode_group = run_parser.add_mutually_exclusive_group()
    mode_group.add_argument("--once", action="store_true")
    mode_group.add_argument("--drain", action="store_true")
    mode_group.add_argument("--ticket", default=None, help="run this ticket of a project (used by the service)")
    run_parser.add_argument("--supervised", action="store_true", help=argparse.SUPPRESS)
    run_parser.add_argument("--poll", type=_positive_float, default=5.0)

    job_parser = subparsers.add_parser("job", help="run one chat or preflight job (used by the service)")
    _add_global_options(job_parser, suppress=True)
    job_parser.add_argument("--id", required=True)
    job_parser.add_argument("--supervised", action="store_true", help=argparse.SUPPRESS)

    serve_parser = subparsers.add_parser("serve", help="run the service the desktop app talks to")
    _add_global_options(serve_parser, suppress=True)
    serve_parser.add_argument("--socket", default=None, help="path of the Unix socket")

    service_parser = subparsers.add_parser("service", help="start the service with your session")
    service_parser.add_argument("action", choices=("install", "uninstall", "status"))

    dry_parser = subparsers.add_parser("dry-run", help="run the graph with a fake harness")
    _add_global_options(dry_parser, suppress=True)
    dry_parser.add_argument("title")

    doctor_parser = subparsers.add_parser("doctor", help="check the local environment")
    _add_global_options(doctor_parser, suppress=True)

    config_parser = subparsers.add_parser("config", help="print the effective config")
    _add_global_options(config_parser, suppress=True)

    subparsers.add_parser("mcp", help="run the MCP server for external chats")

    return parser


def _queue(config: Config, state_dir: Path) -> TicketQueue:
    return TicketQueue(
        state_dir,
        config.limits.followups_per_ticket,
        config.limits.followup_depth,
        crash_claims=config.limits.crash_claims,
        subtickets_per_split=config.limits.subtickets_per_split,
        tickets_per_plan=config.limits.tickets_per_plan,
        split_depth=config.limits.split_depth,
    )


def _state_dir(args: argparse.Namespace, env: os._Environ[str] | dict[str, str]) -> Path:
    return resolve_state_dir(args.state_dir, env)


def _ticket_dict(ticket: Ticket) -> dict[str, Any]:
    return {
        "id": ticket.id,
        "title": ticket.title,
        "details": ticket.details,
        "repo": ticket.repo,
        "priority": ticket.priority,
        "state": ticket.state,
        "checks": list(ticket.checks),
        "parent_id": ticket.parent_id,
        "depth": ticket.depth,
        "dedupe_key": ticket.dedupe_key,
        "created_at": ticket.created_at,
        "updated_at": ticket.updated_at,
        "attempts": ticket.attempts,
        "cancel_requested": ticket.cancel_requested,
        "question": ticket.question,
        "answer": ticket.answer,
        "error": ticket.error,
        "result": ticket.result,
        "generation": ticket.generation,
        "crashes": ticket.crashes,
        "waits": ticket.waits,
        "not_before": ticket.not_before,
        "retry_requested": ticket.retry_requested,
    }


def _event_dict(event: Event) -> dict[str, Any]:
    return {
        "ticket_id": event.ticket_id,
        "at": event.at,
        "kind": event.kind,
        "data": event.data,
    }


_SAFE_PROVIDER_KEYS = {
    "harness", "kind", "base_url", "api_key_env", "session_header",
    "binary", "max_output_tokens",
}
_SECRET_KEY_HINTS = (
    "secret", "token", "password", "passwd", "key", "credential", "auth",
)


def _looks_like_secret_key(key: str, value: Any) -> bool:
    if key in _SAFE_PROVIDER_KEYS:
        return False
    if key == "credentials" and value == "sdk":
        return False
    lowered = key.lower()
    return any(hint in lowered for hint in _SECRET_KEY_HINTS)


def _mask_secret_settings(value: Any, key: str | None = None) -> Any:
    if key is not None and _looks_like_secret_key(key, value):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {
            item_key: _mask_secret_settings(item_value, item_key)
            for item_key, item_value in value.items()
        }
    if isinstance(value, list):
        return [_mask_secret_settings(item) for item in value]
    return value


def _config_dict(config: Config) -> dict[str, Any]:
    providers: dict[str, Any] = {}
    for name, provider in config.providers.items():
        settings = {
            key: value
            for key, value in dict(provider).items()
            if value is not None
        }
        providers[name] = _mask_secret_settings(settings)
    return {
        "providers": providers,
        "harness": dataclasses.asdict(config.harness),
        "harnesses": dict(config.harnesses),
        "roles": {
            name: {
                "models": [str(model) for model in role.models],
                "access": role.access.value,
                "output": role.output.value,
                "effort": role.effort,
                "timeout_s": role.timeout_s,
                "max_turns": role.max_turns,
                "escalation": [str(model) for model in role.escalation],
                "escalate_after": role.escalate_after,
            }
            for name, role in config.roles.items()
        },
        "sandbox": {
            "mode": config.sandbox.mode,
            "network": config.sandbox.network,
            "extra_ro_paths": list(config.sandbox.extra_ro_paths),
            "command_timeout_s": config.sandbox.command_timeout_s,
            "max_output_chars": config.sandbox.max_output_chars,
            "agent_command_timeout_s": config.sandbox.agent_command_timeout_s,
        },
        "limits": dataclasses.asdict(config.limits),
        "service": dataclasses.asdict(config.service),
        "default_pipelines": dataclasses.asdict(config.default_pipelines),
        "git": dataclasses.asdict(config.git),
        "repos": {
            path: {
                "checks": list(repo.checks),
                "network": repo.network,
                "extra_ro_paths": list(repo.extra_ro_paths),
            }
            for path, repo in config.repos.items()
        },
    }


def _question_text(question: Any) -> str:
    if isinstance(question, dict):
        text = question.get("question")
        if isinstance(text, str) and text:
            return text
        return json.dumps(question, sort_keys=True)
    return str(question)


def _answer_command(ticket_id: str) -> str:
    return f'factory-graph answer {ticket_id} "<your answer>"'


def _is_waiting(ticket: Ticket) -> bool:
    return (
        ticket.state == "queued"
        and (ticket.not_before is not None or ticket.waits > 0)
    )


def _waiting_reason(events: list[Event]) -> str | None:
    for event in reversed(events):
        if event.kind != "released":
            continue
        if isinstance(event.data, dict):
            reason = event.data.get("reason")
            if isinstance(reason, str) and reason:
                return reason
    return None


def _run_line(run: Any) -> str:
    """One role run as `review: haiku ok (4 in, 1159 out)`, with any handover after it."""
    if not isinstance(run, dict):
        return str(run)
    usage = run.get("usage") if isinstance(run.get("usage"), dict) else {}
    line = (
        f"{run.get('role')}: {run.get('model') or 'no model'} {run.get('status')} "
        f"({usage.get('input_tokens', 0)} in, {usage.get('output_tokens', 0)} out)"
    )
    handovers = run.get("handovers")
    if isinstance(handovers, (list, tuple)) and handovers:
        line += "; handover " + "; ".join(str(item) for item in handovers)
    return line


def _print_status(
    ticket: Ticket, events: list[Event], waiting_reason: str | None = None,
) -> None:
    _print_safe(f"id: {ticket.id}")
    _print_safe(f"title: {ticket.title}")
    _print_safe(f"state: {ticket.state}")
    _print_safe(f"priority: {ticket.priority}")
    if ticket.repo is not None:
        _print_safe(f"repo: {ticket.repo}")
    if ticket.details:
        _print_field("details", ticket.details, multiline=True)
    _print_safe(f"attempts: {ticket.attempts}")
    if ticket.parent_id is not None:
        _print_safe(f"parent_id: {ticket.parent_id}")
        _print_safe(f"depth: {ticket.depth}")
    if ticket.not_before is not None:
        _print_safe(f"not_before: {ticket.not_before}")
    if waiting_reason is not None:
        _print_safe(f"waiting: {waiting_reason}")
    if ticket.question is not None:
        _print_safe(f"question: {_question_text(ticket.question)}")
        if isinstance(ticket.question, dict):
            context = ticket.question.get("context")
            if isinstance(context, dict):
                warning = context.get("warning")
                if isinstance(warning, str) and warning:
                    _print_safe(f"warning: {warning}")
    if ticket.question is not None and ticket.state == "needs_you":
        _print_safe(f"answer: {_answer_command(ticket.id)}")
    if ticket.answer is not None:
        _print_safe(f"answer: {json.dumps(ticket.answer, sort_keys=True)}")
    if ticket.error is not None:
        _print_safe(f"error: {ticket.error}")
    if ticket.result is not None:
        runs = None
        notes = None
        children = None
        summary = ticket.result
        if isinstance(ticket.result, dict):
            raw_runs = ticket.result.get("runs")
            if isinstance(raw_runs, list):
                runs = raw_runs
            raw_notes = ticket.result.get("notes")
            if raw_notes:
                notes = raw_notes
            raw_children = ticket.result.get("children")
            if isinstance(raw_children, list):
                children = raw_children
            summary = {
                key: value
                for key, value in ticket.result.items()
                if key not in ("runs", "notes", "children")
            }
        if summary:
            _print_safe(f"result: {json.dumps(summary, sort_keys=True)}")
        if children is not None:
            for child in children:
                if isinstance(child, dict):
                    child_id = child.get("id")
                    child_title = child.get("title")
                    line = " ".join(
                        part for part in (
                            str(child_id) if child_id is not None else "",
                            str(child_title) if child_title is not None else "",
                        ) if part
                    )
                    _print_safe(f"child: {line}".rstrip())
                elif isinstance(child, str):
                    _print_safe(f"child: {child}")
        if runs is not None:
            for run in runs:
                _print_safe(f"run: {_run_line(run)}")
        if notes is not None:
            if isinstance(notes, dict):
                for role, entries in notes.items():
                    if isinstance(entries, list):
                        for entry in entries:
                            _print_field(f"notes[{role}]", entry, multiline=True)
                    else:
                        _print_field(f"notes[{role}]", entries, multiline=True)
            elif isinstance(notes, list):
                for entry in notes:
                    _print_field("notes", entry, multiline=True)
            else:
                _print_field("notes", notes, multiline=True)
    for event in events:
        _print_safe(f"event: {event.at} {event.kind} {json.dumps(event.data, sort_keys=True)}")


def _cmd_add(config: Config, args: argparse.Namespace, env: Any) -> int:
    details = args.details or ""
    if args.details_file is not None:
        if args.details_file == "-":
            details = sys.stdin.read()
        else:
            try:
                details = Path(args.details_file).read_text(encoding="utf-8")
            except OSError as exc:
                raise CliError(f"cannot read details file: {exc}") from exc
    repo = resolve_git_repo(args.repo if args.repo is not None else ".")
    ticket = _queue(config, _state_dir(args, env)).add(
        args.title,
        details=details,
        repo=repo,
        priority=args.priority,
        checks=args.checks or [],
    )
    _print_safe(ticket.id)
    return 0


def _cmd_list(config: Config, args: argparse.Namespace, env: Any) -> int:
    queue = _queue(config, _state_dir(args, env))
    tickets = queue.list(args.state)
    reasons: dict[str, str] = {}
    for ticket in tickets:
        if _is_waiting(ticket):
            reason = _waiting_reason(queue.events(ticket.id))
            if reason:
                reasons[ticket.id] = reason
    if args.json:
        items = []
        for ticket in tickets:
            item = _ticket_dict(ticket)
            if ticket.id in reasons:
                item["waiting_reason"] = reasons[ticket.id]
            items.append(item)
        _print_safe(json.dumps(items, sort_keys=True))
        return 0
    for ticket in tickets:
        line = f"{ticket.id}\t{ticket.state}\t{ticket.priority}\t{ticket.title}"
        if ticket.not_before is not None:
            line += f" (waiting until {ticket.not_before})"
        if ticket.id in reasons:
            line += f" {reasons[ticket.id]}"
        _print_safe(line)
    return 0


def _cmd_status(config: Config, args: argparse.Namespace, env: Any) -> int:
    queue = _queue(config, _state_dir(args, env))
    ticket = queue.get(args.id)
    if ticket is None:
        raise CliError(f"ticket not found: {args.id}")
    events = queue.events(args.id)
    waiting_reason = (
        _waiting_reason(events) if _is_waiting(ticket) else None
    )
    if args.json:
        payload = _ticket_dict(ticket)
        payload["events"] = [_event_dict(event) for event in events]
        if waiting_reason is not None:
            payload["waiting_reason"] = waiting_reason
        if ticket.question is not None and ticket.state == "needs_you":
            payload["answer_command"] = _answer_command(ticket.id)
        _print_safe(json.dumps(payload, sort_keys=True))
    else:
        _print_status(ticket, events, waiting_reason)
    return 0


def _cmd_priority(config: Config, args: argparse.Namespace, env: Any) -> int:
    ticket = _queue(config, _state_dir(args, env)).set_priority(
        args.id, args.priority,
    )
    _print_safe(f"{ticket.id} {ticket.priority}")
    return 0


def _cmd_cancel(config: Config, args: argparse.Namespace, env: Any) -> int:
    ticket = _queue(config, _state_dir(args, env)).cancel(args.id)
    _print_safe(f"{ticket.id} {ticket.state}")
    return 0


def _cmd_retry(config: Config, args: argparse.Namespace, env: Any) -> int:
    ticket = _queue(config, _state_dir(args, env)).retry(args.id)
    _print_safe(f"{ticket.id} {ticket.state}")
    return 0


def _cmd_answer(config: Config, args: argparse.Namespace, env: Any) -> int:
    ticket = _queue(config, _state_dir(args, env)).answer(args.id, args.text)
    _print_safe(f"{ticket.id} {ticket.state}")
    return 0


def _cmd_job(config: Config, args: argparse.Namespace, env: Any) -> int:
    from .jobs import run_job
    return run_job(
        args.id, config_path=args.config, state_dir=_state_dir(args, env), harness=args.harness, env=env,
    )


def _cmd_serve(args: argparse.Namespace) -> int:
    from .service import serve
    return serve(args.config, args.state_dir, args.socket, args.harness)


def _cmd_service(args: argparse.Namespace) -> int:
    from . import unit
    if args.action == "status":
        for key, value in unit.status().items():
            _print_safe(f"{key}: {value}")
        return 0
    getattr(unit, args.action)()
    _print_safe(f"service {args.action}ed")
    if args.action == "uninstall" and unit.PACKAGED_UNIT_PATH.is_file():
        _print_safe(
            "the packaged unit remains installed but disabled; enable it with: "
            "systemctl --user enable factory-graph.service"
        )
    return 0


def _manual_service_lock(state_dir: Path) -> int:
    """Manual runs exclude the service (and are excluded by it) through the shared service lock."""
    locks = state_dir / "locks"
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(locks, 0o700)
    lock_path = locks / "service.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise CliError("the service is running; stop it before running tickets by hand") from exc
    return fd


def _cmd_run(config: Config, args: argparse.Namespace, env: Any) -> int:
    if args.ticket is not None:
        from .supervise import run_ticket
        return run_ticket(
            args.ticket, config_path=args.config, state_dir=_state_dir(args, env), harness=args.harness, env=env,
        )
    state_dir = _state_dir(args, env)
    lock_fd = _manual_service_lock(state_dir)
    try:
        return _run_manual_worker(config, args, env, state_dir)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


def _run_manual_worker(config: Config, args: argparse.Namespace, env: Any, state_dir: Path) -> int:
    worker = Worker(
        config,
        state_dir,
        harness=args.harness,
        env=env,
        poll_s=args.poll,
    )
    if args.once:
        mode = "once"
    elif args.drain:
        mode = "drain"
    else:
        mode = "forever"
    code = worker.run(mode, args.poll)
    if code != 0:
        return code
    if mode in ("once", "drain"):
        left = worker.queue.list()
        waiting = [ticket for ticket in left if _is_waiting(ticket)]
        needs_attention = any(
            ticket.state in ("needs_you", "failed") for ticket in left
        )
        if waiting:
            _print_safe(
                f"factory-graph: {len(waiting)} ticket(s) waiting for providers",
                file=sys.stderr,
            )
            for ticket in waiting:
                reason = _waiting_reason(worker.queue.events(ticket.id))
                detail = f"  {ticket.id}"
                if ticket.not_before is not None:
                    detail += f" until {ticket.not_before}"
                if reason:
                    detail += f": {reason}"
                _print_safe(detail, file=sys.stderr)
        if needs_attention or waiting:
            return 3
    return 0


def _cmd_dry_run(config: Config, args: argparse.Namespace, env: Any) -> int:
    result = dry_run(args.title, config)
    _print_safe(f"dry run: {args.title}")
    _print_safe(f"status: {result['status']}")
    if result.get("sha"):
        _print_safe(f"sha: {result['sha']}")
    _print_safe(f"steps: {result['requests']}")
    return 0 if result["status"] == "integrated" else 1


def _cmd_doctor(config: Config, args: argparse.Namespace, env: Any) -> int:
    state_dir = _state_dir(args, env)
    app = App(config, state_dir, harness=args.harness, env=env)
    report = app.doctor_report()
    git = report["git"]
    _print_safe(f"git: {'ok' if git['ok'] else 'failed'} ({git['detail']})")
    sandbox = report["sandbox"]
    _print_safe(
        f"sandbox: {'ok' if sandbox['ok'] else 'failed'} "
        f"(mode={sandbox['mode']}) {sandbox['detail']}"
    )
    _print_safe("keys:")
    if report["keys"]:
        for item in report["keys"]:
            _print_safe(f"  {item['provider']} {item['env']}: {item['status']}")
    else:
        _print_safe("  (none configured)")
    _print_safe("claude-code providers:")
    if report["claude_code"]:
        for item in report["claude_code"]:
            exists = "yes" if item["binary_exists"] else "no"
            signed = "yes" if item["signed_in"] else "no"
            _print_safe(
                f"  {item['provider']}: binary exists: {exists}; "
                f"signed in with subscription: {signed}"
            )
    else:
        _print_safe("  (none configured)")
    _print_safe("roles:")
    for item in report["roles"]:
        models = ", ".join(item["models"])
        _print_safe(
            f"  {item['role']}: {models} [{item['access']}, {item['output']}]"
        )
    return 0 if git["ok"] and sandbox["ok"] else 1


def _cmd_config(config: Config, args: argparse.Namespace, env: Any) -> int:
    payload = _config_dict(config)
    payload["config_path"] = str(resolve_config_path(args.config, env))
    _print_safe(json.dumps(payload, indent=2, sort_keys=True), multiline=True)
    return 0


def _dispatch(args: argparse.Namespace) -> int:
    env = os.environ
    # The service explains a broken config itself, and installing it must work without one.
    if args.command == "serve":
        return _cmd_serve(args)
    if args.command == "service":
        return _cmd_service(args)
    if args.command == "mcp":
        from .mcp_stdio import main as run_mcp

        return run_mcp([])
    config = load(args.config, env)
    handlers = {
        "job": _cmd_job,
        "add": _cmd_add,
        "list": _cmd_list,
        "status": _cmd_status,
        "priority": _cmd_priority,
        "cancel": _cmd_cancel,
        "retry": _cmd_retry,
        "answer": _cmd_answer,
        "run": _cmd_run,
        "dry-run": _cmd_dry_run,
        "doctor": _cmd_doctor,
        "config": _cmd_config,
    }
    return handlers[args.command](config, args, env)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except CliError as exc:
        _print_safe(f"factory-graph: error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        _print_safe("factory-graph: interrupted", file=sys.stderr)
        return 1
    except Exception as exc:
        message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
        _print_safe(f"factory-graph: error: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
