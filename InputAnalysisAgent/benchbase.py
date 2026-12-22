"""Managed MySQL BenchBase background profiles for Direct runs."""
import os
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path


def home(dbms="mysql"):
    default = Path(__file__).resolve().parents[1] / f".tools/benchbase-main/target/benchbase-{dbms}"
    return Path(os.environ.get("DBMAGS_BENCHBASE_PG_HOME" if dbms == "postgres" else "DBMAGS_BENCHBASE_HOME", default)).resolve()


def profile(benchmark, concurrency=1):
    name = benchmark.lower().replace("-", "")
    if name not in ("tpcc", "tpch"):
        raise ValueError("Choose tpcc or tpch")
    return {"enabled": True, "method": "benchbase", "benchmark": name,
            "concurrency": concurrency, "scale_factor": 1 if name == "tpcc" else 0.01}


def configuration(config, database, spec, seconds, dbms="mysql"):
    name = profile(spec["benchmark"])["benchmark"]
    doc = ET.parse((home() if dbms == "mysql" else home(dbms)) / f"config/{dbms}/sample_{name}_config.xml")
    root = doc.getroot()
    params = root.findtext("url").partition("?")[2]
    url = "" if dbms == "postgres" else f"jdbc:mysql://{config.mysql_host}:{config.mysql_port}/{database}?{params}"
    if dbms == "postgres":
        url = f"jdbc:postgresql://{config.host or 'localhost'}:{config.port}/{database}?sslmode=disable&reWriteBatchedInserts=true"
    user = config.user if dbms == "postgres" else config.mysql_user
    password = config.password if dbms == "postgres" else config.mysql_password
    for key, value in {"url": url, "username": user or os.getenv("USER", ""), "password": password,
                       "terminals": spec.get("concurrency", 1),
                       "scalefactor": spec.get("scale_factor", profile(name)["scale_factor"])}.items():
        root.find(key).text = str(value)
    # TPC-H ships with serial, single-pass phases. Use one timed mixed phase.
    works = root.find("works")
    weights = works.findtext("work/weights")
    works.clear()
    work = ET.SubElement(works, "work")
    for key, value in {"time": seconds, "rate": spec.get("rate", "unlimited"), "weights": weights}.items():
        ET.SubElement(work, key).text = str(value)
    return doc


@contextmanager
def workload_database(config, dbms="mysql"):
    """Keep benchmark DDL separate and cancel outstanding JDBC queries after JVM exit."""
    if dbms == "postgres":
        from InputAnalysisAgent.db_adapters import PostgresAdapter
        adapter = PostgresAdapter(config)
        database = "repro_bench_" + uuid.uuid4().hex
        adapter.create_database_if_not_exists(database)
        try:
            yield database
        finally:
            adapter.execute(config.maintenance_db, f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        return
    import pymysql
    database = "repro_bench_" + uuid.uuid4().hex
    with pymysql.connect(host=config.mysql_host, port=config.mysql_port, user=config.mysql_user,
                         password=config.mysql_password, autocommit=True) as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"CREATE DATABASE `{database}`")
            try:
                yield database
            finally:
                conn.ping(reconnect=True)
                cursor.execute("SHOW PROCESSLIST")
                for row in cursor.fetchall():
                    if row[3] == database:
                        try:
                            cursor.execute(f"KILL CONNECTION {int(row[0])}")
                        except pymysql.MySQLError as exc:
                            if exc.args[0] != 1094:  # worker disconnected concurrently
                                raise
                cursor.execute(f"DROP DATABASE `{database}`")


@contextmanager
def background(config, blueprint, run_dir):
    dbms = "postgres" if blueprint.incident_spec.dbms == "postgresql" else "mysql"
    if dbms == "postgres":
        from InputAnalysisAgent.db_adapters import PostgresConfig
        config = PostgresConfig.from_env()
    spec = blueprint.workload_spec
    name = profile(spec["benchmark"])["benchmark"]
    duration = int(blueprint.experiment_request["max_duration_sec"]) + 120
    jar = home(dbms) / "benchbase.jar"
    if not jar.exists():
        raise FileNotFoundError("Install the matching BenchBase distribution and configure its home directory")
    log = run_dir / "benchbase.log"
    with workload_database(config, dbms) as database, tempfile.TemporaryDirectory() as tmp, log.open("w") as output:
        xml = Path(tmp) / "workload.xml"
        configuration(config, database, spec, duration, dbms).write(xml, encoding="utf-8")
        cmd = [os.getenv("DBMAGS_JAVA", "java"), "-jar", str(jar), "-b", name, "-c", str(xml),
               "--create=true", "--load=true", "--execute=true", "-d", str(run_dir / "benchbase")]
        proc = subprocess.Popen(cmd, cwd=home(dbms), stdout=output, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 600
            while "PHASE START" not in log.read_text(errors="replace"):
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"BenchBase startup failed, see {log}")
                time.sleep(.25)
            yield {"enabled": True, "status": lambda: {"running": proc.poll() is None, "errors": []}}
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
