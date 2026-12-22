"""Resumable runtime for reproducing anomalies described by DBA posts."""

from __future__ import annotations

import ast
import json
import re
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from post_agent_support import tools as agent_tools
from post_agent_support.config import RuntimeConfig

from InputAnalysisAgent.hitl import (
    HumanDecision,
    HumanGateRequired,
    RunState,
    apply_controlled_patch,
    gate_reasons,
    load_state,
    record_decision,
    save_state,
    write_gate,
    write_json,
)
from InputAnalysisAgent.db_adapters import PostgresAdapter, SqlServerAdapter, normalize_dbms, supported_execution_dbms
from InputAnalysisAgent.react import (
    ReproductionPlanningError,
    calibrate_reproduction,
    canonicalize_blueprint_payload,
    evaluate_reproduction,
    plan_reproduction,
)
from InputAnalysisAgent.schemas import ReproductionBlueprint
from InputAnalysisAgent.schemas import ReproductionEvaluation
from InputAnalysisAgent.slowlog import SlowLogProbe, evaluate_slow_log_evidence, is_slow_log_reproduction


PHASES = ("planning", "approval", "preparation", "calibration", "execution", "evaluation", "completed")
_UNSAFE_SETUP_SQL = (
    re.compile(r"\bDROP\s+(DATABASE|TABLE)\b", re.I),
    re.compile(r"\bTRUNCATE\b", re.I),
    re.compile(r"\bLOAD\s+DATA\s+(LOCAL\s+)?INFILE\b", re.I),
    re.compile(r"\bSET\s+GLOBAL\b", re.I),
    re.compile(r"\bSHUTDOWN\b", re.I),
)


