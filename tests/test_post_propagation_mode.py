import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from InputAnalysisAgent.codex_runtime import CodexRuntime
from InputAnalysisAgent.hitl import load_state, save_state, write_json
from InputAnalysisAgent.propagation_adapter import validate_spec, validate_injections, evaluate_observations


class PropagationModeTests(unittest.TestCase):
    def spec(self):
        return validate_spec({"graph": {"graph_id": "g", "nodes": [{"node_id": "root"}, {"node_id": "symptom"}],
            "edges": [{"source": "root", "target": "symptom", "mechanism": "test mechanism",
                       "provenance": "agent_inference", "confidence": 0.5}]},
            "active_injection_nodes": ["root"],
            "observation_spec": {"root": "observe root", "symptom": "observe symptom"},
            "phase_windows": {"warmup_seconds": 0, "baseline_seconds": 1,
                "injection_seconds": 1, "recovery_seconds": 0, "sample_interval_seconds": 1}})

    def test_modes_and_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = CodexRuntime()
            for mode in ("direct", "propagation"):
                run = runtime.create("post", tmp, reproduction_mode=mode, max_reflections=1)
                self.assertEqual(run["config"]["reproduction_mode"], mode)
                self.assertEqual(run["config"]["max_attempts"], 2)
            with self.assertRaises(ValueError):
                runtime.create("post", tmp, reproduction_mode="unknown")

    def test_graph_and_injection_validation(self):
        spec = self.spec()
        validate_injections({"task_specs": [{"metadata": {"root_cause": "root"}}]}, spec)
        with self.assertRaises(ValueError):
            validate_injections({"task_specs": [{"metadata": {"root_cause": "symptom"}}]}, spec)
        spec["graph"]["edges"].append({"source": "symptom", "target": "root", "mechanism": "cycle", "provenance": "test", "confidence": 1})
        with self.assertRaises(ValueError):
            validate_spec(spec)

    def test_runtime_graph_gate_and_freeze(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = CodexRuntime()
            run = runtime.create("post", tmp, reproduction_mode="propagation", max_reflections=1)
            root, attempt = Path(run["run_dir"]), Path(run["attempt_dir"])
            state = load_state(attempt)
            state.completed_phases = ["planning", "approval", "preparation", "calibration"]
            state.phase = "calibration"
            save_state(attempt, state)
            write_json(attempt / "blueprint.json", {"task_specs": [{"metadata": {"root_cause": "root"}}]})
            self.assertEqual(runtime.advance(root)["next_action"], "submit_graph")
            with self.assertRaisesRegex(ValueError, "complete graph"):
                runtime.execute(root)
            runtime.submit_graph(root, self.spec())
            self.assertEqual(runtime.advance(root)["next_action"], "execute")
            with self.assertRaisesRegex(ValueError, "frozen"):
                runtime.submit_graph(root, self.spec())
            state = load_state(attempt)
            state.completed_phases.append("execution")
            save_state(attempt, state)
            self.assertEqual(runtime.advance(root)["next_action"], "submit_propagation_evaluation")
            runtime.submit_propagation_evaluation(root, {"observations": []})
            self.assertEqual(runtime.advance(root)["next_action"], "submit_evaluation")

    def test_observations_and_missing_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            attempt = Path(tmp)
            (attempt / "execution.json").write_text('{}')
            entries = [{"observation": {"node_id": n, "hit": True, "timestamp_sec": t},
                        "evidence_references": ["execution.json"]} for n, t in [("root", 1), ("symptom", 2)]]
            self.assertTrue(evaluate_observations(self.spec(), {"observations": entries}, attempt)["success"])
            result = evaluate_observations(self.spec(), {"observations": entries[:1]}, attempt)
            self.assertFalse(result["success"])
            self.assertEqual(result["missing_evidence"], ["symptom"])
            entries[0]["evidence_references"] = ["../missing.json"]
            with self.assertRaises(ValueError):
                evaluate_observations(self.spec(), {"observations": entries}, attempt)

    def test_runtime_executes_only_root_task_and_writes_phase_timeline(self):
        class Provider:
            def collect(self):
                return {"qps": 12.0}

        runtime = CodexRuntime()
        @contextmanager
        def workload(_blueprint):
            yield {"enabled": True, "status": lambda: {"running": True, "errors": []}}
        runtime.runtime._background_workload = workload
        blueprint = SimpleNamespace(
            task_specs=[
                {"task_id": "inject", "metadata": {"root_cause": "root"},
                 "actions": [{"kind": "raw_command", "command": ["inject"], "duration_sec": 0.01}],
                 "cleanup_actions": [{"kind": "raw_command", "command": ["restore"], "duration_sec": 0.01}]},
                {"task_id": "downstream", "metadata": {"root_cause": "symptom"},
                 "actions": [{"kind": "raw_command", "command": ["must-not-run"], "duration_sec": 0.01}]},
            ],
            dependencies=[],
            workload_spec={"enabled": True, "method": "sql", "queries": ["SELECT 1"]},
            experiment_request={"max_duration_sec": 1},
            data_spec=SimpleNamespace(database="repro_test"),
            incident_spec=SimpleNamespace(dbms="mysql"),
        )
        spec = {
            "active_injection_nodes": ["root"],
            "phase_windows": {"warmup_seconds": 0.01, "baseline_seconds": 0.03,
                "injection_seconds": 0.04, "recovery_seconds": 0.03,
                "sample_interval_seconds": 0.005},
        }
        with tempfile.TemporaryDirectory() as tmp, \
             patch("db_repro_agent.tools.database.mysql.MySQLAdapter", return_value=object()), \
             patch("db_repro_agent.metrics.mysql_metrics.MySQLMetricsProvider", return_value=Provider()), \
             patch("db_repro_agent.metrics.system_metrics.SystemMetricsProvider", return_value=Provider()), \
             patch("InputAnalysisAgent.runtime.agent_tools.check_safety", return_value={"approved": True, "reasons": []}), \
             patch("post_agent_support.executor.Executor._run_action", return_value={"ok": True}) as run_action:
            result = runtime.runtime._execute_propagation(blueprint, Path(tmp), spec)

            self.assertEqual(result["active_task_ids"], ["inject"])
            self.assertTrue((Path(tmp) / "metrics_timeline.jsonl").is_file())
            self.assertTrue((Path(tmp) / "metrics_snapshots.json").is_file())
            self.assertGreater(result["phase_sample_counts"]["baseline"], 0)
            self.assertGreater(result["phase_sample_counts"]["recovery"], 0)
            markers = result["timeline_markers"]
            names = [marker["name"] for marker in markers]
            self.assertLess(names.index("injection_start"), names.index("anomaly_cleanup_start"))
            self.assertLess(names.index("anomaly_cleanup_start"), names.index("recovery_start"))
            self.assertEqual([call.args[1]["command"][0] for call in run_action.call_args_list], ["inject", "restore"])
