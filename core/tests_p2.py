"""Kiểm thử thuần P2: Bảo toàn nước, nghiệm giải tích, đảo thứ tự node, sự cố t=95s & Gate hội tụ Spec.md §9.5."""
import copy
import math

from django.test import SimpleTestCase

from core.services import network_engine


def _square_polygon(cx, cy, half_deg=0.005):
    return [
        [cx - half_deg, cy - half_deg],
        [cx + half_deg, cy - half_deg],
        [cx + half_deg, cy + half_deg],
        [cx - half_deg, cy + half_deg],
        [cx - half_deg, cy - half_deg],
    ]


def _make_base_snapshot(nodes, pumps=None, gates=None, duration=1800, dt=60, rain_events=None, tide_series=None, pump_events=None, init_levels=None):
    pumps = pumps or []
    gates = gates or []
    init_levels = init_levels or {}
    node_states = []
    for n in nodes:
        lv = float(init_levels.get(n['id'], n['invert_level_m']))
        vol = max(0.0, lv - n['invert_level_m']) * n['storage_area_m2']
        node_states.append({'channel_id': n['id'], 'volume_m3': vol, 'level_m': lv})
    pump_states = [
        {'pump_id': p['id'], 'availability': 'Available', 'is_on': False, 'seconds_since_transition': 300.0}
        for p in pumps
    ]
    return {
        'schema_version': 'fdss-snapshot-v2',
        'engine_version': network_engine.ENGINE_VERSION,
        'nodes': nodes,
        'pumps': pumps,
        'gates': gates,
        'initial_state': {'time_seconds': 0, 'nodes': node_states, 'pumps': pump_states},
        'config': {
            'duration_seconds': duration,
            'rain_events': rain_events if rain_events is not None else [],
            'tide_series': tide_series if tide_series is not None else [{'time_seconds': 0, 'level_m': 0.0}],
            'pump_events': pump_events if pump_events is not None else [],
            'objective_weights': {'flood': 100.0, 'energy': 1.0, 'switching': 0.1},
        },
        'seed': 42,
        'dt_seconds': dt,
    }


def _node(nid, ds=None, invert=0.0, road=1.5, area=1000.0, cap=2.0, cond=1.0, cx=109.195, cy=12.240):
    return {
        'id': nid, 'zone_id': 1, 'invert_level_m': invert, 'road_level_m': road,
        'storage_area_m2': area, 'runoff_coefficient': 0.75,
        'catchment_boundary': _square_polygon(cx, cy),
        'downstream_channel_id': ds, 'capacity_m3s': cap, 'conductance_m2s': cond,
    }


def _pump(pid, src, dest_type='Channel', dest=None, cap_m3h=360.0, power_kw=30.0):
    return {
        'id': pid, 'source_channel_id': src, 'destination_type': dest_type,
        'destination_channel_id': dest, 'capacity_m3h': cap_m3h, 'power_kw': power_kw,
        'start_level_m': 0.8, 'stop_level_m': 0.3, 'station_active': True,
    }


