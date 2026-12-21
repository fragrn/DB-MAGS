import json
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("langgraph.checkpoint.sqlite")
from langchain_core.messages import AIMessage
from InputAnalysisAgent.codex_runtime import CodexRuntime
from InputAnalysisAgent.direct_agent import DirectController, read
from InputAnalysisAgent.runtime import ReproductionRuntime
from test_input_analysis_reproduction import blueprint_payload


def call(name, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "tool-id"}])


def test_direct_graph_repair_resume_and_frozen_criteria(tmp_path, monkeypatch):
    runtime = CodexRuntime()
    actual = runtime.runtime
    events = []
    monkeypatch.setattr(actual, "_prepare_database", lambda bp: events.append("prepare") or {})
    monkeypatch.setattr(actual, "_execute_direct", lambda bp, path: events.append("execute") or {"execution_trace": {}})
    monkeypatch.setattr(actual, "_drop_assigned_database", lambda db: events.append("reset"))
    run = runtime.create("slow query", str(tmp_path), driver="langchain", max_reflections=1)
    root = Path(run["run_dir"])
    bp = json.loads(json.dumps(blueprint_payload()).replace("input_analysis_repro", run["config"]["target_database"]))
    bp.pop("workload_spec")
    revised = dict(bp, evaluation_spec={"validation_criteria": [], "minimum_plan_similarity": 0})
    evaluation = dict(symptom_hit=False, mechanism_hit=True, success=False, plan_similarity=.5,
                      evidence={"mechanism": "execution_bundle.json"}, reason="missing latency", unmatched_conditions=[])
    steps = iter([call("submit", payload={}), None, call("submit", payload=bp),
                  call("submit", payload=evaluation),
                  call("submit", payload=dict(failure_analysis="too few rows", changes=["increase data"],
                       evidence_references=["evaluation_result.json"], revised_blueprint=revised)),
                  call("submit", payload={**evaluation, "success": True, "symptom_hit": True}),
                  call("submit", payload=evaluation)])

    class Model:
        def bind_tools(self, tools):
            self.names = {t.name for t in tools}
            return self

        def invoke(self, messages):
            step = next(steps)
            if step is None:
                assert "error" in messages[-1].content
                raise ConnectionError("simulate interruption")
            if messages[1].content.startswith("submit_blueprint"):
                assert "inspect_schema" not in self.names
                assert {"benchbase_tpch", "benchbase_tpcc"} <= self.names
                if step.tool_calls[0]["args"]["payload"]:
                    assert "error" in messages[-1].content
            else:
                assert {"inspect_schema", "explain_sql", "read_artifact"} <= self.names
            if step.tool_calls[0]["args"]["payload"] == evaluation and len(events) == 5:
                assert "threshold" in messages[-1].content
                assert "too few rows" in messages[1].content
            return step

    controller = DirectController(SimpleNamespace(model=Model()), runtime)
    with pytest.raises(ConnectionError):
        controller.resume(root)
    result = controller.resume(root)
    assert result["reflections_used"] == 1 and result["outcome"] == "partial"
    assert events == ["prepare", "execute", "reset", "prepare", "execute"]
    assert read(root / "evaluation_spec.json") == read(root / "attempt_codex_2/evaluation_spec.json") == bp["evaluation_spec"]
    assert read(root / "agent_memory.json")[0]["analysis"] == "too few rows"
    assert controller.resume(root) == result
    assert len(events) == 5


def test_sequence_cardinality():
    import sqlite3
    query = ReproductionRuntime._generation_sql("SELECT COUNT(*),MAX(n) FROM {sequence:18000} AS seq", 1)
    with sqlite3.connect(":memory:") as conn:
        assert conn.execute(query).fetchone() == (18000, 18000)


@pytest.mark.parametrize("name,weight_count", [("tpcc", 5), ("tpch", 22)])
def test_benchbase_background_uses_one_timed_phase(monkeypatch, name, weight_count):
    from InputAnalysisAgent import benchbase
    monkeypatch.setattr(benchbase, "home", lambda: Path(__file__).resolve().parents[1] / ".tools/benchbase-main")
    config = SimpleNamespace(mysql_host="localhost", mysql_port=3306, mysql_user="example", mysql_password="test")
    spec = benchbase.profile(name, 2)
    doc = benchbase.configuration(config, "repro_example", spec, 90)
    assert doc.findtext("terminals") == "2"
    assert "/repro_example?" in doc.findtext("url")
    phases = doc.findall("works/work")
    assert len(phases) == 1 and phases[0].findtext("time") == "90"
    assert len(phases[0].findtext("weights").split(",")) == weight_count
