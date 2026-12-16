"""Noninteractive Claude Code decisions for the reproduction controller."""

import json
import os
import shutil
import subprocess
from pathlib import Path


class ClaudeOutputError(ValueError):
    """Claude completed but did not return a valid decision."""


class ClaudeDriver:
    def __init__(self, binary=None, *, model=None, timeout=600):
        self.binary = binary or os.getenv("INPUT_ANALYSIS_CLAUDE_BINARY") or shutil.which("claude")
        if not self.binary:
            raise FileNotFoundError("Claude Code CLI not found; install claude or pass --claude-binary")
        self.model = model
        self.timeout = timeout

    def decide(self, prompt: str, directory: Path, *, probe_kinds=()) -> dict:
        directory.mkdir(parents=True, exist_ok=False)
        (directory / "prompt.txt").write_text(prompt, encoding="utf-8")
        schema = {
            "type": "object",
            "properties": {"kind": {"enum": ["submit", *probe_kinds]},
                           "payload": {"type": "object"}},
            "required": ["kind", "payload"],
            "additionalProperties": False,
        }
        command = [
            self.binary, "-p", "--output-format", "json", "--json-schema", json.dumps(schema),
            "--tools", "", "--no-session-persistence",
        ]
        if self.model:
            command.extend(["--model", self.model])
        with (directory / "response.json").open("w", encoding="utf-8") as stdout, (
            directory / "stderr.log"
        ).open("w", encoding="utf-8") as stderr:
            result = subprocess.run(command, input=prompt, encoding="utf-8",
                                    stdout=stdout, stderr=stderr, timeout=self.timeout)
        response_path = directory / "response.json"
        try:
            envelope = json.loads(response_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            error_type = RuntimeError if result.returncode else ClaudeOutputError
            raise error_type(
                f"Claude returned no valid JSON (exit {result.returncode}); see {directory}"
            ) from exc
        if not isinstance(envelope, dict):
            raise ClaudeOutputError(f"Invalid Claude response; see {directory}")
        if result.returncode or envelope.get("is_error"):
            detail = envelope.get("result") or envelope.get("terminal_reason") or "no error details"
            raise RuntimeError(f"Claude failed (exit {result.returncode}): {str(detail)[:500]}; see {directory}")
        decision = envelope.get("structured_output")
        if (not isinstance(decision, dict)
                or decision.get("kind") not in {"submit", "inspect", "capabilities"}
                or not isinstance(decision.get("payload"), dict)):
            raise ClaudeOutputError(f"Invalid Claude structured decision; see {directory}")
        return decision
