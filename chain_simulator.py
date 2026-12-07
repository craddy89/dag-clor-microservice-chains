# -*- coding: utf-8 -*-
"""
Exact Event-Driven Multi-Tier Microservice Chain Simulator.
Inside each Tp=0.1s Linux CFS quota period, thread progress advances analytically
to the exact next completion, GC sweep, or quota-exhaustion instant without
discrete time-grid quantization artifacts.
"""

import math
from typing import Dict, List, Tuple
import numpy as np

from chain_solver import StageAllocation, StageProfile


class ReplicaState:
    """Tracks one isolated container replica under CFS quota and RAM limit."""

    def __init__(self, prof: StageProfile, alloc: StageAllocation, rng: np.random.Generator):
        self.prof = prof
        self.alloc = alloc
        self.tp = prof.tp_sec
        self.q_budget = alloc.vcpu_per_rep * self.tp
        self.q_rem = self.q_budget
        self.active: List[List[float]] = []  # [remaining_cpu_sec, stage_arr_t, ingress_t, req_id]
        self.waiting: List[Tuple[float, float, float, int]] = []  # (stage_arr_t, ingress_t, cpu_need, req_id)
        self.next_gc_t = float(rng.uniform(0.75 * prof.tau_gc_sec, 1.25 * prof.tau_gc_sec))
        self.transient_heap = 0.0
        self.survivor_heap = 0.0
        self.peak_mem_mb = prof.mem_base_mb + alloc.threads_per_rep * prof.stack_mb
        self.mem_samples: List[float] = []
        self.throttled_periods = 0
        self.total_periods = 0
        self.oom_events = 0
        self.rho_ema = 0.3
        self.was_throttled = False


def generate_arrivals(
    duration_sec: float,
    base_lambda: float,
    rng: np.random.Generator,
    mode: str = "poisson",
    burst_lambda: float = 0.0,
    q01: float = 0.02,
    q10: float = 0.10,
    gamma_ca2: float = 1.0,
) -> Tuple[List[Tuple[float, float, int]], List[float]]:
    """Generate ingress arrival events (t_arr, t_ingress, req_id) over [0, duration_sec]."""
    events: List[Tuple[float, float, int]] = []
    t = 0.0
    rid = 0
    if mode == "mmpp":
        state = 0
        while t < duration_sec:
            cur_lam = base_lambda if state == 0 else burst_lambda
            switch_rate = q01 if state == 0 else q10
            total_rate = cur_lam + switch_rate
            dt = float(rng.exponential(1.0 / max(1e-9, total_rate)))
            t += dt
            if t >= duration_sec:
                break
            if rng.random() < (cur_lam / total_rate):
                events.append((t, t, rid))
                rid += 1
            else:
                state = 1 - state
    elif mode == "gamma" and abs(gamma_ca2 - 1.0) > 1e-3:
        shape = 1.0 / gamma_ca2
        scale = gamma_ca2 / base_lambda
        while t < duration_sec:
            dt = float(rng.gamma(shape, scale))
            t += dt
            if t < duration_sec:
                events.append((t, t, rid))
                rid += 1
    else:
        while t < duration_sec:
            dt = float(rng.exponential(1.0 / max(1e-9, base_lambda)))
            t += dt
            if t < duration_sec:
                events.append((t, t, rid))
                rid += 1

    arr_times = np.array([e[0] for e in events], dtype=np.float64)
    n_secs = max(1, int(math.ceil(duration_sec)))
    counts, _ = np.histogram(arr_times, bins=np.arange(0, n_secs + 1, 1.0))
    return events, counts.astype(float).tolist()


