"""Command-line interface for InputAnalysisAgent."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from InputAnalysisAgent.analyzer import InputAnalysisError, analyze_post
from InputAnalysisAgent.batch import run_batch
from InputAnalysisAgent.hitl import HumanDecision, HumanGateRequired, WAITING_EXIT_CODE
from InputAnalysisAgent.runtime import ReproductionRuntime


def main(argv: list[str] | None = None) -> int:
    argv = list(argv if argv is not None else sys.argv[1:])
    if argv and argv[0] in {"claude-auto", "claude-resume", "langchain-auto", "langchain-resume"}:
        return _agent_main(argv[0], argv[1:])
    if argv and argv[0] == "codex-auto":
        parser = argparse.ArgumentParser(description="Independent Codex CLI reproduction controller")
        parser.add_argument("--input", required=True)
        parser.add_argument("--output-root", required=True)
        parser.add_argument("--max-reflections", type=int, default=2)
        parser.add_argument("--codex-binary")
        parser.add_argument("--decision-timeout-sec", type=float, default=600)
        args = parser.parse_args(argv[1:])
        from InputAnalysisAgent.codex_driver import CodexDriver
        from InputAnalysisAgent.codex_controller import ExperimentController
        try:
            post, _ = _load_input(Path(args.input))
            driver = CodexDriver(args.codex_binary, timeout=args.decision_timeout_sec)
            result = ExperimentController(driver).run(post, args.output_root, args.max_reflections)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "success" else 1
        except Exception as exc:
            print(f"Codex reproduction failed: {exc}", file=sys.stderr)
            return 1
    if argv and argv[0] in {"run", "resume", "batch-run"}:
        return _reproduction_main(argv)

    parser = argparse.ArgumentParser(
        prog="python -m InputAnalysisAgent.cli",
        description="Generate a database anomaly reproduction design from a DBA forum post.",
    )
    parser.add_argument("--input", required=True, help="Input txt or json file")
    parser.add_argument("--output", help="Output JSON path; defaults to stdout")
    parser.add_argument("--pretty", action="store_true", default=True, help="Pretty-print JSON output")
    parser.add_argument("--compact", action="store_true", help="Write compact JSON output")
    args = parser.parse_args(argv)

    try:
        description, metadata = _load_input(Path(args.input))
        design = analyze_post(description, metadata=metadata)
        indent = None if args.compact else (2 if args.pretty else None)
        output_text = json.dumps(design.to_dict(), ensure_ascii=False, indent=indent)
        if args.output:
            output_path = Path(args.output)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(output_text + "\n")
        else:
            print(output_text)
        return 0
    except Exception as exc:
        if isinstance(exc, (InputAnalysisError, ValueError, FileNotFoundError, json.JSONDecodeError)):
            print(f"InputAnalysisAgent failed: {exc}", file=sys.stderr)
            return 1
        raise


def _agent_main(command: str, argv: list[str]) -> int:
    from InputAnalysisAgent.claude_driver import ClaudeDriver
    from InputAnalysisAgent.propagation_controller import PropagationController

    parser = argparse.ArgumentParser(prog=f"python -m InputAnalysisAgent.cli {command}")
    if command.startswith("claude"):
        parser.add_argument("--claude-binary")
    parser.add_argument("--decision-retries", type=int, default=2)
    parser.add_argument("--model")
    parser.add_argument("--decision-timeout-sec", type=float, default=600)
    if command.endswith("-auto"):
        parser.add_argument("--input", required=True)
        parser.add_argument("--output-root", required=True)
        parser.add_argument("--max-reflections", type=int, default=2)
        parser.add_argument("--hitl", action="store_true")
        parser.add_argument("--review", action="store_true")
    else:
        parser.add_argument("--run-dir", required=True)
    args = parser.parse_args(argv)
    try:
        options = dict(model=args.model, timeout=args.decision_timeout_sec, retries=args.decision_retries)
        if command.startswith("langchain"):
            from InputAnalysisAgent.langchain_driver import LangChainDriver
            from InputAnalysisAgent.direct_agent import DirectController
            controller = DirectController(LangChainDriver(**options))
        else:
            controller = PropagationController(ClaudeDriver(args.claude_binary, **options))
        if command.endswith("-auto"):
            post, _ = _load_input(Path(args.input))
            result = controller.run(post, args.output_root, max_reflections=args.max_reflections,
                                    hitl_enabled=args.hitl, review_enabled=args.review)
        else:
            result = controller.resume(args.run_dir)
    except Exception as exc:
        print(f"Agent reproduction failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["outcome"] == "waiting_human":
        return WAITING_EXIT_CODE
    return 0 if result["outcome"] == "success" else 1


def _reproduction_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m InputAnalysisAgent.cli",
        description="Analyze a DBA post and run a resumable anomaly reproduction.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    run_parser = subparsers.add_parser("run", help="Plan and run a post-driven reproduction")
    run_parser.add_argument("--input", required=True, help="Input txt or JSON post")
    run_parser.add_argument("--output-root", default="InputAnalysisExperiment_runs")
    run_parser.add_argument("--interaction", choices=["interactive", "checkpoint"], default="checkpoint")

    resume_parser = subparsers.add_parser("resume", help="Respond to a human gate and resume")
    resume_parser.add_argument("--run-dir", required=True)
    resume_parser.add_argument("--decision", choices=["approve", "reject", "revise", "feedback", "retry"], required=True)
    resume_parser.add_argument("--patch", help="JSON Merge Patch file, required for revise")
    resume_parser.add_argument("--feedback", default="")

    batch_parser = subparsers.add_parser("batch-run", help="Run reproductions for every post below an input root")
    batch_parser.add_argument("--input-root", required=True, help="Directory containing post *.txt files")
    batch_parser.add_argument("--output-root", required=True, help="Directory for batch run artifacts")
    batch_parser.add_argument("--max-attempts", type=int, default=4)
    batch_parser.add_argument("--attempt-timeout-sec", type=int, default=300)
    batch_parser.add_argument("--limit", type=int, help="Only process the first N posts; useful for smoke tests")
    batch_parser.add_argument("--dbms-order", action="store_true", help="Process MySQL-like posts first, then PostgreSQL, then SQL Server-like posts")
    args = parser.parse_args(argv)

    runtime = ReproductionRuntime()
    try:
        if args.command == "batch-run":
            result = run_batch(
                input_root=args.input_root,
                output_root=args.output_root,
                max_attempts=args.max_attempts,
                attempt_timeout_sec=args.attempt_timeout_sec,
                limit=args.limit,
                dbms_order=args.dbms_order,
                runtime=runtime,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "run":
            description, metadata = _load_input(Path(args.input))
            result = runtime.run(
                description,
                metadata=metadata,
                output_root=args.output_root,
                interaction=args.interaction,
            )
        else:
            patch = None
            if args.patch:
                patch_value = json.loads(Path(args.patch).read_text())
                if not isinstance(patch_value, dict):
                    raise ValueError("patch file must contain a JSON object")
                patch = patch_value
            result = runtime.resume(
                args.run_dir,
                HumanDecision(args.decision, patch=patch, feedback=args.feedback),
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") == "completed" else 1
    except HumanGateRequired as exc:
        print(
            f"Human approval required. Run directory: {exc.run_dir}\n"
            f"Review: {exc.run_dir / 'hitl_request.json'}",
            file=sys.stderr,
        )
        return WAITING_EXIT_CODE
    except Exception as exc:
        print(f"InputAnalysisAgent reproduction failed: {exc}", file=sys.stderr)
        return 1


def _load_input(path: Path) -> tuple[str, dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"input file not found: {path}")

    text = path.read_text().strip()
    if path.suffix.lower() != ".json":
        if not text:
            raise ValueError("input post is empty")
        return text, {}

    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("json input must be an object")
    description = str(data.get("dba_description") or data.get("description") or "").strip()
    if not description:
        raise ValueError("json input must contain dba_description")
    metadata = data.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be an object")
    return description, metadata


if __name__ == "__main__":
    sys.exit(main())
