"""Run-scoped MCP stdio tools. The parent validates and commits requested actions."""
import json
import sys
from pathlib import Path

from InputAnalysisAgent.codex_runtime import CodexRuntime
from db_repro_agent.models.anomaly_graph import AnomalyGraph
from db_repro_agent.evaluation.node_evaluator import NodeObservation
from InputAnalysisAgent.propagation_controller import _DECISIONS, _EVIDENCE, _read


def tool(name, description, **fields):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": fields,
                            "required": list(fields), "additionalProperties": False}}


def serve(root, directory, action):
    runtime = CodexRuntime()
    context = runtime.status(root)
    attempt = Path(context["attempt_dir"])
    tools = [
        tool("get_experiment_status", "Current attempt, next action and available evidence"),
        tool("get_schema", "Current submission requirements"),
        tool("inspect_database", "Inspect assigned database"),
        tool("inspect_capabilities", "Inspect available runtime capabilities"),
        tool("read_artifact", "Read a listed artifact by filename and character offset (start at 0)",
             name_or_file={"type": "string"}, offset={"type": "integer", "minimum": 0}),
        tool("query_metrics", "Read samples for a phase from sample index start (0-based)",
             phase={"type": "string"}, start={"type": "integer", "minimum": 0}),
        tool(action, "Request this stage only. Parent validates after turn. Use {} for deterministic actions.",
             payload={"type": "object"}),
    ]

    def call(name, args):
        current = runtime.advance(root)
        if current["next_action"] != action or current["attempt"] != context["attempt"]:
            raise ValueError("Stage changed. Return to controller.")
        files = {f for f in _EVIDENCE if (attempt / f).is_file()}
        if name == "get_experiment_status":
            return {"action": action, "attempt": current["attempt"], "files": sorted(files),
                    "reflections_remaining": current["reflections_remaining"]}
        if name == "get_schema":
            schema = {"instructions": _DECISIONS.get(action, "Use an empty object.")}
            if action == "submit_graph":
                schema["graph"] = AnomalyGraph.model_json_schema()
            elif action == "submit_propagation_evaluation":
                schema["observation"] = NodeObservation.model_json_schema()
            return schema
        if name in {"inspect_database", "inspect_capabilities"}:
            return runtime.inspect(root, capabilities=name == "inspect_capabilities")
        if name == "read_artifact":
            filename, offset = args["name_or_file"], args["offset"]
            if filename not in files or offset < 0 or (attempt / filename).is_symlink():
                raise ValueError("Use a listed artifact and nonnegative offset")
            data = (attempt / filename).read_text()
            return {"length": len(data), "text": data[offset:offset + 16000]}
        if name == "query_metrics":
            data = _read(attempt / "propagation_execution_result.json")
            samples = data["phase_metrics"][args["phase"]]
            start = args["start"]
            if start < 0:
                raise ValueError("Negative sample index")
            return {"total": len(samples), "samples": samples[start:start + 20]}
        if name == action and isinstance(args.get("payload"), dict):
            with (directory / "request.json").open("x") as stream:
                json.dump(args["payload"], stream)
            return "Queued for Runtime validation. End this turn now."
        raise ValueError("Unknown tool or invalid arguments")

    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        method, params = request["method"], request.get("params", {})
        if method == "initialize":
            reply["result"] = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                               "serverInfo": {"name": "experiment", "version": "1.0"}}
        elif method == "tools/list":
            reply["result"] = {"tools": tools}
        elif method == "ping":
            reply["result"] = {}
        elif method == "tools/call":
            try:
                value = call(params["name"], params.get("arguments", {}))
                failed = False
            except Exception as exc:
                value = {"error": str(exc), "tool": params["name"]}
                failed = True
            with (directory / "tools.jsonl").open("a") as log:
                print(json.dumps({"tool": params["name"], "failed": failed}), file=log)
            reply["result"] = {"isError": failed, "content": [
                {"type": "text", "text": json.dumps(value, ensure_ascii=False, default=str)}]}
        else:
            reply["error"] = {"code": -32601, "message": "Unsupported method"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    serve(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
