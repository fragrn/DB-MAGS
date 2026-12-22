"""PostgreSQL adapters for the shared Direct sampler and task executor."""
import json

from InputAnalysisAgent.db_adapters import PostgresAdapter
from post_agent_support.executor import Executor


class Metrics:
    def __init__(self, database):
        self.database = database
        self.adapter = PostgresAdapter()

    def collect(self):
        sql = """SELECT json_build_object(
        'active_connections', (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()),
        'waiting_connections', (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock'),
        'xact_commit', xact_commit, 'xact_rollback', xact_rollback,
        'blks_read', blks_read, 'blks_hit', blks_hit,
        'temp_bytes',temp_bytes,'deadlocks',deadlocks)
        FROM pg_stat_database WHERE datname=current_database()"""
        return json.loads(self.adapter.execute(self.database, sql, tuples_only=True).strip())


class PGExecutor(Executor):
    def _run_action(self, kind, action, task_id):
        adapter = PostgresAdapter()
        if kind in {"raw_sql_workload", "sql_workload"}:
            return adapter.run_sql_workload(action, task_id=task_id, round_dir=self.round_dir)
        if kind == "raw_transaction_script":
            return adapter.run_transaction_script(action, task_id=task_id, round_dir=self.round_dir)
        return super()._run_action(kind, action, task_id)
