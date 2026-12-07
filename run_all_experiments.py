# -*- coding: utf-8 -*-
"""
Reproducible Multi-Seed Evaluation Suite for DAG-CLOR (Suites 1-3 + Figures 1-4):
- Suite 1: Analytical QNA End-to-End P99 & Dispersion Validation (12 configs)
- Suite 2: 5-Seed Non-Stationary MMPP & Heavy-Tailed SOTA Benchmark (100 runs)
- Suite 3: 5-Seed Ablation Study isolating Thread Alignment, QNA, and Burst Guard (20 runs)
"""

import csv
import os
import statistics
from typing import Dict, List
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch
from scipy.stats import wilcoxon

from chain_solver import (
    ClusterPricing,
    StageProfile,
    allocate_baseline_strategy,
    closed_loop_rebalance_weights,
    solve_dag_clor,
)
from chain_simulator import simulate_chain

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RES_DIR = os.path.join(BASE_DIR, "results")
FIG_DIR = os.path.join(BASE_DIR, "figures")
os.makedirs(RES_DIR, exist_ok=True)
os.makedirs(FIG_DIR, exist_ok=True)

plt.rcParams.update({
    "font.family": "serif",
    "font.size": 10.5,
    "axes.labelsize": 11,
    "axes.titlesize": 11.5,
    "legend.fontsize": 9.5,
    "xtick.labelsize": 9.5,
    "ytick.labelsize": 9.5,
})


def make_stages(cs2_scale: float = 1.0) -> List[StageProfile]:
    return [
        StageProfile("gateway", call_mult=1.0, mu_per_vcpu=85.0, cs2=round(0.8 * cs2_scale, 3), mem_base_mb=180.0, mem_req_mb=4.5, mem_alloc_mb=1.4),
        StageProfile("auth_crypto", call_mult=1.0, mu_per_vcpu=60.0, cs2=round(1.6 * cs2_scale, 3), mem_base_mb=240.0, mem_req_mb=6.0, mem_alloc_mb=1.9),
        StageProfile("analytics_worker", call_mult=1.0, mu_per_vcpu=50.0, cs2=round(2.2 * cs2_scale, 3), mem_base_mb=280.0, mem_req_mb=7.0, mem_alloc_mb=2.2),
    ]


