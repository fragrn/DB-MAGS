import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from InputAnalysisAgent.codex_runtime import CodexRuntime
from InputAnalysisAgent.hitl import RunState, load_state, save_state, write_json
from InputAnalysisAgent.runtime import ReproductionRuntime
from post_agent_support.config import RuntimeConfig


class CodexExecutionFailureReflectionTests(unittest.TestCase):
    def _make_run(self, root: Path, *, phase: str) -> tuple[CodexRuntime, Path]:
        attempt = root / "attempt_codex_1"
        attempt.mkdir(parents=True)
        write_json(root / "codex_config.json", {"max_attempts": 2})
        write_json(root / "current_attempt.json", {"number": 1, "directory": attempt.name})
        write_json(attempt / "blueprint.json", {})
        save_state(attempt, RunState(
            run_id="run-1", status="running", phase=phase, interaction="checkpoint"
        ))
        return CodexRuntime(ReproductionRuntime(RuntimeConfig())), attempt

    def test_executor_task_failure_enters_formal_reflection_not_technical_retry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runtime, attempt = self._make_run(root, phase="execution")
            write_json(attempt / "propagation_execution_result.json", {
                "execution_trace": {
                    "tasks": {"inject": {"status": "failed"}},
                    "cleanup_errors": [],
                },
                "cleanup_errors": [],
            })
            with patch("InputAnalysisAgent.codex_runtime.ReproductionBlueprint.from_dict", return_value=object()):
                with self.assertRaisesRegex(RuntimeError, "propagation task execution"):
                    runtime._perform(
                        root, "execution", "execution_bundle.json",
                        lambda _blueprint: (_ for _ in ()).throw(
                            RuntimeError("propagation task execution or cleanup failed: task inject failed")
                        ),
                    )

            state = json.loads((attempt / "state.json").read_text())
            failure = json.loads((attempt / "failure.json").read_text())
            self.assertEqual(state["phase"], "reflection_required")
            self.assertEqual(state["status"], "running")
            self.assertEqual(failure["failure_class"], "experiment_execution")
            self.assertFalse((attempt / "technical_failure.json").exists())
            self.assertFalse(json.loads((root / "run_result.json").read_text())["terminal"])

    def test_preparation_error_remains_technical_retry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runtime, attempt = self._make_run(root, phase="preparation")
            with patch("InputAnalysisAgent.codex_runtime.ReproductionBlueprint.from_dict", return_value=object()):
                with self.assertRaisesRegex(RuntimeError, "database unavailable"):
                    runtime._perform(
                        root, "preparation", "preparation_result.json",
                        lambda _blueprint: (_ for _ in ()).throw(RuntimeError("database unavailable")),
                    )

            state = json.loads((attempt / "state.json").read_text())
            failure = json.loads((attempt / "technical_failure.json").read_text())
            self.assertEqual(state["status"], "failed")
            self.assertEqual(failure["failure_class"], "technical")

    def test_reflection_drops_reused_assigned_database_before_new_attempt(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = CodexRuntime()
            created = runtime.create("post", temp, reproduction_mode="propagation", max_reflections=1)
            root = Path(created["run_dir"])
            attempt = Path(created["attempt_dir"])
            state = load_state(attempt)
            state.phase = "reflection_required"
            state.completed_phases = ["planning", "approval", "preparation", "calibration", "graph", "execution", "propagation_evaluation", "evaluation"]
            save_state(attempt, state)
            (attempt / "evidence.json").write_text("{}")
            target_database = created["config"]["target_database"]
            blueprint_data = {"task_specs": [], "data_spec": {"database": target_database},
                              "experiment_request": {"target_database": target_database}}
            blueprint = SimpleNamespace(
                data_spec=SimpleNamespace(database=target_database),
                experiment_request={"target_database": target_database},
                task_specs=[],
                to_dict=lambda: blueprint_data,
            )
            events = []
            runtime.runtime._drop_assigned_database = lambda database: events.append(("drop", database))
            runtime.runtime._validate_blueprint_safety = lambda *_args, **_kwargs: None
            with patch("InputAnalysisAgent.codex_runtime.ReproductionBlueprint.from_dict", return_value=blueprint), \
                 patch.object(runtime, "submit_blueprint", side_effect=lambda *_args: events.append(("submit", "blueprint"))):
                result = runtime.submit_reflection(root, {
                    "failure_analysis": "Increase the bounded parallelism.",
                    "evidence_references": ["evidence.json"],
                    "changes": ["Increase the writer count."],
                    "revised_blueprint": blueprint_data,
                })

            self.assertEqual(events, [("drop", target_database), ("submit", "blueprint")])
            self.assertEqual(result["attempt"], 2)


if __name__ == "__main__":
    unittest.main()
