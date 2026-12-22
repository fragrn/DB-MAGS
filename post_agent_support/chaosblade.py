"""Typed ChaosBlade profiles. Planning never starts a host experiment."""
import json
import os
import platform
import subprocess
from pathlib import Path


def default_path():
    arch = {"aarch64": "arm64", "x86_64": "amd64"}.get(platform.machine(), platform.machine())
    base = Path(__file__).resolve().parents[1] / ".tools"
    for path in sorted(base.glob(f"chaosblade-*-{platform.system().lower()}_{arch}/blade"), reverse=True):
        if os.access(path, os.X_OK):
            return str(path)
    return "/usr/local/bin/blade"


def action(resource_type, duration_sec, **params):
    spec = dict(kind="chaosblade", resource_type=resource_type, duration_sec=duration_sec, **params)
    arguments(spec, Path("."))
    return spec


def arguments(spec, directory):
    def number(key, default, upper=None):
        value = spec.get(key, default)
        if type(value) is not int or value <= 0 or (upper and value > upper):
            raise ValueError(f"chaosblade.{key} must be a positive integer" +
                             (f" up to {upper}" if upper else ""))
        return str(value)

    resource = spec["resource_type"]
    if resource == "cpu":
        args = ["cpu", "load", "--cpu-percent", number("cpu_percent", 40, 100),
                "--cpu-count", number("cpu_count", 1)]
    elif resource == "memory":
        args = ["mem", "load", "--mode", "ram", "--mem-percent", number("mem_percent", 5, 100),
                "--rate", number("rate_mb_sec", 32)]
    elif resource == "io":
        mode = spec.get("mode", "read")
        if mode not in ("read", "write", "both"):
            raise ValueError("chaosblade.mode must be read, write or both")
        args = ["disk", "burn", "--path", str(directory.resolve()), "--size", number("block_mb", 1)]
        args.extend("--" + m for m in ("read", "write") if mode in (m, "both"))
    elif resource == "network":  # Existing legacy task builder only.
        args = ["network", "delay", "--local-port", "3306", "--time", "300"]
    else:
        raise ValueError(f"Unknown ChaosBlade resource {resource}")
    # The executor destroys the UID at the requested duration. Leave a fallback
    # timeout for interrupted processes and avoid racing automatic destruction.
    return ["create", *args, "--timeout", str(int(number("duration_sec", 5)) + 5)]


def invoke(binary, *args):
    proc = subprocess.run([binary, *args], capture_output=True, text=True, timeout=20)
    try:
        response = json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError(f"ChaosBlade {args[0]}: {(proc.stderr or proc.stdout)[-500:]}") from exc
    if proc.returncode or response.get("success") is not True:
        raise RuntimeError(f"ChaosBlade {args[0]} failed: {str(response)[:500]}")
    return response["result"]


def destroy(binary, uid):
    try:
        invoke(binary, "destroy", uid)
    except RuntimeError:
        if invoke(binary, "status", uid).get("Status") != "Destroyed":
            raise
    if invoke(binary, "status", uid).get("Status") != "Destroyed":
        raise RuntimeError(f"ChaosBlade UID {uid} was not destroyed")


def mac_worker_error(uid, binary, resource, offset, record):
    """The Darwin CLI can report success even after chaos_os has exited."""
    import psutil
    import time
    time.sleep(.35)
    log = Path(binary).resolve().parent / "logs/chaosblade.log"
    if log.exists():
        with log.open(errors="replace") as stream:
            stream.seek(offset)
            for line in stream:
                if uid in line and ("level=fatal" in line or "level=error" in line):
                    return line.split("msg=")[-1][:240]
    for process in psutil.process_iter(["cmdline"]):
        cmd = process.info["cmdline"] or []
        if cmd and Path(cmd[0]).name == "chaos_os" and f"--uid={uid}" in cmd:
            if resource == "memory":
                try:
                    rss = process.memory_info().rss
                    time.sleep(.8)
                    growth = process.memory_info().rss - rss
                    record["worker_rss_growth_bytes"] = growth
                    if growth < 1024 * 1024:
                        return "Darwin memory worker RSS grew less than 1 MiB"
                except psutil.NoSuchProcess:
                    return "Darwin memory worker exited"
            return None
    return "Darwin chaos_os worker exited"


def local_pressure(spec, directory):
    import sys
    workers = []
    count = spec.get("cpu_count", 1) if spec["resource_type"] == "cpu" else 1
    cmd = [sys.executable, str(Path(__file__).with_name("local_pressure.py")), json.dumps(spec), str(directory)]
    try:
        for _ in range(count):
            workers.append(subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        results = []
        for worker in workers:
            out, err = worker.communicate(timeout=spec["duration_sec"] + 5)
            if worker.returncode:
                raise RuntimeError(f"Local pressure worker failed: {err[-500:]}")
            results.append(json.loads(out))
        return results
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
                worker.wait()
