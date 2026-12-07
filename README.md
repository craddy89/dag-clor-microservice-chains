# DAG-CLOR: Multi-Tier Containerized Microservice Chain Orchestration

Official reproducibility repository for the manuscript:

> **End-to-End Tail-Latency Budget Decomposition and Closed-Loop Autoscaling for Multi-Tier Containerized Microservice Chains Under Non-Stationary Burst Traffic**  
> Ivan Yaksun (Department of Computer Information Systems and Technologies, IAPM, Kyiv, Ukraine | ORCID: [0009-0008-3487-3367](https://orcid.org/0009-0008-3487-3367))

---

## Overview

**DAG-CLOR** is a closed-loop analytical resource orchestration framework for multi-tier microservice call chains (`Gateway -> AuthCrypto -> AnalyticsWorker`) operating under Linux Completely Fair Scheduler (CFS) quotas, control groups (`cgroups`), garbage collection cycles, and non-stationary 2-state Markov-Modulated Poisson Process (MMPP) burst arrivals.

Key components:
1. **Queueing-Network Dispersion Propagation (QNA):** Chains Whitt's departure squared coefficient of variation across microservice stages to capture downstream burst amplification.
2. **Two-Moment End-to-End Gamma Convolution:** Computes full chain 99th-percentile latency quantiles (`E2E P99`) and checks intrinsic SLO feasibility in `O(K)` time (Theorem 1).
3. **Decoupled Compute-Pool Alignment:** Separates non-blocking socket/HTTP I/O forwarding from CPU-bound thread pools aligned to integer container CPU quotas (`m_comp = u_i`, Theorem 2), eliminating both Linux CFS periodic throttling and upstream pipeline concurrency stalls.
4. **Hysteretic Closed-Loop Telemetry Controller:** Re-weights stage latency budgets smoothly using Linux `cpu.stat` throttling ratios and per-stage observed `P99`.

---

## Repository Structure

```text
dag-clor-microservice-chains/
|-- chain_solver.py                 # Analytical QNA chain solver, KKT splitter, SOTA baselines (Static, K8s HPA+VPA, Autopilot-SW, Erms)
|-- chain_simulator.py              # Event-driven sub-period CFS + GC discrete-event chain simulator
|-- run_all_experiments.py          # Suites 1-3 runner + statistical tests (Wilcoxon) + figures generator
|-- build_sn_cs_manuscript.py       # Manuscript verification helper & table/figure builder
|-- build_sn_cs_cover_letter.py     # Cover letter builder
|-- requirements.txt                # Python dependencies
|-- CITATION.cff                    # Citation metadata
|-- LICENSE                         # MIT License
|-- tests/
|   `-- test_chain_solver.py        # 6 unit & integration tests verifying monotonicity, QNA accuracy, and theorem invariants
|-- docker_chain/
|   |-- Dockerfile                  # Multi-tier Python 3.12 container image (OpenSSL PBKDF2 + Linux cgroup telemetry)
|   |-- chain_service.py            # HTTP stage service supporting decoupled I/O vs compute pools and cgroups stats
|   `-- run_docker_chain_bench.py   # Live 3-container Docker Engine MMPP benchmark harness
|-- results/
|   |-- exp1_qna_chain_validation.csv
|   |-- exp2_sota_mmpp_raw.csv
|   |-- exp2_sota_mmpp_summary.csv
|   |-- exp3_ablation_summary.csv
|   `-- exp4_docker_chain_validation.csv
`-- figures/
    |-- fig1_chain_architecture.png
    |-- fig2_qna_e2e_validation.png
    |-- fig3_sota_mmpp_comparison.png
    |-- fig4_ablation_impact.png
    `-- fig5_docker_chain_live.png
```

---

## Quick Start

### 1. Environment & Unit Tests

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

### 2. Run Multi-Seed Simulation Suites & Generate Plots (Suites 1-3)

```bash
python run_all_experiments.py
```

Summary of reproduced simulation results:
- **Suite 1 (QNA Chain Validation, 8 configs, SLO = 240 ms):** Mean E2E `P99` absolute percentage error = **2.32%** (`0.14%` to `4.98%`), `0.00%` throttling, `0` OOM restarts.
- **Suite 2 (10-Seed MMPP SOTA Benchmark, 200 runs, SLO = 220 ms):** `DAG-CLOR` is the only evaluated method with **100.0%** Zero-OOM SLO pass rate across all four regimes (`Nominal`, `High Load`, `MMPP_Moderate`, `MMPP_Flash`), reducing monthly cost by **51.2%** vs. `Static` under High Load (`$237.30` vs. `$486.00`) and **18.6% to 20.0%** vs. `Autopilot_SW` (Wilcoxon `p <= 0.0371`).
- **Suite 3 (Ablation Study, 40 runs under MMPP Flash):** Disabling burst guard collapses pass rate to **0.0%** (`317` OOMs); disabling QNA dispersion drops pass rate to **70.0%**; removing thread alignment reintroduces **1.27%** CFS throttling; open-loop `Full_DAG_CLOR` (`80.0%`) confirms the gain from closed-loop telemetry feedback (`100.0%`).

### 3. Live 3-Container Docker Linux cgroups Benchmark (Suite 4)

Requires Docker Engine (tested on Docker Engine 27.2.0, `cgroupfs`):

```bash
python docker_chain/run_docker_chain_bench.py
```

Observed live 3-container results (`chain-gateway -> chain-auth -> chain-worker`, `2,122` open-loop MMPP requests over 30 s bursts of 48 to 96 req/s):

| Configuration | vCPU / Thr | Completed | Errors | E2E P99 (ms) | Cumulative CFS Stall | Sum Peak RAM (MB) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `K8s_HPA_Unaligned` | 6 / 36 | 1973/2122 | 149 | 4112.80 | 145.16 s (350) | 262.9 |
| `Autopilot_SW_Chain` | 8 / 36 | 2113/2122 | 9 | 3171.01 | 35.88 s (188) | 230.4 |
| `Erms_Piecewise_Chain` | 8 / 30 | 2115/2122 | 7 | 3374.96 | 23.61 s (110) | 246.7 |
| **`DAG_CLOR_Aligned`** | **8 / 8** | **2122/2122** | **0** | **547.24** | **0.93 s (99)** | **184.3** |

---

## License

Released under the [MIT License](LICENSE).
