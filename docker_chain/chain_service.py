# -*- coding: utf-8 -*-
"""
Configurable Microservice Stage Node (gateway | auth | worker) for Live 3-Container
Linux cgroups Benchmark. Uses OpenSSL pbkdf2_hmac (releases Python GIL for true
multi-core Linux CFS scheduling) + JSON serialization + downstream HTTP chaining.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import time
import urllib.request
import random

ROLE = os.environ.get("STAGE_ROLE", "worker")
PORT = int(os.environ.get("STAGE_PORT", "8080"))
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "4"))
PBKDF2_ITERS = int(os.environ.get("PBKDF2_ITERS", "45000"))
DOWNSTREAM_URL = os.environ.get("DOWNSTREAM_URL", "").strip()
ALLOC_KB = int(os.environ.get("ALLOC_KB", "192"))
CS2_FACTOR = float(os.environ.get("CS2_FACTOR", "1.0"))

EXECUTOR = ThreadPoolExecutor(max_workers=MAX_WORKERS)
RING_HEAP = []
RING_LOCK = threading.Lock()
MAX_RING_SLOTS = 96


def read_cgroup_stats():
    """Read Linux kernel CFS throttling and memory peak across cgroups v1 or v2."""
    stats = {"nr_periods": 0, "nr_throttled": 0, "throttled_ms": 0.0, "mem_peak_mb": 0.0}
    # Check cgroups v2 first, then fallback to v1
    for cpu_path in ("/sys/fs/cgroup/cpu.stat", "/sys/fs/cgroup/cpu/cpu.stat"):
        if os.path.exists(cpu_path):
            with open(cpu_path, "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.strip().split()
                    if len(parts) == 2:
                        k, v = parts[0], float(parts[1])
                        if k == "nr_periods":
                            stats["nr_periods"] = int(v)
                        elif k == "nr_throttled":
                            stats["nr_throttled"] = int(v)
                        elif k == "throttled_usec":
                            stats["throttled_ms"] = round(v / 1000.0, 2)
                        elif k == "throttled_time":
                            stats["throttled_ms"] = round(v / 1e6, 2)
            break
    for mem_path in ("/sys/fs/cgroup/memory.peak", "/sys/fs/cgroup/memory/memory.max_usage_in_bytes"):
        if os.path.exists(mem_path):
            with open(mem_path, "r", encoding="utf-8") as f:
                val = int(f.read().strip())
                stats["mem_peak_mb"] = round(val / (1024.0 * 1024.0), 2)
            break
    return stats


def _do_stage_compute(req_id: int) -> dict:
    t0 = time.perf_counter()
    if CS2_FACTOR > 1.01:
        scale = random.gammavariate(1.0 / CS2_FACTOR, CS2_FACTOR)
        iters = max(2000, int(PBKDF2_ITERS * min(3.5, scale)))
    else:
        iters = PBKDF2_ITERS
    digest = hashlib.pbkdf2_hmac("sha256", f"req-{req_id}".encode(), b"dag-clor-salt", iters)

    buf = bytearray(ALLOC_KB * 1024)
    buf[0] = digest[0]
    buf[-1] = digest[-1]
    with RING_LOCK:
        RING_HEAP.append(buf)
        if len(RING_HEAP) > MAX_RING_SLOTS:
            RING_HEAP.pop(0)

    local_ms = (time.perf_counter() - t0) * 1000.0
    return {ROLE: round(local_ms, 2)}


class ChainHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path.startswith("/metrics"):
            body = json.dumps(read_cgroup_stats()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path.startswith("/health"):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")
            return

        t_req = time.perf_counter()
        try:
            rid = int(self.path.split("id=")[-1]) if "id=" in self.path else 1
            # Aligned worker pool strictly bounds CPU compute threads; downstream HTTP I/O runs outside CPU pool
            fut = EXECUTOR.submit(_do_stage_compute, rid)
            timings = fut.result(timeout=8.0)
            if DOWNSTREAM_URL:
                req = urllib.request.Request(f"{DOWNSTREAM_URL}/work?id={rid}", method="GET")
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    timings.update(json.loads(resp.read().decode("utf-8")))
            timings[f"{ROLE}_total_ms"] = round((time.perf_counter() - t_req) * 1000.0, 2)
            body = json.dumps(timings).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as exc:
            msg = json.dumps({"error": str(exc)}).encode("utf-8")
            self.send_response(503)
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), ChainHandler)
    srv.daemon_threads = True
    srv.serve_forever()
