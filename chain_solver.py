# -*- coding: utf-8 -*-
"""
Closed-Loop Multi-Tier Microservice Chain Lifecycle Orchestrator (DAG-CLOR)
and reference implementations of SOTA autoscaling baselines (K8s HPA+VPA,
Autopilot sliding-window, Erms piecewise-latency split, Static).
"""

from dataclasses import dataclass, field
import math
from typing import Dict, List, Optional, Tuple
from scipy.special import gammaincc
from scipy.stats import gamma as gamma_dist, norm


@dataclass
class StageProfile:
    """Workload and runtime resource parameters for one microservice tier."""
    name: str
    call_mult: float = 1.0          # expected downstream invocations per ingress request
    mu_per_vcpu: float = 40.0       # service rate on 1.0 vCPU (req/s)
    cs2: float = 1.5                # squared coefficient of variation of service time
    tp_sec: float = 0.1             # Linux CFS quota period (s)
    mem_base_mb: float = 220.0      # static runtime RSS (MB)
    stack_mb: float = 1.0           # stack cost per worker thread (MB)
    mem_req_mb: float = 5.5         # active in-flight buffer per request (MB)
    mem_alloc_mb: float = 1.8       # transient allocation per request between GC passes (MB)
    tau_gc_sec: float = 1.6         # mean GC cycle interval (s)
    f_surv: float = 0.12            # survivor fraction across GC sweeps
    alpha_gc: float = 0.16          # GC CPU contention factor near saturation
    eps_oom: float = 0.001          # OOM violation risk tolerance


@dataclass
class ClusterPricing:
    w_cpu: float = 18.0   # USD per vCPU per month
    w_mem: float = 6.0    # USD per GB RAM per month


@dataclass
class StageAllocation:
    name: str
    replicas: int
    vcpu_per_rep: int
    threads_per_rep: int
    mem_lim_mb: float
    budget_ms: float
    pred_p99_ms: float
    pred_rho: float
    pred_ca2: float
    pred_cd2: float
    monthly_cost_usd: float


@dataclass
class ChainAllocation:
    strategy: str
    feasible: bool
    stages: List[StageAllocation]
    total_e2e_p99_ms: float
    total_cost_usd: float
    reason: str = "OK"


def erlang_c(c: int, a: float) -> float:
    """Exact Erlang-C queueing probability C(c, a) computed in log-safe form."""
    if c <= 0 or a <= 0.0:
        return 0.0
    rho = a / c
    if rho >= 1.0:
        return 1.0
    sum_terms = 0.0
    term = 1.0
    for k in range(c):
        if k > 0:
            term *= a / k
        sum_terms += term
    last_term = (term * (a / c)) / (1.0 - rho)
    return last_term / (sum_terms + last_term)


def qna_departure_cv2(rho: float, ca2: float, cs2: float, c: int) -> float:
    """
    Whitt's Queueing Network Analyzer (Bell Syst. Tech. J., 1983) departure
    squared coefficient of variation for a G/G/c node.
    """
    rho_c = min(0.98, max(0.0, rho))
    return 1.0 + (1.0 - rho_c ** 2) * (ca2 - 1.0) + (rho_c ** 2) * (max(cs2, 0.05) - 1.0) / math.sqrt(max(1, c))


def stage_mgc_moments(lam_rep: float, c: int, mu: float, ca2: float, cs2: float) -> Tuple[float, float, float, float]:
    """
    Two-moment G/G/c latency statistics using Whitt's heavy-traffic / Allen-Cunneen
    approximation with arbitrary inter-arrival dispersion ca2 >= 0.
    Returns (mean_R_sec, var_R_sec2, p99_R_sec, var_W_sec2).
    """
    a = lam_rep / mu
    rho = a / c
    if rho >= 0.995:
        return 10.0, 25.0, 30.0, 24.0
    prob_wait = erlang_c(c, a)
    var_factor = (ca2 + cs2) / 2.0
    drain = c * mu - lam_rep
    mean_w = var_factor * prob_wait / drain
    psi = var_factor ** 2 if var_factor >= 1.0 else var_factor
    var_w = psi * (2.0 * prob_wait - prob_wait ** 2) / (drain ** 2)
    mean_r = mean_w + 1.0 / mu
    var_r = var_w + cs2 / (mu ** 2)
    if var_r <= 1e-12 or mean_r <= 1e-12:
        p99_r = mean_r
    else:
        k_shape = (mean_r ** 2) / var_r
        theta_scale = var_r / mean_r
        p99_r = float(gamma_dist.ppf(0.99, a=k_shape, scale=theta_scale))
    return mean_r, var_r, p99_r, var_w