class P2PureEngineTests(SimpleTestCase):
    def test_analytical_rain_bucket_and_no_rain(self):
        # Bể mưa: kiểm tra nghiệm giải tích
        n1 = _node(1, area=2000.0)
        rain = [{'latitude': 12.240, 'longitude': 109.195, 'radius_m': 5000.0,
                 'intensity_mm_h': 60.0, 'start_seconds': 0, 'duration_seconds': 1800}]
        snap = _make_base_snapshot([n1], duration=1800, dt=60, rain_events=rain)
        res = network_engine.run_simulation_from_snapshot(snap)
        inter = network_engine.precompute_rain_intersections(snap)[0][1]
        expected_vol = (60.0 / 1000.0) * inter * 0.75 * (1800.0 / 3600.0)
        final_v = res['frames'][-1]['nodes'][0]['volume_m3']
        self.assertAlmostEqual(final_v, expected_vol, places=5)
        self.assertLess(res['metrics']['max_abs_balance_error_m3'], 1e-6)

        # Không mưa
        snap_dry = _make_base_snapshot([n1], duration=600, dt=60, rain_events=[])
        res_dry = network_engine.run_simulation_from_snapshot(snap_dry)
        self.assertEqual(res_dry['frames'][-1]['nodes'][0]['volume_m3'], 0.0)

    def test_node_order_invariance_and_short_final_step(self):
        n1 = _node(1, ds=2, area=1000.0, cond=0.5)
        n2 = _node(2, ds=None, area=1000.0, cond=0.5)
        snap_a = _make_base_snapshot([n1, n2], duration=100, dt=60, init_levels={1: 1.0, 2: 0.2})
        snap_b = copy.deepcopy(snap_a)
        snap_b['nodes'] = [n2, n1]
        res_a = network_engine.run_simulation_from_snapshot(snap_a)
        res_b = network_engine.run_simulation_from_snapshot(snap_b)
        self.assertEqual([f['time_seconds'] for f in res_a['frames']], [0.0, 60.0, 100.0])
        self.assertAlmostEqual(res_a['frames'][-1]['nodes'][0]['level_m'], res_b['frames'][-1]['nodes'][0]['level_m'], places=9)

    def test_dry_source_stops_pump_and_fault_mid_step_t95_no_autostart(self):
        n1 = _node(1, area=100.0)
        n2 = _node(2, area=1000.0)
        p1 = _pump(7, src=1, dest_type='Channel', dest=2, cap_m3h=720.0, power_kw=20.0)  # 0.2 m3/s
        # Nguồn 1 có 10 m3 -> chạy hết sau 50s -> dry_source
        snap_dry = _make_base_snapshot([n1, n2], pumps=[p1], duration=120, dt=60, init_levels={1: 0.1, 2: 0.0})
        res_dry = network_engine.run_simulation_from_snapshot(snap_dry, controller_fn=lambda *a: {7: True})
        self.assertFalse(res_dry['frames'][-1]['pumps'][0]['is_on'])
        self.assertEqual(res_dry['frames'][1]['pumps'][0]['reason'], 'dry_source')
        self.assertAlmostEqual(res_dry['frames'][1]['pumps'][0]['actual_runtime_seconds'], 50.0, places=3)
        # Bơm dừng ở 50s trong bước 60s -> timer sau bước phải là 60 - 50 = 10s (không cộng cả 60s)
        self.assertAlmostEqual(res_dry['frames'][1]['pumps'][0]['seconds_since_transition'], 10.0, places=3)

        # Sự cố đúng t=95s (giữa bước [60, 120]), phục hồi ở t=240s -> không tự bật!
        snap_fault = _make_base_snapshot(
            [_node(1, area=5000.0), n2], pumps=[p1], duration=360, dt=60,
            init_levels={1: 1.0, 2: 0.0},
            pump_events=[
                {'time_seconds': 95, 'pump_id': 7, 'availability': 'Fault'},
                {'time_seconds': 240, 'pump_id': 7, 'availability': 'Available'},
            ],
        )
        res_fault = network_engine.run_simulation_from_snapshot(snap_fault, controller_fn=lambda *a: {7: True})
        # Frame tại t=120: chỉ chạy 35s trong đoạn [60, 95] rồi dừng do fault
        self.assertAlmostEqual(res_fault['frames'][2]['pumps'][0]['actual_runtime_seconds'], 35.0, places=3)
        self.assertFalse(res_fault['frames'][2]['pumps'][0]['is_on'])
        # Frame tại t=240: phục hồi Available nhưng is_on vẫn False (không tự bật)
        self.assertEqual(res_fault['frames'][4]['pumps'][0]['availability'], 'Available')
        self.assertFalse(res_fault['frames'][4]['pumps'][0]['is_on'])

    def test_spec_9_5_convergence_gate_all_8_fixtures(self):
        # 8 fixtures theo Spec.md §9.5 với cùng lịch điều khiển cố định theo thời gian
        rain_big = [{'latitude': 12.240, 'longitude': 109.195, 'radius_m': 4000.0,
                     'intensity_mm_h': 90.0, 'start_seconds': 0, 'duration_seconds': 900}]
        fixtures = [
            ('1_rain_bucket', _make_base_snapshot([_node(1, area=1500.0)], duration=900, rain_events=rain_big)),
            ('2_a_to_b', _make_base_snapshot([_node(1, ds=2), _node(2)], duration=900, init_levels={1: 1.2, 2: 0.1})),
            ('3_chain_3', _make_base_snapshot([_node(1, ds=2), _node(2, ds=3), _node(3)], duration=900, init_levels={1: 1.2})),
            ('4_cycle_3', _make_base_snapshot([_node(1, ds=2), _node(2, ds=3), _node(3, ds=1)], duration=900, init_levels={1: 1.2, 2: 0.4})),
            ('5_multi_source', _make_base_snapshot([_node(1, ds=3), _node(2, ds=3), _node(3)], duration=900, init_levels={1: 1.1, 2: 0.9})),
            ('6_dry_compete', _make_base_snapshot(
                [_node(1, ds=2, area=200.0, cap=1.0), _node(2, area=1000.0), _node(3, area=1000.0)],
                pumps=[_pump(1, src=1, dest_type='Channel', dest=3, cap_m3h=1800.0)],
                duration=900, init_levels={1: 0.6},
            )),
            ('7_tide_gate', _make_base_snapshot(
                [_node(1, area=1500.0)],
                gates=[{'id': 1, 'source_channel_id': 1, 'gate_type': 'Flap', 'open_threshold_m': 0.2,
                        'max_flow_m3s': 2.0, 'conductance_m2s': 1.0, 'is_active': True}],
                duration=900, init_levels={1: 1.1},
                tide_series=[{'time_seconds': 0, 'level_m': 0.0}, {'time_seconds': 450, 'level_m': 1.3}, {'time_seconds': 900, 'level_m': 0.2}],
            )),
            ('8_fault_t95', _make_base_snapshot(
                [_node(1, area=2000.0), _node(2, area=2000.0)],
                pumps=[_pump(7, src=1, dest_type='Channel', dest=2, cap_m3h=720.0)],
                duration=900, init_levels={1: 1.0},
                pump_events=[{'time_seconds': 95, 'pump_id': 7, 'availability': 'Fault'}],
            )),
        ]

        fixed_ctrl = lambda t, dt, st, sn, ri: {p['id']: (t < 600) for p in sn['pumps']}

        for name, base_snap in fixtures:
            s75 = copy.deepcopy(base_snap); s75['dt_seconds'] = 7.5
            s15 = copy.deepcopy(base_snap); s15['dt_seconds'] = 15
            s30 = copy.deepcopy(base_snap); s30['dt_seconds'] = 30
            s60 = copy.deepcopy(base_snap); s60['dt_seconds'] = 60
            s300 = copy.deepcopy(base_snap); s300['dt_seconds'] = 300

            r75 = network_engine.run_simulation_from_snapshot(s75, controller_fn=fixed_ctrl, internal_dt=7.5)
            r15 = network_engine.run_simulation_from_snapshot(s15, controller_fn=fixed_ctrl, internal_dt=15.0)
            r30 = network_engine.run_simulation_from_snapshot(s30, controller_fn=fixed_ctrl, internal_dt=30.0)
            r60 = network_engine.run_simulation_from_snapshot(s60, controller_fn=fixed_ctrl, internal_dt=60.0)

            # Reference dt=15 vs dt=7.5 <= 0.01 m (bước tích phân thực sự khác nhau)
            h75_end = {n['channel_id']: n['level_m'] for n in r75['frames'][-1]['nodes']}
            h15_end = {n['channel_id']: n['level_m'] for n in r15['frames'][-1]['nodes']}
            for nid in h75_end:
                self.assertLessEqual(abs(h15_end[nid] - h75_end[nid]), 0.01, f'{name} ref 15 vs 7.5')

            # dt=30, 60 (internal_dt=30, 60) <= 0.02 m
            for label, r_cur, tol_h in [('30', r30, 0.02), ('60', r60, 0.02)]:
                h_cur = {n['channel_id']: n['level_m'] for n in r_cur['frames'][-1]['nodes']}
                for nid in h75_end:
                    self.assertLessEqual(abs(h_cur[nid] - h75_end[nid]), tol_h, f'{name} dt={label}')
                self.assertLess(r_cur['metrics']['max_abs_balance_error_m3'], 1e-5, f'{name} dt={label} ledger')
