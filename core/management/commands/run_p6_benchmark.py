"""Benchmark thực nghiệm 3 khu vực, 3 seed (42/43/44), độ nhạy & stress cho P6 (Spec.md §5.3 & §8)."""
import csv
import json
import os
import platform
import statistics
import tempfile

from django.core.management.base import BaseCommand

from core.services import controllers, ml_surrogate, network_engine, snapshot


def build_three_zone_demo_snapshot(seed=42, dt_seconds=60, intensity=95.0, flood_w=100.0, energy_w=1.0, pump_events=None):
    """Mạng demo giả lập 3 khu vực (Zone 1 -> Zone 2 -> Zone 3 -> External)."""
    def _poly(cx, cy):
        d = 0.004
        return [[cx - d, cy - d], [cx + d, cy - d], [cx + d, cy + d], [cx - d, cy + d], [cx - d, cy - d]]

    nodes = [
        {
            'id': 1, 'zone_id': 1, 'invert_level_m': 0.0, 'road_level_m': 1.4,
            'storage_area_m2': 1400.0, 'runoff_coefficient': 0.75,
            'catchment_boundary': _poly(109.188, 12.242),
            'downstream_channel_id': 2, 'capacity_m3s': 1.5, 'conductance_m2s': 0.8,
        },
        {
            'id': 2, 'zone_id': 2, 'invert_level_m': 0.0, 'road_level_m': 1.6,
            'storage_area_m2': 1800.0, 'runoff_coefficient': 0.75,
            'catchment_boundary': _poly(109.195, 12.242),
            'downstream_channel_id': 3, 'capacity_m3s': 2.0, 'conductance_m2s': 1.0,
        },
        {
            'id': 3, 'zone_id': 3, 'invert_level_m': 0.0, 'road_level_m': 1.8,
            'storage_area_m2': 2400.0, 'runoff_coefficient': 0.75,
            'catchment_boundary': _poly(109.202, 12.242),
            'downstream_channel_id': None, 'capacity_m3s': 2.5, 'conductance_m2s': 1.0,
        },
    ]
    pumps = [
        {
            'id': 1, 'source_channel_id': 1, 'destination_type': 'Channel', 'destination_channel_id': 2,
            'capacity_m3h': 720.0, 'power_kw': 25.0, 'start_level_m': 0.8, 'stop_level_m': 0.3, 'station_active': True,
        },
        {
            'id': 2, 'source_channel_id': 2, 'destination_type': 'Channel', 'destination_channel_id': 3,
            'capacity_m3h': 1080.0, 'power_kw': 35.0, 'start_level_m': 0.9, 'stop_level_m': 0.4, 'station_active': True,
        },
        {
            'id': 3, 'source_channel_id': 3, 'destination_type': 'External', 'destination_channel_id': None,
            'capacity_m3h': 1440.0, 'power_kw': 45.0, 'start_level_m': 1.0, 'stop_level_m': 0.4, 'station_active': True,
        },
    ]
    gates = [
        {
            'id': 1, 'source_channel_id': 3, 'gate_type': 'Flap',
            'open_threshold_m': 0.3, 'max_flow_m3s': 2.0, 'conductance_m2s': 1.0, 'is_active': True,
        }
    ]
    snap = {
        'schema_version': snapshot.SCHEMA_VERSION,
        'engine_version': network_engine.ENGINE_VERSION,
        'nodes': nodes,
        'pumps': pumps,
        'gates': gates,
        'initial_state': {
            'time_seconds': 0,
            'nodes': [{'channel_id': n['id'], 'volume_m3': 0.0, 'level_m': 0.0} for n in nodes],
            'pumps': [
                {'pump_id': p['id'], 'availability': 'Available', 'is_on': False, 'seconds_since_transition': 300.0}
                for p in pumps
            ],
        },
        'config': {
            'duration_seconds': 1800,
            'rain_events': [{
                'latitude': 12.242, 'longitude': 109.195, 'radius_m': 2500.0,
                'intensity_mm_h': intensity, 'start_seconds': 0, 'duration_seconds': 1500,
            }],
            'tide_series': [
                {'time_seconds': 0, 'level_m': 0.2},
                {'time_seconds': 900, 'level_m': 0.9},
                {'time_seconds': 1800, 'level_m': 0.4},
            ],
            'pump_events': pump_events or [],
            'objective_weights': {'flood': flood_w, 'energy': energy_w, 'switching': 0.1},
        },
        'seed': seed,
        'dt_seconds': dt_seconds,
    }
    return snap


