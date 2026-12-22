# InputAnalysisAgent

## LangChain + DeepSeek

Use Python 3.11+, a local experimental MySQL instance configured for the
existing Runtime, and `DEEPSEEK_API_KEY` (on macOS the driver also checks
the current user's `claude-code-deepseek` Keychain entry). Run from the repository root.

```bash
python -m pip install -e '.[langchain]'
python -m InputAnalysisAgent.cli langchain-auto \
  --input post/slowsql/152446-mysql-slow-select-query.txt \
  --output-root InputAnalysisExperiment_runs/langchain_152446 \
  --max-reflections 1
```

The driver calls DeepSeek directly. Set `--model` or `DEEPSEEK_MODEL` to
override `deepseek-flash`. Each stage receives the post and saved evidence.
Inspect `attempt_codex_*/langchain_decisions/` for prompts and tool calls.
Use `langchain-resume --run-dir <run-directory>` for an interrupted run.
A completed evaluation can still report partial or unsuccessful reproduction.

New LangChain runs use Direct mode. The diagram-free workflow is plan → prepare →
execute → evaluate → optional reflection. There is no trial run or mandatory
EXPLAIN. The agent can request schema, statistics and EXPLAIN after execution.
The run stores LangGraph checkpoints in `agent.sqlite`, attempt summaries in
`agent_memory.json`, and the immutable first evaluation contract in
`evaluation_spec.json`. An interrupted decision can resume with the same tool
context. A technical failure is recorded separately. Avoid concurrent resumes.

MySQL Direct starts the selected background before the 3 s warmup, records
5 s of baseline, runs the full injection DAG, cleans up, and records 5 s of
recovery. Sampling is every second. See `metrics_timeline.jsonl` and
`metrics_snapshots.json`. PostgreSQL Direct uses the same sampling lifecycle with PG statistics. SQL Server retains its existing executor.
MySQL generation SQL supports `FROM {sequence:18000} AS seq` for integers
`seq.n` from 1 through 18000.

Omit `workload_spec` for no background. For custom SQL use
`{"enabled":true,"method":"sql","queries":["SELECT 1"],"concurrency":1}`.
The `benchbase_tpcc` and `benchbase_tpch` tools return profiles for the Runtime.
Set `DBMAGS_BENCHBASE_HOME` to an extracted MySQL distribution containing
`benchbase.jar`, `lib/` and `config/mysql/` (default
`.tools/benchbase-main/target/benchbase-mysql`). A compatible Java executable
must be on PATH or supplied in `DBMAGS_JAVA`. Each benchmark uses a separate
temporary database on the same MySQL server. Use custom SQL for contention on
the incident tables. The profiles are background traffic, not audited TPC scores.

## Session-driven reproduction modes

Use Python 3.11 or newer for propagation integration. Existing runs and new
runs default to `direct`; no graph is required and the existing TaskSpec
executor is unchanged. The external Session can opt in when creating a run:

```python
runtime = CodexRuntime()
run = runtime.create(post, output_root, reproduction_mode="propagation",
                     max_reflections=1)
```

After preparation and accepted calibration, `advance()` requests `submit_graph`.
Submit a payload with `graph` (the db_repro_agent AnomalyGraph contract),
`active_injection_nodes`, and `observation_spec` (node ID to non-empty evidence
objective). TaskSpec metadata.root_cause values must exactly cover the approved
injection nodes. The graph is frozen before execution; reflection creates a new
attempt requiring a fresh graph. The configured mode is retained across attempts.

After execution, `advance()` requests `submit_propagation_evaluation`. Its payload
is `{"observations": [{"observation": {"node_id": "...", "hit": true,
"timestamp_sec": 1, "metrics": {}}, "evidence_references": ["execution_bundle.json"]}]}`.
The Session interprets actual evidence; references must point inside the current
attempt. Missing observations are listed in `missing_evidence` and prevent graph
success. All nodes (including injection nodes) and edge timing constraints must
pass before the final evaluation can claim success. Timing consistency alone is
not proof of causality. Session decisions are not internal LLM API calls.

This initial integration reuses graph validation/evaluation while retaining the
post TaskSpec execution path. It does not yet replace execution with the new
Action DAG/PropagationRunner, implement new warmup/baseline/recovery sampling,
or expose the mode on the internal-LLM `run` CLI or independent `codex-auto`.
Use the external CodexRuntime interface above, not those model-driven controllers.

`InputAnalysisAgent` converts a DBA forum post into a mechanism-level anomaly
reproduction. It separates evidence from assumptions, designs synthetic data,
calibrates with `EXPLAIN`, compiles raw TaskSpecs, executes them through the
existing DB-MAGS executor, and evaluates symptom/mechanism hits.

The legacy analysis-only command remains available:

```bash
python3 -m InputAnalysisAgent.cli --input post.txt --output plan.json
```

Run a resumable reproduction:

```bash
python3 -m InputAnalysisAgent.cli run \
  --input post.txt \
  --output-root InputAnalysisExperiment_runs \
  --interaction checkpoint
```

Exit code `2` means the run is waiting for a human decision. Review
`hitl_request.json` and the blueprint artifacts, then resume:

```bash
python3 -m InputAnalysisAgent.cli resume \
  --run-dir InputAnalysisExperiment_runs/<run_id> \
  --decision approve
```

To revise controlled fields, provide a JSON Merge Patch:

```bash
python3 -m InputAnalysisAgent.cli resume \
  --run-dir InputAnalysisExperiment_runs/<run_id> \
  --decision revise \
  --patch revision.json
```

Use `--decision feedback --feedback "..."` to ask the agent to regenerate the
blueprint from DBA guidance. Human decisions cannot modify source evidence or
bypass hard SQL/command safety checks.

Transient planner failures can be retried in the same run directory:

```bash
python3 -m InputAnalysisAgent.cli resume \
  --run-dir InputAnalysisExperiment_runs/<run_id> \
  --decision retry
```

The ReAct request timeout and attempt count are configurable through
`INPUT_ANALYSIS_LLM_TIMEOUT_SEC` (default `300`) and
`INPUT_ANALYSIS_LLM_MAX_ATTEMPTS` (default `2`).

Version 1 executes MySQL-compatible reproductions. DBMS-specific incidents for
unsupported environments are marked `blocked` and routed to Human-in-the-loop
instead of being translated into a misleading MySQL substitute.

For slow-log incidents, the runtime records a pre-execution FILE/TABLE cursor and
writes `slow_log_marker.json` plus `slow_log_evidence.json`. Success requires an
incremental fast target query entry, positive `Rows_examined`, matching EXPLAIN
calibration, and an executed plan that enables `log_queries_not_using_indexes`.
Global variables must be restored through TaskSpec `cleanup_actions`.

After data preparation, Calibration runs a dedicated ReAct loop that must call
`explain_sql` for every declared calibration query. The LLM judges the raw plan
against each query's natural-language `objective` and `expected_evidence`; the
runtime validates tool coverage and output structure but does not apply a
rule-based execution-plan matcher.

### Claude Code CLI propagation runs

With Claude Code installed and authenticated, start a propagation experiment:

```sh
python -m InputAnalysisAgent.cli claude-auto --input post.txt --output-root InputAnalysisExperiment_runs
```

Use `--hitl` and/or `--review` to require the existing approval gates.
After an approval or an interrupted Claude decision, resume with:

```sh
python -m InputAnalysisAgent.cli claude-resume --run-dir <run-directory>
```

The controller uses the existing runtime for database preparation, EXPLAIN,
fault execution and evaluation checks. Claude supplies stage decisions. If
Claude requests an environment or capability probe, Python runs the existing
read-only inspection interface. Prompts and CLI responses are stored in each
attempt's `claude_decisions/` directory. A runtime technical failure must be
handled through the existing technical retry interface before resuming.

Claude runs persist one session ID per experiment in claude_session.json.
Run resume from the same checkout with the same Claude profile. Built-in tools
use normal CLI permissions. The experiment MCP server provides status, schema,
inspection, paged artifacts and metrics. Only the current Runtime action can
be requested. The parent applies it once after the turn and reports validation
errors to the same session. See claude_decisions/*/tools.jsonl for tool calls.
--decision-retries defaults to 2 additional timeout retries per call. Invalid
submissions allow three corrections, independently of --max-reflections.

### Optional host pressure in LangChain Direct (MySQL)

During planning and reflection the agent can call `chaosblade_cpu(cpu_percent,
cpu_count, duration_sec)`, `chaosblade_memory(mem_percent, rate_mb_sec, duration_sec)`
or `chaosblade_io(mode, block_mb, duration_sec)`. Each returns one TaskSpec
action. No pressure starts during planning. The executor applies the action
in the injection window, independently of optional SQL/BenchBase traffic.
Use concurrent tasks for overlapping workloads. CPU percentage applies per
selected core. Disk modes are read, write and both. Pressure affects the
machine running the agent, not a remote database host. MySQL-internal CPU
usage alone does not imply external CPU contention.

Set `DBMAGS_CHAOSBLADE_PATH` to the blade executable or install the matching
`.tools/chaosblade-<version>-<os>_<arch>/blade` package. The executor records
the returned UID and verifies destruction. Inspect each attempt's
`chaosblade/*/injection.json` for timing, parameters and actual backend.
On Darwin a CLI success can mask an ineffective background worker. After
destroying that UID, Runtime uses a time-limited local worker when it detects
a failed worker or insufficient memory growth. Such results are marked
`backend=local_pressure`, with the reason and worker measurements. The local
RAM worker allocates incrementally up to the requested fraction of total RAM;
it may not reach that target within a short window. Use actual system metrics
to judge effects. The requested duration excludes launch and cleanup overhead.

### PostgreSQL Direct

The local PostgreSQL 18 service is available through psql. The adapter uses
DBMAGS_PG_HOST, DBMAGS_PG_PORT, DBMAGS_PG_USER, DBMAGS_PG_PASSWORD and
DBMAGS_PG_MAINTENANCE_DB (or the usual PG variables). With no host it uses
the local Unix socket. Database creation and deletion require the matching
PostgreSQL role privileges. Set DBMAGS_PSQL_BIN when psql is not on PATH.

Agent tools support PostgreSQL schema, indexes, table statistics, instance
settings and optional EXPLAIN. Use PostgreSQL syntax and generate_series
in data preparation. SQL workloads, transaction scripts and host pressure
use the shared Direct sampling lifecycle. PG metrics include connections,
lock waiters, commits, rollbacks, block reads/hits, temp bytes and deadlocks.
These are PG counters, not direct substitutes for MySQL metric names.
Reflection recreates the assigned PG database, leaving prior attempt evidence
and the first evaluation contract on disk.

BenchBase PostgreSQL uses DBMAGS_BENCHBASE_PG_HOME, defaulting to
.tools/benchbase-main/target/benchbase-postgres. Build from the bundled source
with mvn -P postgres -DskipTests package and extract benchbase-postgres.tgz
there. Runtime uses PostgreSQL JDBC over TCP (localhost when no host is set),
while psql can use sockets. Supply a PG password when TCP authentication
requires it. Both TPC-C and TPC-H use their own temporary PG database on the
same instance. Runtime terminates residual connections and drops that database
after stopping the JVM. Host pressure acts on the agent machine.