def compound_poisson_throttling(lam_rep: float, u_cpu: float, m_wrk: int, mu: float, cs2: float, tp_sec: float = 0.1) -> float:
    """Compound Poisson CFS periodic quota exhaustion probability when m_wrk > u_cpu."""
    if m_wrk <= u_cpu + 1e-9:
        return 0.0
    c_int = max(1, int(round(u_cpu)))
    a = lam_rep / mu
    rho = min(0.98, a / max(1e-6, u_cpu))
    backlog = erlang_c(c_int, min(a, c_int * 0.98)) * rho / max(0.02, 1.0 - rho)
    lam_eff = lam_rep * tp_sec + 0.5 * backlog
    q_budget = u_cpu * tp_sec
    p_thr = 0.0
    max_n = max(40, int(lam_eff + 8.0 * math.sqrt(max(1.0, lam_eff)) + 15))
    poisson_pmf = math.exp(-lam_eff)
    for n in range(1, max_n + 1):
        poisson_pmf *= lam_eff / n
        if poisson_pmf < 1e-10:
            if n > lam_eff:
                break
            continue
        p_thr += poisson_pmf * float(gammaincc(n / max(0.05, cs2), (q_budget * mu) / max(0.05, cs2)))
    return min(1.0, max(0.0, p_thr))


def compute_stage_memory_limit(prof: StageProfile, lam_rep: float, u_cpu: float, m_wrk: int, mean_r: float, var_w: float, ca2: float = 1.0) -> float:
    """Queue-coupled OOM-safe memory bound per replica (MB) incorporating arrival dispersion ca2 and transient GC pressure."""
    rho = min(0.92, lam_rep / (max(1e-6, u_cpu) * prof.mu_per_vcpu))
    # During transient traffic surges matching L_tail, instantaneous CPU occupancy rises above mean rho
    rho_transient = min(0.92, rho + 0.15)
    kappa = prof.alpha_gc / max(0.08, 1.0 - rho_transient)
    mean_l = lam_rep * mean_r
    var_l = max(1e-6, max(1.0, ca2) * mean_l + 0.5 * (lam_rep ** 2) * var_w)
    k_l = (mean_l ** 2) / var_l if mean_l > 1e-6 else 1.0
    theta_l = var_l / mean_l if mean_l > 1e-6 else 1.0
    eps_eff = min(0.0005, prof.eps_oom)
    l_tail = float(gamma_dist.ppf(1.0 - eps_eff, a=max(0.1, k_l), scale=max(1e-6, theta_l))) if mean_l > 1e-6 else 0.0
    tau_max = 1.25 * prof.tau_gc_sec
    z = float(norm.ppf(1.0 - eps_eff))
    disp_factor = max(1.0, ca2)
    g_peak = prof.mem_alloc_mb * (lam_rep * tau_max + z * math.sqrt(max(1e-9, disp_factor * lam_rep * tau_max))) / (1.0 - prof.f_surv)
    mem_lim = prof.mem_base_mb + m_wrk * prof.stack_mb + (1.0 + kappa) * (prof.mem_req_mb * l_tail + g_peak)
    return round(mem_lim, 1)


