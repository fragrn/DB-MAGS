import unittest

from db_repro_agent.metrics.mysql_metrics import MySQLMetricsProvider


class _Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, _query, _params):
        self.calls += 1

    def fetchall(self):
        return self.rows


class _Connection:
    open = True

    def __init__(self, rows):
        self._cursor = _Cursor(rows)
        self.closed = False

    def cursor(self):
        return self._cursor

    def close(self):
        self.closed = True
        self.open = False


class _Adapter:
    def __init__(self):
        self.connections = []

    def connect(self):
        rows = [
            {"Variable_name": name, "Value": "7"}
            for name in MySQLMetricsProvider.STATUS_NAMES
        ]
        connection = _Connection(rows)
        self.connections.append(connection)
        return connection


class PersistentMySQLMetricsConnectionTests(unittest.TestCase):
    def test_status_sampling_reuses_preopened_observer_connection(self):
        adapter = _Adapter()
        provider = MySQLMetricsProvider(adapter, persistent_connection=True)

        first = provider._read_status()
        second = provider._read_status()

        self.assertEqual(first["Max_used_connections"], 7.0)
        self.assertEqual(second["Max_used_connections"], 7.0)
        self.assertEqual(len(adapter.connections), 1)
        self.assertEqual(adapter.connections[0]._cursor.calls, 2)
        provider.close()
        self.assertTrue(adapter.connections[0].closed)

    def test_default_sampling_keeps_existing_adapter_path(self):
        class Result:
            success = True
            error_message = None
            data = [{"Variable_name": "Threads_connected", "Value": "2"}]

        class NonPersistentAdapter:
            def execute_readonly(self, _query, _params):
                return Result()

        provider = MySQLMetricsProvider(NonPersistentAdapter())
        self.assertEqual(provider._read_status(), {"Threads_connected": 2.0})


if __name__ == "__main__":
    unittest.main()
