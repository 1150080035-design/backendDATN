"""Kiểm thử thuần P3: No-pump, Threshold hysteresis, Candidate generator & Receding-horizon MPC."""
from django.test import SimpleTestCase

from core.services import controllers, network_engine
from core.tests_p2 import _make_base_snapshot, _node, _pump


class P3ControllersTests(SimpleTestCase):
    def setUp(self):
        self.n1 = _node(1, area=1500.0, road=1.2)
        self.n2 = _node(2, area=3000.0, road=2.5)
        self.p1 = _pump(1, src=1, dest_type='Channel', dest=2, cap_m3h=720.0, power_kw=25.0)
        self.rain = [{
            'latitude': 12.240, 'longitude': 109.195, 'radius_m': 4000.0,
            'intensity_mm_h': 90.0, 'start_seconds': 0, 'duration_seconds': 1800,
        }]
        self.snap = _make_base_snapshot(
            [self.n1, self.n2], pumps=[self.p1], duration=1800, dt=60,
            rain_events=self.rain, init_levels={1: 0.9, 2: 0.1},
        )

    def test_candidate_generator_is_deterministic_with_seed(self):
        st = network_engine.make_initial_state(self.snap)
        ri = network_engine.precompute_rain_intersections(self.snap)
        c1, _ = controllers.generate_candidates(st, self.snap, ri, t_now=0.0, decision_index=0)
        c2, _ = controllers.generate_candidates(st, self.snap, ri, t_now=0.0, decision_index=0)
        self.assertEqual(c1, c2)
        self.assertLessEqual(len(c1), controllers.MAX_CANDIDATES)
        self.assertGreaterEqual(len(c1), 2)

    def test_mpc_and_threshold_outperform_no_pump_and_respect_destination(self):
        r_np = controllers.run_strategy(self.snap, strategy='no_pump')
        r_th = controllers.run_strategy(self.snap, strategy='threshold')
        r_mpc = controllers.run_strategy(self.snap, strategy='network_mpc')

        self.assertLessEqual(r_mpc['metrics']['objective'], r_np['metrics']['objective'])
        self.assertLessEqual(r_th['metrics']['max_flood_depth_m'], r_np['metrics']['max_flood_depth_m'])
        self.assertLess(r_mpc['metrics']['max_abs_balance_error_m3'], 1e-6)
        self.assertGreater(r_mpc['metrics']['decision_latency_ms_median'], 0.0)

    def test_mpc_considers_flooded_destination_and_ml_fallback(self):
        # Đích n2 đã sát mặt đường (road=1.0, H2=1.2) -> bơm vào n2 làm ngập thêm đích!
        n1 = _node(1, area=2000.0, road=2.0)
        n2 = _node(2, area=1000.0, road=1.0)
        p1 = _pump(1, src=1, dest_type='Channel', dest=2, cap_m3h=1440.0, power_kw=30.0)
        snap_dest = _make_base_snapshot(
            [n1, n2], pumps=[p1], duration=600, dt=60,
            init_levels={1: 1.0, 2: 1.2},
        )
        r_mpc = controllers.run_strategy(snap_dest, strategy='network_mpc')
        r_np = controllers.run_strategy(snap_dest, strategy='no_pump')
        # Vì bơm sang đích đang ngập sẽ làm tổng J xấu hơn, MPC chọn không tệ hơn no_pump
        self.assertLessEqual(r_mpc['metrics']['objective'], r_np['metrics']['objective'] + 1e-9)

        # ml_assisted_mpc thiếu model -> fallback về MPC vật lý và ghi rõ lý do
        r_ml_fb = controllers.run_strategy(self.snap, strategy='ml_assisted_mpc', ml_ranker=None)
        self.assertFalse(r_ml_fb['ml']['used'])
        self.assertGreater(r_ml_fb['ml']['fallback_count'], 0)
        self.assertIn('missing_model', r_ml_fb['ml']['fallback_reasons'])

    def test_planner_objective_matches_real_run_for_fixed_schedule(self):
        st = network_engine.make_initial_state(self.snap)
        ri = network_engine.precompute_rain_intersections(self.snap)
        fixed_sched = ((1,), (1,), (0,), (1,), (1,), (0,))
        j_planner = controllers.evaluate_candidate_horizon(st, self.snap, ri, 0.0, fixed_sched)

        def fixed_ctrl(t_now, step_dt, state, snap, rain_inter):
            blk = min(5, int((t_now + 1e-9) // 300.0))
            return {1: bool(fixed_sched[blk][0])}

        run_out = network_engine.run_simulation_from_snapshot(self.snap, controller_fn=fixed_ctrl)
        j_run = run_out['metrics']['objective']
        self.assertAlmostEqual(j_planner, j_run, places=9)
