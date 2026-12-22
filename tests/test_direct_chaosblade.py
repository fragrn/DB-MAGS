import json
from unittest.mock import Mock

import pytest

from post_agent_support import chaosblade
from post_agent_support.config import RuntimeConfig
from post_agent_support.executor import Executor
from InputAnalysisAgent.schemas import _validate_action


def test_planning_never_injects_and_returns_valid_actions(tmp_path, monkeypatch):
    pytest.importorskip("langgraph.checkpoint.sqlite")
    from InputAnalysisAgent.direct_agent import experiment_tools
    from InputAnalysisAgent.codex_runtime import CodexRuntime
    runtime = CodexRuntime()
    runtime.runtime.config.chaosblade_path = __file__
    run = runtime.create("host load", tmp_path, driver="langchain")
    monkeypatch.setattr(chaosblade, "invoke", Mock(side_effect=AssertionError))
    tools = experiment_tools(runtime, tmp_path / run["state"]["run_id"], "submit_blueprint")
    for name in ("cpu", "memory", "io"):
        spec = tools["chaosblade_" + name].invoke({"duration_sec": 2})
        _validate_action(spec, "test")
        assert spec["resource_type"] == name
    with pytest.raises(ValueError, match="generation_sql"):
        tools["submit"].invoke({"payload": {"task_specs": [{"sql": "SELECT * FROM {sequence:200}"}]}})
    assert "chaosblade_cpu" not in experiment_tools(runtime, tmp_path / run["state"]["run_id"], "submit_evaluation")


def test_native_uid_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(chaosblade.platform, "system", lambda: "Linux")
    invoke = Mock(side_effect=["native-id", {}, {"Status": "Destroyed"}])
    monkeypatch.setattr(chaosblade, "invoke", invoke)
    monkeypatch.setattr("post_agent_support.executor.time.sleep", lambda seconds: None)
    executor = Executor(RuntimeConfig(chaosblade_path="blade"), str(tmp_path))
    record = executor._run_chaosblade(chaosblade.action("cpu", 2, cpu_percent=35), "pressure")
    assert record["status"] == "Destroyed"
    assert invoke.call_args_list[1].args == ("blade", "destroy", "native-id")
    assert not executor._chaosblade_uids
    assert json.loads(next(tmp_path.rglob("injection.json")).read_text()) == record


def test_rejected_creation_is_a_task_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(chaosblade.subprocess, "run", lambda *a, **kw: Mock(
        returncode=0, stdout='{"success":false,"error":"no worker"}'))
    executor = Executor(RuntimeConfig(), str(tmp_path))
    trace = executor.execute({"tasks": {"a": {"actions": [chaosblade.action("memory", 2)]}}})
    assert trace.tasks["a"].status == "failed"


def test_mac_worker_failure_is_not_reported_as_blade_success(tmp_path, monkeypatch):
    monkeypatch.setattr(chaosblade.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(chaosblade, "invoke", Mock(side_effect=["native-id", {}, {"Status": "Destroyed"}]))
    monkeypatch.setattr(chaosblade, "mac_worker_error", lambda *a: "unsupported")
    monkeypatch.setattr(chaosblade, "local_pressure", lambda *a: [{"cpu_seconds": .4}])
    executor = Executor(RuntimeConfig(), str(tmp_path))
    record = executor._run_chaosblade(chaosblade.action("cpu", 2), "pressure")
    assert record["backend"] == "local_pressure" and record["fallback_reason"] == "unsupported"