def solve_dag_clor(
    stages: List[StageProfile],
    ingress_lambda: float,
    ingress_ca2: float,
    t_slo_ms: float,
    pricing: ClusterPricing,
    burst_multiplier: float = 1.0,
    max_replicas: int = 8,
    max_vcpu_per_rep: int = 8,
    stage_weights: Optional[List[float]] = None,
    use_qna: bool = True,
    align_threads: bool = True,
) -> ChainAllocation:
    """
    DAG-CLOR joint multi-tier optimization:
    1) Computes intrinsic asymptotic feasibility sum_i R_{inf,i}(0.99) <= T_SLO.
    2) Propagates inter-arrival dispersion c_{a,i}^2 via QNA along serial stages.
    3) Decomposes T_SLO across stages via latency-sensitivity weights (KKT-guided search)
       while selecting minimal-cost (replicas r_i, vcpu c_i, threads m_i=c_i, RAM M_lim,i).
    """
    k_stages = len(stages)
    if stage_weights is None:
        # Proportional to service demand + heavy-tail sensitivity 1/mu_i * (1 + cs2_i)
        raw_w = [s.call_mult * (1.0 + 0.5 * s.cs2) / s.mu_per_vcpu for s in stages]
        tot_w = sum(raw_w)
        stage_weights = [w / tot_w for w in raw_w]

    # Intrinsic single-request lower bound across the full chain via 2-moment convolution
    inf_mean = 0.0
    inf_var = 0.0
    for s in stages:
        inf_mean += 1.0 / s.mu_per_vcpu
        inf_var += s.cs2 / (s.mu_per_vcpu ** 2)
    min_e2e_ms = 1000.0 * float(gamma_dist.ppf(0.99, a=(inf_mean ** 2) / inf_var, scale=inf_var / inf_mean))
    if min_e2e_ms > t_slo_ms:
        return ChainAllocation("DAG-CLOR", False, [], min_e2e_ms, float("inf"), f"Intrinsic bound {min_e2e_ms:.1f} ms > SLO {t_slo_ms:.1f} ms")

    plan_lambda = ingress_lambda * burst_multiplier

    def _allocate_with_budgets(budgets_ms: List[float]) -> Optional[ChainAllocation]:
        allocs: List[StageAllocation] = []
        ca2_curr = ingress_ca2 if use_qna else 1.0
        total_cost = 0.0
        e2e_mean = 0.0
        e2e_var = 0.0
        e2e_thr_pen = 0.0

        for idx, prof in enumerate(stages):
            stage_lam = plan_lambda * prof.call_mult
            budget_sec = budgets_ms[idx] / 1000.0
            best_opt = None

            for r in range(1, max_replicas + 1):
                lam_rep = stage_lam / r
                c_min = int(math.floor(lam_rep / prof.mu_per_vcpu)) + 1
                if c_min > max_vcpu_per_rep:
                    continue
                for c in range(c_min, max_vcpu_per_rep + 1):
                    m_wrk = c if align_threads else max(c, 12)
                    mean_r, var_r, p99_r, var_w = stage_mgc_moments(lam_rep, c, prof.mu_per_vcpu, ca2_curr, prof.cs2)
                    p_thr = 0.0 if m_wrk <= c else compound_poisson_throttling(lam_rep, float(c), m_wrk, prof.mu_per_vcpu, prof.cs2, prof.tp_sec)
                    thr_pen = 0.5 * prof.tp_sec * p_thr if p_thr > 0.01 else 0.0
                    p99_eff_sec = p99_r + thr_pen
                    mem_lim = compute_stage_memory_limit(prof, lam_rep, float(c), m_wrk, mean_r, var_w, ca2=ca2_curr)
                    cost_usd = r * (pricing.w_cpu * c + pricing.w_mem * mem_lim / 1024.0)
                    if p99_eff_sec <= budget_sec:
                        if best_opt is None or cost_usd < best_opt[0]:
                            rho = lam_rep / (c * prof.mu_per_vcpu)
                            cd2 = qna_departure_cv2(rho, ca2_curr, prof.cs2, c) if use_qna else 1.0
                            best_opt = (cost_usd, r, c, m_wrk, mem_lim, p99_eff_sec * 1000.0, rho, ca2_curr, cd2, mean_r, var_r, thr_pen)
            if best_opt is None:
                return None

            cost_usd, r, c, m_wrk, mem_lim, p99_ms, rho, ca_used, cd2, mr, vr, tpen = best_opt
            allocs.append(
                StageAllocation(
                    name=prof.name,
                    replicas=r,
                    vcpu_per_rep=c,
                    threads_per_rep=m_wrk,
                    mem_lim_mb=mem_lim,
                    budget_ms=round(budgets_ms[idx], 2),
                    pred_p99_ms=round(p99_ms, 2),
                    pred_rho=round(rho, 4),
                    pred_ca2=round(ca_used, 3),
                    pred_cd2=round(cd2, 3),
                    monthly_cost_usd=round(cost_usd, 2),
                )
            )
            total_cost += cost_usd
            e2e_mean += mr
            e2e_var += vr
            e2e_thr_pen += tpen
            ca2_curr = cd2

        e2e_p99_sec = float(gamma_dist.ppf(0.99, a=(e2e_mean ** 2) / max(1e-12, e2e_var), scale=max(1e-12, e2e_var) / max(1e-12, e2e_mean))) + e2e_thr_pen
        e2e_p99_ms = e2e_p99_sec * 1000.0
        if e2e_p99_ms > t_slo_ms:
            return None
        return ChainAllocation("DAG-CLOR", True, allocs, round(e2e_p99_ms, 2), round(total_cost, 2), "OK")

    # Coordinate search over KKT-proportional budget factor (slack multiplier m_slo in [1.0, 1.55] exploiting variance convolution)
    best_chain = None
    for slack_mult in (1.0, 1.15, 1.30, 1.45):
        base_b = [t_slo_ms * slack_mult * w for w in stage_weights]
        cand0 = _allocate_with_budgets(base_b)
        if cand0 is not None and (best_chain is None or cand0.total_cost_usd < best_chain.total_cost_usd):
            best_chain = cand0

        step = 0.04
        for i in range(k_stages):
            for j in range(k_stages):
                if i == j:
                    continue
                for sign in (-1.0, 1.0):
                    for mult in (1, 2):
                        cand_w = list(stage_weights)
                        cand_w[i] += sign * mult * step
                        cand_w[j] -= sign * mult * step
                        if any(w <= 0.08 for w in cand_w):
                            continue
                        cand = _allocate_with_budgets([t_slo_ms * slack_mult * w for w in cand_w])
                        if cand is not None and (best_chain is None or cand.total_cost_usd < best_chain.total_cost_usd):
                            best_chain = cand

    if best_chain is None:
        return ChainAllocation("DAG-CLOR", False, [], float("inf"), float("inf"), "Budget search exhausted")
    return best_chain


