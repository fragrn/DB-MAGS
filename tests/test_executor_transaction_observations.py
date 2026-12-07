import sys
import types
import time
import unittest
from unittest.mock import patch

from post_agent_support.config import RuntimeConfig
from post_agent_support.executor import Executor


class _Cursor:
    description = None
    rowcount = 1

    def __init__(self):
        self.sql = None

    def execute(self, sql):
        self.sql = sql
        self.description = (("value",),) if sql.startswith("SELECT") else None
        if sql == "UPDATE deadlock_target SET value = value + 1 WHERE id = 2":
            raise Exception(1213, "Deadlock found when trying to get lock")

    def fetchmany(self, _limit):
        return [(1,)]

    def close(self):
        pass


class _Connection:
    def cursor(self):
        return _Cursor()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass

    def thread_id(self):
        return 123


class _TimedOutCursor(_Cursor):
    def execute(self, sql):
        self.sql = sql
        raise Exception(2013, "Lost connection to MySQL server during query (The read operation timed out)")


class _KillCursor:
    description = None
    rowcount = 0

    def __init__(self, statements):
        self.statements = statements

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql):
        self.statements.append(sql)


class _KillConnection:
    def __init__(self, statements):
        self.statements = statements

    def cursor(self):
        return _KillCursor(self.statements)

    def close(self):
        pass


class RawTransactionObservationTests(unittest.TestCase):
    def test_step_timings_results_and_expected_deadlock_are_recorded(self):
        fake_pymysql = types.SimpleNamespace(connect=lambda **_kwargs: _Connection())
        executor = Executor(RuntimeConfig())
        action = {
            "database": "repro_test",
            "duration_sec": 2,
            "expected_error_codes": [1213],
            "scripts": [
                {
                    "role": "holder",
                    "steps": ["SELECT 1", {"sleep_sec": 0.001}],
                },
                {
                    "role": "deadlock_victim",
                    "steps": ["UPDATE deadlock_target SET value = value + 1 WHERE id = 2"],
                },
            ],
        }
        with patch.dict(sys.modules, {"pymysql": fake_pymysql}):
            result = executor._run_raw_transaction_script(action)

        self.assertEqual(result["error_count"], 0)
        self.assertEqual(result["expected_errors"][0]["code"], 1213)
        self.assertEqual(
            result["expected_errors"][0]["sql"],
            "UPDATE deadlock_target SET value = value + 1 WHERE id = 2",
        )
        self.assertEqual({step["role"] for step in result["step_results"]}, {"holder"})
        select_result = result["step_results"][0]
        self.assertGreaterEqual(select_result["elapsed_ms"], 0)
        self.assertEqual(select_result["result_sample"], ["(1,)"])

    def test_unexpected_sql_error_still_fails_action(self):
        fake_pymysql = types.SimpleNamespace(connect=lambda **_kwargs: _Connection())
        executor = Executor(RuntimeConfig())
        action = {
            "database": "repro_test",
            "duration_sec": 2,
            "scripts": [{"role": "worker", "steps": [
                "UPDATE deadlock_target SET value = value + 1 WHERE id = 2"
            ]}],
        }
        with patch.dict(sys.modules, {"pymysql": fake_pymysql}):
            with self.assertRaisesRegex(RuntimeError, "raw_transaction_script failed"):
                executor._run_raw_transaction_script(action)

    def test_lost_connection_cancels_server_side_query(self):
        statements = []
        connections = [_Connection()]

        def connect(**_kwargs):
            if connections:
                conn = connections.pop(0)
                conn.cursor = lambda: _TimedOutCursor()
                return conn
            return _KillConnection(statements)

        fake_pymysql = types.SimpleNamespace(connect=connect)
        executor = Executor(RuntimeConfig())
        action = {
            "database": "repro_test",
            "duration_sec": 1,
            "scripts": [{"role": "slow_delete", "steps": ["DELETE FROM t WHERE id > 0"]}],
        }
        with patch.dict(sys.modules, {"pymysql": fake_pymysql}):
            with self.assertRaisesRegex(RuntimeError, "server_query_cancel=.*cancelled"):
                executor._run_raw_transaction_script(action)

        self.assertEqual(statements, ["KILL QUERY 123"])

    def test_sleep_step_cannot_extend_action_deadline(self):
        fake_pymysql = types.SimpleNamespace(connect=lambda **_kwargs: _Connection())
        executor = Executor(RuntimeConfig())
        action = {
            "database": "repro_test",
            "duration_sec": 0.05,
            "scripts": [{"role": "bounded_wait", "steps": [{"sleep_sec": 0.2}]}],
        }
        started = time.perf_counter()
        with patch.dict(sys.modules, {"pymysql": fake_pymysql}):
            with self.assertRaisesRegex(RuntimeError, "action deadline exceeded"):
                executor._run_raw_transaction_script(action)
        self.assertLess(time.perf_counter() - started, 0.2)


if __name__ == "__main__":
    unittest.main()
