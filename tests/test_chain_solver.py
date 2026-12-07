# -*- coding: utf-8 -*-
"""Unit tests for DAG-CLOR analytical solver, QNA propagation, and closed-loop rebalance."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chain_solver import (
    ClusterPricing,
    StageProfile,
    allocate_baseline_strategy,
    closed_loop_rebalance_weights,
    compound_poisson_throttling,
    qna_departure_cv2,
    solve_dag_clor,
)


def sample_stages():
    return [
        StageProfile("gateway", call_mult=1.0, mu_per_vcpu=85.0, cs2=0.8, mem_base_mb=180.0),
        StageProfile("auth_crypto", call_mult=1.0, mu_per_vcpu=60.0, cs2=1.6, mem_base_mb=240.0),
        StageProfile("analytics_worker", call_mult=1.0, mu_per_vcpu=50.0, cs2=2.2, mem_base_mb=280.0),
    ]


class TestDagClor(unittest.TestCase):
    def test_intrinsic_infeasibility(self):
        stages = sample_stages()
        res = solve_dag_clor(stages, ingress_lambda=40.0, ingress_ca2=1.0, t_slo_ms=50.0, pricing=ClusterPricing())
        self.assertFalse(res.feasible)

    def test_thread_alignment_zero_throttling(self):
        stages = sample_stages()
        res = solve_dag_clor(stages, ingress_lambda=80.0, ingress_ca2=1.2, t_slo_ms=220.0, pricing=ClusterPricing())
        self.assertTrue(res.feasible)
        for st in res.stages:
            self.assertEqual(st.threads_per_rep, st.vcpu_per_rep)
            self.assertEqual(compound_poisson_throttling(80.0 / st.replicas, float(st.vcpu_per_rep), st.threads_per_rep, 50.0, 1.5), 0.0)

    def test_qna_amplifies_bursty_dispersion(self):
        cd2 = qna_departure_cv2(rho=0.7, ca2=1.8, cs2=2.4, c=2)
        self.assertGreater(cd2, 1.5)

    def test_closed_loop_hysteresis_and_rebalance(self):
        prev = [0.25, 0.35, 0.40]
        same = closed_loop_rebalance_weights([51.0, 70.0, 81.0], [0.0, 0.0, 0.0], prev, hysteresis_band=0.05)
        self.assertEqual(same, prev)
        shifted = closed_loop_rebalance_weights([40.0, 140.0, 70.0], [0.0, 18.0, 0.0], prev, hysteresis_band=0.05)
        self.assertGreater(shifted[1], prev[1])
        self.assertAlmostEqual(sum(shifted), 1.0, places=6)

    def test_baselines_all_produce_valid_allocations(self):
        stages = sample_stages()
        pricing = ClusterPricing()
        for name in ("Static", "K8s_HPA_VPA", "Autopilot_SW", "Erms_Piecewise"):
            res = allocate_baseline_strategy(name, stages, 80.0, 220.0, pricing, history_window_rates=[60.0, 75.0, 110.0])
            self.assertTrue(res.feasible)
            self.assertEqual(len(res.stages), 3)

    def test_end_to_end_simulator_smoke(self):
        from chain_simulator import simulate_chain
        stages = sample_stages()
        res = solve_dag_clor(stages, ingress_lambda=75.0, ingress_ca2=1.0, t_slo_ms=220.0, pricing=ClusterPricing())
        self.assertTrue(res.feasible)
        sim = simulate_chain(stages, res.stages, duration_sec=60.0, base_lambda=75.0, seed=42)
        self.assertEqual(sim["max_thr_pct"], 0.0)
        self.assertEqual(sim["total_oom"], 0)
        self.assertLess(sim["e2e_p99_ms"], 260.0)


if __name__ == "__main__":
    unittest.main()