class ReproductionRuntime:
    def __init__(self, config: RuntimeConfig | None = None):
        self.config = config or RuntimeConfig.from_env()

    def run(
        self,
        post: str,
        *,
        metadata: dict[str, Any] | None = None,
        output_root: str = "InputAnalysisExperiment_runs",
        interaction: str = "checkpoint",
    ) -> dict[str, Any]:
        if interaction not in {"interactive", "checkpoint"}:
            raise ValueError("interaction must be interactive or checkpoint")
        run_id = time.strftime("%Y%m%d-%H%M%S") + "_" + uuid.uuid4().hex[:8]
        run_dir = Path(output_root) / run_id
        run_dir.mkdir(parents=True, exist_ok=False)
        write_json(run_dir / "input.json", {"dba_description": post, "metadata": metadata or {}})
        state = RunState(run_id=run_id, status="running", phase="planning", interaction=interaction)
        save_state(run_dir, state)
        return self._continue(run_dir, state)

    def resume(self, run_dir: str | Path, decision: HumanDecision) -> dict[str, Any]:
        run_dir = Path(run_dir)
        state = load_state(run_dir)
        gate_phase = state.phase
        decision.validate()
        if decision.decision == "retry":
            if state.status != "failed":
                raise ValueError(f"retry requires a failed run: status={state.status}")
            state.status = "running"
            state.last_error = ""
            state.pending_gate = None
            save_state(run_dir, state)
            record_decision(run_dir, decision)
            candidate_path = run_dir / "candidate_blueprint.json"
            if state.phase == "planning" and candidate_path.exists():
                try:
                    candidate, changes = canonicalize_blueprint_payload(self._read_json(candidate_path))
                    blueprint = ReproductionBlueprint.from_dict(candidate)
                    self._validate_blueprint_safety(blueprint)
                    self._write_blueprint_artifacts(run_dir, blueprint)
                    trace_path = run_dir / "react_trace.json"
                    trace = json.loads(trace_path.read_text()) if trace_path.exists() else []
                    if not isinstance(trace, list):
                        trace = []
                    trace.append({
                        "step": "resume_retry",
                        "event": "reused_candidate_blueprint",
                        "changes": changes,
                    })
                    write_json(trace_path, trace)
                    state.artifacts["blueprint"] = "blueprint.json"
                    self._complete_phase(run_dir, state, "planning")
                    return self._continue(run_dir, state)
                except Exception as exc:
                    write_json(run_dir / "candidate_reuse_failure.json", {
                        "error": str(exc),
                        "exception_type": type(exc).__name__,
                        "timestamp": time.time(),
                    })
            return self._continue(run_dir, state)
        if state.status != "waiting_human":
            raise ValueError(f"run is not waiting for human input: status={state.status}")
        record_decision(run_dir, decision)
        blueprint_data = self._read_json(run_dir / "blueprint.json")
        if decision.decision == "reject":
            state.status = "rejected"
            state.phase = "approval"
            state.pending_gate = None
            save_state(run_dir, state)
            return {"run_id": state.run_id, "run_dir": str(run_dir), "status": "rejected"}
        if decision.decision == "revise":
            blueprint_data = apply_controlled_patch(blueprint_data, decision.patch or {})
            blueprint = ReproductionBlueprint.from_dict(blueprint_data)
            self._validate_blueprint_safety(blueprint)
            self._write_blueprint_artifacts(run_dir, blueprint)
            self._reset_after_human_revision(state, gate_phase)
            state.phase = "approval"
            state.status = "running"
            state.pending_gate = None
            save_state(run_dir, state)
            reasons = gate_reasons(
                blueprint.to_dict(),
                state.evaluation_failed_rounds,
                calibration_failed_rounds=state.calibration_failed_rounds,
            )
            if reasons:
                return self._request_human(run_dir, state, reasons, "Review the revised reproduction blueprint")
        elif decision.decision == "feedback":
            input_data = self._read_json(run_dir / "input.json")
            try:
                blueprint, trace = plan_reproduction(
                    str(input_data["dba_description"]),
                    metadata=input_data.get("metadata") or {},
                    config=self.config,
                    feedback=decision.feedback,
                    previous_blueprint=blueprint_data,
                )
            except ReproductionPlanningError as exc:
                self._write_planner_failure(run_dir, state, exc, stage="feedback_replanning")
                state.status = "failed"
                state.last_error = str(exc)
                save_state(run_dir, state)
                raise
            self._validate_blueprint_safety(blueprint)
            self._write_blueprint_artifacts(run_dir, blueprint)
            write_json(run_dir / "react_trace_feedback.json", trace)
            self._reset_after_human_revision(state, gate_phase)
            state.phase = "approval"
            state.status = "running"
            state.pending_gate = None
            save_state(run_dir, state)
            reasons = gate_reasons(
                blueprint.to_dict(),
                state.evaluation_failed_rounds,
                calibration_failed_rounds=state.calibration_failed_rounds,
            )
            if reasons:
                return self._request_human(run_dir, state, reasons, "Review the blueprint regenerated from human feedback")
        else:
            if gate_phase == "calibration":
                self._approve_calibration_override(run_dir, state)
                return self._continue(run_dir, state, human_approved=True)
            state.phase = "approval"
            state.status = "running"
            state.pending_gate = None
            save_state(run_dir, state)
        self._complete_phase(run_dir, state, "approval")
        return self._continue(run_dir, state, human_approved=True)

    def _continue(self, run_dir: Path, state: RunState, *, human_approved: bool = False) -> dict[str, Any]:
        try:
            input_data = self._read_json(run_dir / "input.json")
            if "planning" not in state.completed_phases:
                try:
                    blueprint, trace = plan_reproduction(
                        str(input_data["dba_description"]),
                        metadata=input_data.get("metadata") or {},
                        config=self.config,
                    )
                except ReproductionPlanningError as exc:
                    self._write_planner_failure(run_dir, state, exc, stage="initial_planning")
                    raise
                write_json(run_dir / "candidate_blueprint.json", blueprint.to_dict())
                write_json(run_dir / "react_trace.json", trace)
                self._validate_blueprint_safety(blueprint)
                self._write_blueprint_artifacts(run_dir, blueprint)
                write_json(run_dir / "react_trace.json", trace)
                state.artifacts.update({
                    "blueprint": "blueprint.json",
                    "incident_spec": "incident_spec.json",
                    "feasibility": "feasibility.json",
                    "environment_spec": "environment_spec.json",
                    "data_spec": "data_spec.json",
                    "workload_spec": "workload_spec.json",
                    "evaluation_spec": "evaluation_spec.json",
                    "experiment_request": "experiment_request.json",
                    "task_specs": "generated_task_specs.json",
                    "react_trace": "react_trace.json",
                })
                self._complete_phase(run_dir, state, "planning")
            else:
                blueprint = ReproductionBlueprint.from_dict(self._read_json(run_dir / "blueprint.json"))

            if not human_approved and "approval" not in state.completed_phases:
                reasons = gate_reasons(
                    blueprint.to_dict(),
                    state.evaluation_failed_rounds,
                    calibration_failed_rounds=state.calibration_failed_rounds,
                )
                if reasons:
                    state.phase = "approval"
                    save_state(run_dir, state)
                    return self._request_human(run_dir, state, reasons, "Human review required before environment mutation")
                self._complete_phase(run_dir, state, "approval")

            if blueprint.feasibility.level == "blocked":
                raise RuntimeError(
                    "Reproduction is blocked by missing capabilities: "
                    + "; ".join(blueprint.feasibility.missing_capabilities)
                )
            dbms = normalize_dbms(blueprint.incident_spec.dbms)
            if dbms not in supported_execution_dbms():
                raise RuntimeError(f"No execution adapter for DBMS: {blueprint.incident_spec.dbms}")

            if "preparation" not in state.completed_phases:
                state.phase = "preparation"
                save_state(run_dir, state)
                prep = self._prepare_database(blueprint)
                write_json(run_dir / "preparation_result.json", prep)
                state.artifacts["preparation"] = "preparation_result.json"
                self._complete_phase(run_dir, state, "preparation")

            if "calibration" not in state.completed_phases:
                state.phase = "calibration"
                save_state(run_dir, state)
                blueprint, calibration = self._calibrate(run_dir, state, input_data, blueprint)
                write_json(run_dir / "calibration_result.json", calibration)
                self._write_blueprint_artifacts(run_dir, blueprint)
                state.artifacts["calibration"] = "calibration_result.json"
                if not calibration.get("matched"):
                    state.calibration_failed_rounds = max(state.calibration_failed_rounds, 1)
                    save_state(run_dir, state)
                    reasons = gate_reasons(
                        blueprint.to_dict(),
                        state.evaluation_failed_rounds,
                        calibration_failed_rounds=state.calibration_failed_rounds,
                    )
                    if calibration.get("status") == "weak_match":
                        reasons = list(dict.fromkeys([*reasons, "calibration_weak_match"]))
                        summary = "Calibration found a weak match; DBA judgment is required"
                    elif calibration.get("status") == "rejected_by_llm":
                        reasons = list(dict.fromkeys([*reasons, "calibration_rejected_by_llm"]))
                        summary = "Calibration was rejected by the LLM; DBA judgment is required"
                    else:
                        summary = "Calibration requires DBA judgment"
                    return self._request_human(
                        run_dir,
                        state,
                        reasons,
                        summary,
                        details={
                            "calibration": {
                                "status": calibration.get("status"),
                                "decision": calibration.get("decision"),
                                "concerns": calibration.get("concerns") or [],
                                "recommended_changes": calibration.get("recommended_changes") or [],
                            }
                        },
                    )
                self._complete_phase(run_dir, state, "calibration")

            if "execution" not in state.completed_phases:
                state.phase = "execution"
                save_state(run_dir, state)
                execution = self._execute(blueprint, run_dir)
                write_json(run_dir / "execution_bundle.json", execution)
                state.artifacts["execution"] = "execution_bundle.json"
                self._complete_phase(run_dir, state, "execution")
            else:
                execution = self._read_json(run_dir / "execution_bundle.json")

            if "evaluation" not in state.completed_phases:
                state.phase = "evaluation"
                save_state(run_dir, state)
                evaluation = self._evaluate(blueprint, execution)
                write_json(run_dir / "evaluation_result.json", evaluation.to_dict())
                state.artifacts["evaluation"] = "evaluation_result.json"
                if not evaluation.success:
                    state.evaluation_failed_rounds += 1
                    state.failed_rounds = state.evaluation_failed_rounds
                    save_state(run_dir, state)
                    if state.evaluation_failed_rounds >= 2:
                        return self._request_human(
                            run_dir,
                            state,
                            gate_reasons(blueprint.to_dict(), state.evaluation_failed_rounds),
                            "Reproduction failed twice; review evidence and adjust the design",
                        )
                    try:
                        revised, trace = plan_reproduction(
                            str(input_data["dba_description"]),
                            metadata=input_data.get("metadata") or {},
                            config=self.config,
                            previous_blueprint=blueprint.to_dict(),
                            observations={"execution": execution, "evaluation": evaluation.to_dict()},
                        )
                    except ReproductionPlanningError as exc:
                        self._write_planner_failure(run_dir, state, exc, stage="execution_reflection")
                        raise
                    self._validate_blueprint_safety(revised)
                    write_json(run_dir / f"blueprint_reflection_round_{state.evaluation_failed_rounds + 1}.json", revised.to_dict())
                    write_json(run_dir / f"react_trace_reflection_round_{state.evaluation_failed_rounds + 1}.json", trace)
                    self._write_blueprint_artifacts(run_dir, revised)
                    revised_gate_reasons = gate_reasons(revised.to_dict(), state.evaluation_failed_rounds)
                    if revised_gate_reasons:
                        return self._request_human(
                            run_dir,
                            state,
                            revised_gate_reasons,
                            "Review the reproduction plan revised after a failed execution",
                        )
                    for phase in ("preparation", "calibration", "execution", "evaluation"):
                        if phase in state.completed_phases:
                            state.completed_phases.remove(phase)
                    state.phase = "preparation"
                    save_state(run_dir, state)
                    return self._continue(run_dir, state, human_approved=True)
                self._complete_phase(run_dir, state, "evaluation")
            else:
                evaluation = None

            state.status = "completed"
            state.phase = "completed"
            report = {
                "run_id": state.run_id,
                "reproduction_level": blueprint.feasibility.level,
                "original_data_available": False,
                "evaluation": evaluation.to_dict() if evaluation else self._read_json(run_dir / "evaluation_result.json"),
                "unmatched_conditions": blueprint.feasibility.unmatched_conditions,
                "decision_history": "decision_history.jsonl",
            }
            write_json(run_dir / "reproduction_report.json", report)
            state.artifacts["report"] = "reproduction_report.json"
            self._complete_phase(run_dir, state, "completed")
            return {
                "run_id": state.run_id,
                "run_dir": str(run_dir),
                "status": "completed",
                "evaluation": evaluation.to_dict() if evaluation else self._read_json(run_dir / "evaluation_result.json"),
            }
        except HumanGateRequired:
            raise
        except Exception as exc:
            state.status = "failed"
            state.last_error = str(exc)
            save_state(run_dir, state)
            write_json(run_dir / "failure.json", {
                "phase": state.phase,
                "error": str(exc),
                "exception_type": type(exc).__name__,
                "traceback": traceback.format_exc(),
                "timestamp": time.time(),
            })
            raise

    def _approve_calibration_override(self, run_dir: Path, state: RunState) -> None:
        calibration_path = run_dir / "calibration_result.json"
        if not calibration_path.exists():
            raise ValueError("calibration approval requires calibration_result.json")
        calibration = self._read_json(calibration_path)
        observed_matched = bool(calibration.get("matched"))
        override = {
            "status": "approved_by_human",
            "phase": "calibration",
            "observed_matched": observed_matched,
            "effective_matched": True,
            "calibration_failed_rounds": state.calibration_failed_rounds,
            "timestamp": time.time(),
        }
        write_json(run_dir / "calibration_override.json", override)
        calibration.update({
            "status": "overridden",
            "observed_matched": observed_matched,
            "matched": True,
            "overridden": True,
        })
        write_json(calibration_path, calibration)
        state.artifacts["calibration_override"] = "calibration_override.json"
        state.pending_gate = None
        self._complete_phase(run_dir, state, "calibration")

    @staticmethod
    def _reset_after_human_revision(state: RunState, gate_phase: str) -> None:
        if gate_phase not in {"calibration", "execution", "evaluation"}:
            return
        for phase in ("preparation", "calibration", "execution", "evaluation", "completed"):
            if phase in state.completed_phases:
                state.completed_phases.remove(phase)
        state.calibration_failed_rounds = 0
        if gate_phase in {"execution", "evaluation"}:
            state.evaluation_failed_rounds = 0
            state.failed_rounds = 0

    def _request_human(
        self,
        run_dir: Path,
        state: RunState,
        reasons: list[str],
        summary: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request = write_gate(run_dir, state, phase=state.phase, reasons=reasons, summary=summary, details=details)
        if state.interaction == "checkpoint":
            raise HumanGateRequired(run_dir, request)
        decision = self._interactive_decision(request)
        return self.resume(run_dir, decision)

    def _interactive_decision(self, request: dict[str, Any]) -> HumanDecision:
        print(json.dumps(request, ensure_ascii=False, indent=2))
        choice = input("Decision [approve/reject/revise/feedback]: ").strip().lower()
        if choice == "revise":
            patch = json.loads(input("JSON Merge Patch: ").strip())
            return HumanDecision("revise", patch=patch)
        if choice == "feedback":
            return HumanDecision("feedback", feedback=input("DBA feedback: ").strip())
        return HumanDecision(choice)  # type: ignore[arg-type]

    @staticmethod
    def _generation_sql(sql, row_count):
        def sequence(match):
            upper = int(match[1])
            digits = len(str(max(0, upper - 1)))
            values = "(SELECT 0 d " + " ".join(f"UNION ALL SELECT {i}" for i in range(1, 10)) + ")"
            source = " CROSS JOIN ".join(f"{values} d{i}" for i in range(digits))
            number = "+".join(f"d{i}.d*{10**i}" for i in range(digits))
            return f"(SELECT 1+{number} AS n FROM {source} WHERE {number} < {upper})"
        return re.sub(r"\{sequence:(\d+)\}", sequence, sql).format(row_count=row_count)

    def _prepare_mysql(self, blueprint: ReproductionBlueprint) -> dict[str, Any]:
        import pymysql

        spec = blueprint.data_spec
        database = self._safe_database_name(spec.database)
        executed: list[str] = []
        connection = pymysql.connect(
            host=self.config.mysql_host,
            port=self.config.mysql_port,
            user=self.config.mysql_user,
            password=self.config.mysql_password,
            autocommit=True,
            connect_timeout=5,
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{database}`")
            connection.select_db(database)
            with connection.cursor() as cursor:
                for sql in spec.schema_sql:
                    self._validate_setup_sql(sql)
                    cursor.execute(sql)
                    executed.append(sql)
                for sql in spec.generation_sql:
                    statement = self._generation_sql(sql, spec.scale_strategy.initial_rows)
                    self._validate_setup_sql(statement)
                    cursor.execute(statement)
                    executed.append(statement)
                for table in spec.analyze_tables:
                    if not re.fullmatch(r"[A-Za-z0-9_]+", table):
                        raise ValueError(f"unsafe table name in analyze_tables: {table}")
                    cursor.execute(f"ANALYZE TABLE `{table}`")
        finally:
            connection.close()
        return {"database": database, "statement_count": len(executed), "statements": executed}

    def _prepare_database(self, blueprint: ReproductionBlueprint) -> dict[str, Any]:
        dbms = normalize_dbms(blueprint.incident_spec.dbms)
        if dbms == "postgresql":
            spec = blueprint.data_spec
            database = self._safe_database_name(spec.database)
            return PostgresAdapter().prepare(
                database,
                list(spec.schema_sql),
                list(spec.generation_sql),
                list(spec.analyze_tables),
                row_count=spec.scale_strategy.initial_rows,
            )
        if dbms == "sqlserver":
            spec = blueprint.data_spec
            database = self._safe_database_name(spec.database)
            return SqlServerAdapter().prepare(
                database,
                list(spec.schema_sql),
                list(spec.generation_sql),
                list(spec.analyze_tables),
                row_count=spec.scale_strategy.initial_rows,
            )
        return self._prepare_mysql(blueprint)

    def _calibrate(
        self,
        run_dir: Path,
        state: RunState,
        input_data: dict[str, Any],
        blueprint: ReproductionBlueprint,
    ) -> tuple[ReproductionBlueprint, dict[str, Any]]:
        if not blueprint.data_spec.calibration_queries:
            state.calibration_failed_rounds = 0
            save_state(run_dir, state)
            return blueprint, {"status": "not_applicable", "matched": True, "rounds": []}
        rounds: list[dict[str, Any]] = []
        preparation_path = run_dir / "preparation_result.json"
        preparation = self._read_json(preparation_path) if preparation_path.exists() else {}
        round_no = 1
        try:
            decision, _revised, trace = calibrate_reproduction(
                str(input_data["dba_description"]),
                blueprint,
                preparation,
                round_no=round_no,
                previous_calibration=None,
                config=self.config,
            )
        except ReproductionPlanningError as exc:
            write_json(run_dir / f"react_trace_calibration_round_{round_no}.json", exc.trace)
            self._write_planner_failure(run_dir, state, exc, stage=f"calibration_round_{round_no}")
            raise
        status_by_decision = {
            "accept": "accepted",
            "weak_match": "weak_match",
            "reject": "rejected_by_llm",
        }
        matched = decision["decision"] == "accept"
        round_result = {**decision, "round": round_no, "matched": matched}
        rounds.append(round_result)
        write_json(run_dir / f"calibration_round_{round_no}.json", round_result)
        write_json(run_dir / f"react_trace_calibration_round_{round_no}.json", trace)
        if matched:
            state.calibration_failed_rounds = 0
        else:
            state.calibration_failed_rounds = 1
        save_state(run_dir, state)
        return blueprint, {
            "status": status_by_decision[decision["decision"]],
            "matched": matched,
            "decision": decision["decision"],
            "weak_match": decision["decision"] == "weak_match",
            "concerns": decision.get("concerns") or [],
            "recommended_changes": decision.get("recommended_changes") or [],
            "rounds": rounds,
        }

    def _execute(self, blueprint: ReproductionBlueprint, run_dir: Path) -> dict[str, Any]:
        if normalize_dbms(blueprint.incident_spec.dbms) in {"postgresql", "sqlserver"}:
            return self._execute_external_dbms(blueprint, run_dir)
        dag = agent_tools.build_task_dag(blueprint.task_specs, blueprint.dependencies)
        request = blueprint.experiment_request
        safety = self._check_external_safety(blueprint, dag)
        write_json(run_dir / "task_dag.json", dag)
        write_json(run_dir / "safety.json", safety)
        if not safety.get("approved"):
            raise RuntimeError("TaskSpec safety check failed: " + "; ".join(safety.get("reasons", [])))
        database = blueprint.data_spec.database
        slow_log_probe = SlowLogProbe(self.config) if is_slow_log_reproduction(blueprint.to_dict()) else None
        slow_log_marker = slow_log_probe.marker() if slow_log_probe else None
        if slow_log_marker is not None:
            write_json(run_dir / "slow_log_marker.json", slow_log_marker)
        baseline = agent_tools.collect_baseline_metrics(self.config, database)
        with self._background_workload(blueprint):
            trace = agent_tools.execute_dag(
                dag,
                self.config,
                max_duration_sec=int(request.get("max_duration_sec", self.config.max_duration_sec)),
                round_dir=str(run_dir),
            )
        after = agent_tools.collect_baseline_metrics(self.config, database)
        slow_log_evidence = slow_log_probe.collect(slow_log_marker or {}) if slow_log_probe else None
        if slow_log_evidence is not None:
            calibration_path = run_dir / "calibration_result.json"
            slow_log_evidence["calibration"] = self._read_json(calibration_path) if calibration_path.exists() else {}
            write_json(run_dir / "slow_log_evidence.json", slow_log_evidence)
        return {
            "baseline": baseline,
            "execution_trace": trace,
            "after": after,
            "task_dag": dag,
            "safety": safety,
            "slow_log_evidence": slow_log_evidence,
        }

    def _execute_propagation(
        self,
        blueprint: ReproductionBlueprint,
        run_dir: Path,
        propagation_spec: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute only graph-root TaskSpecs while sampling the full lifecycle."""
        windows = propagation_spec["phase_windows"]
        active_nodes = set(propagation_spec["active_injection_nodes"])
        active_tasks = [
            task for task in blueprint.task_specs
            if task.get("metadata", {}).get("root_cause") in active_nodes
        ]
        if not active_tasks:
            raise ValueError("propagation execution has no TaskSpec for an active injection root")
        active_task_ids = {task["task_id"] for task in active_tasks}
        active_dependencies = [
            edge for edge in blueprint.dependencies
            if edge[0] in active_task_ids and edge[1] in active_task_ids
        ]
        dag = agent_tools.build_task_dag(active_tasks, active_dependencies)
        max_action_duration = max(
            (float(action.get("duration_sec") or 0)
             for task in active_tasks for action in task.get("actions", [])),
            default=0.0,
        )
        if max_action_duration > float(windows["injection_seconds"]):
            raise ValueError(
                f"active injection action duration {max_action_duration}s exceeds "
                f"injection window {windows['injection_seconds']}s"
            )
        safety = agent_tools.check_safety(
            dag,
            self.config,
            max_duration_sec=float(blueprint.experiment_request["max_duration_sec"]),
            injection_observe_sec=float(windows["injection_seconds"]),
            expected_workload=blueprint.workload_spec,
            allow_alter_table=self._is_assigned_codex_database(run_dir, blueprint.data_spec.database),
            allow_drop_table_in_assigned_database=self._is_assigned_codex_database(
                run_dir, blueprint.data_spec.database
            ),
            assigned_database=(
                blueprint.data_spec.database
                if self._is_assigned_codex_database(run_dir, blueprint.data_spec.database)
                else None
            ),
        )
        write_json(run_dir / "task_dag.json", dag)
        write_json(run_dir / "safety.json", safety)
        if not safety.get("approved"):
            raise RuntimeError("TaskSpec safety check failed: " + "; ".join(safety.get("reasons", [])))

        if not blueprint.workload_spec.get("enabled") or blueprint.workload_spec.get("method") != "sql":
            raise ValueError("propagation mode requires an enabled SQL background workload")

        return self._sample_tasks(blueprint, run_dir, dag, safety, windows, active_task_ids, active_nodes)

    def _execute_direct(self, blueprint, run_dir):
        """Run every Direct task, without requiring graph nodes or calibration."""
        from post_agent_support.safety import estimate_dag_required_sec
        if normalize_dbms(blueprint.incident_spec.dbms) == "sqlserver":
            return self._execute_external_dbms(blueprint, run_dir)
        dag = agent_tools.build_task_dag(blueprint.task_specs, blueprint.dependencies)
        safety = self._check_external_safety(blueprint, dag)
        write_json(run_dir / "task_dag.json", dag)
        write_json(run_dir / "safety.json", safety)
        if not safety["approved"]:
            raise RuntimeError("; ".join(safety["reasons"]))
        seconds, _ = estimate_dag_required_sec(dag)
        windows = {"warmup_seconds": 3, "baseline_seconds": 5, "recovery_seconds": 5,
                   "injection_seconds": max(1, seconds), "sample_interval_seconds": 1}
        probe = SlowLogProbe(self.config) if is_slow_log_reproduction(blueprint.to_dict()) else None
        marker = probe.marker() if probe else None
        result = self._sample_tasks(blueprint, run_dir, dag, safety, windows,
                                    {t["task_id"] for t in blueprint.task_specs}, None)
        result.update(baseline=result["snapshots"]["baseline"], after=result["snapshots"]["post_recovery"],
                      task_dag=dag, slow_log_evidence=probe.collect(marker) if probe else None)
        if probe:
            write_json(run_dir / "slow_log_evidence.json", result["slow_log_evidence"])
        return result

    def _sample_tasks(self, blueprint, run_dir, dag, safety, windows, active_task_ids, active_nodes):
        from db_repro_agent.metrics.collector import MetricsCollector
        from db_repro_agent.metrics.mysql_metrics import MySQLMetricsProvider
        from db_repro_agent.metrics.sampler import MetricsSampler
        from db_repro_agent.metrics.system_metrics import SystemMetricsProvider
        from db_repro_agent.metrics.timeline import ExperimentPhase, ExperimentTimeline
        from db_repro_agent.models.evidence import SnapshotBoundary
        from db_repro_agent.tools.database.mysql import MySQLAdapter, MySQLConfig
        from post_agent_support.executor import Executor
        from post_agent_support.tools import to_jsonable

        from InputAnalysisAgent.benchbase import background
        direct = active_nodes is None
        active_nodes = active_nodes or set()
        spec = blueprint.workload_spec
        workload = (background(self.config, blueprint, run_dir)
                    if direct and spec.get("enabled") and spec.get("method") == "benchbase"
                    else self._background_workload(blueprint))
        adapter = MySQLAdapter(MySQLConfig(
            host=self.config.mysql_host,
            port=self.config.mysql_port,
            user=self.config.mysql_user,
            password=self.config.mysql_password,
            database=blueprint.data_spec.database,
        ))
        pg = normalize_dbms(blueprint.incident_spec.dbms) == "postgresql"
        from InputAnalysisAgent.pg_execution import Metrics, PGExecutor
        mysql_metrics = Metrics(blueprint.data_spec.database) if pg else MySQLMetricsProvider(adapter, persistent_connection=True)
        collector = MetricsCollector({
            "postgresql" if pg else "mysql": mysql_metrics,
            "system": SystemMetricsProvider(),
        })
        sampler = MetricsSampler(collector, interval_seconds=float(windows["sample_interval_seconds"]))
        timeline = ExperimentTimeline()
        snapshots: dict[str, Any] = {}
        trace = None
        execution_error: str | None = None
        executor = (PGExecutor if pg else Executor)(self.config, round_dir=str(run_dir))

        def wait_window(seconds: float, workload_handle: dict[str, Any], phase: str) -> None:
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                status = workload_handle["status"]()
                if status.get("errors"):
                    raise RuntimeError(f"background workload failed during {phase}: {status['errors'][:3]}")
                if workload_handle.get("enabled") and not status.get("running"):
                    raise RuntimeError(f"background workload stopped during {phase}")
                time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))

        try:
            with workload as workload_handle:
                if not direct and not workload_handle.get("enabled"):
                    raise RuntimeError("background workload did not start")
                sampler.start(timeline, phase=ExperimentPhase.WARMUP)
                try:
                    wait_window(float(windows["warmup_seconds"]), workload_handle, "warmup")
                    sampler.set_phase(ExperimentPhase.BASELINE, name="baseline_start")
                    wait_window(float(windows["baseline_seconds"]), workload_handle, "baseline")
                    snapshots["baseline"] = sampler.capture_snapshot(SnapshotBoundary.PRE_INJECTION).model_dump(mode="json")

                    injection_start = time.monotonic()
                    sampler.set_phase(ExperimentPhase.INJECTION, name="injection_start", metadata={
                        "active_injection_nodes": sorted(active_nodes),
                        "active_task_ids": sorted(active_task_ids),
                    })
                    try:
                        trace = executor.execute(
                            dag,
                            max_duration_sec=int(blueprint.experiment_request["max_duration_sec"]) if direct else min(
                                int(blueprint.experiment_request["max_duration_sec"]),
                                int(windows["injection_seconds"]),
                            ),
                            cleanup=False,
                        )
                    except Exception as exc:
                        execution_error = f"{type(exc).__name__}: {exc}"

                    remaining = float(windows["injection_seconds"]) - (time.monotonic() - injection_start)
                    if remaining > 0:
                        wait_window(remaining, workload_handle, "injection")
                    snapshots["post_action"] = sampler.capture_snapshot(SnapshotBoundary.POST_ACTION).model_dump(mode="json")
                finally:
                    # The anomaly cleanup is deliberately before recovery sampling.
                    sampler.set_phase(ExperimentPhase.OBSERVING, name="anomaly_cleanup_start")
                    if trace is not None:
                        executor.cleanup(dag, trace)
                    sampler.set_phase(ExperimentPhase.RECOVERY, name="recovery_start")
                    try:
                        wait_window(float(windows["recovery_seconds"]), workload_handle, "recovery")
                        snapshots["post_recovery"] = sampler.capture_snapshot(SnapshotBoundary.POST_RECOVERY).model_dump(mode="json")
                    finally:
                        sampler.stop()
        except Exception as exc:
            execution_error = execution_error or f"{type(exc).__name__}: {exc}"
        finally:
            if sampler.running:
                sampler.stop()
            close_metrics = getattr(mysql_metrics, "close", None)
            if close_metrics is not None:
                close_metrics()

        records = timeline.records()
        timeline.write_jsonl(run_dir / "metrics_timeline.jsonl")
        phase_samples = {
            phase.value: [sample.model_dump(mode="json") for sample in timeline.samples if sample.phase == phase]
            for phase in ExperimentPhase
        }
        result = {
            "execution_trace": to_jsonable(trace) if trace is not None else None,
            "timeline_markers": [item for item in records if item["record_type"] == "marker"],
            "phase_sample_counts": {key: len(value) for key, value in phase_samples.items()},
            "phase_metrics": phase_samples,
            "snapshots": snapshots,
            "metric_collection_errors": list(collector.errors),
            "active_injection_nodes": sorted(active_nodes),
            "active_task_ids": sorted(active_task_ids),
            "safety": safety,
            "execution_error": execution_error,
            "cleanup_status": getattr(trace, "cleanup_status", "not_run"),
            "cleanup_errors": list(getattr(trace, "cleanup_errors", [])),
            "workload_config": {
                key: value for key, value in blueprint.workload_spec.items()
                if key not in {"password", "secret", "api_key"}
            },
        }
        write_json(run_dir / "metrics_snapshots.json", snapshots)
        write_json(run_dir / ("direct_execution_result.json" if direct else "propagation_execution_result.json"), result)
        if execution_error:
            raise RuntimeError(f"experiment executor failed: {execution_error}")
        if trace is None:
            raise RuntimeError("experiment executor produced no execution trace")
        task_failures = [
            task_id for task_id, task in trace.tasks.items()
            if task.status != "completed"
        ]
        if task_failures or trace.cleanup_status not in {"completed", "success"} or trace.cleanup_errors:
            raise RuntimeError(
                f"experiment task execution or cleanup failed: tasks={task_failures}, "
                f"cleanup_status={trace.cleanup_status}, cleanup_errors={trace.cleanup_errors}"
            )
        return result

    def _execute_external_dbms(self, blueprint: ReproductionBlueprint, run_dir: Path) -> dict[str, Any]:
        dbms = normalize_dbms(blueprint.incident_spec.dbms)
        adapter = SqlServerAdapter() if dbms == "sqlserver" else PostgresAdapter()
        dag = agent_tools.build_task_dag(blueprint.task_specs, blueprint.dependencies)
        request = blueprint.experiment_request
        safety = self._check_external_safety(blueprint, dag)
        write_json(run_dir / "task_dag.json", dag)
        write_json(run_dir / "safety.json", safety)
        if not safety.get("approved"):
            raise RuntimeError("TaskSpec safety check failed: " + "; ".join(safety.get("reasons", [])))
        before = {
            "schema": adapter.schema(blueprint.data_spec.database),
            "table_stats": adapter.table_stats(blueprint.data_spec.database),
            "db_metrics": adapter.db_metrics(blueprint.data_spec.database),
        }
        trace = {"tasks": {}, "cleanup_status": "not_started", "cleanup_errors": []}
        with self._background_workload(blueprint):
            for task in blueprint.task_specs:
                task_id = str(task.get("task_id") or f"task_{len(trace['tasks']) + 1}")
                result = {"task_id": task_id, "status": "success", "actions": [], "errors": []}
                for action in task.get("actions") or []:
                    try:
                        kind = action.get("kind")
                        if kind == "raw_sql_workload":
                            action_result = adapter.run_sql_workload(action, task_id=task_id, round_dir=run_dir)
                        elif kind == "raw_transaction_script":
                            if dbms == "postgresql":
                                action_result = adapter.run_transaction_script(action, task_id=task_id, round_dir=run_dir)
                            else:
                                action_result = adapter.run_transaction_script(action)
                        else:
                            raise RuntimeError(f"{dbms} executor does not support action kind: {kind}")
                        result["actions"].append(action_result)
                    except Exception as exc:
                        result["status"] = "failed"
                        result["errors"].append(str(exc))
                        break
                trace["tasks"][task_id] = result
                if result["status"] != "success":
                    break
            trace["cleanup_status"] = "success"
        failed = [task for task in trace["tasks"].values() if task.get("status") != "success"]
        if failed:
            raise RuntimeError(f"{dbms} TaskSpec execution failed: " + json.dumps(failed[:3], ensure_ascii=False))
        after = {
            "schema": adapter.schema(blueprint.data_spec.database),
            "table_stats": adapter.table_stats(blueprint.data_spec.database),
            "db_metrics": adapter.db_metrics(blueprint.data_spec.database),
        }
        return {"baseline": before, "execution_trace": trace, "after": after, "task_dag": dag, "safety": safety}

    def _check_external_safety(self, blueprint: ReproductionBlueprint, dag: dict[str, Any]) -> dict[str, Any]:
        reasons: list[str] = []
        max_duration = float((blueprint.experiment_request or {}).get("max_duration_sec", self.config.max_duration_sec))
        supported_kinds = {
            "raw_sql_workload",
            "raw_transaction_script",
            "raw_command",
            "logical_backup_command",
        }
        if normalize_dbms(blueprint.incident_spec.dbms) != "sqlserver":
            supported_kinds.add("chaosblade")
        for task in blueprint.task_specs:
            for action in task.get("actions") or []:
                duration = float(action.get("duration_sec") or 0)
                if duration <= 0 or duration > max_duration:
                    reasons.append(f"action duration {duration} exceeds allowed window {max_duration}")
                text = json.dumps(action, ensure_ascii=False).lower()
                if re.search(r"\bdrop\s+database\b|\btruncate\b|\bshutdown\b|rm\s+-rf|mkfs|reboot", text, re.I):
                    reasons.append("dangerous operation in external DBMS TaskSpec")
                kind = action.get("kind")
                if kind not in supported_kinds:
                    reasons.append(f"unsupported external DBMS action kind: {action.get('kind')}")
                if kind in {"raw_command", "logical_backup_command"}:
                    command = action.get("command")
                    if not isinstance(command, list) or not command or not all(isinstance(part, str) and part for part in command):
                        reasons.append(f"{kind}.command must be a non-empty argv string array")
                    elif Path(command[0]).name.lower() in {"sh", "bash", "zsh", "fish"} and "-c" in command[1:3]:
                        reasons.append("shell command strings are not allowed; use direct argv")
        return {
            "approved": not reasons,
            "reasons": reasons,
            "scope": "InputAnalysisAgent external DBMS dedicated database safety",
            "dag_task_count": len((dag or {}).get("tasks") or []),
        }

    def _evaluate(self, blueprint: ReproductionBlueprint, execution: dict[str, Any]) -> ReproductionEvaluation:
        objective = None
        if is_slow_log_reproduction(blueprint.to_dict()):
            objective = evaluate_slow_log_evidence(
                execution.get("slow_log_evidence") or {},
                blueprint.to_dict(),
            )
        try:
            evaluation = evaluate_reproduction(blueprint, execution, config=self.config)
        except ReproductionPlanningError:
            fallback = self._objective_evaluate_execution(blueprint, execution, objective)
            if fallback is None:
                raise
            evaluation = fallback
        if objective is not None:
            evaluation.symptom_hit = bool(objective["symptom_hit"])
            evaluation.mechanism_hit = bool(objective["mechanism_hit"])
            evaluation.plan_similarity = 1.0 if objective.get("calibration_matched") else 0.0
            minimum = float(blueprint.evaluation_spec.get("minimum_plan_similarity", 0.0) or 0.0)
            evaluation.success = bool(objective["success"]) and evaluation.plan_similarity >= minimum
            evaluation.reason = str(objective["reason"])
            evaluation.evidence = {**evaluation.evidence, "slow_log": objective}
            if not objective.get("available"):
                evaluation.unmatched_conditions.append("Slow log was not readable through FILE or mysql.slow_log TABLE")
        return evaluation

    def _objective_evaluate_execution(
        self,
        blueprint: ReproductionBlueprint,
        execution: dict[str, Any],
        slow_log_objective: dict[str, Any] | None = None,
    ) -> ReproductionEvaluation | None:
        """Fallback evaluator for structured evidence when the LLM evaluator is unavailable."""
        if slow_log_objective is not None:
            return ReproductionEvaluation(
                symptom_hit=bool(slow_log_objective.get("symptom_hit")),
                mechanism_hit=bool(slow_log_objective.get("mechanism_hit")),
                plan_similarity=1.0 if slow_log_objective.get("calibration_matched") else 0.0,
                success=bool(slow_log_objective.get("success")),
                reason=str(slow_log_objective.get("reason") or "Objective slow-log evidence was used."),
                evidence={"slow_log": slow_log_objective},
            )
        evidence: dict[str, Any] = {"source": "objective structured execution fallback"}
        trace = execution.get("execution_trace") or {}
        task_values = list((trace.get("tasks") or {}).values()) if isinstance(trace, dict) else []
        action_results: list[dict[str, Any]] = []
        for task in task_values:
            if isinstance(task.get("actions"), list):
                action_results.extend([item for item in task["actions"] if isinstance(item, dict)])
            stdout = task.get("stdout")
            if isinstance(stdout, str) and stdout.strip().startswith("{"):
                try:
                    parsed = ast.literal_eval(stdout.strip())
                    if isinstance(parsed, dict):
                        action_results.append(parsed)
                except Exception:
                    pass
        baseline = execution.get("baseline") or {}
        after = execution.get("after") or {}
        before_metrics = baseline.get("db_metrics") if isinstance(baseline, dict) else {}
        after_metrics = after.get("db_metrics") if isinstance(after, dict) else {}

        def int_metric(metrics: Any, name: str) -> int | None:
            try:
                return int((metrics or {}).get(name))
            except Exception:
                return None

        temp_before = int_metric(before_metrics, "Created_tmp_disk_tables")
        temp_after = int_metric(after_metrics, "Created_tmp_disk_tables")
        if temp_before is not None and temp_after is not None and temp_after > temp_before:
            delta = temp_after - temp_before
            evidence["Created_tmp_disk_tables_delta"] = delta
            return ReproductionEvaluation(True, True, 0.8, True, f"Objective evidence: Created_tmp_disk_tables increased by {delta}.", evidence=evidence)

        max_used = int_metric(after_metrics, "Max_used_connections")
        max_connections = int_metric(after_metrics, "max_connections")
        too_many_count = sum(int(item.get("too_many_connections_count") or 0) for item in action_results)
        if too_many_count > 0 or (max_used is not None and max_connections is not None and max_used >= max_connections):
            evidence.update({"too_many_connections_count": too_many_count, "Max_used_connections": max_used, "max_connections": max_connections})
            return ReproductionEvaluation(True, True, 0.85, True, "Objective evidence: connection pressure saturated MySQL connections or captured Too many connections errors.", evidence=evidence)

        lock_samples = sum(int(item.get("lock_wait_sample_count") or 0) for item in action_results)
        worker_p95 = max((float((item.get("worker_latency_ms") or {}).get("p95") or 0) for item in action_results), default=0.0)
        if lock_samples > 0 or worker_p95 >= 1000.0:
            evidence.update({"lock_wait_sample_count": lock_samples, "worker_latency_p95_ms": worker_p95})
            return ReproductionEvaluation(True, True, 0.75, True, "Objective evidence: PostgreSQL transaction workers showed lock waits or elevated wait latency.", evidence=evidence)

        explain_hits = [item.get("explain_analyze_summary") for item in action_results if isinstance(item.get("explain_analyze_summary"), dict)]
        if any(hit.get("mentions_temp") or hit.get("mentions_external") for hit in explain_hits):
            evidence["explain_analyze_summary"] = explain_hits
            return ReproductionEvaluation(True, True, 0.75, True, "Objective evidence: PostgreSQL EXPLAIN ANALYZE reported temp/external execution evidence.", evidence=evidence)

        latencies = [item.get("latency_ms") or item.get("worker_latency_ms") or {} for item in action_results]
        p95 = max((float(item.get("p95") or 0) for item in latencies if isinstance(item, dict)), default=0.0)
        executions = sum(int(item.get("executions") or 0) for item in action_results)
        if executions > 0 or p95 > 0:
            evidence.update({"executions": executions, "p95_ms": p95})
            return ReproductionEvaluation(
                symptom_hit=p95 >= 200.0,
                mechanism_hit=True,
                plan_similarity=0.45,
                success=False,
                reason="Objective evidence: task executed and produced latency artifacts, but evidence is not strong enough for a success verdict.",
                evidence=evidence,
            )
        return None

    @contextmanager
    def _background_workload(self, blueprint: ReproductionBlueprint) -> Iterator[dict[str, Any]]:
        spec = blueprint.workload_spec
        if not spec.get("enabled") or spec.get("method") in {None, "none"}:
            yield {"enabled": False, "status": lambda: {"running": False, "errors": []}}
            return
        if spec.get("method") != "sql":
            raise RuntimeError(f"Unsupported InputAnalysis workload method: {spec.get('method')}")
        queries = spec.get("queries") or []
        if not queries or not all(isinstance(query, str) for query in queries):
            raise ValueError("SQL background workload requires query strings")
        stop = threading.Event()
        errors: list[str] = []
        external_dbms = normalize_dbms(blueprint.incident_spec.dbms)
        if external_dbms in {"postgresql", "sqlserver"}:
            adapter = SqlServerAdapter() if external_dbms == "sqlserver" else PostgresAdapter()

            def pg_worker() -> None:
                try:
                    while not stop.is_set():
                        for query in queries:
                            if stop.is_set():
                                break
                            adapter.execute(blueprint.data_spec.database, query, timeout=30)
                except Exception as exc:
                    errors.append(str(exc))

            threads = [threading.Thread(target=pg_worker, daemon=True) for _ in range(max(1, int(spec.get("concurrency", 1))))]
            for thread in threads:
                thread.start()
            handle = {"enabled": True, "status": lambda: {
                "running": any(thread.is_alive() for thread in threads), "errors": list(errors)
            }}
            try:
                yield handle
            finally:
                stop.set()
                for thread in threads:
                    thread.join(timeout=5)
            if errors:
                raise RuntimeError(f"background workload failed: {errors[:3]}")
            return

        def worker() -> None:
            import pymysql
            try:
                connection = pymysql.connect(
                    host=self.config.mysql_host,
                    port=self.config.mysql_port,
                    user=self.config.mysql_user,
                    password=self.config.mysql_password,
                    database=blueprint.data_spec.database,
                    autocommit=True,
                    connect_timeout=5,
                )
                with connection.cursor() as cursor:
                    while not stop.is_set():
                        for query in queries:
                            if stop.is_set():
                                break
                            cursor.execute(query)
                            try:
                                cursor.fetchmany(10)
                            except Exception:
                                pass
                connection.close()
            except Exception as exc:
                errors.append(str(exc))

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, int(spec.get("concurrency", 1))))]
        for thread in threads:
            thread.start()
        handle = {"enabled": True, "status": lambda: {
            "running": any(thread.is_alive() for thread in threads), "errors": list(errors)
        }}
        try:
            yield handle
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=5)
        if errors:
            raise RuntimeError(f"background workload failed: {errors[:3]}")

    def _validate_blueprint_safety(
        self, blueprint: ReproductionBlueprint, *, allow_alter_table: bool = False
    ) -> None:
        self._safe_database_name(blueprint.data_spec.database)
        for statement in blueprint.data_spec.schema_sql + blueprint.data_spec.generation_sql:
            self._validate_setup_sql(statement)
        dag = agent_tools.build_task_dag(blueprint.task_specs, blueprint.dependencies)
        if normalize_dbms(blueprint.incident_spec.dbms) in {"postgresql", "sqlserver"}:
            result = self._check_external_safety(blueprint, dag)
            if not result.get("approved"):
                raise ValueError("unsafe blueprint TaskSpecs: " + "; ".join(result.get("reasons", [])))
            return
        request = blueprint.experiment_request
        result = agent_tools.check_safety(
            dag,
            self.config,
            max_duration_sec=float(request.get("max_duration_sec", self.config.max_duration_sec)),
            expected_workload=request.get("workload") or {},
            allow_alter_table=allow_alter_table,
            allow_drop_table_in_assigned_database=allow_alter_table,
            assigned_database=blueprint.data_spec.database if allow_alter_table else None,
        )
        if not result.get("approved"):
            raise ValueError("unsafe blueprint TaskSpecs: " + "; ".join(result.get("reasons", [])))

    def _validate_setup_sql(self, sql: str) -> None:
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("setup SQL statements must be non-empty strings")
        if any(pattern.search(sql) for pattern in _UNSAFE_SETUP_SQL):
            raise ValueError(f"unsafe setup SQL: {sql[:160]}")

    def _safe_database_name(self, database: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_]+", database):
            raise ValueError(f"unsafe database name: {database}")
        if re.search(r"(^|_)(prod|production|live)($|_)", database, re.I):
            raise ValueError(f"database name looks like production: {database}")
        return database

    def _drop_assigned_database(self, database: str, dbms: str = "mysql") -> None:
        """Drop only a database name allocated by CodexRuntime for this run."""
        if not re.fullmatch(r"repro_[A-Za-z0-9_]+", database):
            raise ValueError("refusing to drop a database not allocated by CodexRuntime")
        if normalize_dbms(dbms) == "postgresql":
            adapter = PostgresAdapter()
            adapter.execute(adapter.config.maintenance_db, f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
            return
        import pymysql

        connection = pymysql.connect(
            host=self.config.mysql_host,
            port=self.config.mysql_port,
            user=self.config.mysql_user,
            password=self.config.mysql_password,
            autocommit=True,
            connect_timeout=5,
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")
        finally:
            connection.close()

    @staticmethod
    def _is_assigned_codex_database(run_dir: Path, database: str) -> bool:
        config_path = run_dir.parent / "codex_config.json"
        if not config_path.is_file() or not re.fullmatch(r"repro_[A-Za-z0-9_]+", database):
            return False
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        return config.get("reproduction_mode") == "propagation" and config.get("target_database") == database

    def _complete_phase(self, run_dir: Path, state: RunState, phase: str) -> None:
        if phase not in state.completed_phases:
            state.completed_phases.append(phase)
        state.phase = phase
        state.status = "completed" if phase == "completed" else "running"
        save_state(run_dir, state)

    @staticmethod
    def _write_planner_failure(
        run_dir: Path,
        state: RunState,
        error: ReproductionPlanningError,
        *,
        stage: str,
    ) -> None:
        write_json(run_dir / "react_trace.json", error.trace)
        write_json(run_dir / "planner_failure.json", {
            "status": "failed",
            "stage": stage,
            "reason": error.reason,
            "trace": error.trace,
            "retry_command": (
                f"python3 -m InputAnalysisAgent.cli resume --run-dir {run_dir} --decision retry"
            ),
            "timestamp": time.time(),
        })
        if error.candidate is not None:
            write_json(run_dir / "candidate_blueprint.json", error.candidate)
            state.artifacts["candidate_blueprint"] = "candidate_blueprint.json"
        state.artifacts["react_trace"] = "react_trace.json"
        state.artifacts["planner_failure"] = "planner_failure.json"
        save_state(run_dir, state)

    @staticmethod
    def _write_blueprint_artifacts(run_dir: Path, blueprint: ReproductionBlueprint) -> None:
        write_json(run_dir / "incident_spec.json", blueprint.incident_spec.to_dict())
        write_json(run_dir / "feasibility.json", blueprint.feasibility.to_dict())
        write_json(run_dir / "environment_spec.json", blueprint.environment_spec)
        write_json(run_dir / "data_spec.json", blueprint.data_spec.to_dict())
        write_json(run_dir / "workload_spec.json", blueprint.workload_spec)
        write_json(run_dir / "evaluation_spec.json", blueprint.evaluation_spec)
        write_json(run_dir / "experiment_request.json", blueprint.experiment_request)
        write_json(run_dir / "generated_task_specs.json", {
            "task_specs": blueprint.task_specs,
            "dependencies": blueprint.dependencies,
        })
        write_json(run_dir / "blueprint.json", blueprint.to_dict())

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any]:
        value = json.loads(path.read_text())
        if not isinstance(value, dict):
            raise ValueError(f"expected JSON object in {path}")
        return value
