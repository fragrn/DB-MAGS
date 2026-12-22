"""External Codex decisions over the existing reproduction phase executors."""

from __future__ import annotations

import json
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from InputAnalysisAgent.hitl import RunState, gate_reasons, load_state, save_state, write_json
from InputAnalysisAgent.react import _call_tool
from InputAnalysisAgent.runtime import ReproductionRuntime
from InputAnalysisAgent.schemas import ReproductionBlueprint, ReproductionEvaluation


def _direct_agent(config):
    return config.get("driver") == "langchain" and config.get("reproduction_mode") == "direct"


def _fixed_criteria(root, payload):
    path = root / "evaluation_spec.json"
    if path.exists():
        return {**payload, "evaluation_spec": json.loads(path.read_text())}
    return payload


class CodexRuntime:
    """One post, explicit phase commands, and no internal model calls."""

    def __init__(self, runtime: ReproductionRuntime | None = None):
        self.runtime = runtime or ReproductionRuntime()

    def create(self, post: str, output_root: str, *, hitl_enabled: bool = False,
               review_enabled: bool = False, max_attempts: int | None = None,
               max_reflections: int | None = None, allow_abandon: bool = False,
               reproduction_mode: str = "direct", driver: str = "codex") -> dict[str, Any]:
        if reproduction_mode not in {"direct", "propagation"}:
            raise ValueError("reproduction_mode must be direct or propagation")
        if max_reflections is not None and max_attempts is not None:
            raise ValueError("configure max_reflections only, not both budgets")
        if max_reflections is None:
            max_reflections = max_attempts - 1 if max_attempts is not None else 3
        if isinstance(max_reflections, bool) or not isinstance(max_reflections, int) or max_reflections < 0:
            raise ValueError("max_reflections must be a non-negative integer")
        max_attempts = 1 + max_reflections
        if not post.strip() or max_attempts < 1:
            raise ValueError("non-empty post and positive max_attempts required")
        run_id = time.strftime("%Y%m%d-%H%M%S") + "_" + uuid.uuid4().hex[:8]
        root = Path(output_root).resolve() / run_id
        root.mkdir(parents=True, exist_ok=False)
        write_json(root / "input.json", {"dba_description": post})
        write_json(root / "codex_config.json", {
            "driver": driver, "hitl_enabled": hitl_enabled,
            "review_enabled": review_enabled, "max_attempts": max_attempts,
            "max_reflections": max_reflections, "allow_abandon": allow_abandon,
            "reproduction_mode": reproduction_mode,
            "target_database": "repro_" + run_id.replace("-", ""),
        })
        self._new_attempt(root, 1)
        return self.status(root)

    def _drop_experiment_database(self, database, blueprint):
        if blueprint.get("incident_spec", {}).get("dbms") == "postgresql":
            self.runtime._drop_assigned_database(database, dbms="postgresql")
        else:
            self.runtime._drop_assigned_database(database)

    def _new_attempt(self, root: Path, number: int) -> None:
        attempt = root / f"attempt_codex_{number}"
        attempt.mkdir(exist_ok=False)
        save_state(attempt, RunState(run_id=root.name, status="running", phase="planning",
                                    interaction="checkpoint"))
        write_json(root / "current_attempt.json", {"number": number, "directory": attempt.name})

    def _context(self, root: str | Path):
        root = Path(root).resolve()
        config = self.runtime._read_json(root / "codex_config.json")
        current = self.runtime._read_json(root / "current_attempt.json")
        attempt = root / current["directory"]
        return root, config, current, attempt, load_state(attempt)

    def _event(self, root: Path, command: str, **details: Any) -> None:
        with (root / "decision_history.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"timestamp": time.time(), "actor": self.runtime._read_json(root / "codex_config.json").get("driver", "codex"),
                                     "command": command, **details}, ensure_ascii=False) + "\n")

    def status(self, root: str | Path) -> dict[str, Any]:
        root, config, current, attempt, state = self._context(root)
        return {"run_dir": str(root), "attempt_dir": str(attempt), "attempt": current["number"],
                "config": config, "state": state.to_dict()}

    def submit_blueprint(self, root: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
        root, config, _, attempt, state = self._context(root)
        if state.phase in {"reflection_required", "completed"}:
            raise ValueError("attempt is closed; follow advance()")
        if "planning" in state.completed_phases:
            raise ValueError("blueprint already submitted; use revise to create a new attempt")
        if _direct_agent(config):
            payload = _fixed_criteria(root, payload)
        blueprint = ReproductionBlueprint.from_dict(payload)
        if blueprint.data_spec.database != config["target_database"]:
            raise ValueError(f"use assigned database {config['target_database']}")
        if blueprint.experiment_request["target_database"] != blueprint.data_spec.database:
            raise ValueError("experiment_request database must match data_spec")
        for task in blueprint.task_specs:
            for action in task.get("actions", []) + task.get("cleanup_actions", []):
                if action.get("database", blueprint.data_spec.database) != blueprint.data_spec.database:
                    raise ValueError("all actions must use the assigned database")
        self.runtime._validate_blueprint_safety(blueprint, allow_alter_table=True)
        if _direct_agent(config) and not (root / "evaluation_spec.json").exists():
            write_json(root / "evaluation_spec.json", blueprint.evaluation_spec)
        self.runtime._write_blueprint_artifacts(attempt, blueprint)
        self.runtime._complete_phase(attempt, state, "planning")
        state.phase = "approval"
        reasons = gate_reasons(blueprint.to_dict())
        write_json(attempt / "approval.json", {
            "human_approved": False, "review_approved": False,
            "hitl_enabled": config["hitl_enabled"], "review_enabled": config["review_enabled"],
            "reasons": reasons,
        })
        save_state(attempt, state)
        self._event(root, "submit-blueprint", hitl_skipped=not config["hitl_enabled"],
                    review_skipped=not config["review_enabled"])
        return self.status(root)

    def approve(self, root: str | Path, reason: str, *, review: bool = False) -> dict[str, Any]:
        root, _, _, attempt, state = self._context(root)
        if not reason.strip() or "planning" not in state.completed_phases:
            raise ValueError("submitted blueprint and non-empty reason required")
        if state.phase not in {"approval", "calibration"}:
            raise ValueError("approval is only allowed at approval or calibration")
        approval = self.runtime._read_json(attempt / "approval.json")
        approval["review_approved" if review else "human_approved"] = True
        write_json(attempt / "approval.json", approval)
        self._event(root, "review" if review else "approve", reason=reason, phase=state.phase,
                    actor_source="reviewer" if review else "human")
        if state.phase == "calibration" and not review:
            write_json(attempt / "calibration_override.json", {"reason": reason, "actor": "human"})
            self.runtime._complete_phase(attempt, state, "calibration")
        return self.status(root)

    def _require(self, state: RunState, phase: str) -> None:
        if phase not in state.completed_phases:
            raise ValueError(f"complete {phase} first")

    def prepare(self, root: str | Path) -> dict[str, Any]:
        root, config, _, attempt, state = self._context(root)
        self._require(state, "planning")
        if "preparation" in state.completed_phases:
            return self.runtime._read_json(attempt / "preparation_result.json")
        approval = self.runtime._read_json(attempt / "approval.json")
        if config["hitl_enabled"] and not approval["human_approved"]:
            raise ValueError("human approval required: use codex approve")
        if config["review_enabled"] and not approval["review_approved"]:
            raise ValueError("independent review required: use codex review")
        self.runtime._complete_phase(attempt, state, "approval")
        return self._perform(root, "preparation", "preparation_result.json",
                             lambda bp: self.runtime._prepare_database(bp))

    def _perform(self, root: Path, phase: str, filename: str, operation) -> dict[str, Any]:
        _, _, _, attempt, state = self._context(root)
        state.phase = phase
        save_state(attempt, state)
        try:
            bp = ReproductionBlueprint.from_dict(self.runtime._read_json(attempt / "blueprint.json"))
            result = operation(bp)
            write_json(attempt / filename, result)
            self.runtime._complete_phase(attempt, state, phase)
            self._event(root, phase, status="completed")
            return result
        except Exception as exc:
            execution_result_path = attempt / "propagation_execution_result.json"
            if (attempt / "direct_execution_result.json").exists():
                execution_result_path = attempt / "direct_execution_result.json"
            experiment_execution_failure = False
            if phase == "execution" and execution_result_path.is_file():
                execution_result = self.runtime._read_json(execution_result_path)
                execution_trace = execution_result.get("execution_trace") or {}
                task_results = (execution_trace.get("tasks") or {}).values()
                experiment_execution_failure = any(
                    task.get("status") == "failed" for task in task_results
                ) and not execution_result.get("cleanup_errors")
            state.last_error = str(exc)
            failure = {
                "failure_class": "experiment_execution" if experiment_execution_failure else "technical",
                "phase": phase, "error": str(exc),
                       "exception_type": type(exc).__name__, "timestamp": time.time()}
            write_json(attempt / "failure.json", failure)
            if experiment_execution_failure:
                run_config = self.runtime._read_json(root / "codex_config.json")
                current = self.runtime._read_json(root / "current_attempt.json")
                terminal = int(current["number"]) >= int(run_config["max_attempts"])
                state.phase = "completed" if terminal else "reflection_required"
                state.status = "completed" if terminal else "running"
                save_state(attempt, state)
                write_json(root / "run_result.json", {
                    "terminal": terminal,
                    "outcome": "not_reproduced",
                    "attempt": current["number"],
                    "reflections_used": int(current["number"]) - 1,
                    "termination_reason": "budget_exhausted" if terminal else None,
                })
                self._event(root, "experiment-execution-failure", **failure)
            else:
                state.status = "failed"
                save_state(attempt, state)
                write_json(attempt / "technical_failure.json", failure)
                self._event(root, "technical-failure", **failure)
            raise

    def retry_technical(self, root: str | Path, reason: str) -> dict[str, Any]:
        """Archive a failed technical attempt and reopen its deterministic phases."""
        root, config, current, attempt, state = self._context(root)
        failure_path = attempt / "technical_failure.json"
        if state.status != "failed" or not failure_path.is_file():
            raise ValueError("technical retry requires a persisted technical_failure.json")
        if not reason.strip():
            raise ValueError("technical retry reason is required")

        retries_root = root / "technical_retries"
        retries_root.mkdir(exist_ok=True)
        existing = [path for path in retries_root.glob(f"attempt_{current['number']}_retry_*")]
        retry_number = len(existing) + 1
        archive = retries_root / f"attempt_{current['number']}_retry_{retry_number}"
        shutil.copytree(attempt, archive)

        database = config["target_database"]
        blueprint_path = attempt / "blueprint.json"
        blueprint = self.runtime._read_json(blueprint_path) if blueprint_path.exists() else {}
        self._drop_experiment_database(database, blueprint)
        reset_phases = {"preparation", "calibration", "graph", "execution", "propagation_evaluation", "evaluation", "completed"}
        state.completed_phases = [phase for phase in state.completed_phases if phase not in reset_phases]
        state.phase, state.status, state.last_error = "approval", "running", ""
        save_state(attempt, state)
        for name in (
            "preparation_result.json", "explain_result.json", "calibration_result.json",
            "propagation_spec.json", "task_dag.json", "safety.json", "execution_bundle.json",
            "direct_execution_result.json", "propagation_execution_result.json", "metrics_timeline.jsonl", "metrics_snapshots.json",
            "propagation_evaluation.json", "evaluation_result.json", "reproduction_report.json",
            "failure.json", "technical_failure.json",
        ):
            path = attempt / name
            if path.is_file():
                path.unlink()
        write_json(attempt / "technical_retry.json", {
            "retry_number": retry_number, "reason": reason,
            "archived_attempt": str(archive.relative_to(root)), "timestamp": time.time(),
        })
        self._event(root, "retry-technical", retry_number=retry_number, reason=reason,
                    archived_attempt=str(archive.relative_to(root)))
        return self.status(root)

    def inspect(self, root: str | Path, *, capabilities: bool = False) -> dict[str, Any]:
        _, config, _, attempt, _ = self._context(root)
        bp_path = attempt / "blueprint.json"
        bp = self.runtime._read_json(bp_path) if bp_path.exists() else {}
        arguments = {} if capabilities else {
            "database": config["target_database"],
            "dbms": (bp.get("incident_spec") or {}).get("dbms", "mysql"),
        }
        result = _call_tool("inspect_capabilities" if capabilities else "inspect_db_environment",
                            arguments, self.runtime.config)
        write_json(attempt / ("capabilities.json" if capabilities else "inspection.json"), result)
        return result

    def explain(self, root: str | Path) -> dict[str, Any]:
        _, _, _, attempt, state = self._context(root)
        self._require(state, "preparation")
        bp = ReproductionBlueprint.from_dict(self.runtime._read_json(attempt / "blueprint.json"))
        results = []
        for query in bp.data_spec.calibration_queries:
            try:
                evidence = _call_tool("explain_sql", {"database": bp.data_spec.database,
                    "dbms": bp.incident_spec.dbms, "sql": query["sql"]}, self.runtime.config)
                results.append({"sql": query["sql"], "evidence": evidence})
            except Exception as exc:
                results.append({"sql": query["sql"], "error": str(exc)})
        result = {"queries": results}
        write_json(attempt / "explain_result.json", result)
        state.phase = "calibration"
        save_state(attempt, state)
        return result

    def submit_calibration(self, root: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
        root, config, _, attempt, state = self._context(root)
        self._require(state, "preparation")
        decision = payload.get("decision")
        if decision not in {"accept", "weak_match", "reject"} or not str(payload.get("reasoning", "")).strip():
            raise ValueError("decision accept/weak_match/reject and reasoning required")
        bp = self.runtime._read_json(attempt / "blueprint.json")
        if bp["data_spec"].get("calibration_queries") and not (attempt / "explain_result.json").exists():
            raise ValueError("run explain before submitting calibration")
        continued = decision == "accept" or (not config["hitl_enabled"] and payload.get("continue_execution") is True)
        write_json(attempt / "calibration_result.json", {**payload, "matched": continued,
                   "status": "accepted" if decision == "accept" else decision, "actor": config.get("driver", "codex")})
        if continued:
            self.runtime._complete_phase(attempt, state, "calibration")
        else:
            state.phase = "calibration"
            state.status = "waiting_human" if config["hitl_enabled"] else "running"
            save_state(attempt, state)
            if not config["hitl_enabled"]:
                self._finish_attempt(root, "not_reproduced")
        self._event(root, "submit-calibration", **payload)
        return self.status(root)

    def submit_graph(self, root: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
        root, config, _, attempt, state = self._context(root)
        if config.get("reproduction_mode", "direct") != "propagation":
            raise ValueError("graph submission requires propagation mode")
        self._require(state, "calibration")
        if state.phase in {"completed", "reflection_required"} or "graph" in state.completed_phases or "execution" in state.completed_phases:
            raise ValueError("graph is frozen; use reflection to revise")
        from InputAnalysisAgent.propagation_adapter import validate_spec, validate_injections
        blueprint = self.runtime._read_json(attempt / "blueprint.json")
        spec = validate_spec(payload, blueprint=blueprint)
        validate_injections(blueprint, spec)
        write_json(attempt / "propagation_spec.json", spec)
        self.runtime._complete_phase(attempt, state, "graph")
        self._event(root, "submit-graph", graph_id=spec["graph"]["graph_id"])
        return self.status(root)

    def submit_propagation_evaluation(self, root: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
        root, config, _, attempt, state = self._context(root)
        if config.get("reproduction_mode", "direct") != "propagation":
            raise ValueError("propagation mode required")
        self._require(state, "execution")
        self._require(state, "graph")
        if state.phase in {"completed", "reflection_required"} or "propagation_evaluation" in state.completed_phases:
            raise ValueError("propagation evaluation already closed")
        from InputAnalysisAgent.propagation_adapter import evaluate_observations
        result = evaluate_observations(self.runtime._read_json(attempt / "propagation_spec.json"), payload, attempt)
        write_json(attempt / "propagation_evaluation.json", result)
        self.runtime._complete_phase(attempt, state, "propagation_evaluation")
        self._event(root, "submit-propagation-evaluation", success=result["success"])
        return result

    def execute(self, root: str | Path) -> dict[str, Any]:
        root, config, _, attempt, state = self._context(root)
        self._require(state, "preparation" if _direct_agent(config) else "calibration")
        if config.get("reproduction_mode", "direct") == "propagation":
            self._require(state, "graph")
            from InputAnalysisAgent.propagation_adapter import validate_injections
            validate_injections(self.runtime._read_json(attempt / "blueprint.json"),
                                self.runtime._read_json(attempt / "propagation_spec.json"))
        if state.status == "failed":
            raise ValueError("failed attempt cannot execute again; use revise")
        if "execution" in state.completed_phases:
            return self.runtime._read_json(attempt / "execution_bundle.json")
        if config.get("reproduction_mode") == "propagation":
            spec = self.runtime._read_json(attempt / "propagation_spec.json")
            return self._perform(root, "execution", "execution_bundle.json",
                                 lambda bp: self.runtime._execute_propagation(bp, attempt, spec))
        if _direct_agent(config):
            return self._perform(root, "execution", "execution_bundle.json",
                                 lambda bp: self.runtime._execute_direct(bp, attempt))
        return self._perform(root, "execution", "execution_bundle.json",
                             lambda bp: self.runtime._execute(bp, attempt))

    def submit_evaluation(self, root: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
        root, config, _, attempt, state = self._context(root)
        self._require(state, "execution")
        if state.phase in {"reflection_required", "completed"}:
            raise ValueError("evaluation already submitted; follow advance()")
        for field in ("success", "symptom_hit", "mechanism_hit"):
            if not isinstance(payload.get(field), bool):
                raise ValueError(f"{field} must be boolean")
        evaluation = ReproductionEvaluation.from_dict(payload)
        if config.get("reproduction_mode", "direct") == "propagation":
            self._require(state, "propagation_evaluation")
            graph_result = self.runtime._read_json(attempt / "propagation_evaluation.json")
            if evaluation.success and not graph_result["success"]:
                raise ValueError("success requires complete propagation evidence")
        bp = self.runtime._read_json(attempt / "blueprint.json")
        minimum = float(bp["evaluation_spec"].get("minimum_plan_similarity", 0.6))
        if evaluation.success and not (evaluation.symptom_hit and evaluation.mechanism_hit
                                       and evaluation.plan_similarity >= minimum):
            raise ValueError("success requires symptom, mechanism, and similarity threshold")
        if not evaluation.reason.strip() or not evaluation.evidence:
            raise ValueError("reason and evidence required")
        write_json(attempt / "evaluation_result.json", evaluation.to_dict())
        self.runtime._complete_phase(attempt, state, "evaluation")
        save_state(attempt, state)
        self._finish_attempt(root, "success" if evaluation.success else
                             ("partial" if evaluation.symptom_hit or evaluation.mechanism_hit else "not_reproduced"))
        report = {"driver": config.get("driver", "codex"), "evaluation": evaluation.to_dict(), "attempt_dir": str(attempt)}
        write_json(attempt / "reproduction_report.json", report)
        self._event(root, "submit-evaluation", success=evaluation.success)
        return report

    def revise(self, root: str | Path, reason: str) -> dict[str, Any]:
        raise ValueError("use submit_reflection with evidence and a revised_blueprint")

    def _finish_attempt(self, root: str | Path, outcome: str) -> None:
        root, config, current, attempt, state = self._context(root)
        terminal = outcome == "success" or current["number"] >= config["max_attempts"]
        state.phase = "completed" if terminal else "reflection_required"
        state.status = "completed" if terminal else "running"
        save_state(attempt, state)
        write_json(root / "run_result.json", {
            "terminal": terminal, "outcome": outcome, "attempt": current["number"],
            "reflections_used": current["number"] - 1,
            "termination_reason": ("success" if outcome == "success" else "budget_exhausted") if terminal else None,
        })

    def advance(self, root: str | Path) -> dict[str, Any]:
        root, config, current, attempt, state = self._context(root)
        actions = [("planning", "submit_blueprint"), ("approval", "prepare"),
                   ("preparation", "prepare"), ("calibration", "explain"),
                   ("execution", "submit_evaluation")]
        if _direct_agent(config):
            actions = [("planning", "submit_blueprint"), ("preparation", "prepare"),
                       ("execution", "execute"), ("evaluation", "submit_evaluation")]
        if state.phase == "reflection_required":
            action = "submit_reflection"
        elif state.phase == "completed":
            action = "finished"
        elif state.phase == "calibration" and "calibration" not in state.completed_phases:
            action = "submit_calibration"
        else:
            action = next((a for p, a in actions if p not in state.completed_phases), "finished")
        if config.get("reproduction_mode", "direct") == "propagation":
            if state.phase not in {"completed", "reflection_required"} and "calibration" in state.completed_phases:
                if "graph" not in state.completed_phases:
                    action = "submit_graph"
                elif "execution" not in state.completed_phases:
                    action = "execute"
                elif "propagation_evaluation" not in state.completed_phases:
                    action = "submit_propagation_evaluation"
                else:
                    action = "submit_evaluation"
        return {"next_action": action, "attempt": current["number"],
                "reflections_used": current["number"] - 1,
                "reflections_remaining": config["max_attempts"] - current["number"],
                "context_files": [str(p) for p in sorted(attempt.glob("*.json"))]}

    def submit_reflection(self, root: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
        root, config, current, attempt, _ = self._context(root)
        state = load_state(attempt)
        if state.phase != "reflection_required":
            raise ValueError("reflection is only allowed in reflection_required")
        reason = str(payload.get("failure_analysis") or "").strip()
        for key in ("evidence_references", "changes"):
            values = payload.get(key)
            if not isinstance(values, list) or not values or not all(isinstance(v, str) and v.strip() for v in values):
                raise ValueError(f"{key} must contain non-empty strings")
        for reference in payload["evidence_references"]:
            path = (attempt / reference).resolve()
            if attempt.resolve() not in path.parents or not path.is_file():
                raise ValueError("evidence must reference an existing current-attempt artifact")
        if not reason.strip():
            raise ValueError("revision reason required")
        if current["number"] >= config["max_attempts"]:
            raise ValueError("max_attempts reached; no more attempts allowed")
        if _direct_agent(config):
            payload = {**payload, "revised_blueprint": _fixed_criteria(root, payload["revised_blueprint"])}
        bp = ReproductionBlueprint.from_dict(payload.get("revised_blueprint"))
        if bp.data_spec.database != config["target_database"] or bp.experiment_request["target_database"] != config["target_database"]:
            raise ValueError("revised blueprint must retain assigned database")
        for task in bp.task_specs:
            for action in task.get("actions", []) + task.get("cleanup_actions", []):
                if action.get("database", config["target_database"]) != config["target_database"] or action["kind"] == "benchbase_burst_command":
                    raise ValueError("invalid revised action database or unsupported kind")
        self.runtime._validate_blueprint_safety(bp, allow_alter_table=True)
        write_json(attempt / "reflection_result.json", payload)
        old_path = attempt / "blueprint.json"
        old = self.runtime._read_json(old_path) if old_path.exists() else {}
        write_json(attempt / "blueprint_diff.json", {k: {"before": old.get(k), "after": v} for k, v in bp.to_dict().items() if old.get(k) != v})
        # Attempts reuse the run's assigned database name; remove the prior
        # attempt's schema before the revised blueprint is prepared.
        self._drop_experiment_database(config["target_database"], old)
        self._new_attempt(root, current["number"] + 1)
        _, _, _, next_attempt, _ = self._context(root)
        write_json(next_attempt / "revision.json", {"previous_attempt": str(attempt), "reason": reason})
        self._event(root, "revise", reason=reason)
        self.submit_blueprint(root, bp.to_dict())
        return self.status(root)

    def abandon(self, root: str | Path, reason: str, evidence_references: list[str]) -> dict[str, Any]:
        root, config, _, attempt, state = self._context(root)
        before_execution = state.phase in {"planning", "approval", "preparation", "calibration"} and "execution" not in state.completed_phases
        if not config.get("allow_abandon") or (state.phase != "reflection_required" and not before_execution):
            raise ValueError("abandon is disabled or run is not at a pre-execution blocker/reflection checkpoint")
        if not reason.strip() or not evidence_references:
            raise ValueError("abandon requires reason and evidence")
        for reference in evidence_references:
            path = (attempt / reference).resolve()
            if attempt.resolve() not in path.parents or not path.is_file():
                raise ValueError("invalid abandonment evidence")
        phase_at_abandon = state.phase
        state.phase, state.status = "completed", "completed"
        save_state(attempt, state)
        result = {"terminal": True, "outcome": "abandoned", "termination_reason": reason,
                  "evidence_references": evidence_references, "abandoned_before_execution": before_execution,
                  "phase_at_abandon": phase_at_abandon}
        write_json(root / "run_result.json", result)
        self._event(root, "abandon", **result)
        return result
