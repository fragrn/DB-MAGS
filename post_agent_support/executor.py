"""
Task DAG executor: runs an ExecutableTaskDAG using a ThreadPoolExecutor,
dispatching actions by kind (sql_workload, workload_ramp, lock_conflict,
chaosblade, logical_backup), tracking per-task start/end times, and
collecting cleanup actions at the end.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import xml.etree.ElementTree as ET

from post_agent_support.config import RuntimeConfig
from post_agent_support import chaosblade
from post_agent_support.types import ExecutionTrace, TaskResult
from post_agent_support.tools import benchbase_transaction_types, validate_traffic_surge_profile


class Executor:
    """Execute an ExecutableTaskDAG dict and return an ExecutionTrace."""

    def __init__(self, config: RuntimeConfig, round_dir: str | None = None):
        self.config = config
        self.round_dir = Path(round_dir) if round_dir else Path.cwd()
        self._chaosblade_uids: dict[str, str] = {}
        self._lock = threading.Lock()

    def execute(
        self,
        task_dag: dict[str, Any],
        max_duration_sec: int = 300,
        *,
        cleanup: bool = True,
    ) -> ExecutionTrace:
        """
        Execute all tasks in topological order, respecting dependencies and
        start_after_sec offsets.
        """
        tasks = task_dag.get("tasks", {})
        edges = task_dag.get("edges", [])
        schedule = task_dag.get("schedule", {})

        trace = ExecutionTrace()
        for task_id in tasks:
            trace.tasks[task_id] = TaskResult(task_id=task_id)

        def run_task(task_id: str, spec: dict, scheduled_offset: float) -> None:
            tr = trace.tasks[task_id]

            # Wait for scheduled offset
            if scheduled_offset > 0:
                time.sleep(scheduled_offset)

            # Mark start
            tr.status = "running"
            tr.start_time = _now_iso()

            try:
                for action in spec.get("actions", []):
                    kind = action.get("kind", "")
                    try:
                        result = self._run_action(kind, action, task_id)
                        tr.stdout += str(result) + "\n"
                    except Exception as exc:
                        tr.stderr += str(exc) + "\n"
                        tr.errors.append(str(exc))
                tr.status = "completed" if not tr.errors else "failed"
            except Exception as exc:
                tr.status = "failed"
                tr.errors.append(str(exc))
                tr.stderr += str(exc) + "\n"
            finally:
                tr.end_time = _now_iso()

        dependencies: dict[str, list[str]] = {task_id: [] for task_id in tasks}
        for edge in edges:
            source = edge["source"] if isinstance(edge, dict) else edge.source
            target = edge["target"] if isinstance(edge, dict) else edge.target
            dependencies.setdefault(target, []).append(source)

        pending = set(tasks)
        futures: dict[Any, str] = {}
        deadline = time.monotonic() + max_duration_sec + 30
        with ThreadPoolExecutor(max_workers=max(1, min(len(tasks), 20))) as pool:
            while pending or futures:
                ready = sorted(
                    task_id for task_id in pending
                    if all(trace.tasks[dep].status in ("completed", "failed", "skipped")
                           for dep in dependencies.get(task_id, []))
                )
                for task_id in ready:
                    spec = tasks[task_id]
                    future = pool.submit(run_task, task_id, spec, schedule.get(task_id, 0.0))
                    futures[future] = task_id
                    pending.remove(task_id)

                if not futures:
                    for task_id in pending:
                        trace.tasks[task_id].status = "skipped"
                        trace.tasks[task_id].errors.append("task dependencies could not be scheduled")
                    break

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    done, not_done = wait(futures, timeout=0, return_when=FIRST_COMPLETED)
                else:
                    done, not_done = wait(futures, timeout=remaining, return_when=FIRST_COMPLETED)
                if not done:
                    for future, task_id in list(futures.items()):
                        future.cancel()
                        trace.tasks[task_id].status = "failed"
                        trace.tasks[task_id].errors.append("DAG execution exceeded max_duration_sec")
                    break
                for future in done:
                    task_id = futures.pop(future)
                    try:
                        future.result()
                    except Exception as exc:
                        trace.tasks[task_id].status = "failed"
                        trace.tasks[task_id].errors.append(str(exc))

        if cleanup:
            self.cleanup(task_dag, trace)

        return trace

    def cleanup(self, task_dag: dict[str, Any], trace: ExecutionTrace) -> ExecutionTrace:
        """Run deferred task cleanup after an observation window."""
        self._run_cleanup(task_dag, trace)
        return trace

    # -------------------------------------------------------------------------
    # Action dispatch
    # -------------------------------------------------------------------------

    def _run_action(self, kind: str, action: dict, task_id: str) -> Any:
        if kind in {"sql_workload", "raw_sql_workload"}:
            return self._run_sql_workload(action, task_id)
        elif kind == "raw_transaction_script":
            return self._run_raw_transaction_script(action)
        elif kind == "raw_command":
            return self._run_raw_command(action, task_id)
        elif kind == "benchbase_burst_command":
            return self._run_raw_command(action, task_id)
        elif kind == "logical_backup_command":
            return self._run_logical_backup_command(action)
        elif kind == "workload_ramp":
            return self._run_workload_ramp(action)
        elif kind == "benchbase_burst":
            return self._run_benchbase_burst(action, task_id)
        elif kind == "lock_conflict":
            return self._run_lock_conflict(action, task_id)
        elif kind == "chaosblade":
            return self._run_chaosblade(action, task_id)
        elif kind == "logical_backup":
            return self._run_backup(action)
        else:
            raise ValueError(f"Unknown action kind: {kind}")

    def _run_sql_workload(self, action: dict, task_id: str = "") -> dict:
        """Run a SQL workload in multiple threads."""
        import pymysql

        sql = action.get("sql", "SELECT 1")
        concurrency = action.get("concurrency", 4)
        duration_sec = action.get("duration_sec", 30)
        database = action.get("database", self.config.default_database)
        results: list[float] = []
        errors: list[str] = []
        connect_errors: list[str] = []
        lock = threading.Lock()
        stop_flag = threading.Event()

        def worker() -> None:
            conn = None
            try:
                conn = pymysql.connect(
                    host=self.config.mysql_host,
                    port=self.config.mysql_port,
                    user=self.config.mysql_user,
                    password=self.config.mysql_password,
                    database=database,
                    autocommit=bool(action.get("autocommit", True)),
                    connect_timeout=5,
                    read_timeout=max(10, int(duration_sec) + 10),
                    write_timeout=max(10, int(duration_sec) + 10),
                )
                cur = conn.cursor()
                deadline = time.time() + duration_sec
                while not stop_flag.is_set() and time.time() < deadline:
                    try:
                        t0 = time.perf_counter()
                        cur.execute(sql)
                        cur.fetchall()
                        with lock:
                            results.append((time.perf_counter() - t0) * 1000)
                    except Exception as exc:
                        with lock:
                            errors.append(str(exc))
                    time.sleep(0.01)
                cur.close()
            except Exception as exc:
                with lock:
                    message = str(exc)
                    errors.append(message)
                    connect_errors.append(message)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        threads = [threading.Thread(target=worker) for _ in range(concurrency)]
        for t in threads:
            t.start()
        deadline = time.time() + duration_sec + 5
        for t in threads:
            t.join(timeout=max(0, deadline - time.time()))
        stop_flag.set()

        results.sort()
        n = len(results)
        latency = {}
        if results:
            latency = {
                "min": round(results[0], 3),
                "p50": round(results[n // 2], 3),
                "p95": round(results[min(n - 1, int(n * 0.95))], 3),
                "max": round(results[-1], 3),
            }
        too_many = [err for err in errors if "1040" in err or "Too many connections" in err]
        payload = {
            "concurrency": concurrency,
            "duration_sec": duration_sec,
            "executions": len(results),
            "latency_ms": latency,
            "error_count": len(errors),
            "connect_error_count": len(connect_errors),
            "too_many_connections_count": len(too_many),
            "errors": errors[:20],
            "connect_errors": connect_errors[:20],
        }
        try:
            self.round_dir.mkdir(parents=True, exist_ok=True)
            artifact_name = f"{task_id}_mysql_raw_sql_workload.json" if task_id else f"mysql_sql_workload_{uuid.uuid4().hex[:8]}.json"
            artifact = self.round_dir / artifact_name
            artifact.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            payload["artifact"] = str(artifact)
        except Exception:
            pass
        return payload

    def _run_workload_ramp(self, action: dict) -> dict:
        """Gradually increase concurrency in stages."""
        database = action.get("database", self.config.default_database)
        stages = action.get("ramp_stages", [{"at_sec": 0, "connections": 10}])
        duration_sec = action.get("duration_sec", 60)
        sql = action.get("sql", "SELECT 1")
        results = {}

        for stage in stages:
            at_sec = stage.get("at_sec", 0)
            connections = stage.get("connections", 10)
            time.sleep(at_sec - sum(s.get("at_sec", 0) for s in stages[:stages.index(stage)]))
            import pymysql
            conns = []
            for _ in range(connections):
                c = pymysql.connect(
                    host=self.config.mysql_host, port=self.config.mysql_port,
                    user=self.config.mysql_user, password=self.config.mysql_password,
                    database=database,
                )
                conns.append(c)
            results[f"stage_{at_sec}s"] = {"connections": connections, "connected": True}
            time.sleep(min(5, duration_sec - at_sec))

        time.sleep(max(0, duration_sec - sum(s.get("at_sec", 0) + 5 for s in stages)))
        return results

    def _run_benchbase_burst(self, action: dict, task_id: str) -> dict:
        """Run an additional BenchBase client using a validated burst profile."""
        profile = validate_traffic_surge_profile(action.get("profile") or {})
        self.round_dir.mkdir(parents=True, exist_ok=True)
        config_path = self._materialize_benchbase_burst_config(profile, task_id)
        jar_path = _resolve_path(str(action.get("jar_path") or ".tools/benchbase-main/target/benchbase-mysql/benchbase.jar"))
        java_bin = str(action.get("java_bin") or "/opt/homebrew/opt/openjdk/bin/java")
        command = [
            java_bin,
            "-jar",
            str(jar_path),
            "-b",
            profile["benchmark"],
            "-c",
            str(config_path),
            "--create=false",
            "--load=false",
            "--execute=true",
        ]
        stdout_path = self.round_dir / f"{task_id}_benchbase_burst_stdout.log"
        stderr_path = self.round_dir / f"{task_id}_benchbase_burst_stderr.log"
        timeout_sec = float(profile["duration_sec"]) + 30.0
        with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open("w", encoding="utf-8") as stderr:
            proc = subprocess.Popen(
                command,
                cwd=str(jar_path.parent),
                stdout=stdout,
                stderr=stderr,
                text=True,
            )
            try:
                exit_code = proc.wait(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
                raise RuntimeError(f"BenchBase burst timed out after {timeout_sec:.1f}s")
        result = {
            "kind": "benchbase_burst",
            "pid": proc.pid,
            "exit_code": exit_code,
            "command": command,
            "runtime_config_path": str(config_path),
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "stdout_tail": _tail(stdout_path),
            "stderr_tail": _tail(stderr_path),
            "profile": profile,
        }
        if exit_code != 0:
            raise RuntimeError(f"BenchBase burst exited with {exit_code}: {_tail(stderr_path)}")
        return result

    def _materialize_benchbase_burst_config(self, profile: dict[str, Any], task_id: str) -> Path:
        source = _resolve_path(str(profile["config_path"]))
        if not source.exists():
            raise FileNotFoundError(f"BenchBase burst config not found: {source}")
        tree = ET.parse(source)
        root = tree.getroot()
        _set_text(root, ".//work/time", str(int(float(profile["duration_sec"]))))
        _set_text(root, "terminals", str(int(profile["terminals"])))
        rate = str(profile["rate"])
        _set_text(root, ".//works/work/rate", rate)
        _set_text(root, ".//work/rate", rate)
        transaction_types = benchbase_transaction_types(profile["benchmark"], str(source))
        weights = ",".join(str(_format_weight(profile["transaction_mix"].get(name, 0))) for name in transaction_types)
        _set_text(root, ".//work/weights", weights)
        _replace_jdbc_database(root, profile["database"])
        out = self.round_dir / f"{task_id}_benchbase_burst_config.xml"
        tree.write(out, encoding="utf-8", xml_declaration=True)
        return out

    def _run_lock_conflict(self, action: dict, task_id: str) -> dict:
        """Run holder/waiter lock conflict pattern."""
        database = action.get("database", self.config.default_database)
        table = action.get("table", "")
        key_column = action.get("key_column", "")
        holder_conc = action.get("holder_concurrency", 1)
        waiter_conc = action.get("waiter_concurrency", 4)
        hold_sec = action.get("hold_sec", 10.0)
        lock_type = action.get("lock_type", "record_lock")

        import pymysql

        holder_errors: list[str] = []
        waiter_errors: list[str] = []

        def holder():
            try:
                conn = pymysql.connect(
                    host=self.config.mysql_host, port=self.config.mysql_port,
                    user=self.config.mysql_user, password=self.config.mysql_password,
                    database=database,
                )
                cur = conn.cursor()
                if lock_type == "record_lock":
                    cur.execute(f"SELECT * FROM {table} LIMIT 1")
                    row = cur.fetchone()
                    if row:
                        key_val = row[0]
                        cur.execute(
                            f"SELECT * FROM {table} WHERE {key_column}=%s FOR UPDATE",
                            (key_val,),
                        )
                        time.sleep(hold_sec)
                conn.commit()
                cur.close()
                conn.close()
            except Exception as exc:
                holder_errors.append(str(exc))

        def waiter():
            try:
                time.sleep(0.5)  # let holder acquire lock first
                conn = pymysql.connect(
                    host=self.config.mysql_host, port=self.config.mysql_port,
                    user=self.config.mysql_user, password=self.config.mysql_password,
                    database=database,
                    connect_timeout=5,
                )
                cur = conn.cursor()
                if lock_type == "record_lock":
                    cur.execute(f"SELECT * FROM {table} LIMIT 1")
                    row = cur.fetchone()
                    if row:
                        key_val = row[0]
                        cur.execute(
                            f"UPDATE {table} SET {key_column}=%s WHERE {key_column}=%s",
                            (key_val, key_val),
                        )
                conn.commit()
                cur.close()
                conn.close()
            except Exception as exc:
                waiter_errors.append(str(exc))

        threads = (
            [threading.Thread(target=holder) for _ in range(holder_conc)]
            + [threading.Thread(target=waiter) for _ in range(waiter_conc)]
        )
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=hold_sec + 10)

        return {
            "holder_errors": holder_errors,
            "waiter_errors": waiter_errors,
        }

    def _run_raw_transaction_script(self, action: dict) -> dict:
        """Run multi-role MySQL transaction scripts from InputAnalysisAgent raw TaskSpecs."""
        import pymysql

        database = action.get("database", self.config.default_database)
        scripts = action.get("scripts") or []
        duration = float(action.get("duration_sec") or 30)
        errors: list[str] = []
        expected_errors: list[dict[str, Any]] = []
        step_results: list[dict[str, Any]] = []
        executed_steps = 0
        lock = threading.Lock()
        action_started_at = time.perf_counter()
        expected_error_codes = {int(code) for code in action.get("expected_error_codes", [])}

        def run_script(script: dict, worker_index: int) -> None:
            nonlocal executed_steps
            conn = None
            current_statement_active = False
            local_steps: list[dict[str, Any]] = []
            try:
                conn = pymysql.connect(
                    host=self.config.mysql_host,
                    port=self.config.mysql_port,
                    user=self.config.mysql_user,
                    password=self.config.mysql_password,
                    database=database,
                    autocommit=bool(script.get("autocommit", False)),
                    connect_timeout=5,
                    read_timeout=max(1.0, duration),
                    write_timeout=max(1.0, duration),
                )
                cur = conn.cursor()
                for step in script.get("steps") or []:
                    step_started = time.perf_counter()
                    if isinstance(step, str):
                        sql = step
                        remaining = duration - (step_started - action_started_at)
                        if remaining <= 0:
                            raise TimeoutError("raw_transaction_script action deadline exceeded")
                        if hasattr(conn, "_read_timeout"):
                            conn._read_timeout = max(0.01, remaining)
                        current_statement_active = True
                        cur.execute(sql)
                        current_statement_active = False
                    elif isinstance(step, dict) and step.get("sleep_sec") is not None:
                        sleep_sec = float(step.get("sleep_sec") or 0)
                        remaining = duration - (step_started - action_started_at)
                        if remaining <= 0:
                            raise TimeoutError("raw_transaction_script action deadline exceeded")
                        time.sleep(min(sleep_sec, remaining))
                        if sleep_sec > remaining:
                            raise TimeoutError("raw_transaction_script action deadline exceeded")
                        sql = None
                    elif isinstance(step, dict) and step.get("sql"):
                        sql = str(step["sql"])
                        remaining = duration - (step_started - action_started_at)
                        if remaining <= 0:
                            raise TimeoutError("raw_transaction_script action deadline exceeded")
                        if hasattr(conn, "_read_timeout"):
                            conn._read_timeout = max(0.01, remaining)
                        current_statement_active = True
                        cur.execute(sql)
                        current_statement_active = False
                    else:
                        continue
                    row_count = 0
                    result_sample: list[str] = []
                    if sql is not None and getattr(cur, "description", None):
                        rows = cur.fetchmany(10)
                        row_count = len(rows)
                        result_sample = [str(row)[:500] for row in rows[:5]]
                    local_steps.append({
                        "sql": sql,
                        "elapsed_ms": round((time.perf_counter() - step_started) * 1000.0, 3),
                        "elapsed_since_action_start_sec": round(time.perf_counter() - action_started_at, 6),
                        "row_count_sampled": row_count,
                        "result_sample": result_sample,
                        "rowcount": getattr(cur, "rowcount", None) if sql is not None else None,
                    })
                    with lock:
                        executed_steps += 1
                if not bool(script.get("autocommit", False)):
                    conn.commit()
                cur.close()
            except Exception as exc:
                error_code = exc.args[0] if getattr(exc, "args", None) else None
                cancel_result = None
                if conn is not None and current_statement_active and (
                    error_code in {2006, 2013}
                    or isinstance(exc, TimeoutError)
                    or "timed out" in str(exc).lower()
                ):
                    try:
                        connection_id = int(conn.thread_id())
                        self._kill_mysql_query(pymysql, connection_id)
                        cancel_result = {"connection_id": connection_id, "status": "cancelled"}
                    except Exception as cancel_exc:
                        cancel_result = {"status": "failed", "error": str(cancel_exc)}
                with lock:
                    if isinstance(error_code, int) and error_code in expected_error_codes:
                        expected_errors.append({
                            "role": script.get("role", "script"),
                            "worker_index": worker_index,
                            "code": error_code,
                            "message": str(exc),
                            "sql": locals().get("sql"),
                            "elapsed_ms": round((time.perf_counter() - locals().get("step_started", action_started_at)) * 1000.0, 3),
                            "elapsed_since_action_start_sec": round(time.perf_counter() - action_started_at, 6),
                        })
                    else:
                        message = f"{script.get('role', 'script')}[{worker_index}]: {exc}"
                        if cancel_result is not None:
                            message += f"; server_query_cancel={cancel_result}"
                        errors.append(message)
                    if cancel_result is not None:
                        local_steps.append({
                            "sql": locals().get("sql"),
                            "elapsed_ms": round((time.perf_counter() - locals().get("step_started", action_started_at)) * 1000.0, 3),
                            "elapsed_since_action_start_sec": round(time.perf_counter() - action_started_at, 6),
                            "error": str(exc),
                            "server_query_cancel": cancel_result,
                        })
                if conn is not None:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
            finally:
                with lock:
                    step_results.extend({
                        "role": script.get("role", "script"),
                        "worker_index": worker_index,
                        **item,
                    } for item in local_steps)
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        threads: list[threading.Thread] = []
        for script in scripts:
            concurrency = max(1, int(script.get("concurrency") or action.get("concurrency") or 1))
            for index in range(concurrency):
                thread = threading.Thread(target=run_script, args=(script, index))
                thread.start()
                threads.append(thread)
        deadline = time.time() + duration + 25
        for thread in threads:
            thread.join(timeout=max(0.1, deadline - time.time()))
        alive = sum(1 for thread in threads if thread.is_alive())
        result = {
            "kind": "raw_transaction_script",
            "database": database,
            "thread_count": len(threads),
            "executed_steps": executed_steps,
            "step_results": step_results,
            "expected_errors": expected_errors,
            "error_count": len(errors),
            "errors": errors[:10],
            "alive_threads_after_timeout": alive,
        }
        if errors or alive:
            raise RuntimeError(f"raw_transaction_script failed: {result}")
        return result

    def _kill_mysql_query(self, pymysql_module: Any, connection_id: int) -> None:
        if connection_id <= 0:
            raise ValueError("invalid MySQL connection id")
        control = pymysql_module.connect(
            host=self.config.mysql_host,
            port=self.config.mysql_port,
            user=self.config.mysql_user,
            password=self.config.mysql_password,
            autocommit=True,
            connect_timeout=5,
        )
        try:
            with control.cursor() as cursor:
                cursor.execute(f"KILL QUERY {connection_id}")
        finally:
            control.close()

    def _run_raw_command(self, action: dict, task_id: str) -> dict:
        command = action.get("command") or []
        if not isinstance(command, list) or not all(isinstance(part, str) and part for part in command):
            raise ValueError("raw_command.command must be a non-empty argv string array")
        duration = float(action.get("duration_sec") or 30)
        cwd = action.get("cwd") or None
        env = None
        if isinstance(action.get("env"), dict):
            import os
            env = {**os.environ, **{str(k): str(v) for k, v in action["env"].items()}}
        proc = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=duration + 10)
        result = {"kind": "raw_command", "command": command, "returncode": proc.returncode, "stdout": proc.stdout[-4000:], "stderr": proc.stderr[-4000:]}
        if proc.returncode != 0:
            raise RuntimeError(f"raw_command exited with {proc.returncode}: {proc.stderr[-1000:]}")
        return result

    def _run_logical_backup_command(self, action: dict) -> dict:
        command = action.get("command") or []
        if not isinstance(command, list) or not all(isinstance(part, str) and part for part in command):
            raise ValueError("logical_backup_command.command must be a non-empty argv string array")
        duration = float(action.get("duration_sec") or 120)
        proc = subprocess.run(command, capture_output=True, text=True, timeout=duration + 10)
        result = {"kind": "logical_backup_command", "command": command, "returncode": proc.returncode, "stdout_len": len(proc.stdout), "stderr": proc.stderr[-4000:]}
        if proc.returncode != 0:
            raise RuntimeError(f"logical_backup_command exited with {proc.returncode}: {proc.stderr[-1000:]}")
        return result

    def _run_chaosblade(self, action: dict, task_id: str) -> dict:
        binary = action.get("chaosblade_path") or self.config.chaosblade_path
        directory = self.round_dir / "chaosblade" / uuid.uuid4().hex
        directory.mkdir(parents=True)
        args = chaosblade.arguments(action, directory)
        log = Path(binary).resolve().parent / "logs/chaosblade.log"
        offset = log.stat().st_size if log.exists() else 0
        uid = chaosblade.invoke(binary, *args)
        if not isinstance(uid, str) or not uid:
            raise RuntimeError(f"ChaosBlade returned no UID: {uid}")
        with self._lock:
            self._chaosblade_uids[uid] = binary
        record = {"task_id": task_id, "uid": uid, "resource_type": action["resource_type"],
                  "arguments": args, "started_at": _now_iso(), "status": "created"}
        path = directory / "injection.json"
        record["backend"] = "chaosblade"
        fallback = None
        try:
            path.write_text(json.dumps(record, indent=2))
            started = time.monotonic()
            if chaosblade.platform.system() == "Darwin" and action["resource_type"] != "network":
                fallback = chaosblade.mac_worker_error(uid, binary, action["resource_type"], offset, record)
            if not fallback:
                time.sleep(max(0, action["duration_sec"] - (time.monotonic() - started)))
        finally:
            chaosblade.destroy(binary, uid)
            with self._lock:
                self._chaosblade_uids.pop(uid, None)
            record.update(status="Destroyed", ended_at=_now_iso())
            path.write_text(json.dumps(record, indent=2))
        if fallback:
            record.update(backend="local_pressure", blade_status="Destroyed", fallback_reason=fallback, status="running",
                          fallback_started_at=_now_iso())
            path.write_text(json.dumps(record, indent=2))
            record["measurements"] = chaosblade.local_pressure(action, directory)
            record.update(status="completed", ended_at=_now_iso())
            path.write_text(json.dumps(record, indent=2))
        return record

    def _run_backup(self, action: dict) -> dict:
        """Run mysqldump on a table."""
        database = action.get("database", self.config.default_database)
        table = action.get("table", "")
        tool = action.get("tool", "mysqldump")

        if tool == "mysqldump":
            cmd = [
                "mysqldump",
                f"--host={self.config.mysql_host}",
                f"--port={self.config.mysql_port}",
                f"--user={self.config.mysql_user}",
                f"--password={self.config.mysql_password}",
                "--single-transaction",
                database, table,
            ]
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=120,
                )
                return {"returncode": result.returncode, "stdout_len": len(result.stdout)}
            except Exception as exc:
                return {"error": str(exc)}
        return {"error": f"Unknown backup tool: {tool}"}

    # -------------------------------------------------------------------------
    # Cleanup
    # -------------------------------------------------------------------------

    def _run_cleanup(self, task_dag: dict, trace: ExecutionTrace) -> None:
        """Run task and action cleanup before ending the injection phase."""
        for task_id, task in reversed(list((task_dag.get("tasks") or {}).items())):
            for action in reversed(task.get("actions") or []):
                cleanup_command = action.get("cleanup_command")
                if cleanup_command:
                    try:
                        self._run_raw_command({
                            "command": cleanup_command,
                            "duration_sec": 10,
                            "cwd": action.get("cwd"),
                            "env": action.get("env"),
                        }, f"{task_id}_action_cleanup")
                    except Exception as exc:
                        trace.cleanup_errors.append(f"{task_id} action cleanup failed: {exc}")
            for action in task.get("cleanup_actions") or []:
                try:
                    self._run_action(action.get("kind", ""), action, f"{task_id}_cleanup")
                except Exception as exc:
                    trace.cleanup_errors.append(f"{task_id} cleanup action failed: {exc}")

        for uid, binary in self._chaosblade_uids.items():
            try:
                chaosblade.destroy(binary, uid)
            except Exception as exc:
                trace.cleanup_errors.append(f"Failed to destroy {uid}: {exc}")
        self._chaosblade_uids.clear()
        trace.cleanup_status = "completed" if not trace.cleanup_errors else "partial_failure"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _resolve_path(path: str) -> Path:
    p = Path(path).expanduser()
    if p.is_absolute():
        return p
    return (Path.cwd() / p).resolve()


def _tail(path: Path, limit: int = 4000) -> str:
    try:
        if not path.exists():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
        return text[-limit:]
    except Exception:
        return ""


def _format_weight(value: Any) -> str:
    numeric = float(value)
    if numeric.is_integer():
        return str(int(numeric))
    return f"{numeric:g}"


def _set_text(root: ET.Element, path: str, value: str) -> None:
    elems = root.findall(path)
    if elems:
        for elem in elems:
            elem.text = value
        return
    if path == "terminals":
        ET.SubElement(root, "terminals").text = value
        return
    if path.endswith("/rate") or path.endswith("/weights") or path.endswith("/time"):
        work = root.find(".//work")
        if work is not None:
            ET.SubElement(work, path.rsplit("/", 1)[-1]).text = value


def _replace_jdbc_database(root: ET.Element, database: str) -> None:
    for elem in root.iter():
        if elem.text and "jdbc:mysql://" in elem.text:
            elem.text = re.sub(
                r"(jdbc:mysql://[^/]+/)([^?]+)",
                rf"\g<1>{database}",
                elem.text,
                count=1,
            )
