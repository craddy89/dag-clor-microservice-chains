# -*- coding: utf-8 -*-
"""
Live 3-Container Microservice Chain Benchmark on Docker Linux Engine.
Deploys Gateway -> AuthCrypto -> AnalyticsWorker on an isolated Docker bridge
network with explicit Linux CFS CPU quotas, memory limits, and worker pools,
drives open-loop MMPP burst traffic, and measures real kernel cgroups telemetry.
"""

from concurrent.futures import ThreadPoolExecutor
import csv
import json
import os
import subprocess
import sys
import time
import urllib.request
import numpy as np

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCKER_DIR = os.path.dirname(os.path.abspath(__file__))
RES_PATH = os.path.join(BASE_DIR, "results", "exp4_docker_chain_validation.csv")
IMAGE = "dag-clor-chain:latest"
NET = "dag-clor-net"


def sh(cmd, check=True):
    res = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"CMD failed: {cmd}\n{res.stderr}")
    return res.stdout.strip()


def wait_healthy(url, timeout=15.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(url, timeout=2.0) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"Timeout waiting for {url}")


def cleanup_containers():
    for name in ("chain-gateway", "chain-auth", "chain-worker"):
        sh(f"docker rm -f {name}", check=False)


def start_chain(cfg: dict):
    cleanup_containers()
    sh(f"docker network create {NET}", check=False)

    # Start Stage 3: Worker
    sh(
        f"docker run -d --name chain-worker --network {NET} "
        f"--cpus={cfg['w_cpu']} --memory={cfg['w_mem']}m "
        f"-e STAGE_ROLE=worker -e STAGE_PORT=8083 -e MAX_WORKERS={cfg['w_wrk']} "
        f"-e PBKDF2_ITERS={cfg['w_iters']} -e CS2_FACTOR=1.8 -e ALLOC_KB=256 "
        f"-p 18083:8083 {IMAGE}"
    )
    # Start Stage 2: Auth
    sh(
        f"docker run -d --name chain-auth --network {NET} "
        f"--cpus={cfg['a_cpu']} --memory={cfg['a_mem']}m "
        f"-e STAGE_ROLE=auth -e STAGE_PORT=8082 -e MAX_WORKERS={cfg['a_wrk']} "
        f"-e PBKDF2_ITERS={cfg['a_iters']} -e CS2_FACTOR=1.4 -e ALLOC_KB=192 "
        f"-e DOWNSTREAM_URL=http://chain-worker:8083 "
        f"-p 18082:8082 {IMAGE}"
    )
    # Start Stage 1: Gateway
    sh(
        f"docker run -d --name chain-gateway --network {NET} "
        f"--cpus={cfg['g_cpu']} --memory={cfg['g_mem']}m "
        f"-e STAGE_ROLE=gateway -e STAGE_PORT=8081 -e MAX_WORKERS={cfg['g_wrk']} "
        f"-e PBKDF2_ITERS={cfg['g_iters']} -e CS2_FACTOR=0.8 -e ALLOC_KB=128 "
        f"-e DOWNSTREAM_URL=http://chain-auth:8082 "
        f"-p 18081:8081 {IMAGE}"
    )
    wait_healthy("http://127.0.0.1:18083/health")
    wait_healthy("http://127.0.0.1:18082/health")
    wait_healthy("http://127.0.0.1:18081/health")


def fetch_metrics(port: int) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=3.0) as r:
        return json.loads(r.read().decode("utf-8"))


def drive_mmpp_load(duration_sec: float = 30.0, base_rps: float = 28.0, burst_rps: float = 56.0, seed: int = 42):
    """Open-loop 2-state MMPP load generator sending concurrent HTTP requests to chain-gateway."""
    rng = np.random.default_rng(seed)
    schedule = []
    t = 0.0
    state = 0
    q01, q10 = 0.08, 0.25
    while t < duration_sec:
        lam = base_rps if state == 0 else burst_rps
        sw = q01 if state == 0 else q10
        tot = lam + sw
        dt = float(rng.exponential(1.0 / tot))
        t += dt
        if t >= duration_sec:
            break
        if rng.random() < lam / tot:
            schedule.append(t)
        else:
            state = 1 - state

    results = []
    pool = ThreadPoolExecutor(max_workers=128)
    start_t = time.perf_counter()

    def _send(rid):
        ts = time.perf_counter()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:18081/work?id={rid}", timeout=5.0) as r:
                _ = r.read()
                return (True, (time.perf_counter() - ts) * 1000.0)
        except Exception:
            return (False, 5000.0)

    futs = []
    for rid, target_dt in enumerate(schedule, start=1):
        now = time.perf_counter() - start_t
        if target_dt > now:
            time.sleep(target_dt - now)
        futs.append(pool.submit(_send, rid))

    for f in futs:
        results.append(f.result())
    pool.shutdown(wait=True)

    ok_lats = [lat for ok, lat in results if ok]
    errs = sum(1 for ok, _ in results if not ok)
    p99 = float(np.percentile(ok_lats, 99)) if ok_lats else 5000.0
    mean_l = float(np.mean(ok_lats)) if ok_lats else 5000.0
    return len(schedule), len(ok_lats), errs, round(mean_l, 2), round(p99, 2)


