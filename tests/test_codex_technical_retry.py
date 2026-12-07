import tempfile
import unittest
from pathlib import Path

from InputAnalysisAgent.codex_runtime import CodexRuntime
from InputAnalysisAgent.hitl import load_state, save_state, write_json


class CodexTechnicalRetryTests(unittest.TestCase):
    def test_technical_retry_archives_and_does_not_consume_reflection(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = CodexRuntime()
            run = runtime.create("post", tmp, reproduction_mode="propagation", max_reflections=1)
            root = Path(run["run_dir"])
            attempt = Path(run["attempt_dir"])
            state = load_state(attempt)
            state.phase = "execution"
            state.status = "failed"
            state.completed_phases = ["planning", "approval", "preparation", "calibration", "graph"]
            save_state(attempt, state)
            write_json(attempt / "technical_failure.json", {"phase": "execution", "error": "test"})
            (attempt / "metrics_timeline.jsonl").write_text('{"record_type":"sample"}\n')
            runtime.runtime._drop_assigned_database = lambda database: self.assertTrue(database.startswith("repro_"))

            result = runtime.retry_technical(root, "fixed deterministic executor bug")

            self.assertEqual(result["attempt"], 1)
            self.assertEqual(result["config"]["max_reflections"], 1)
            self.assertEqual(result["state"]["completed_phases"], ["planning", "approval"])
            archive = root / "technical_retries/attempt_1_retry_1"
            self.assertTrue((archive / "metrics_timeline.jsonl").is_file())
            self.assertFalse((attempt / "metrics_timeline.jsonl").exists())
            self.assertEqual(result["state"]["status"], "running")


if __name__ == "__main__":
    unittest.main()
