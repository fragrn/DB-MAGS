import unittest

from post_agent_support.config import RuntimeConfig
from post_agent_support.safety import SafetyChecker


def _dag(sql):
    return {
        "tasks": {
            "ddl_task": {
                "task_type": "raw_transaction_script",
                "actions": [{
                    "kind": "raw_transaction_script",
                    "duration_sec": 1,
                    "scripts": [{"role": "session", "steps": [sql]}],
                }],
            }
        },
        "edges": [],
        "schedule": {},
    }


class IsolatedDatabaseDDLTests(unittest.TestCase):
    def setUp(self):
        self.checker = SafetyChecker(RuntimeConfig())

    def test_alter_table_is_rejected_by_default(self):
        result = self.checker.check(_dag("ALTER TABLE account DROP FOREIGN KEY account_fk"))
        self.assertFalse(result.approved)
        self.assertTrue(any("ALTER" in reason for reason in result.reasons))

    def test_alter_table_can_be_allowed_for_assigned_isolated_database(self):
        result = self.checker.check(
            _dag("ALTER TABLE account DROP FOREIGN KEY account_fk"),
            allow_alter_table=True,
        )
        self.assertTrue(result.approved, result.reasons)

    def test_allow_alter_does_not_allow_drop_table(self):
        result = self.checker.check(
            _dag("DROP TABLE account"),
            allow_alter_table=True,
        )
        self.assertFalse(result.approved)
        self.assertTrue(any("DROP" in reason for reason in result.reasons))

    def test_drop_table_allowed_only_in_assigned_database(self):
        result = self.checker.check(
            _dag("DROP TABLE `repro_case`.`large_table`"),
            allow_drop_table_in_assigned_database=True,
            assigned_database="repro_case",
        )
        self.assertTrue(result.approved, result.reasons)

    def test_drop_table_rejected_for_other_database(self):
        result = self.checker.check(
            _dag("DROP TABLE `other_db`.`large_table`"),
            allow_drop_table_in_assigned_database=True,
            assigned_database="repro_case",
        )
        self.assertFalse(result.approved)
        self.assertTrue(any("DROP" in reason for reason in result.reasons))


if __name__ == "__main__":
    unittest.main()
