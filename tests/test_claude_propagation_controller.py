import json

import pytest

from InputAnalysisAgent.propagation_controller import PropagationController


def test_planning_probe_handles_database_not_created(tmp_path):
    (tmp_path / "input.json").write_text(json.dumps({"dba_description": "test post"}))

    class Runtime:
        def inspect(self, root, *, capabilities):
            assert root == tmp_path
            assert not capabilities
            raise RuntimeError(1049, "Unknown database")

    class Driver:
        def decide(self, prompt, directory, *, probe_kinds):
            if "has not been created yet" in prompt:
                return {"kind": "submit", "payload": {"fixture": True}}
            return {"kind": "inspect", "payload": {}}

    context = {
        "attempt_dir": str(tmp_path),
        "config": {"target_database": "repro_fixture"},
        "state": {"completed_phases": []},
    }
    controller = PropagationController(Driver(), Runtime())
    assert controller._decide(tmp_path, context, "submit_blueprint") == {"fixture": True}


def test_runtime_recommends_explain_after_preparation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from InputAnalysisAgent.codex_runtime import CodexRuntime

    runtime = CodexRuntime()
    state = SimpleNamespace(
        phase="preparation",
        completed_phases=["planning", "approval", "preparation"],
    )
    config = {"reproduction_mode": "propagation", "max_attempts": 4}
    context = (tmp_path, config, {"number": 1}, tmp_path, state)
    monkeypatch.setattr(runtime, "_context", lambda root: context)

    assert runtime.advance(tmp_path)["next_action"] == "explain"
    state.phase = "calibration"
    assert runtime.advance(tmp_path)["next_action"] == "submit_calibration"
    state.completed_phases.append("calibration")
    assert runtime.advance(tmp_path)["next_action"] == "submit_graph"


def test_graph_recovers_from_duplicate_probe(tmp_path):
    (tmp_path / "input.json").write_text('{"dba_description":"test post"}')
    (tmp_path / "inspection.json").write_text('{"schema":{"app_clients":{}}}')

    class Driver:
        def decide(self, prompt, directory, *, probe_kinds):
            assert "inspect" not in probe_kinds
            assert '"app_clients"' in prompt
            if "Return kind=submit now" in prompt:
                assert not probe_kinds
                return {"kind": "submit", "payload": {"fixture": True}}
            return {"kind": "inspect", "payload": {}}

    context = {
        "attempt_dir": str(tmp_path),
        "config": {"target_database": "repro_fixture"},
        "state": {"completed_phases": ["preparation"]},
    }
    assert PropagationController(Driver(), object())._decide(
        tmp_path, context, "submit_graph"
    ) == {"fixture": True}


@pytest.mark.parametrize("stage", [
    "submit_blueprint", "submit_calibration", "submit_graph",
    "submit_propagation_evaluation", "submit_evaluation", "submit_reflection",
])
def test_resume_repairs_invalid_decision_without_reexecution(tmp_path, monkeypatch, stage):
    class Runtime:
        done = False

        def status(self, root):
            return {
                "attempt_dir": str(root),
                "config": {"reproduction_mode": "propagation"},
                "state": {"status": "running"},
            }

        def advance(self, root):
            return {"next_action": "finished" if self.done else stage}

        def submit_evaluation(self, root, payload):
            if not isinstance(payload["evidence"], dict):
                raise ValueError("evaluation.evidence must be an object")
            self.done = True
            (root / "run_result.json").write_text('{"terminal":true}')

    runtime = Runtime()
    setattr(runtime, stage, runtime.submit_evaluation)
    controller = PropagationController(object(), runtime)
    bad = {"evidence": ["observed metric"]}

    def decide(root, context, action, correction):
        if correction is None:
            return bad
        assert correction == {
            "validation_error": "evaluation.evidence must be an object",
            "rejected_payload": bad,
        }
        return {"evidence": {"symptom": ["observed metric"]}}

    monkeypatch.setattr(controller, "_decide", decide)
    assert controller.resume(tmp_path)["terminal"]


def test_cli_timeout_retries_same_stage(tmp_path, monkeypatch):
    from InputAnalysisAgent.claude_driver import ClaudeDriver

    calls = []

    def turn(prompt, root, directory, action, session):
        calls.append(action)
        if len(calls) == 1:
            raise TimeoutError("API timed out")
        return {"kind": "submit", "payload": {}}

    driver = ClaudeDriver("fake", retries=1)
    monkeypatch.setattr(driver, "_turn", turn)
    monkeypatch.setattr("InputAnalysisAgent.claude_driver.time.sleep", lambda _: None)
    directory = tmp_path / "attempt" / "claude_decisions" / "submit_graph_123"
    assert driver.decide("test", directory)["kind"] == "submit"
    assert calls == ["submit_graph", "submit_graph"]
    assert (directory / "timeout.txt").is_file()


def test_reading_runtime_status_does_not_refresh_timestamp(tmp_path):
    from InputAnalysisAgent.codex_runtime import CodexRuntime

    runtime = CodexRuntime()
    run = runtime.create("post", str(tmp_path), reproduction_mode="propagation")
    root = run["run_dir"]
    assert runtime.status(root) == runtime.status(root)