def run_suite_1():
    """Suite 1: Analytical QNA vs Multi-Stage Simulator validation (12 runs)."""
    pricing = ClusterPricing()
    rows = []
    t_slo_ms = 240.0
    for lam in (50.0, 75.0, 100.0, 125.0):
        for scale in (0.6, 1.0, 1.5):
            stages = make_stages(scale)
            alloc = solve_dag_clor(stages, ingress_lambda=lam, ingress_ca2=1.0, t_slo_ms=t_slo_ms, pricing=pricing)
            if not alloc.feasible:
                continue
            sim = simulate_chain(stages, alloc.stages, duration_sec=120.0, base_lambda=lam, seed=42)
            ape = abs(alloc.total_e2e_p99_ms - sim["e2e_p99_ms"]) / max(1e-6, sim["e2e_p99_ms"]) * 100.0
            rows.append({
                "lambda_rps": lam,
                "cs2_scale": scale,
                "cs2_worker": stages[2].cs2,
                "ana_e2e_p99_ms": alloc.total_e2e_p99_ms,
                "sim_e2e_p99_ms": sim["e2e_p99_ms"],
                "e2e_ape_pct": round(ape, 2),
                "ana_cd2_s2": alloc.stages[1].pred_cd2,
                "sim_cd2_s2": sim["stage_results"][1]["cd2_meas"],
                "max_thr_pct": sim["max_thr_pct"],
                "total_oom": sim["total_oom"],
                "cost_usd": alloc.total_cost_usd,
            })

    path = os.path.join(RES_DIR, "exp1_qna_chain_validation.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    mean_ape = statistics.mean(r["e2e_ape_pct"] for r in rows)
    print(f"Suite 1 saved ({len(rows)} rows): Mean E2E P99 APE = {mean_ape:.2f}%, total OOM = {sum(r['total_oom'] for r in rows)}")
    return rows


def run_suite_2():
    """Suite 2: 10-seed SOTA comparison under Stationary & MMPP Flash-Crowd regimes (200 runs)."""
    pricing = ClusterPricing()
    t_slo_ms = 220.0
    stages = make_stages(1.0)
    seeds = list(range(42, 52))
    regimes = [
        {"name": "Nominal", "mode": "poisson", "base": 75.0, "burst": 75.0, "q01": 0.0, "q10": 0.0, "guard": 1.05},
        {"name": "High_Load", "mode": "poisson", "base": 115.0, "burst": 115.0, "q01": 0.0, "q10": 0.0, "guard": 1.05},
        {"name": "MMPP_Moderate", "mode": "mmpp", "base": 65.0, "burst": 125.0, "q01": 0.03, "q10": 0.12, "guard": 1.45},
        {"name": "MMPP_Flash", "mode": "mmpp", "base": 60.0, "burst": 145.0, "q01": 0.03, "q10": 0.12, "guard": 1.70},
    ]
    strategies = ["Static", "K8s_HPA_VPA", "Autopilot_SW", "Erms_Piecewise", "DAG-CLOR"]

    raw_rows = []
    for reg in regimes:
        for seed in seeds:
            # Generate 60s pre-window telemetry rate trace for fair baseline sliding-window estimation
            hist_rates = [reg["base"] * (0.9 + 0.2 * ((k + seed) % 3) / 2.0) for k in range(15)]
            if reg["mode"] == "mmpp":
                hist_rates[-3:] = [reg["base"], 0.85 * reg["burst"], 0.75 * reg["burst"]]

            obs_lam = float(np.mean(hist_rates[-6:]))
            for strat in strategies:
                if strat == "DAG-CLOR":
                    # Initial solve + 1 closed-loop feedback adaptation step using warmup telemetry
                    init_alloc = solve_dag_clor(
                        stages,
                        ingress_lambda=obs_lam,
                        ingress_ca2=1.35 if reg["mode"] == "mmpp" else 1.0,
                        t_slo_ms=t_slo_ms,
                        pricing=pricing,
                        burst_multiplier=reg["guard"],
                    )
                    warm_sim = simulate_chain(
                        stages, init_alloc.stages, duration_sec=40.0, base_lambda=reg["base"],
                        seed=seed + 100, mode=reg["mode"], burst_lambda=reg["burst"], q01=reg["q01"], q10=reg["q10"]
                    )
                    w_prev = [st.budget_ms / max(1e-6, sum(x.budget_ms for x in init_alloc.stages)) for st in init_alloc.stages]
                    w_new = closed_loop_rebalance_weights(
                        [sr["p99_ms"] for sr in warm_sim["stage_results"]],
                        [sr["thr_pct"] for sr in warm_sim["stage_results"]],
                        w_prev,
                    )
                    alloc = solve_dag_clor(
                        stages,
                        ingress_lambda=obs_lam,
                        ingress_ca2=1.35 if reg["mode"] == "mmpp" else 1.0,
                        t_slo_ms=t_slo_ms,
                        pricing=pricing,
                        burst_multiplier=reg["guard"],
                        stage_weights=w_new,
                    )
                else:
                    alloc = allocate_baseline_strategy(
                        strat, stages, obs_lam, t_slo_ms, pricing, history_window_rates=hist_rates
                    )

                sim = simulate_chain(
                    stages,
                    alloc.stages,
                    duration_sec=140.0,
                    base_lambda=reg["base"],
                    seed=seed,
                    mode=reg["mode"],
                    burst_lambda=reg["burst"],
                    q01=reg["q01"],
                    q10=reg["q10"],
                )
                slo_ok = (sim["e2e_p99_ms"] <= t_slo_ms) and (sim["total_oom"] == 0)
                raw_rows.append({
                    "regime": reg["name"],
                    "seed": seed,
                    "strategy": strat,
                    "cost_usd": alloc.total_cost_usd,
                    "e2e_p99_ms": sim["e2e_p99_ms"],
                    "slo_met": int(slo_ok),
                    "max_thr_pct": sim["max_thr_pct"],
                    "total_oom": sim["total_oom"],
                })

    raw_path = os.path.join(RES_DIR, "exp2_sota_mmpp_raw.csv")
    with open(raw_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(raw_rows[0].keys()))
        w.writeheader()
        w.writerows(raw_rows)

    # Aggregate summary with mean, std, 95% CI, and paired Wilcoxon test vs DAG-CLOR
    sum_rows = []
    for reg in regimes:
        rname = reg["name"]
        dag_p99s = [r["e2e_p99_ms"] for r in raw_rows if r["regime"] == rname and r["strategy"] == "DAG-CLOR"]
        for strat in strategies:
            sub = [r for r in raw_rows if r["regime"] == rname and r["strategy"] == strat]
            p99s = [r["e2e_p99_ms"] for r in sub]
            costs = [r["cost_usd"] for r in sub]
            thrs = [r["max_thr_pct"] for r in sub]
            ooms = [r["total_oom"] for r in sub]
            slos = [r["slo_met"] for r in sub]
            p_val = 1.0
            if strat != "DAG-CLOR" and any(a != b for a, b in zip(dag_p99s, p99s)):
                _, p_val = wilcoxon(dag_p99s, p99s)
            sum_rows.append({
                "regime": rname,
                "strategy": strat,
                "cost_mean_usd": round(statistics.mean(costs), 2),
                "p99_mean_ms": round(statistics.mean(p99s), 2),
                "p99_std_ms": round(statistics.stdev(p99s), 2),
                "slo_pass_pct": round(100.0 * sum(slos) / len(slos), 1),
                "thr_mean_pct": round(statistics.mean(thrs), 2),
                "oom_total": sum(ooms),
                "wilcoxon_p_vs_dag": round(float(p_val), 4),
            })

    sum_path = os.path.join(RES_DIR, "exp2_sota_mmpp_summary.csv")
    with open(sum_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(sum_rows[0].keys()))
        w.writeheader()
        w.writerows(sum_rows)
    print(f"Suite 2 saved ({len(raw_rows)} raw runs across {len(regimes)} regimes)")
    return raw_rows, sum_rows


def run_suite_3():
    """Suite 3: 10-seed Ablation Study under MMPP Flash Workload (40 runs)."""
    pricing = ClusterPricing()
    t_slo_ms = 220.0
    stages = make_stages(1.0)
    seeds = list(range(42, 52))
    variants = [
        ("Full_DAG_CLOR", True, True, 1.70),
        ("No_ThreadAlign", False, True, 1.70),
        ("No_QNA_Disp", True, False, 1.70),
        ("No_BurstGuard", True, True, 1.00),
    ]
    rows = []
    for vname, align, qna, guard in variants:
        p99s, costs, thrs, ooms, slos = [], [], [], [], []
        for seed in seeds:
            alloc = solve_dag_clor(
                stages,
                ingress_lambda=75.0,
                ingress_ca2=1.35 if qna else 1.0,
                t_slo_ms=t_slo_ms,
                pricing=pricing,
                burst_multiplier=guard,
                use_qna=qna,
                align_threads=align,
            )
            sim = simulate_chain(
                stages, alloc.stages, duration_sec=140.0, base_lambda=60.0, seed=seed,
                mode="mmpp", burst_lambda=145.0, q01=0.03, q10=0.12
            )
            p99s.append(sim["e2e_p99_ms"])
            costs.append(alloc.total_cost_usd)
            thrs.append(sim["max_thr_pct"])
            ooms.append(sim["total_oom"])
            slos.append(int((sim["e2e_p99_ms"] <= t_slo_ms) and (sim["total_oom"] == 0)))
        rows.append({
            "variant": vname,
            "cost_mean_usd": round(statistics.mean(costs), 2),
            "p99_mean_ms": round(statistics.mean(p99s), 2),
            "p99_std_ms": round(statistics.stdev(p99s), 2),
            "slo_pass_pct": round(100.0 * sum(slos) / len(slos), 1),
            "thr_mean_pct": round(statistics.mean(thrs), 2),
            "oom_total": sum(ooms),
        })

    path = os.path.join(RES_DIR, "exp3_ablation_summary.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print("Suite 3 Ablation saved:", rows)
    return rows


def render_figures(suite1, suite2_sum, suite3):
    # Fig 1: DAG-CLOR closed-loop system architecture
    fig, ax = plt.subplots(figsize=(10.5, 4.4), dpi=300)
    ax.axis("off")

    def draw_box(x, y, w, h, title, body, fc, ec):
        box = FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.02,rounding_size=0.03", facecolor=fc, edgecolor=ec, lw=1.6)
        ax.add_patch(box)
        ax.text(x + w / 2, y + h * 0.72, title, ha="center", va="center", weight="bold", fontsize=9.5, color="#1A202C")
        ax.text(x + w / 2, y + h * 0.34, body, ha="center", va="center", fontsize=8.5, color="#2D3748")

    draw_box(0.02, 0.56, 0.22, 0.34, "Ingress Traffic", "MMPP Burst & Heavy-Tail\nRate $\\lambda$, Dispersion $c_a^2$", "#EDF2F7", "#4A5568")
    draw_box(0.30, 0.56, 0.20, 0.34, "Stage 1: Gateway", "$r_1$ reps, Quota $u_1 = m_1$\nRAM $M_{\\lim,1}$ | $c_{d,1}^2 \\rightarrow$", "#EBF8FF", "#2B6CB0")
    draw_box(0.55, 0.56, 0.20, 0.34, "Stage 2: AuthCrypto", "$r_2$ reps, Quota $u_2 = m_2$\nRAM $M_{\\lim,2}$ | $c_{d,2}^2 \\rightarrow$", "#EBF8FF", "#2B6CB0")
    draw_box(0.80, 0.56, 0.18, 0.34, "Stage 3: Worker", "$r_3$ reps, Quota $u_3 = m_3$\nRAM $M_{\\lim,3}$ | E2E $P_{99}$", "#EBF8FF", "#2B6CB0")

    draw_box(0.18, 0.08, 0.28, 0.30, "QNA + KKT Budget Splitter", "Splits $T_{\\mathrm{SLO}}$ via $(1+0.5 c_s^2)/\\mu$\n2-Moment Convolution Guard", "#F0FFF4", "#2F855A")
    draw_box(0.54, 0.08, 0.32, 0.30, "Closed-Loop Hysteretic Controller", "Reads Linux cgroups cpu.stat & Stage $P_{99}$\nRe-weights budgets | Eliminates flapping", "#FFF5F5", "#C53030")

    arrow = dict(arrowstyle="->", lw=1.6, color="#2D3748")
    for x0, x1 in [(0.24, 0.30), (0.50, 0.55), (0.75, 0.80)]:
        ax.annotate("", xy=(x1, 0.73), xytext=(x0, 0.73), arrowprops=arrow)
    ax.annotate("", xy=(0.70, 0.38), xytext=(0.89, 0.56), arrowprops=dict(arrowstyle="->", lw=1.4, color="#C53030", ls="--"))
    ax.annotate("", xy=(0.46, 0.23), xytext=(0.54, 0.23), arrowprops=dict(arrowstyle="->", lw=1.6, color="#C53030"))
    ax.annotate("", xy=(0.40, 0.56), xytext=(0.32, 0.38), arrowprops=dict(arrowstyle="->", lw=1.4, color="#2F855A"))
    ax.annotate("", xy=(0.65, 0.56), xytext=(0.32, 0.38), arrowprops=dict(arrowstyle="->", lw=1.2, color="#2F855A", ls=":"))

    fig.tight_layout()
    fig.savefig(os.path.join(FIG_DIR, "fig1_chain_architecture.png"), dpi=300)
    plt.close(fig)

    # Fig 2: Suite 1 Analytical QNA vs Simulated E2E P99
    fig, axes = plt.subplots(1, 2, figsize=(10.2, 4.0), dpi=300)
    labels = [f"{int(r['lambda_rps'])}/{r['cs2_scale']}x" for r in suite1]
    x = np.arange(len(suite1))
    ana = [r["ana_e2e_p99_ms"] for r in suite1]
    sim = [r["sim_e2e_p99_ms"] for r in suite1]
    axes[0].bar(x - 0.18, ana, width=0.36, label="DAG-CLOR Analytical", color="#2B6CB0", edgecolor="black", lw=0.7)
    axes[0].bar(x + 0.18, sim, width=0.36, label="Multi-Tier DES", color="#CBD5E0", edgecolor="black", lw=0.7)
    axes[0].axhline(240.0, color="#C53030", ls="--", lw=1.3, label="E2E SLO (240 ms)")
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(labels, rotation=38, ha="right", fontsize=8)
    axes[0].set_ylabel("End-to-End P99 Latency (ms)")
    axes[0].set_title("(a) End-to-End P99 Model Validation")
    axes[0].legend(fontsize=8)
    axes[0].grid(axis="y", ls=":", alpha=0.5)

    acd = [r["ana_cd2_s2"] for r in suite1]
    scd = [r["sim_cd2_s2"] for r in suite1]
    axes[1].plot(x, acd, marker="o", lw=1.8, color="#2F855A", label="QNA Predicted cd2 (Stage 2)")
    axes[1].plot(x, scd, marker="s", lw=1.6, ls="--", color="#2D3748", label="Measured DES cd2 (Stage 2)")
    axes[1].set_xticks(x)
    axes[1].set_xticklabels(labels, rotation=38, ha="right", fontsize=8)
    axes[1].set_ylabel("Departure Squared CV (cd2)")
    axes[1].set_title("(b) QNA Dispersion Propagation Accuracy")
    axes[1].legend(fontsize=8)
    axes[1].grid(True, ls=":", alpha=0.5)
    fig.tight_layout()
    fig.savefig(os.path.join(FIG_DIR, "fig2_qna_e2e_validation.png"), dpi=300)
    plt.close(fig)

    # Fig 3: Suite 2 SOTA Benchmark across 4 Regimes
    fig, axes = plt.subplots(1, 3, figsize=(12.0, 4.1), dpi=300)
    regs = ["Nominal", "High_Load", "MMPP_Moderate", "MMPP_Flash"]
    strats = ["Static", "K8s_HPA_VPA", "Autopilot_SW", "Erms_Piecewise", "DAG-CLOR"]
    colors = ["#718096", "#DD6B20", "#D69E2E", "#805AD5", "#2B6CB0"]
    xr = np.arange(len(regs))
    width = 0.15

    for idx, st in enumerate(strats):
        sub = {r["regime"]: r for r in suite2_sum if r["strategy"] == st}
        p99s = [sub[rg]["p99_mean_ms"] for rg in regs]
        stds = [sub[rg]["p99_std_ms"] for rg in regs]
        costs = [sub[rg]["cost_mean_usd"] for rg in regs]
        slos = [sub[rg]["slo_pass_pct"] for rg in regs]
        offset = (idx - 2) * width
        axes[0].bar(xr + offset, p99s, width=width, yerr=stds, capsize=2, label=st, color=colors[idx], edgecolor="black", lw=0.5)
        axes[1].bar(xr + offset, costs, width=width, label=st, color=colors[idx], edgecolor="black", lw=0.5)
        axes[2].bar(xr + offset, slos, width=width, label=st, color=colors[idx], edgecolor="black", lw=0.5)

    axes[0].axhline(220.0, color="#C53030", ls="--", lw=1.3, label="SLO (220 ms)")
    axes[0].set_xticks(xr); axes[0].set_xticklabels(["Nom.", "High", "MMPP-M", "Flash"], fontsize=8.5)
    axes[0].set_ylabel("Mean E2E P99 (ms)"); axes[0].set_title("(a) End-to-End Tail Latency")
    axes[0].grid(axis="y", ls=":", alpha=0.5)

    axes[1].set_xticks(xr); axes[1].set_xticklabels(["Nom.", "High", "MMPP-M", "Flash"], fontsize=8.5)
    axes[1].set_ylabel("Monthly Cluster Cost (USD)"); axes[1].set_title("(b) Infrastructure Cost")
    axes[1].grid(axis="y", ls=":", alpha=0.5)

    axes[2].set_xticks(xr); axes[2].set_xticklabels(["Nom.", "High", "MMPP-M", "Flash"], fontsize=8.5)
    axes[2].set_ylabel("Zero-OOM SLO Pass Rate (%)"); axes[2].set_title("(c) Reliability & SLO Compliance")
    axes[2].set_ylim(0, 114)
    axes[2].grid(axis="y", ls=":", alpha=0.5)
    handles, lbls = axes[0].get_legend_handles_labels()
    fig.legend(handles, lbls, loc="upper center", ncol=6, fontsize=8.2, frameon=True, bbox_to_anchor=(0.5, 1.02))
    fig.tight_layout(rect=[0, 0, 1, 0.91])
    fig.savefig(os.path.join(FIG_DIR, "fig3_sota_mmpp_comparison.png"), dpi=300)
    plt.close(fig)

    # Fig 4: Ablation Study
    fig, axes = plt.subplots(1, 2, figsize=(9.8, 3.8), dpi=300)
    vnames = [r["variant"].replace("_", "\n") for r in suite3]
    xv = np.arange(len(suite3))
    axes[0].bar(xv, [r["p99_mean_ms"] for r in suite3], yerr=[r["p99_std_ms"] for r in suite3], capsize=4, color=["#2B6CB0", "#C53030", "#D69E2E", "#805AD5"], edgecolor="black", lw=0.7)
    axes[0].axhline(220.0, color="#1A202C", ls="--", lw=1.2, label="SLO (220 ms)")
    axes[0].set_xticks(xv); axes[0].set_xticklabels(vnames, fontsize=8.5)
    axes[0].set_ylabel("Mean E2E P99 Latency (ms)"); axes[0].set_title("(a) Ablation Impact on Tail Latency")
    axes[0].grid(axis="y", ls=":", alpha=0.5); axes[0].legend(fontsize=8)

    ax_r = axes[1].twinx()
    b1 = axes[1].bar(xv - 0.16, [r["thr_mean_pct"] for r in suite3], width=0.32, label="CFS Throttling (%)", color="#DD6B20", edgecolor="black", lw=0.7)
    b2 = ax_r.bar(xv + 0.16, [r["oom_total"] for r in suite3], width=0.32, label="Total OOM Restarts", color="#9B2C2C", edgecolor="black", lw=0.7)
    axes[1].set_xticks(xv); axes[1].set_xticklabels(vnames, fontsize=8.5)
    axes[1].set_ylabel("CFS Throttling (%)", color="#C05621")
    axes[1].set_ylim(0, 1.65)
    ax_r.set_ylabel("Total OOM Restarts", color="#9B2C2C")
    ax_r.set_ylim(0, 390)
    axes[1].set_title("(b) Throttling & OOM Degradation")
    axes[1].grid(axis="y", ls=":", alpha=0.5)
    lines1, labels1 = axes[1].get_legend_handles_labels()
    lines2, labels2 = ax_r.get_legend_handles_labels()
    axes[1].legend(lines1 + lines2, labels1 + labels2, fontsize=8, loc="upper left")

    fig.tight_layout()
    fig.savefig(os.path.join(FIG_DIR, "fig4_ablation_impact.png"), dpi=300)
    plt.close(fig)
    print("Saved Figures 1-4 to", FIG_DIR)


if __name__ == "__main__":
    s1 = run_suite_1()
    _, s2_sum = run_suite_2()
    s3 = run_suite_3()
    render_figures(s1, s2_sum, s3)
