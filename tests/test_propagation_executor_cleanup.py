import unittest

from post_agent_support.config import RuntimeConfig
from post_agent_support.dag import build_task_dag
from post_agent_support.executor import Executor


class PropagationExecutorCleanupTests(unittest.TestCase):
    def test_deferred_cleanup_executes_task_cleanup_actions(self):
        calls = []
        executor = Executor(RuntimeConfig())
        executor._run_action = lambda kind, action, task_id: calls.append(action["command"][0]) or {"ok": True}
        dag = build_task_dag([{
            "task_id": "root",
            "actions": [{"kind": "raw_command", "command": ["inject"], "duration_sec": 1}],
            "cleanup_actions": [{"kind": "raw_command", "command": ["restore"], "duration_sec": 1}],
            "metadata": {"root_cause": "root"},
        }])

        trace = executor.execute(dag, max_duration_sec=1, cleanup=False)
        self.assertEqual(calls, ["inject"])
        self.assertEqual(trace.cleanup_status, "not_run")

        executor.cleanup(dag, trace)
        self.assertEqual(calls, ["inject", "restore"])
        self.assertEqual(trace.cleanup_status, "completed")

    def test_unknown_action_fails_task_instead_of_returning_error_payload(self):
        executor = Executor(RuntimeConfig())
        dag = build_task_dag([{
            "task_id": "bad",
            "actions": [{"kind": "not_an_action", "duration_sec": 1}],
            "metadata": {"root_cause": "root"},
        }])
        trace = executor.execute(dag, max_duration_sec=1)
        self.assertEqual(trace.tasks["bad"].status, "failed")
        self.assertIn("Unknown action kind", trace.tasks["bad"].errors[0])


if __name__ == "__main__":
    unittest.main()
