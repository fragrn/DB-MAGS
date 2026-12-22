"""Time-limited macOS fallback when the bundled ChaosBlade worker is ineffective."""
import json
import os
import sys
import tempfile
import time

import psutil


def run(spec):
    duration = spec["duration_sec"]
    until = time.monotonic() + duration
    if spec["resource_type"] == "cpu":
        start = time.process_time()
        fraction = spec.get("cpu_percent", 40) / 100
        while time.monotonic() < until:
            tick = time.monotonic()
            while time.monotonic() < min(until, tick + .05 * fraction):
                pass
            time.sleep(max(0, min(until, tick + .05) - time.monotonic()))
        return {"cpu_seconds": time.process_time() - start}
    if spec["resource_type"] == "memory":
        blocks = []
        target = psutil.virtual_memory().total * spec.get("mem_percent", 5) // 100
        rate = spec.get("rate_mb_sec", 32)
        start = time.monotonic()
        while time.monotonic() < until and len(blocks) * 1048576 < target:
            blocks.append(bytearray(b"x" * 1048576))
            time.sleep(max(0, min(until, start + len(blocks) / rate) - time.monotonic()))
        time.sleep(max(0, until - time.monotonic()))
        return {"allocated_mib": len(blocks)}
    mode = spec.get("mode", "read")
    size = spec.get("block_mb", 1) * 1048576
    total = 0
    with tempfile.TemporaryFile(dir=sys.argv[2]) as stream:
        import fcntl
        fcntl.fcntl(stream, fcntl.F_NOCACHE, 1)
        block = os.urandom(size)
        stream.write(block)
        stream.flush()
        while time.monotonic() < until:
            if mode in ("write", "both"):
                stream.seek(0)
                total += stream.write(block)
                stream.flush()
                os.fsync(stream.fileno())
            if mode in ("read", "both"):
                stream.seek(0)
                total += len(stream.read(size))
    return {"io_bytes": total}


if __name__ == "__main__":
    print(json.dumps(run(json.loads(sys.argv[1]))))