def simulate_stage(
    prof: StageProfile,
    alloc: StageAllocation,
    arrival_events: List[Tuple[float, float, int]],
    duration_sec: float,
    rng: np.random.Generator,
    warmup_frac: float = 0.15,
) -> Dict[str, object]:
    """
    Simulate one multi-replica microservice stage with exact continuous sub-period
    completion timing and Linux CFS periodic quota enforcement.
    """
    reps = [ReplicaState(prof, alloc, rng) for _ in range(alloc.replicas)]
    tp = prof.tp_sec
    n_periods = int(math.ceil(duration_sec / tp))
    warmup_t = warmup_frac * duration_sec

    k_s = 1.0 / max(0.05, prof.cs2)
    theta_s = prof.cs2 / prof.mu_per_vcpu
    demands = rng.gamma(k_s, theta_s, size=len(arrival_events)) if arrival_events else np.array([])

    arr_idx = 0
    n_arr = len(arrival_events)
    stage_lat_ms: List[float] = []
    departure_events: List[Tuple[float, float, int]] = []

    for pidx in range(n_periods):
        t_start = pidx * tp
        t_end = (pidx + 1) * tp

        for r in reps:
            r.q_rem = r.q_budget
            r.was_throttled = False
            if t_end > warmup_t:
                r.total_periods += 1

        # Collect arrivals inside [t_start, t_end)
        period_arrs: List[Tuple[float, float, float, int]] = []
        while arr_idx < n_arr and arrival_events[arr_idx][0] < t_end:
            ta, ti, rid = arrival_events[arr_idx]
            period_arrs.append((ta, ti, float(demands[arr_idx]), rid))
            arr_idx += 1

        # Route each arrival to shortest-queue replica at exact arrival time
        # Process sub-period timeline cleanly per replica using event stepping
        rep_arrivals: List[List[Tuple[float, float, float, int]]] = [[] for _ in range(alloc.replicas)]
        for ta, ti, cpu_need, rid in period_arrs:
            best_idx = min(range(alloc.replicas), key=lambda ix: len(reps[ix].active) + len(reps[ix].waiting) + len(rep_arrivals[ix]))
            rep_arrivals[best_idx].append((ta, ti, cpu_need, rid))

        for r_idx, r in enumerate(reps):
            cur_t = t_start
            p_arrs = rep_arrivals[r_idx]
            pa_ptr = 0
            n_pa = len(p_arrs)

            while cur_t < t_end - 1e-11:
                # 1) Inject any arrivals occurring at or before cur_t
                while pa_ptr < n_pa and p_arrs[pa_ptr][0] <= cur_t + 1e-11:
                    ta, ti, cpu_need, rid = p_arrs[pa_ptr]
                    pa_ptr += 1
                    r.transient_heap += prof.mem_alloc_mb
                    if len(r.active) < alloc.threads_per_rep:
                        r.active.append([cpu_need, ta, ti, rid])
                    else:
                        r.waiting.append((ta, ti, cpu_need, rid))

                # 2) Trigger GC sweep if due at cur_t
                if cur_t >= r.next_gc_t - 1e-11:
                    r.survivor_heap = prof.f_surv * (r.survivor_heap + r.transient_heap)
                    r.transient_heap = 0.0
                    r.next_gc_t = cur_t + float(rng.uniform(0.75 * prof.tau_gc_sec, 1.25 * prof.tau_gc_sec))

                # Next wall-clock event candidates: t_end, next arrival, next GC
                t_next = t_end
                if pa_ptr < n_pa:
                    t_next = min(t_next, p_arrs[pa_ptr][0])
                t_next = min(t_next, r.next_gc_t)

                n_act = len(r.active)
                if n_act == 0:
                    cur_t = t_next
                    continue

                if r.q_rem <= 1e-11:
                    if not r.was_throttled:
                        r.was_throttled = True
                        if cur_t > warmup_t:
                            r.throttled_periods += 1
                    cur_t = t_next
                    continue

                # Active compute rate is 1.0 vCPU per active thread up to remaining CFS budget
                min_rem_cpu = min(item[0] for item in r.active)
                dt_to_finish = min_rem_cpu
                dt_to_quota = r.q_rem / n_act
                dt_step = min(t_next - cur_t, dt_to_finish, dt_to_quota)
                if dt_step <= 1e-12:
                    dt_step = min(t_next - cur_t, 1e-9)

                r.q_rem -= n_act * dt_step
                cur_t += dt_step

                still_active = []
                for item in r.active:
                    item[0] -= dt_step
                    if item[0] <= 1e-9:
                        t_stage_arr = item[1]
                        t_ingress = item[2]
                        rid = int(item[3])
                        departure_events.append((cur_t, t_ingress, rid))
                        if t_ingress >= warmup_t:
                            stage_lat_ms.append((cur_t - t_stage_arr) * 1000.0)
                    else:
                        still_active.append(item)
                r.active = still_active

                while len(r.active) < alloc.threads_per_rep and r.waiting:
                    ta_w, ti_w, cpu_w, rid_w = r.waiting.pop(0)
                    r.active.append([cpu_w, ta_w, ti_w, rid_w])

                if r.q_rem <= 1e-9 and cur_t < t_end - 1e-6 and (r.active or r.waiting):
                    if not r.was_throttled:
                        r.was_throttled = True
                        if cur_t > warmup_t:
                            r.throttled_periods += 1

            # Sample memory cleanly at period boundary
            in_flight = len(r.active) + len(r.waiting)
            inst_rho = min(0.95, (r.q_budget - max(0.0, r.q_rem)) / max(1e-9, r.q_budget))
            r.rho_ema = 0.85 * r.rho_ema + 0.15 * inst_rho
            kappa = prof.alpha_gc / max(0.08, 1.0 - min(0.92, r.rho_ema))
            rss_mb = (
                prof.mem_base_mb
                + alloc.threads_per_rep * prof.stack_mb
                + (1.0 + kappa) * (prof.mem_req_mb * in_flight + r.transient_heap + r.survivor_heap)
            )
            if t_end > warmup_t:
                r.mem_samples.append(rss_mb)
                if rss_mb > r.peak_mem_mb:
                    r.peak_mem_mb = rss_mb
                if rss_mb > alloc.mem_lim_mb:
                    r.oom_events += 1
                    r.transient_heap = 0.0
                    r.survivor_heap = 0.0

    departure_events.sort(key=lambda x: x[0])
    post_dep = [e[0] for e in departure_events if e[0] >= warmup_t]
    if len(post_dep) > 10:
        iat = np.diff(np.array(post_dep, dtype=np.float64))
        cd2_meas = float(np.var(iat) / max(1e-12, np.mean(iat) ** 2))
    else:
        cd2_meas = 1.0

    p99 = float(np.percentile(stage_lat_ms, 99)) if stage_lat_ms else 9999.0
    mean_lat = float(np.mean(stage_lat_ms)) if stage_lat_ms else 9999.0
    tot_per = sum(r.total_periods for r in reps)
    tot_thr = sum(r.throttled_periods for r in reps)
    thr_pct = (100.0 * tot_thr / tot_per) if tot_per > 0 else 0.0
    all_mem = [m for r in reps for m in r.mem_samples]
    mean_mem = float(np.mean(all_mem)) if all_mem else 0.0
    peak_mem = max((r.peak_mem_mb for r in reps), default=0.0)
    oom_cnt = sum(r.oom_events for r in reps)

    return {
        "departure_events": departure_events,
        "p99_ms": round(p99, 2),
        "mean_ms": round(mean_lat, 2),
        "thr_pct": round(thr_pct, 2),
        "mean_mem_mb": round(mean_mem, 1),
        "peak_mem_mb": round(peak_mem, 1),
        "oom_events": oom_cnt,
        "cd2_meas": round(cd2_meas, 3),
    }