class Command(BaseCommand):
    help = 'Chạy benchmark đa kịch bản (3 seed 42/43/44), phân tích độ nhạy & stress, xuất CSV/JSON'

    def add_arguments(self, parser):
        parser.add_argument('--scenarios', type=int, default=300, help='Số kịch bản parent mỗi seed (Spec.md §9.3 = 300)')
        parser.add_argument('--states', type=int, default=7, help='Số state mỗi kịch bản (Spec.md §9.3 = 7)')
        parser.add_argument('--cands', type=int, default=64, help='Số candidate mỗi state (Spec.md §9.3 = 64)')
        parser.add_argument('--stress-scenarios', type=int, default=40, help='Số kịch bản stress độc lập mỗi seed (Spec.md §9.3 = 40)')
        parser.add_argument('--reuse-artifacts', action='store_true', help='Dùng lại artifact đã train nếu khớp tham số & hash')

    def handle(self, *args, **options):
        import math
        import random
        out_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'benchmarks')
        os.makedirs(out_dir, exist_ok=True)
        rows = []

        n_scen = int(options['scenarios'])
        n_states = int(options['states'])
        n_cands = int(options['cands'])
        n_stress = int(options['stress_scenarios'])
        seeds = (42, 43, 44)

        base_snap = build_three_zone_demo_snapshot(seed=42)
        topo_hash = snapshot.compute_topology_hash(base_snap['nodes'], base_snap['pumps'], base_snap['gates'])
        weights = base_snap['config']['objective_weights']

        rankers_by_seed = {}
        artifact_manifests = {}
        for seed in seeds:
            stem = ml_surrogate.make_artifact_stem(topo_hash, 60, weights, seed=seed)
            art_path = os.path.join(ml_surrogate.ARTIFACT_DIR, f'{stem}.joblib')
            man_path = os.path.join(ml_surrogate.ARTIFACT_DIR, f'{stem}.manifest.json')
            can_reuse = False
            if options['reuse_artifacts'] and os.path.exists(art_path) and os.path.exists(man_path):
                with open(man_path, 'r', encoding='utf-8') as f:
                    art_meta = json.load(f)
                can_reuse = (
                    int(art_meta.get('seed', -1)) == seed
                    and art_meta.get('topology_hash') == topo_hash
                    and art_meta.get('engine_version') == network_engine.ENGINE_VERSION
                    and art_meta.get('feature_schema_version') == ml_surrogate.FEATURE_SCHEMA_VERSION
                    and int(art_meta.get('dt_seconds', -1)) == 60
                    and art_meta.get('objective_weights') == weights
                    and art_meta.get('model_id') == stem
                    and art_meta.get('dataset_params') == {'n_scenarios': n_scen, 'max_states': n_states, 'max_cands': n_cands}
                    and bool(art_meta.get('dataset_hash'))
                )
            if not can_reuse:
                art, art_path = ml_surrogate.train_and_save_artifact(
                    base_snap, topo_hash, seed=seed,
                    n_scenarios=n_scen, max_states=n_states, max_cands=n_cands,
                    grid_configs=[(40, 12, 3), (80, 12, 1), (100, 12, 3)],
                )
                art_meta = {k: v for k, v in art.items() if k != 'model'}
            artifact_manifests[str(seed)] = {
                'model_id': art_meta.get('model_id', stem),
                'dataset_hash': art_meta.get('dataset_hash'),
                'dataset_params': art_meta.get('dataset_params'),
                'split_counts': art_meta.get('split_counts'),
                'val_metrics': art_meta.get('val_metrics'),
                'test_metrics': art_meta.get('test_metrics'),
                'status': art_meta.get('status', 'Experimental'),
            }
            rankers_by_seed[seed] = ml_surrogate.make_ml_ranker(
                topo_hash, 60, weights, artifact_path=art_path
            )
            self.stdout.write(f"[Seed {seed}] Ready: {art_meta.get('model_id', stem)} | split={art_meta.get('split_counts')}")
            self.stdout.flush()

        # 1. Benchmark đa kịch bản độc lập x 3 seed x 4 chiến lược (paired trên cùng snapshot)
        scenario_specs = [
            ('medium_rain_95', {'intensity': 95.0}),
            ('heavy_rain_140', {'intensity': 140.0}),
            ('coastal_high_tide', {'intensity': 110.0}),
            ('stress_extreme_200_fault', {
                'intensity': 200.0,
                'pump_events': [{'time_seconds': 300, 'pump_id': 2, 'availability': 'Fault'}],
            }),
        ]

        mpc_latencies = []
        ml_latencies = []
        mpc_p95s = []
        ml_p95s = []
        j_diffs_pct = []
        max_bal_err_all = 0.0
        n_decisions_measured = 0

        for scen_name, scen_kw in scenario_specs:
            for seed in seeds:
                snap = build_three_zone_demo_snapshot(seed=seed, **scen_kw)
                if scen_name == 'coastal_high_tide':
                    snap['config']['tide_series'] = [
                        {'time_seconds': 0, 'level_m': 0.8},
                        {'time_seconds': 900, 'level_m': 1.5},
                        {'time_seconds': 1800, 'level_m': 1.1},
                    ]
                res_by_strat = {}
                for strat in ('no_pump', 'threshold', 'network_mpc', 'ml_assisted_mpc'):
                    out = controllers.run_strategy(
                        snap, strategy=strat,
                        ml_ranker=rankers_by_seed[seed] if strat == 'ml_assisted_mpc' else None,
                    )
                    m = out['metrics']
                    res_by_strat[strat] = m
                    rows.append({
                        'scenario': scen_name,
                        'seed': seed,
                        'strategy': strat,
                        'dt_seconds': snap['dt_seconds'],
                        'objective': round(m['objective'], 6),
                        'max_flood_depth_m': round(m['max_flood_depth_m'], 4),
                        'flooded_channel_minutes': round(m['flooded_channel_minutes'], 2),
                        'energy_kwh': round(m['energy_kwh'], 3),
                        'switch_count': m['switch_count'],
                        'latency_median_ms': m['decision_latency_ms_median'],
                        'latency_p95_ms': m['decision_latency_ms_p95'],
                        'max_balance_err_m3': m['max_abs_balance_error_m3'],
                        'ml_used': out['ml']['used'],
                        'ml_model_id': out['ml'].get('model_id') or '',
                        'ml_fallback_count': out['ml']['fallback_count'],
                    })

                mpc_latencies.append(res_by_strat['network_mpc']['decision_latency_ms_median'])
                ml_latencies.append(res_by_strat['ml_assisted_mpc']['decision_latency_ms_median'])
                mpc_p95s.append(res_by_strat['network_mpc']['decision_latency_ms_p95'])
                ml_p95s.append(res_by_strat['ml_assisted_mpc']['decision_latency_ms_p95'])

                j_mpc = res_by_strat['network_mpc']['objective']
                j_ml = res_by_strat['ml_assisted_mpc']['objective']
                diff_pct = (((j_ml - j_mpc) / j_mpc) * 100.0) if j_mpc > 1e-9 else abs(j_ml - j_mpc)
                j_diffs_pct.append(diff_pct)
                max_bal_err_all = max(max_bal_err_all, res_by_strat['ml_assisted_mpc']['max_abs_balance_error_m3'])
                n_decisions_measured += int(snap['config']['duration_seconds'] // 300)

        # 1b. Tập stress độc lập (n_stress kịch bản/seed: mưa cực đoan, mất 25-50% bơm, nguồn cạn, đích đầy)
        stress_rows = []
        stress_j_diffs_pct = []
        stress_mpc_lat = []
        stress_ml_lat = []
        for seed in seeds:
            rng = random.Random(seed * 9001)
            for s_idx in range(n_stress):
                s_kind = s_idx % 4
                intensity = rng.uniform(160.0, 240.0) if s_kind in (0, 1) else rng.uniform(15.0, 140.0)
                fault_pumps = [1] if s_kind % 2 == 0 else [1, 2]
                p_ev = [
                    {'time_seconds': 300, 'pump_id': pid, 'availability': 'Fault'}
                    for pid in fault_pumps
                ]
                snap = build_three_zone_demo_snapshot(seed=seed * 1000 + s_idx, intensity=intensity, pump_events=p_ev)
                if s_kind == 2:
                    # Nguồn cạn: đáy nước thấp, mưa nhỏ
                    snap['initial_state']['nodes'][0]['level_m'] = 0.05
                    snap['initial_state']['nodes'][0]['volume_m3'] = 0.05 * 1400.0
                elif s_kind == 3:
                    # Đích đầy: cống đích gần ngập
                    snap['initial_state']['nodes'][1]['level_m'] = 1.55
                    snap['initial_state']['nodes'][1]['volume_m3'] = 1.55 * 1800.0
                out_mpc = controllers.run_strategy(snap, strategy='network_mpc')
                out_ml = controllers.run_strategy(snap, strategy='ml_assisted_mpc', ml_ranker=rankers_by_seed[seed])
                m_mpc, m_ml = out_mpc['metrics'], out_ml['metrics']
                max_bal_err_all = max(max_bal_err_all, m_mpc['max_abs_balance_error_m3'], m_ml['max_abs_balance_error_m3'])
                j_mpc, j_ml = m_mpc['objective'], m_ml['objective']
                s_diff = (((j_ml - j_mpc) / j_mpc) * 100.0) if j_mpc > 1e-9 else abs(j_ml - j_mpc)
                stress_j_diffs_pct.append(s_diff)
                stress_mpc_lat.append(m_mpc['decision_latency_ms_median'])
                stress_ml_lat.append(m_ml['decision_latency_ms_median'])
                stress_rows.append({
                    'seed': seed, 'stress_idx': s_idx, 'stress_kind': s_kind,
                    'intensity_mm_h': round(intensity, 2),
                    'mpc_obj': round(j_mpc, 6), 'ml_obj': round(j_ml, 6),
                    'obj_diff_pct': round(s_diff, 4),
                    'ml_flood_depth_m': round(m_ml['max_flood_depth_m'], 4),
                    'ml_used': out_ml['ml']['used'],
                    'ml_fallback_count': out_ml['ml']['fallback_count'],
                    'max_balance_err_m3': m_ml['max_abs_balance_error_m3'],
                })

        stress_csv_path = os.path.join(out_dir, 'p6_stress_results.csv')
        if stress_rows:
            with open(stress_csv_path, 'w', newline='', encoding='utf-8') as f:
                w = csv.DictWriter(f, fieldnames=list(stress_rows[0].keys()))
                w.writeheader()
                w.writerows(stress_rows)

        # 2. Phân tích độ nhạy dt & trọng số
        for label, kw in [
            ('sensitivity_dt_30', {'dt_seconds': 30}),
            ('sensitivity_weight_flood_200', {'flood_w': 200.0}),
            ('sensitivity_weight_energy_2', {'energy_w': 2.0}),
        ]:
            snap = build_three_zone_demo_snapshot(seed=42, **kw)
            out = controllers.run_strategy(snap, strategy='network_mpc')
            m = out['metrics']
            rows.append({
                'scenario': label,
                'seed': 42,
                'strategy': 'network_mpc',
                'dt_seconds': snap['dt_seconds'],
                'objective': round(m['objective'], 6),
                'max_flood_depth_m': round(m['max_flood_depth_m'], 4),
                'flooded_channel_minutes': round(m['flooded_channel_minutes'], 2),
                'energy_kwh': round(m['energy_kwh'], 3),
                'switch_count': m['switch_count'],
                'latency_median_ms': m['decision_latency_ms_median'],
                'latency_p95_ms': m['decision_latency_ms_p95'],
                'max_balance_err_m3': m['max_abs_balance_error_m3'],
                'ml_used': False,
                'ml_model_id': '',
                'ml_fallback_count': 0,
            })

        csv_path = os.path.join(out_dir, 'p6_benchmark_results.csv')
        with open(csv_path, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

        med_mpc = statistics.median(mpc_latencies)
        med_ml = statistics.median(ml_latencies)
        p95_mpc = statistics.median(mpc_p95s)
        p95_ml = statistics.median(ml_p95s)
        speedup = round(med_mpc / max(med_ml, 1e-6), 3)
        med_j_diff = round(statistics.median(j_diffs_pct), 4)
        p95_j_diff = round(sorted(j_diffs_pct)[min(len(j_diffs_pct) - 1, int(0.95 * (len(j_diffs_pct) - 1)))], 4)
        mean_j_diff = statistics.mean(j_diffs_pct)
        se_j_diff = (statistics.stdev(j_diffs_pct) / math.sqrt(len(j_diffs_pct))) if len(j_diffs_pct) > 1 else 0.0
        ci95_j_diff = [round(mean_j_diff - 1.96 * se_j_diff, 4), round(mean_j_diff + 1.96 * se_j_diff, 4)]

        gates = {
            'speedup_ge_2x': speedup >= 2.0,
            'objective_median_le_5pct': med_j_diff <= 5.0,
            'objective_p95_le_15pct': p95_j_diff <= 15.0,
            'balance_error_le_1e_6': max_bal_err_all <= 1e-6,
            'stress_evaluated': len(stress_rows) >= 40 * len(seeds),
            'stress_ml_used_without_fallback': all(r['ml_used'] and r['ml_fallback_count'] == 0 for r in stress_rows),
        }
        all_gates_passed = all(gates.values())

        manifest = {
            'engine_version': network_engine.ENGINE_VERSION,
            'feature_schema_version': ml_surrogate.FEATURE_SCHEMA_VERSION,
            'topology_hash': topo_hash,
            'seeds': list(seeds),
            'scenarios': [s[0] for s in scenario_specs],
            'dataset_params': {'n_scenarios': n_scen, 'max_states': n_states, 'max_cands': n_cands},
            'platform': platform.platform(),
            'python': platform.python_version(),
            'ml_status': 'Candidate' if all_gates_passed else 'Experimental',
            'gates': gates,
            'artifacts': artifact_manifests,
            'paired_summary': {
                'n_pairs': len(j_diffs_pct),
                'n_decisions_measured': n_decisions_measured,
                'median_mpc_latency_ms': round(med_mpc, 3),
                'median_ml_latency_ms': round(med_ml, 3),
                'p95_mpc_latency_ms': round(p95_mpc, 3),
                'p95_ml_latency_ms': round(p95_ml, 3),
                'speedup_ratio': speedup,
                'gate_speedup_passed': speedup >= 2.0,
                'objective_diff_pct_median': med_j_diff,
                'objective_diff_pct_p95': p95_j_diff,
                'objective_diff_pct_ci95': ci95_j_diff,
                'objective_diff_pct_range': [round(min(j_diffs_pct), 4), round(max(j_diffs_pct), 4)],
            },
            'stress_summary': {
                'n_stress_runs': len(stress_rows),
                'stress_scenarios_per_seed': n_stress,
                'objective_diff_pct_median': round(statistics.median(stress_j_diffs_pct), 4) if stress_j_diffs_pct else None,
                'objective_diff_pct_range': [round(min(stress_j_diffs_pct), 4), round(max(stress_j_diffs_pct), 4)] if stress_j_diffs_pct else None,
                'median_speedup_ratio': round(statistics.median(stress_mpc_lat) / max(statistics.median(stress_ml_lat), 1e-6), 3) if stress_ml_lat else None,
            },
            'rows_count': len(rows),
            'stress_rows_count': len(stress_rows),
            'note': 'Mạng demo 3 khu vực giả lập; kết quả dùng cho đánh giá mô phỏng.',
        }
        manifest_path = os.path.join(out_dir, 'p6_manifest.json')
        with open(manifest_path, 'w', encoding='utf-8') as f:
            json.dump(manifest, f, indent=2, ensure_ascii=False)

        self.stdout.write(
            f'P6 Benchmark xong: {len(rows)} dòng -> {csv_path} | '
            f'MPC median={med_mpc:.2f}ms | ML median={med_ml:.2f}ms | '
            f'Speedup={speedup}x (gate>=2x: {speedup >= 2.0}) | J_diff_med={med_j_diff}%'
        )
