"""Persistent Claude Code sessions and run-scoped experiment tools."""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path


class ClaudeOutputError(ValueError):
    """Claude completed but did not return a valid decision."""


class ClaudeDriver:
    def __init__(self, binary=None, *, model=None, timeout=600, retries=2):
        self.binary = binary or os.getenv("INPUT_ANALYSIS_CLAUDE_BINARY") or shutil.which("claude")
        if not self.binary:
            raise FileNotFoundError("Install Claude Code or pass --claude-binary")
        if retries < 0 or timeout <= 0:
            raise ValueError("Invalid Claude timeout or retry budget")
        self.model, self.timeout, self.retries = model, timeout, retries

    def decide(self, prompt: str, directory: Path, *, probe_kinds=()) -> dict:
        root = directory.parents[2]
        action = directory.name.rsplit("_", 1)[0]
        session = root / "claude_session.json"
        for index in range(self.retries + 1):
            dest = directory if not index else directory.with_name(f"{directory.name}_retry_{index}")
            dest.mkdir(parents=True, exist_ok=False)
            print(f"[Claude] {action} call {index+1}/{self.retries+1}, timeout {self.timeout:g}s, {dest}",
                  file=sys.stderr, flush=True)
            try:
                return self._turn(prompt, root, dest, action, session)
            except (TimeoutError, subprocess.TimeoutExpired) as exc:
                (dest / "timeout.txt").write_text(str(exc))
                if index == self.retries:
                    raise TimeoutError(f"Claude timed out. Logs: {dest}") from exc
                time.sleep(2 ** index)

    def _turn(self, prompt, root, directory, action, session):
        config = {"mcpServers": {"experiment": {"command": sys.executable, "args": [
            "-m", "InputAnalysisAgent.experiment_mcp", str(root), str(directory), action]}}}
        command = [self.binary, "-p", "--output-format", "json", "--mcp-config", json.dumps(config),
                   "--allowedTools", "mcp__experiment"]
        if session.exists():
            command.extend(["--resume", json.loads(session.read_text())["session_id"]])
        else:
            command.extend(["--session-id", str(uuid.uuid4())])
        if self.model:
            command.extend(["--model", self.model])
        (directory / "prompt.txt").write_text(prompt)
        response = directory / "response.json"
        with response.open("w") as stdout, (directory / "stderr.log").open("w") as stderr:
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
                                  text=True, start_new_session=True) as proc:
                try:
                    proc.communicate(prompt, timeout=self.timeout)
                except BaseException:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    raise
        try:
            envelope = json.loads(response.read_text())
        except json.JSONDecodeError as exc:
            error = RuntimeError if proc.returncode else ClaudeOutputError
            raise error(f"Invalid CLI response. Logs: {directory}") from exc
        if proc.returncode or envelope.get("is_error"):
            detail = str(envelope.get("result", ""))[:500]
            if "timed out" in detail.lower() or "timeout" in detail.lower():
                raise TimeoutError(detail)
            raise RuntimeError(f"Claude failed: {detail}. Logs: {directory}")
        if envelope.get("session_id"):
            temp = session.with_suffix(".tmp")
            temp.write_text(json.dumps({"session_id": envelope["session_id"]}))
            temp.replace(session)
        request = directory / "request.json"
        if request.exists():
            return {"kind": "submit", "payload": json.loads(request.read_text())}
        raise ClaudeOutputError(f"Use the experiment {action} MCP tool to submit your payload.")
