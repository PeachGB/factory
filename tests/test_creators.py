from __future__ import annotations

import json
from pathlib import Path

from factory_graph import agents as agents_module
from factory_graph import config as config_module
from factory_graph import pipeline
from factory_graph.api.schema import PipelineDoc

ROOT = Path(__file__).resolve().parents[1]
STARTERS = ROOT / "ui" / "src" / "pipeline" / "starterPipelines.json"


def _cfg(tmp_path: Path):
    env = {
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }
    return config_module.load(None, env)


def test_starter_pipelines_validate_without_errors(tmp_path: Path) -> None:
    builtin_agents = agents_module.builtin_agents(_cfg(tmp_path))
    raw = json.loads(STARTERS.read_text(encoding="utf-8"))
    assert set(raw) == {"work", "research", "merge", "subdivide"}
    for kind, item in raw.items():
        assert item["kind"] == kind
        doc = PipelineDoc.model_validate({
            **item, "id": f"nuevo-{kind}", "name": f"Nuevo {kind}", "layout": {},
        })
        issues = pipeline.validate(doc, builtin_agents)
        assert [issue for issue in issues if issue.severity == "error"] == [], (kind, issues)
        compiled = pipeline.compile(doc, builtin_agents)
        assert compiled.entry and compiled.terminal
    subdivide = raw["subdivide"]
    assert [node["type"] for node in subdivide["nodes"]] == ["agent", "split"]
    assert subdivide["nodes"][0]["agent"] == "splitter"
    assert subdivide["edges"] == [{"from": "split-plan", "on": "ok", "to": "split"}]