def closed_loop_rebalance_weights(
    observed_stage_p99_ms: List[float],
    observed_throttle_pct: List[float],
    prev_weights: List[float],
    ema_alpha: float = 0.35,
    hysteresis_band: float = 0.05,
) -> List[float]:
    """
    Closed-loop telemetry feedback rule: re-weights stage latency budgets smoothly
    toward congested stages experiencing higher observed P99 or residual throttling,
    with hysteresis deadband to prevent controller oscillation.
    """
    tot_p99 = max(1e-6, sum(observed_stage_p99_ms))
    pressure = [
        (p / tot_p99) * (1.0 + 0.02 * thr)
        for p, thr in zip(observed_stage_p99_ms, observed_throttle_pct)
    ]
    p_sum = sum(pressure)
    target = [x / p_sum for x in pressure]
    max_diff = max(abs(t - p) for t, p in zip(target, prev_weights))
    if max_diff < hysteresis_band:
        return list(prev_weights)
    updated = [max(0.10, (1.0 - ema_alpha) * p + ema_alpha * t) for p, t in zip(prev_weights, target)]
    u_sum = sum(updated)
    return [u / u_sum for u in updated]


def allocate_baseline_strategy(
    strategy: str,
    stages: List[StageProfile],
    ingress_lambda: float,
    t_slo_ms: float,
    pricing: ClusterPricing,
    history_window_rates: Optional[List[float]] = None,
) -> ChainAllocation:
    """
    Reference SOTA baseline policies on identical stage profiles:
    - Static: fixed worst-case provisioning (4 vCPU, 16 threads, 2048 MB per rep, fixed replicas).
    - K8s_HPA_VPA: standard 60% CPU utilization HPA target + reactive 1.25x mean memory VPA + default 12 threads.
    - Autopilot_SW: Google Autopilot-style exponentially decayed 95th-percentile sliding window
      over arrival history + 15% safety headroom, fixed runtime thread pools (12 threads).
    - Erms_Piecewise: critical-path proportional latency split with isolated single-stage M/M/c sizing
      (ignoring downstream QNA variance propagation & keeping default unaligned 10 threads).
    """
    allocs: List[StageAllocation] = []
    total_cost = 0.0
    total_p99 = 0.0

    for idx, prof in enumerate(stages):
        stage_lam = ingress_lambda * prof.call_mult
        if strategy == "Static":
            r = 2 if stage_lam > 80 else 1
            c = 4
            m_wrk = 16
            mem_lim = 1536.0
        elif strategy == "K8s_HPA_VPA":
            # Target 60% utilization on 2 vCPU pods
            c = 2
            m_wrk = 12
            r = max(1, int(math.ceil(stage_lam / (0.60 * c * prof.mu_per_vcpu))))
            lam_rep = stage_lam / r
            mean_r, _, _, _ = stage_mgc_moments(lam_rep, c, prof.mu_per_vcpu, 1.0, prof.cs2)
            rho = min(0.95, lam_rep / (c * prof.mu_per_vcpu))
            mean_m = (
                prof.mem_base_mb
                + m_wrk * prof.stack_mb
                + (1.0 + prof.alpha_gc / max(0.08, 1.0 - rho))
                * (prof.mem_req_mb * lam_rep * mean_r + ((1.0 + prof.f_surv) / (2.0 * (1.0 - prof.f_surv))) * lam_rep * prof.mem_alloc_mb * prof.tau_gc_sec)
            )
            mem_lim = round(1.25 * mean_m, 1)
        elif strategy == "Autopilot_SW":
            # Sliding-window weighted 95th percentile arrival rate with +15% safety margin
            hist = history_window_rates or [ingress_lambda]
            weights = [0.5 ** ((len(hist) - 1 - k) / 4.0) for k in range(len(hist))]
            paired = sorted(zip(hist, weights), key=lambda x: x[0])
            w_tot = sum(w for _, w in paired)
            acc = 0.0
            p95_ing = paired[-1][0]
            for val, w in paired:
                acc += w / w_tot
                if acc >= 0.95:
                    p95_ing = val
                    break
            eff_lam = p95_ing * prof.call_mult * 1.15
            c = 3
            m_wrk = 12
            r = max(1, int(math.ceil(eff_lam / (0.70 * c * prof.mu_per_vcpu))))
            lam_rep = eff_lam / r
            mean_r, _, _, var_w = stage_mgc_moments(lam_rep, c, prof.mu_per_vcpu, 1.0, 1.0)
            mem_lim = round(compute_stage_memory_limit(prof, lam_rep, float(c), m_wrk, mean_r, var_w) * 0.90, 1)
        elif strategy == "Erms_Piecewise":
            # Critical-path equal/demand budget split with M/M/c (no QNA, unaligned 10 threads)
            stage_budget_sec = (t_slo_ms / len(stages)) / 1000.0
            chosen = None
            for r in range(1, 9):
                lam_rep = stage_lam / r
                c_min = int(math.floor(lam_rep / prof.mu_per_vcpu)) + 1
                for c in range(c_min, 9):
                    mean_r, _, p99_r, var_w = stage_mgc_moments(lam_rep, c, prof.mu_per_vcpu, 1.0, 1.0)
                    if p99_r <= stage_budget_sec:
                        m_wrk = 10
                        mem_lim = compute_stage_memory_limit(prof, lam_rep, float(c), m_wrk, mean_r, var_w, ca2=1.0)
                        cost = r * (pricing.w_cpu * c + pricing.w_mem * mem_lim / 1024.0)
                        if chosen is None or cost < chosen[0]:
                            chosen = (cost, r, c, m_wrk, mem_lim, p99_r * 1000.0)
            if chosen is None:
                # Fallback to minimal SLO-aware capacity if M/M/c stage budget misses strict equal split
                c = 4
                r = max(1, int(math.ceil(stage_lam / (0.65 * c * prof.mu_per_vcpu))))
                m_wrk = 10
                lam_rep = stage_lam / r
                mean_r, _, _, var_w = stage_mgc_moments(lam_rep, c, prof.mu_per_vcpu, 1.0, 1.0)
                mem_lim = compute_stage_memory_limit(prof, lam_rep, float(c), m_wrk, mean_r, var_w, ca2=1.0)
            else:
                _, r, c, m_wrk, mem_lim, _ = chosen
        else:
            raise ValueError(f"Unknown baseline: {strategy}")

        lam_rep = stage_lam / r
        mean_r, _, p99_r, _ = stage_mgc_moments(lam_rep, c, prof.mu_per_vcpu, 1.0, prof.cs2)
        p_thr = compound_poisson_throttling(lam_rep, float(c), m_wrk, prof.mu_per_vcpu, prof.cs2, prof.tp_sec)
        p99_ms = (p99_r + (0.5 * prof.tp_sec * p_thr if p_thr > 0.01 else 0.0)) * 1000.0
        rho = lam_rep / (c * prof.mu_per_vcpu)
        cost_usd = r * (pricing.w_cpu * c + pricing.w_mem * mem_lim / 1024.0)
        allocs.append(
            StageAllocation(
                name=prof.name,
                replicas=r,
                vcpu_per_rep=c,
                threads_per_rep=m_wrk,
                mem_lim_mb=mem_lim,
                budget_ms=round(t_slo_ms / len(stages), 2),
                pred_p99_ms=round(p99_ms, 2),
                pred_rho=round(rho, 4),
                pred_ca2=1.0,
                pred_cd2=1.0,
                monthly_cost_usd=round(cost_usd, 2),
            )
        )
        total_cost += cost_usd
        total_p99 += p99_ms

    return ChainAllocation(strategy, True, allocs, round(total_p99, 2), round(total_cost, 2), "OK")
