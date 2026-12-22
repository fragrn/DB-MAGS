from pathlib import Path
from unittest.mock import Mock

from InputAnalysisAgent.benchbase import configuration, profile
from InputAnalysisAgent.db_adapters import PostgresConfig
from InputAnalysisAgent.runtime import ReproductionRuntime


def test_pg_profile_uses_pg_jdbc_and_credentials(monkeypatch):
    from InputAnalysisAgent import benchbase
    source = Path(__file__).resolve().parents[1] / ".tools/benchbase-main"
    monkeypatch.setattr(benchbase, "home", lambda dbms="mysql": source)
    config = PostgresConfig(host="127.0.0.1", user="tester", port=5433, password="example")
    for name in ("tpcc", "tpch"):
        xml = configuration(config, "repro_pg", profile(name), 90, "postgres")
        assert xml.findtext("url").startswith("jdbc:postgresql://127.0.0.1:5433/repro_pg?")
        assert xml.findtext("username") == "tester"
        assert xml.findtext("works/work/time") == "90"
        assert xml.findtext("type") == "POSTGRES"


def test_pg_reset_never_connects_to_mysql(monkeypatch):
    from InputAnalysisAgent import runtime
    adapter = Mock()
    adapter.config.maintenance_db = "postgres"
    monkeypatch.setattr(runtime, "PostgresAdapter", lambda: adapter)
    monkeypatch.setattr("pymysql.connect", Mock(side_effect=AssertionError("wrong DBMS")))
    ReproductionRuntime()._drop_assigned_database("repro_pg", dbms="postgresql")
    adapter.execute.assert_called_once_with("postgres", 'DROP DATABASE IF EXISTS "repro_pg" WITH (FORCE)')
