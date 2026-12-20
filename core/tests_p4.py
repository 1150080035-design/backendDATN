"""Kiểm thử tích hợp P4: Run API contract, Worker fencing token, Publish & Legacy adapter."""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import ControlScenario, DrainageChannel, DrainageZone, Pump, PumpStation, SimulationRun, User
from core.services import controllers, worker


class P4RunApiAndWorkerTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.officer = User.objects.create(
            username='p4_officer', password='secret123', email='off@test.local',
            full_name='Officer', role='Officer', is_active=True,
        )
        self.staff = User.objects.create(
            username='p4_staff', password='secret123', email='stf@test.local',
            full_name='Staff', role='Staff', is_active=True,
        )
        self.zone = DrainageZone.objects.create(
            zone_code='Z1', zone_name='Zone 1',
            boundary=[[109.19, 12.235], [109.20, 12.235], [109.20, 12.245], [109.19, 12.245], [109.19, 12.235]],
        )
        self.c1 = DrainageChannel.objects.create(
            channel_name='C1', latitude=12.238, longitude=109.193, zone=self.zone,
            invert_level_m=0.0, road_level_m=1.5, storage_area_m2=1500.0,
        )
        self.c2 = DrainageChannel.objects.create(
            channel_name='C2', latitude=12.242, longitude=109.197, zone=self.zone,
            invert_level_m=0.0, road_level_m=2.0, storage_area_m2=2500.0,
        )
        st = PumpStation.objects.create(station_name='S1', channel=self.c1, latitude=12.238, longitude=109.193, is_active=True)
        self.pump = Pump.objects.create(
            pump_name='P1', station=st, channel=self.c1,
            destination_type='Channel', destination_channel=self.c2,
            latitude=12.238, longitude=109.193, capacity_m3h=360.0, power_kw=20.0,
            start_level_m=0.8, stop_level_m=0.3,
        )
        login = self.client.post('/api/auth/login/', {'username': 'p4_officer', 'password': 'secret123'}, format='json')
        self.token = login.data['access_token']
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.token}')

    def test_voronoi_preview_does_not_overwrite_and_apply_saves(self):
        prev_res = self.client.post(f'/api/zones/{self.zone.id}/voronoi_preview/')
        self.assertEqual(prev_res.status_code, 200)
        self.assertEqual(len(prev_res.data['preview']), 2)
        self.c1.refresh_from_db()
        self.assertEqual(self.c1.catchment_boundary, [])

        app_res = self.client.post(f'/api/zones/{self.zone.id}/voronoi_apply/')
        self.assertEqual(app_res.status_code, 200)
        self.c1.refresh_from_db()
        self.assertGreater(len(self.c1.catchment_boundary), 3)

    def test_run_api_contract_worker_fencing_and_publish(self):
        self.client.post(f'/api/zones/{self.zone.id}/voronoi_apply/')

        # Unknown field -> 400 VALIDATION_ERROR
        bad = self.client.post('/api/simulation-runs/', {'strategy': 'no_pump', 'unknown_x': 1, 'config': {'rain_events': []}}, format='json')
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.data['error']['code'], 'VALIDATION_ERROR')

        # Valid create -> 202 Pending
        payload = {
            'strategy': 'network_mpc',
            'seed': 42,
            'dt_seconds': 60,
            'config': {
                'duration_seconds': 600,
                'rain_events': [{'latitude': 12.24, 'longitude': 109.195, 'radius_m': 2000, 'intensity_mm_h': 80, 'start_seconds': 0, 'duration_seconds': 600}],
            },
        }
        res = self.client.post('/api/simulation-runs/', payload, format='json')
        self.assertEqual(res.status_code, 202)
        run_id = res.data['run_id']

        # Timeline before Completed -> 409
        tl_409 = self.client.get(f'/api/simulation-runs/{run_id}/timeline/')
        self.assertEqual(tl_409.status_code, 409)

        # Staff cannot enqueue or publish
        stf_login = self.client.post('/api/auth/login/', {'username': 'p4_staff', 'password': 'secret123'}, format='json')
        stf_client = APIClient()
        stf_client.credentials(HTTP_AUTHORIZATION=f"Bearer {stf_login.data['access_token']}")
        self.assertEqual(stf_client.post('/api/simulation-runs/', payload, format='json').status_code, 403)

        # Worker claim & execute
        processed_id = worker.process_one_run(worker_id='test-worker')
        self.assertEqual(processed_id, run_id)

        st_res = self.client.get(f'/api/simulation-runs/{run_id}/')
        self.assertEqual(st_res.status_code, 200)
        self.assertEqual(st_res.data['status'], 'Completed')
        self.assertIn('max_abs_balance_error_m3', st_res.data['metrics'])

        tl_res = self.client.get(f'/api/simulation-runs/{run_id}/timeline/?offset=0&limit=5')
        self.assertEqual(tl_res.status_code, 200)
        self.assertEqual(tl_res.data['count'], 11)
        self.assertEqual(tl_res.data['next_offset'], 5)

        # Publish & verify public_overview uses published run
        pub = self.client.post(f'/api/simulation-runs/{run_id}/publish/')
        self.assertEqual(pub.status_code, 200)
        self.assertTrue(pub.data['is_published'])

        anon = APIClient()
        ov = anon.get('/api/public/overview/')
        self.assertEqual(ov.status_code, 200)
        self.assertEqual(ov.data['status'], 'published')
        self.assertEqual(ov.data['run_id'], run_id)
        self.assertTrue(ov.data['simulation'])

    def test_published_run_keeps_channel_metadata_after_network_edit(self):
        response = self.client.post('/api/simulation-runs/', {
            'strategy': 'no_pump', 'config': {'duration_seconds': 60, 'rain_events': []},
        }, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        run = SimulationRun.objects.get(pk=response.data['run_id'])
        outcome = controllers.run_strategy(run.snapshot, strategy=run.strategy)
        run.result = {'frames': outcome['frames'], 'metrics': outcome['metrics']}
        run.status = 'Completed'
        run.save(update_fields=['result', 'status'])
        self.assertEqual(self.client.post(f'/api/simulation-runs/{run.id}/publish/').status_code, 200)

        anon = APIClient()
        ov = anon.get('/api/public/overview/')
        self.assertEqual(ov.status_code, 200)
        initial = {c['channel_id']: c for c in ov.data['channels']}
        self.assertEqual(initial[self.c1.id]['channel_name'], 'C1')
        self.assertEqual(initial[self.c1.id]['latitude'], 12.238)
        self.assertEqual(initial[self.c1.id]['longitude'], 109.193)
        DrainageChannel.objects.filter(pk=self.c1.pk).update(
            channel_name='C1 renamed', latitude=12.25, longitude=109.21,
        )
        self.assertEqual(anon.get('/api/public/overview/').data['channels'], ov.data['channels'])

    def test_legacy_public_run_omits_unsaved_channel_coordinates(self):
        SimulationRun.objects.create(
            strategy='no_pump', status='Completed', is_published=True, published_at=timezone.now(),
            snapshot={'nodes': [{'id': self.c1.id}]},
            result={'frames': [{'time_seconds': 0, 'nodes': [
                {'channel_id': self.c1.id, 'level_m': 0.5, 'flood_depth_m': 0.0},
            ]}]},
        )
        response = APIClient().get('/api/public/overview/')
        self.assertEqual(response.status_code, 200)
        channel = response.data['channels'][0]
        self.assertEqual(channel['channel_name'], f'Cống #{self.c1.id}')
        self.assertIsNone(channel['latitude'])
        self.assertIsNone(channel['longitude'])

    def test_fencing_token_blocks_stale_worker_overwrite(self):
        payload = {'strategy': 'no_pump', 'config': {'duration_seconds': 300, 'rain_events': []}}
        run_id = self.client.post('/api/simulation-runs/', payload, format='json').data['run_id']

        claimed = worker.claim_next_run('worker-A')
        self.assertIsNotNone(claimed)
        _, token_a = claimed
        # Second worker cannot claim same Pending run
        self.assertIsNone(worker.claim_next_run('worker-B'))

        # Simulate stale heartbeat -> sweeper fails run
        SimulationRun.objects.filter(id=run_id).update(heartbeat_at=timezone.now() - timedelta(seconds=300))
        swept = worker.sweep_stale_runs(stale_seconds=120)
        self.assertEqual(swept, 1)

        # Stale worker-A heartbeat & finalize are rejected (0 rows)
        self.assertFalse(worker.send_heartbeat(run_id, token_a))
        self.assertFalse(worker.finalize_run(run_id, token_a, 'Completed', result={'frames': []}))
        self.assertEqual(SimulationRun.objects.get(id=run_id).error_code, 'WORKER_LOST')

    def test_compare_4_strategies_and_legacy_apply_rejected(self):
        cmp_res = self.client.post('/api/simulation-runs/compare/', {'config': {'duration_seconds': 300, 'rain_events': []}}, format='json')
        self.assertEqual(cmp_res.status_code, 202)
        self.assertEqual(len(cmp_res.data['runs']), 4)

        grp = cmp_res.data['comparison_group']
        grp_res = self.client.get(f'/api/simulation-runs/comparisons/{grp}/')
        self.assertEqual(grp_res.status_code, 200)
        self.assertFalse(grp_res.data['is_complete'])

        # Legacy apply=true -> 400
        leg = self.client.post('/api/rain-events/simulate/', {'latitude': 12.24, 'longitude': 109.19, 'radius_m': 500, 'rainfall_mm': 50, 'apply': True}, format='json')
        self.assertEqual(leg.status_code, 400)

    def test_r1_legacy_adapters_and_scenario_conversion(self):
        self.assertEqual(self.client.post(f'/api/zones/{self.zone.id}/voronoi_apply/').status_code, 200)

        # 1. rain-events/simulate -> 202 & intensity_mm_h = rainfall_mm * 60 / duration_minutes
        r_sim = self.client.post('/api/rain-events/simulate/', {
            'latitude': 12.24, 'longitude': 109.19,
            'radius_m': 1200, 'rainfall_mm': 45, 'duration_minutes': 30,
        }, format='json')
        self.assertEqual(r_sim.status_code, 202)
        run_obj = SimulationRun.objects.get(id=r_sim.data['run_id'])
        self.assertEqual(run_obj.status, 'Pending')
        self.assertAlmostEqual(run_obj.snapshot['config']['rain_events'][0]['intensity_mm_h'], 90.0, places=6)

        # 2. ControlScenario thiếu config_json và không có mưa hợp lệ -> 400 (không âm thầm tạo run khô)
        dry_scen = ControlScenario.objects.create(
            scenario_name='Empty Legacy', created_by=self.officer,
            rainfall_scenario=[], tide_scenario=[],
        )
        bad_run = self.client.post('/api/simulation-runs/', {'scenario_id': dry_scen.id}, format='json')
        self.assertEqual(bad_run.status_code, 400)

        # 3. ControlScenario có rainfall_scenario hợp lệ -> quy đổi xác định sang SimulationRun (202)
        valid_scen = ControlScenario.objects.create(
            scenario_name='Valid Legacy', created_by=self.officer,
            rainfall_scenario=[{'hours': 0, 'rainfall_mm': 60.0, 'duration_minutes': 60}],
            tide_scenario=[{'hours': 0, 'tide_level_m': 0.5}],
        )
        ok_scen_run = self.client.post(f'/api/scenarios/{valid_scen.id}/run/', {}, format='json')
        self.assertEqual(ok_scen_run.status_code, 202)
        scen_run_obj = SimulationRun.objects.get(id=ok_scen_run.data['run_id'])
        self.assertEqual(len(scen_run_obj.snapshot['config']['rain_events']), 1)
        self.assertAlmostEqual(scen_run_obj.snapshot['config']['rain_events'][0]['intensity_mm_h'], 60.0, places=6)

        # 4. scenarios/compare & simulation/compare-mpc -> 202 comparison_group
        cmp_scen = self.client.post('/api/scenarios/compare/', {
            'rainfall_scenario': [{'hours': 0, 'rainfall_mm': 50.0, 'duration_minutes': 60}],
        }, format='json')
        self.assertEqual(cmp_scen.status_code, 202)
        self.assertEqual(len(cmp_scen.data['runs']), 4)

        cmp_mpc = self.client.post('/api/simulation/compare-mpc/', {
            'peak_rainfall_mm': 80, 'hours': 2,
        }, format='json')
        self.assertEqual(cmp_mpc.status_code, 202)
        self.assertEqual(len(cmp_mpc.data['runs']), 4)

    def test_r5_worker_autoloads_ml_artifact_and_lease_abort(self):
        import os
        from core.services import controllers, ml_surrogate

        self.assertEqual(self.client.post(f'/api/zones/{self.zone.id}/voronoi_apply/').status_code, 200)
        cfg = {
            'duration_seconds': 600,
            'rain_events': [{
                'start_seconds': 0, 'duration_seconds': 600,
                'latitude': 12.24, 'longitude': 109.195, 'radius_m': 2500, 'intensity_mm_h': 60.0,
            }],
            'tide_series': [{'time_seconds': 0, 'level_m': 0.5}],
            'pump_events': [],
        }

        # 1. Chưa có artifact -> worker vẫn chạy và fallback missing_model
        r_miss = self.client.post('/api/simulation-runs/', {
            'strategy': 'ml_assisted_mpc', 'dt_seconds': 60, 'seed': 42, 'config': cfg,
        }, format='json')
        self.assertEqual(r_miss.status_code, 202)
        worker.process_one_run('w-r5-miss')
        run_miss = SimulationRun.objects.get(id=r_miss.data['run_id'])
        self.assertEqual(run_miss.status, 'Completed')
        self.assertFalse(run_miss.result['ml']['used'])
        self.assertIn('missing_model', run_miss.result['ml']['fallback_reasons'])
        self.assertIsNone(run_miss.result['ml']['model_id'])

        # 2. Có artifact khớp topology/dt/weights -> worker tự nạp và dùng ML ranking
        art, art_path = ml_surrogate.train_and_save_artifact(
            run_miss.snapshot,
            run_miss.topology_hash,
            seed=42,
            n_scenarios=12,
            max_states=3,
            max_cands=4,
            grid_configs=[(10, 4, 1)],
        )
        man_path = os.path.splitext(art_path)[0] + '.manifest.json'
        try:
            r_hit = self.client.post('/api/simulation-runs/', {
                'strategy': 'ml_assisted_mpc', 'dt_seconds': 60, 'seed': 42, 'config': cfg,
            }, format='json')
            self.assertEqual(r_hit.status_code, 202)
            worker.process_one_run('w-r5-hit')
            run_hit = SimulationRun.objects.get(id=r_hit.data['run_id'])
            self.assertEqual(run_hit.status, 'Completed')
            self.assertTrue(run_hit.result['ml']['used'])
            self.assertIsNotNone(run_hit.result['ml']['model_id'])
        finally:
            for p in (art_path, man_path):
                if os.path.exists(p):
                    os.remove(p)

        # 3. Checkpoint dừng tính khi mất lease
        with self.assertRaises(RuntimeError):
            controllers.run_strategy(run_miss.snapshot, strategy='network_mpc', should_abort=lambda: True)
