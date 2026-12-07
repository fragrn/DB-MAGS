import unittest

from db_repro_agent.models.action import ActionResult, BenchBaseAction, SQLAction
from db_repro_agent.models.anomaly_graph import AnomalyEdge, AnomalyGraph, AnomalyNode
from db_repro_agent.models.common import ResultStatus
from db_repro_agent.reproduction.propagation_runner import (
    PropagationReproductionRequest,
    PropagationRunner,
)
from db_repro_agent.evaluation.node_evaluator import NodeObservation


def _action_result(action, status="succeeded", success=True):
    return ActionResult(
        action_id=action.action_id,
        action_type=action.type,
        success=success,
        status=status,
        started_at="2026-01-01T00:00:00Z",
        finished_at="2026-01-01T00:00:00Z",
        duration_ms=0,
    )


class FakeSampler:
    def __init__(self, events):
        self.events = events
        self.running = False
        self.timeline = None

    def start(self, timeline, *, phase):
        self.events.append("sampler_start")
        self.running = True
        self.timeline = timeline

    def set_phase(self, phase, *, name=None, metadata=None):
        self.events.append(f"phase:{phase.value}")
        self.timeline.mark(phase, name=name, metadata=metadata)

    def stop(self):
        self.events.append("sampler_stop")
        self.running = False


class FakeBenchBase:
    def __init__(self, events):
        self.events = events
        self.alive = False

    def start(self, action):
        self.events.append("workload_start")
        self.alive = True
        return _action_result(action, "started")

    def is_alive(self):
        return self.alive

    def cleanup(self, action):
        self.events.append("workload_cleanup")
        self.alive = False
        return _action_result(action, "cleaned")


class FakeDispatcher:
    def __init__(self, events):
        self.events = events
        self.benchbase = FakeBenchBase(events)

    def start(self, action):
        self.events.append("anomaly_start")
        return _action_result(action, "started")

    def execute(self, action):
        self.events.append("anomaly_execute")
        return _action_result(action)

    def cleanup(self, action):
        self.events.append("anomaly_cleanup")
        return _action_result(action, "cleaned")


class PropagationRunnerTests(unittest.TestCase):
    def test_cleanup_precedes_recovery_and_workload_stops_after_recovery(self):
        events = []
        graph = AnomalyGraph(
            graph_id="g",
            nodes=[AnomalyNode(node_id="root"), AnomalyNode(node_id="symptom")],
            edges=[AnomalyEdge(source="root", target="symptom", mechanism="observed", provenance="post", confidence=0.8)],
            root_nodes=["root"],
        )
        root_action = SQLAction(
            action_id="inject",
            target_node="root",
            database="repro_test",
            sql="SELECT 1",
        )
        background = BenchBaseAction(
            action_id="workload",
            target_node="root",
            benchmark="tpcc",
            database="repro_test",
            terminals=1,
            duration_sec=1,
            config_path="config.xml",
            jar_path="benchbase.jar",
            results_dir="results",
        )
        runner = PropagationRunner(
            dispatcher=FakeDispatcher(events),
            sampler=FakeSampler(events),
        )
        result = runner.run(
            PropagationReproductionRequest(
                incident_id="test",
                graph=graph,
                root_action=root_action,
                background_workload=background,
                warmup_seconds=0,
                baseline_seconds=0,
                observe_seconds=0,
                recovery_seconds=0,
            ),
            observations=[
                NodeObservation(node_id="root", hit=True, timestamp_sec=0),
                NodeObservation(node_id="symptom", hit=True, timestamp_sec=0),
            ],
        )
        self.assertLess(events.index("anomaly_cleanup"), events.index("phase:recovery"))
        self.assertLess(events.index("phase:recovery"), events.index("sampler_stop"))
        self.assertLess(events.index("sampler_stop"), events.index("workload_cleanup"))
        self.assertEqual(result.cleanup_errors, [])
        self.assertEqual(result.status, ResultStatus.EXPERIMENT_SUCCESS)
        self.assertTrue(result.timeline_records)


if __name__ == "__main__":
    unittest.main()
