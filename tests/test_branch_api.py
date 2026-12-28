"""Real-socket API tests for merging local branches (section 1 and acceptance test 5)."""
from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from factory_graph import branchdesk
from factory_graph.api.client import RpcClient
from factory_graph.api.schema import METHODS
from test_api_handlers import Api, _commit, _git, _new_repo


def _branch(repo: Path, name: str, filename: str, text: str) -> str:
    _git(repo, "checkout", "-q", "-b", name, "main")
    sha = _commit(repo, filename, text)
    _git(repo, "checkout", "-q", "main")
    return sha


def _sha(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", ref).stdout.strip()


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    instance = Api(tmp_path / "srv", monkeypatch).start()
    try:
        yield instance
    finally:
        instance.close()


def _create(api: Api, project_id: str, target: dict[str, str],
            sources: list[dict[str, str]], key: str = "k1") -> Any:
    return api.call(
        "branch_merge.create", project_id=project_id, target=target,
        sources=sources, client_key=key,
    )


def test_branch_list_and_branch_merge_methods_through_api(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    main_sha = _sha(repo, "main")
    feature_sha = _branch(repo, "feature", "feature.txt", "feature\n")

    listed = api.call("branch.list", project_id=pid)
    assert listed["target"] == {"name": "main", "sha": main_sha}
    assert listed["truncated"] is False
    rows = {row["name"]: row for row in listed["branches"]}
    assert set(rows) == {"main", "feature", "factory/integration"}
    assert rows["factory/integration"]["source_reason"] == "integration"
    assert rows["factory/integration"]["target_reason"] == "integration"
    assert rows["main"]["sha"] == main_sha
    assert rows["main"]["source_reason"] == "destination"
    assert rows["main"]["target_reason"] is None
    assert rows["main"]["checked_out"] == str(repo.resolve())
    assert rows["main"]["dirty"] is False
    assert rows["feature"]["sha"] == feature_sha
    assert rows["feature"]["source_reason"] is None
    assert rows["feature"]["target_reason"] is None
    assert rows["feature"]["ahead"] == 1
    assert rows["feature"]["behind"] == 0
    assert rows["feature"]["checked_out"] is None

    by_feature = api.call("branch.list", project_id=pid, target="feature")
    assert by_feature["target"] == {"name": "feature", "sha": feature_sha}
    feature_rows = {row["name"]: row for row in by_feature["branches"]}
    assert feature_rows["main"]["source_reason"] == "contained"

    before = api.call("merge.status", project_id=pid)
    kicks = api.kicks
    created = _create(
        api, pid, {"name": "main", "sha": main_sha},
        [{"name": "feature", "sha": feature_sha}],
    )
    assert api.kicks == kicks + 1
    assert created["state"] == "preparing"
    assert created["ticket_state"] == "queued"
    assert created["target_branch"] == "main"
    assert created["target_sha"] == main_sha
    assert created["merge_sha"] is None
    assert created["blocked"] is None
    assert created["sources"] == [{
        "name": "feature", "sha": feature_sha, "state": "current", "now": "same", "inside": None,
    }]
    tid = created["ticket_id"]
    assert api.queue.get(tid).kind == "merge"
    assert api.call("merge.status", project_id=pid) == before

    assert api.call("branch_merge.get", ticket_id=tid) == {"merge": created}
    assert api.call("branch_merge.list", project_id=pid) == {"merges": [created]}
    work = api.queue.add("plain work", project_id=pid, repo=str(repo))
    assert api.call("branch_merge.get", ticket_id=work.id) == {"merge": None}
    assert api.call("branch_merge.get", ticket_id="t-missing") == {"merge": None}

    again = _create(
        api, pid, {"name": "main", "sha": main_sha},
        [{"name": "feature", "sha": feature_sha}],
    )
    assert again == created
    assert len(api.queue.branch_merges(pid)) == 1

    assert api.call("branch_merge.discard", ticket_id=tid) == {}
    assert api.queue.get(tid).state == "cancelled"
    assert api.queue.get_branch_merge(tid).state == "discarded"
    assert api.call("branch_merge.list", project_id=pid) == {"merges": []}
    assert api.call("branch_merge.get", ticket_id=tid)["merge"]["state"] == "discarded"
    kind, data = api.error("branch_merge.discard", ticket_id=tid)
    assert kind == "BAD_STATE" and data["state"] == "discarded"
    kind, data = api.error("branch_merge.discard", ticket_id="t-missing")
    assert kind == "NOT_FOUND" and data["what"] == "merge"


def test_branch_merge_create_refusals_and_client_key_conflict_through_api(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    main_sha = _sha(repo, "main")
    feature_sha = _branch(repo, "feature", "feature.txt", "feature\n")
    target = {"name": "main", "sha": main_sha}
    source = {"name": "feature", "sha": feature_sha}

    kind, data = api.error(
        "branch_merge.create", project_id=pid, target=target,
        sources=[source, source], client_key="dup",
    )
    assert kind == "MERGE" and data["reason"] == "branches"
    assert any(item["reason"] == "duplicate" for item in data["branches"])
    assert api.queue.branch_merges(pid) == []
    assert api.queue.ticket_by_client_key("dup") is None

    api.queue.add("taken", project_id=pid, repo=str(repo), client_key="taken")
    kind, data = api.error(
        "branch_merge.create", project_id=pid, target=target,
        sources=[source], client_key="taken",
    )
    assert kind == "CONFLICT"
    assert api.queue.branch_merges(pid) == []

    kind, data = api.error("branch.list", project_id="missing")
    assert kind == "NOT_FOUND" and data["what"] == "project"


def test_factory_merge_and_branch_merge_open_together_do_not_affect_each_other(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    feature_sha = _branch(repo, "feature", "feature.txt", "feature\n")
    _commit(repo, "user.txt", "user commit\n")
    main_sha = _sha(repo, "main")
    api.land(repo, lambda w: (w / "work.txt").write_text("ticket work\n", encoding="utf-8"))

    factory = api.call("merge.prepare", project_id=pid)
    assert factory["state"] == "preparing"
    assert not factory["ticket_id"].startswith("m-")
    branch = _create(
        api, pid, {"name": "main", "sha": main_sha},
        [{"name": "feature", "sha": feature_sha}],
    )
    branch_id = branch["ticket_id"]
    factory_id = factory["ticket_id"]

    status = api.call("merge.status", project_id=pid)
    assert status["current"]["ticket_id"] == factory_id
    assert status["current"]["state"] == "preparing"
    assert api.call("branch_merge.get", ticket_id=factory_id) == {"merge": None}
    assert [m["ticket_id"] for m in api.call("branch_merge.list", project_id=pid)["merges"]] == [branch_id]

    kind, data = api.error("merge.apply", ticket_id=branch_id, merge_sha=feature_sha)
    assert kind == "NOT_FOUND" and data["what"] == "merge"

    assert api.call("branch_merge.discard", ticket_id=branch_id) == {}
    status = api.call("merge.status", project_id=pid)
    assert status["current"]["ticket_id"] == factory_id
    assert status["current"]["state"] == "preparing"
    assert api.queue.get_merge(factory_id).state == "preparing"

    branch2 = _create(
        api, pid, {"name": "main", "sha": main_sha},
        [{"name": "feature", "sha": feature_sha}], key="k2",
    )
    assert api.call("merge.discard", ticket_id=factory_id) == {}
    assert api.queue.get_merge(factory_id).state == "discarded"
    assert api.call("branch_merge.get", ticket_id=branch2["ticket_id"])["merge"]["state"] == "preparing"
    assert [m["ticket_id"] for m in api.call("branch_merge.list", project_id=pid)["merges"]] == [
        branch2["ticket_id"],
    ]


def test_branch_merge_discard_running_interrupts(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    main_sha = _sha(repo, "main")
    feature_sha = _branch(repo, "feature", "feature.txt", "feature\n")
    created = _create(
        api, pid, {"name": "main", "sha": main_sha},
        [{"name": "feature", "sha": feature_sha}],
    )
    tid = created["ticket_id"]
    with api.queue.transaction() as conn:
        conn.execute("UPDATE tickets SET state = 'running' WHERE id = ?", (tid,))
    assert api.call("branch_merge.discard", ticket_id=tid) == {}
    assert api.interrupted == [tid]
    assert api.queue.get(tid).cancel_requested
    assert api.queue.get_branch_merge(tid).state == "discarded"


def test_ticket_retry_and_diff_of_a_branch_ticket(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    main_sha = _sha(repo, "main")
    feature_sha = _branch(repo, "feature", "feature.txt", "feature\n")
    created = _create(
        api, pid, {"name": "main", "sha": main_sha},
        [{"name": "feature", "sha": feature_sha}],
    )
    tid = created["ticket_id"]
    with api.queue.transaction() as conn:
        conn.execute("UPDATE tickets SET state = 'failed', error = 'boom' WHERE id = ?", (tid,))
    retried = api.call("ticket.retry", id=tid)
    assert retried["state"] == "queued"
    assert api.queue.get(tid).retry_requested

    assert api.call("branch_merge.discard", ticket_id=tid) == {}
    kind, data = api.error("ticket.retry", id=tid)
    assert kind == "BAD_STATE" and data["state"] == "discarded"
    assert data["allowed"] == ["preparing"]

    result = {"sha": feature_sha, "diff": {"base": main_sha, "head": feature_sha}}
    with api.queue.transaction() as conn:
        conn.execute(
            "UPDATE tickets SET state = 'done', result_json = ? WHERE id = ?",
            (json.dumps(result), tid),
        )
    diff = api.call("ticket.diff", id=tid, offset=0, limit=200000)
    assert diff["files"] == ["feature.txt"]
    assert "feature" in diff["text"]
    assert diff["live"] is False

    orphan = api.queue.add(
        "orphan merge", kind="merge", project_id=pid, repo=str(repo), start="now",
    )
    with api.queue.transaction() as conn:
        conn.execute("UPDATE tickets SET state = 'failed' WHERE id = ?", (orphan.id,))
    kind, data = api.error("ticket.retry", id=orphan.id)
    assert kind == "BAD_STATE" and data["state"] == "missing"
    assert data["allowed"] == ["preparing"]


def test_branch_merge_renew_through_api(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    main_sha = _sha(repo, "main")
    feature_sha = _branch(repo, "feature", "feature.txt", "feature\n")
    created = _create(
        api, pid, {"name": "main", "sha": main_sha},
        [{"name": "feature", "sha": feature_sha}],
    )
    tid = created["ticket_id"]
    kind, data = api.error("branch_merge.renew", ticket_id=tid)
    assert kind == "BAD_STATE" and data["state"] == "preparing"
    assert data["allowed"] == ["stale"]

    new_main_sha = _commit(repo, "more.txt", "more\n")
    api.queue.update_branch_merge(tid, state="stale", merge_sha=feature_sha)
    stale = api.call("branch_merge.get", ticket_id=tid)["merge"]
    assert stale["state"] == "stale"
    kicks = api.kicks
    renewed = api.call("branch_merge.renew", ticket_id=tid)
    assert api.kicks == kicks + 1
    assert renewed["ticket_id"] != tid
    assert renewed["state"] == "preparing"
    assert renewed["target_sha"] == new_main_sha
    assert renewed["sources"] == [{
        "name": "feature", "sha": feature_sha, "state": "done", "now": "same", "inside": None,
    }]
    assert api.queue.get_branch_merge(tid).state == "discarded"
    assert api.queue.get(renewed["ticket_id"]).kind == "merge"
    assert api.queue.ticket_by_client_key(f"renew:{tid}").id == renewed["ticket_id"]
    row = api.queue.get_branch_merge(renewed["ticket_id"])
    assert row.target_sha == new_main_sha
    assert row.start_sha == feature_sha

    kind, data = api.error("branch_merge.renew", ticket_id=renewed["ticket_id"])
    assert kind == "BAD_STATE" and data["state"] == "preparing"
    assert data["allowed"] == ["stale"]


def test_branch_merge_apply_through_api(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    main_sha = _sha(repo, "main")
    feature_sha = _branch(repo, "feature", "feature.txt", "feature\n")
    created = _create(
        api, pid, {"name": "main", "sha": main_sha},
        [{"name": "feature", "sha": feature_sha}],
    )
    tid = created["ticket_id"]
    api.queue.update_branch_merge(tid, state="ready", merge_sha=feature_sha)
    kind, data = api.error(
        "branch_merge.apply", ticket_id=tid, merge_sha="0" * 40,
    )
    assert kind == "CONFLICT" and data["hash"] == feature_sha
    assert _sha(repo, "main") == main_sha
    applied = api.call("branch_merge.apply", ticket_id=tid, merge_sha=feature_sha)
    assert applied["state"] == "merged"
    assert _sha(repo, "main") == feature_sha
    assert _sha(repo, "feature") == feature_sha
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "feature\n"
    again = api.call("branch_merge.apply", ticket_id=tid, merge_sha=feature_sha)
    assert again["state"] == "merged"


def test_client_keys_of_the_service_are_not_for_clients(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    target = {"name": "main", "sha": _sha(repo, "main")}
    source = {"name": "feature", "sha": _branch(repo, "feature", "feature.txt", "feature\n")}
    for key in ("renew:t-00000000", "k" * 65):
        kind, _data = api.error(
            "branch_merge.create", project_id=pid, target=target, sources=[source], client_key=key,
        )
        assert kind == "INVALID_PARAMS"
    assert api.queue.branch_merges(pid) == []
    assert _create(api, pid, target, [source], "k" * 64)["state"] == "preparing"


def test_removing_a_project_ends_its_branch_merges(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    source = {"name": "feature", "sha": _branch(repo, "feature", "feature.txt", "feature\n")}
    tid = _create(api, pid, {"name": "main", "sha": _sha(repo, "main")}, [source])["ticket_id"]
    assert _git(repo, "for-each-ref", "refs/factory-graph/pins").stdout
    api.call("project.remove", id=pid)
    assert _git(repo, "for-each-ref", "refs/factory-graph/pins", "refs/factory-graph/merge").stdout == ""
    assert (api.queue.get(tid).state, api.queue.get_branch_merge(tid).state) == ("cancelled", "discarded")


def test_a_busy_list_and_a_project_removed_during_a_create(
    api: Api, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    source = {"name": "feature", "sha": _branch(repo, "feature", "feature.txt", "feature\n")}
    target = {"name": "main", "sha": _sha(repo, "main")}
    monkeypatch.setattr(branchdesk, "LIST_WAIT_S", 0.01)
    monkeypatch.setattr(branchdesk.BranchDesk, "_reading", lambda *_args: nullcontext(False))
    assert api.error("branch.list", project_id=pid) == ("LIMIT", {"what": "branches"})

    real = branchdesk.BranchDesk._unfit

    def removed_meanwhile(self: Any, *args: Any) -> Any:
        found = real(self, *args)
        with RpcClient(api.socket_path, timeout=20) as other:
            other.call("project.remove", {"id": pid})
        return found
    monkeypatch.setattr(branchdesk.BranchDesk, "_unfit", removed_meanwhile)
    kind, _data = api.error(
        "branch_merge.create", project_id=pid, target=target, sources=[source], client_key="k",
    )
    assert kind == "NOT_FOUND" and api.queue.branch_merges(pid) == []
    assert _git(repo, "for-each-ref", "refs/factory-graph").stdout == ""


def test_a_missing_repository_answers_a_declared_error(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    source = {"name": "feature", "sha": _branch(repo, "feature", "feature.txt", "feature\n")}
    target = {"name": "main", "sha": _sha(repo, "main")}
    ticket_id = _create(api, pid, target, [source])["ticket_id"]
    repo.rename(tmp_path / "moved")
    for method, params in (
        ("branch.list", {"project_id": pid}),
        ("branch_merge.get", {"ticket_id": ticket_id}),
        ("branch_merge.create", {"project_id": pid, "target": target, "sources": [source], "client_key": "new"}),
    ):
        kind, _data = api.error(method, **params)
        assert kind == "BAD_STATE" and kind in METHODS[method].errors, method
    assert set(METHODS["branch.list"].errors) == {"BAD_STATE", "LIMIT"}


def test_renew_gets_a_way_to_read_the_project_again(
    api: Api, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    source = {"name": "feature", "sha": _branch(repo, "feature", "feature.txt", "feature\n")}
    ticket_id = _create(api, pid, {"name": "main", "sha": _sha(repo, "main")}, [source])["ticket_id"]
    seen: list[Any] = []

    def renew(self: Any, project: Any, ticket_id: str, again: Any = None) -> Any:
        seen.append(again().id)
        return self.get(project, ticket_id)
    monkeypatch.setattr(branchdesk.BranchDesk, "renew", renew)
    api.call("branch_merge.renew", ticket_id=ticket_id)
    assert seen == [pid]