def main():
    print("Building Docker chain image...")
    sh(f'docker build -t {IMAGE} "{DOCKER_DIR}"')

    # Calibrated CPU work: ~12-26 ms per stage (~55 ms e2e baseline); burst 95 rps reaches ~82% on 3 vCPU
    configs = [
        {
            "name": "K8s_HPA_Unaligned",
            "g_cpu": 2, "g_wrk": 12, "g_mem": 512, "g_iters": 45000,
            "a_cpu": 2, "a_wrk": 12, "a_mem": 512, "a_iters": 75000,
            "w_cpu": 2, "w_wrk": 12, "w_mem": 512, "w_iters": 105000,
        },
        {
            "name": "Autopilot_SW_Chain",
            "g_cpu": 2, "g_wrk": 12, "g_mem": 640, "g_iters": 45000,
            "a_cpu": 3, "a_wrk": 12, "a_mem": 640, "a_iters": 75000,
            "w_cpu": 3, "w_wrk": 12, "w_mem": 640, "w_iters": 105000,
        },
        {
            "name": "Erms_Piecewise_Chain",
            "g_cpu": 2, "g_wrk": 10, "g_mem": 640, "g_iters": 45000,
            "a_cpu": 3, "a_wrk": 10, "a_mem": 768, "a_iters": 75000,
            "w_cpu": 3, "w_wrk": 10, "w_mem": 768, "w_iters": 105000,
        },
        {
            "name": "DAG_CLOR_Aligned",
            "g_cpu": 2, "g_wrk": 2, "g_mem": 512, "g_iters": 45000,
            "a_cpu": 3, "a_wrk": 3, "a_mem": 768, "a_iters": 75000,
            "w_cpu": 3, "w_wrk": 3, "w_mem": 768, "w_iters": 105000,
        },
    ]

    rows = []
    try:
        for cfg in configs:
            print(f"Running live 3-container chain config: {cfg['name']}...")
            start_chain(cfg)
            drive_mmpp_load(duration_sec=4.0, base_rps=25.0, burst_rps=45.0, seed=7)
            m0 = [fetch_metrics(p) for p in (18081, 18082, 18083)]
            sent, ok_cnt, errs, mean_ms, p99_ms = drive_mmpp_load(duration_sec=30.0, base_rps=48.0, burst_rps=96.0, seed=42)
            m1 = [fetch_metrics(p) for p in (18081, 18082, 18083)]

            total_thr_ms = sum(max(0.0, b["throttled_ms"] - a["throttled_ms"]) for a, b in zip(m0, m1))
            total_nr_thr = sum(max(0, b["nr_throttled"] - a["nr_throttled"]) for a, b in zip(m0, m1))
            max_ram = max(b["mem_peak_mb"] for b in m1)
            sum_ram = sum(b["mem_peak_mb"] for b in m1)

            row = {
                "config": cfg["name"],
                "total_vcpu": cfg["g_cpu"] + cfg["a_cpu"] + cfg["w_cpu"],
                "total_threads": cfg["g_wrk"] + cfg["a_wrk"] + cfg["w_wrk"],
                "sent": sent,
                "completed": ok_cnt,
                "errors": errs,
                "e2e_mean_ms": mean_ms,
                "e2e_p99_ms": p99_ms,
                "chain_throttled_ms": round(total_thr_ms, 2),
                "chain_nr_throttled": total_nr_thr,
                "chain_sum_peak_ram_mb": round(sum_ram, 1),
                "max_stage_peak_ram_mb": round(max_ram, 1),
            }
            print("  RESULT:", row)
            rows.append(row)
    finally:
        cleanup_containers()

    with open(RES_PATH, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print("Saved Docker live chain results to", RES_PATH)


if __name__ == "__main__":
    main()
