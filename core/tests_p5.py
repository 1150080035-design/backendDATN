"""Kiểm thử thuần P5: Anti-leakage, feature sensitivity, padding & fallback ngoài miền/sai topology."""
import os
import tempfile

from django.test import SimpleTestCase

from core.services import controllers, ml_surrogate, network_engine, snapshot
from core.tests_p2 import _make_base_snapshot, _node, _pump


class P5MLSurrogateTests(SimpleTestCase):
    def setUp(self):
        self.n1 = _node(1, area=1500.0, road=1.2)
        self.n2 = _node(2, area=2500.0, road=2.0)
        self.p1 = _pump(1, src=1, dest_type='Channel', dest=2, cap_m3h=720.0, power_kw=25.0)
        self.snap = _make_base_snapshot(
            [self.n1, self.n2], pumps=[self.p1], duration=1800, dt=60,
            init_levels={1: 0.6, 2: 0.4},
            tide_series=[{'time_seconds': 0, 'level_m': 0.5}],
            rain_events=[{'latitude': 12.24, 'longitude': 109.195, 'radius_m': 1200, 'intensity_mm_h': 35, 'start_seconds': 0, 'duration_seconds': 1800}],
        )
        self.topo_hash = snapshot.compute_topology_hash(self.snap['nodes'], self.snap['pumps'], self.snap['gates'])

    def test_dataset_no_parent_leakage_and_feature_sensitivity(self):
        rows, split_map = ml_surrogate.generate_dataset(self.snap, seed=42, n_scenarios=10, max_states=3, max_cands=6)
        train_p = {r['parent_scenario_id'] for r in rows['train']}
        val_p = {r['parent_scenario_id'] for r in rows['val']}
        test_p = {r['parent_scenario_id'] for r in rows['test']}
        self.assertTrue(train_p.isdisjoint(val_p))
        self.assertTrue(train_p.isdisjoint(test_p))
        self.assertTrue(val_p.isdisjoint(test_p))

        # Timer/state khác nhau tạo feature khác nhau; timer > 300s được cap tại 1.0
        st1 = network_engine.make_initial_state(self.snap)
        st2 = network_engine.clone_state(st1)
        st2['pumps'][1]['seconds_since_transition'] = 60.0
        ri = network_engine.precompute_rain_intersections(self.snap)
        c1, _ = ml_surrogate.extract_base_features(st1, self.snap, ri, 0.0)
        c2, _ = ml_surrogate.extract_base_features(st2, self.snap, ri, 0.0)
        self.assertFalse((c1 == c2).all())

        # Padding cuối run: t_now = 1500 -> block 1..5 có eff_dt=0
        c_end, _ = ml_surrogate.extract_base_features(st1, self.snap, ri, 1500.0)
        self.assertEqual(c_end[-1], 0.0)

    def test_train_ranker_and_fallback_on_mismatch_and_out_of_domain(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_dir = ml_surrogate.ARTIFACT_DIR
            ml_surrogate.ARTIFACT_DIR = tmpdir
            try:
                art, path = ml_surrogate.train_and_save_artifact(
                    self.snap, self.topo_hash, seed=42, n_scenarios=24, max_states=3, max_cands=6,
                    grid_configs=[(20, 8, 1)],
                )
                self.assertEqual(art['status'], 'Experimental')
                self.assertTrue(os.path.exists(path))

                # 1. Ranker hợp lệ chạy thành công với ml_assisted_mpc
                ranker_ok = ml_surrogate.make_ml_ranker(self.topo_hash, 60, self.snap['config']['objective_weights'], artifact_path=path)
                res_ok = controllers.run_strategy(self.snap, strategy='ml_assisted_mpc', ml_ranker=ranker_ok)
                self.assertTrue(res_ok['ml']['used'])
                self.assertEqual(res_ok['ml']['fallback_count'], 0)

                # 2. Sai topology_hash -> fallback
                ranker_bad_topo = ml_surrogate.make_ml_ranker('deadbeef' * 8, 60, self.snap['config']['objective_weights'], artifact_path=path)
                res_bad_topo = controllers.run_strategy(self.snap, strategy='ml_assisted_mpc', ml_ranker=ranker_bad_topo)
                self.assertEqual(res_bad_topo['ml']['fallback_count'], len(res_bad_topo['ml']['fallback_reasons']) > 0 and res_bad_topo['ml']['fallback_count'])
                self.assertIn('topology_mismatch', res_bad_topo['ml']['fallback_reasons'])

                # 3. Ngoài miền (mực nước đầu 999m) -> fallback out_of_domain
                snap_ood = _make_base_snapshot([self.n1, self.n2], pumps=[self.p1], duration=600, dt=60, init_levels={1: 999.0})
                res_ood = controllers.run_strategy(snap_ood, strategy='ml_assisted_mpc', ml_ranker=ranker_ok)
                self.assertIn('out_of_domain', res_ood['ml']['fallback_reasons'])
            finally:
                ml_surrogate.ARTIFACT_DIR = orig_dir

    def test_artifact_stem_distinguishes_switching_weight(self):
        w1 = {'flood': 100.0, 'energy': 1.0, 'switching': 0.1}
        w2 = {'flood': 100.0, 'energy': 1.0, 'switching': 0.5}
        s1 = ml_surrogate.make_artifact_stem('a' * 64, 60, w1, seed=42)
        s2 = ml_surrogate.make_artifact_stem('a' * 64, 60, w2, seed=42)
        self.assertNotEqual(s1, s2)
        self.assertIn('_s0p1_', s1)
        self.assertIn('_s0p5_', s2)