def simulate_chain(
    stages: List[StageProfile],
    allocs: List[StageAllocation],
    duration_sec: float,
    base_lambda: float,
    seed: int = 42,
    mode: str = "poisson",
    burst_lambda: float = 0.0,
    q01: float = 0.02,
    q10: float = 0.10,
    gamma_ca2: float = 1.0,
    warmup_frac: float = 0.15,
) -> Dict[str, object]:
    """Simulate an end-to-end multi-stage microservice chain tracking exact per-request latency."""
    rng = np.random.default_rng(seed)
    ingress_events, per_sec_rates = generate_arrivals(
        duration_sec,
        base_lambda,
        rng,
        mode=mode,
        burst_lambda=burst_lambda,
        q01=q01,
        q10=q10,
        gamma_ca2=gamma_ca2,
    )
    warmup_t = warmup_frac * duration_sec
    stage_results = []
    cur_events = ingress_events
    total_oom = 0
    sum_p99 = 0.0
    max_thr = 0.0

    for prof, alloc in zip(stages, allocs):
        res = simulate_stage(prof, alloc, cur_events, duration_sec, rng, warmup_frac=warmup_frac)
        stage_results.append(res)
        total_oom += res["oom_events"]
        sum_p99 += res["p99_ms"]
        max_thr = max(max_thr, res["thr_pct"])
        cur_events = res["departure_events"]

    e2e_latencies = [
        (finish_t - t_ing) * 1000.0
        for (finish_t, t_ing, _) in cur_events
        if t_ing >= warmup_t
    ]
    e2e_p99 = float(np.percentile(e2e_latencies, 99)) if len(e2e_latencies) >= 10 else sum_p99
    e2e_mean = float(np.mean(e2e_latencies)) if e2e_latencies else 9999.0

    return {
        "e2e_p99_ms": round(e2e_p99, 2),
        "e2e_mean_ms": round(e2e_mean, 2),
        "stage_sum_p99_ms": round(sum_p99, 2),
        "max_thr_pct": round(max_thr, 2),
        "total_oom": total_oom,
        "completed_post_warmup": len(e2e_latencies),
        "stage_results": stage_results,
        "per_sec_rates": per_sec_rates,
    }
