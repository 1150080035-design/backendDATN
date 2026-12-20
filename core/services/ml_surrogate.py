"""ML Surrogate (RandomForestRegressor) xếp hạng lịch bơm offline theo Spec.md §5 & §9.3."""
import hashlib
import json
import os
import random

import joblib
import numpy as np
from scipy.stats import spearmanr
from sklearn.ensemble import RandomForestRegressor

from core.services import controllers, network_engine

FEATURE_SCHEMA_VERSION = 'fdss-ml-features-v1'
ARTIFACT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'ml_artifacts')
HORIZON_BLOCKS = 6
BLOCK_SECONDS = 300.0


def _node_ids(snapshot):
    return sorted(n['id'] for n in snapshot['nodes'])


def _pump_ids(snapshot):
    return sorted(p['id'] for p in snapshot['pumps'])


def extract_base_features(state, snapshot, rain_intersections, t_now):
    """Trích xuất vector đặc trưng trạng thái + 6 block dự báo mưa/triều (không chứa control bits)."""
    nids = _node_ids(snapshot)
    pids = _pump_ids(snapshot)
    duration = float(snapshot['config']['duration_seconds'])
    rain_events = snapshot['config'].get('rain_events', [])
    tide_series = snapshot['config'].get('tide_series', [])
    nodes_meta = {n['id']: n for n in snapshot['nodes']}

    cont_feats = []
    # State đầu: level_m, volume_m3 từng node
    for nid in nids:
        ns = state['nodes'][nid]
        cont_feats.append(float(ns['level_m']))
        cont_feats.append(float(ns['volume_m3']))

    # State bơm: availability one-hot (category), is_on (category), timer_norm (continuous)
    cat_feats = []
    for pid in pids:
        ps = state['pumps'][pid]
        av = ps['availability']
        cat_feats.extend([
            1.0 if av == 'Available' else 0.0,
            1.0 if av == 'Fault' else 0.0,
            1.0 if av == 'Maintenance' else 0.0,
            1.0 if ps['is_on'] else 0.0,
        ])
        cont_feats.append(min(float(ps['seconds_since_transition']), 300.0) / 300.0)

    # 6 block cố định (padding cuối run: duration/runoff=0, triều giữ giá trị cuối)
    last_tide = network_engine.interpolate_tide(tide_series, duration)
    for b in range(HORIZON_BLOCKS):
        bt0 = t_now + b * BLOCK_SECONDS
        bt1 = min(duration, bt0 + BLOCK_SECONDS)
        eff_dt = max(0.0, bt1 - bt0)
        cont_feats.append(eff_dt / BLOCK_SECONDS)
        if eff_dt > 0:
            tide_val = network_engine.interpolate_tide(tide_series, 0.5 * (bt0 + bt1))
        else:
            tide_val = last_tide
        cont_feats.append(float(tide_val))

        for nid in nids:
            runoff_b = 0.0
            if eff_dt > 0:
                nm = nodes_meta[nid]
                for ev_idx, ev in enumerate(rain_events):
                    es = max(bt0, ev['start_seconds'])
                    ee = min(bt1, ev['start_seconds'] + ev['duration_seconds'])
                    if ee > es:
                        area = rain_intersections[ev_idx].get(nid, 0.0)
                        if area > 0:
                            runoff_b += (ev['intensity_mm_h'] / 1000.0) * area * nm['runoff_coefficient'] * ((ee - es) / 3600.0)
            cont_feats.append(float(runoff_b))

    return np.array(cont_feats, dtype=float), np.array(cat_feats, dtype=float)


def encode_schedule_bits(schedule, n_pumps):
    """Padding lịch về kích thước cố định HORIZON_BLOCKS * n_pumps (0 nếu padded)."""
    bits = []
    for b in range(HORIZON_BLOCKS):
        if b < len(schedule):
            row = schedule[b]
            bits.extend(float(row[p]) for p in range(n_pumps))
        else:
            bits.extend(0.0 for _ in range(n_pumps))
    return np.array(bits, dtype=float)


def build_feature_matrix(base_cont, base_cat, candidates, n_pumps):
    """Ghép [base_cont | base_cat | control_bits] cho toàn bộ danh sách ứng viên."""
    base = np.concatenate([base_cont, base_cat])
    rows = []
    for sched in candidates:
        bits = encode_schedule_bits(sched, n_pumps)
        rows.append(np.concatenate([base, bits]))
    return np.vstack(rows)


def _sample_scenario_config(base_snapshot, rng, include_fault=False):
    """Sinh 1 cấu hình kịch bản trong miền train giả lập (Spec.md §5.1)."""
    nodes = base_snapshot['nodes']
    lats = [c[1] for n in nodes for c in (n.get('catchment_boundary') or [])] or [12.24]
    lons = [c[0] for n in nodes for c in (n.get('catchment_boundary') or [])] or [109.195]
    min_lat, max_lat = min(lats), max(lats)
    min_lon, max_lon = min(lons), max(lons)

    duration = 1800 if rng.random() < 0.5 else 3600
    n_rain = rng.randint(1, 3)
    rain_events = []
    for _ in range(n_rain):
        dur_r = rng.randint(600, duration)
        start_r = rng.randint(0, max(0, duration - dur_r))
        rain_events.append({
            'latitude': rng.uniform(min_lat, max_lat),
            'longitude': rng.uniform(min_lon, max_lon),
            'radius_m': rng.uniform(200.0, 3000.0),
            'intensity_mm_h': rng.uniform(0.0, 150.0),
            'start_seconds': start_r,
            'duration_seconds': dur_r,
        })

    min_inv = min(n['invert_level_m'] for n in nodes)
    max_road = max(n['road_level_m'] for n in nodes)
    tide_lv = rng.uniform(min_inv - 0.5, max_road + 0.5)
    tide_series = [{'time_seconds': 0, 'level_m': round(tide_lv, 3)}]

    pump_events = []
    pids = _pump_ids(base_snapshot)
    if include_fault and pids and duration >= 900:
        pid = rng.choice(pids)
        t_fault = 300.0
        t_rec = t_fault + rng.choice([300.0, 600.0])
        pump_events.append({'time_seconds': t_fault, 'pump_id': pid, 'availability': 'Fault'})
        if t_rec < duration:
            pump_events.append({'time_seconds': t_rec, 'pump_id': pid, 'availability': 'Available'})

    snap = {
        'schema_version': base_snapshot['schema_version'],
        'engine_version': network_engine.ENGINE_VERSION,
        'nodes': base_snapshot['nodes'],
        'pumps': base_snapshot['pumps'],
        'gates': base_snapshot['gates'],
        'initial_state': {
            'time_seconds': 0,
            'nodes': [
                {
                    'channel_id': n['id'],
                    'level_m': (lv := n['invert_level_m'] + rng.uniform(0.0, 0.9) * (n['road_level_m'] - n['invert_level_m'])),
                    'volume_m3': (lv - n['invert_level_m']) * n['storage_area_m2'],
                }
                for n in nodes
            ],
            'pumps': [
                {'pump_id': p['id'], 'availability': 'Available', 'is_on': False, 'seconds_since_transition': 300.0}
                for p in base_snapshot['pumps']
            ],
        },
        'config': {
            'duration_seconds': duration,
            'rain_events': rain_events,
            'tide_series': tide_series,
            'pump_events': pump_events,
            'objective_weights': base_snapshot['config']['objective_weights'],
        },
        'seed': rng.randint(1, 100000),
        'dt_seconds': base_snapshot['dt_seconds'],
    }
    return snap


def _rollout_one_parent(parent_id, snap, rain_inter, n_pumps, max_states, max_cands, rollout_seed):
    """Sinh mẫu (X, y) cho 1 kịch bản parent (thuần hàm, an toàn chạy song song)."""
    rng = random.Random(rollout_seed)
    duration = float(snap['config']['duration_seconds'])
    sample_times = [0.0]
    for frac in (0.25, 0.50, 0.75):
        tm = float(int((duration * frac) // 300.0) * 300)
        if 0.0 < tm < duration and tm not in sample_times:
            sample_times.append(tm)
    sample_times = sample_times[:max_states]

    rows = []
    states_collected = 0
    for policy in ('threshold', 'random'):
        st = network_engine.make_initial_state(snap)
        pump_events = sorted(snap['config']['pump_events'], key=lambda e: e['time_seconds'])
        ev_i = 0
        pumps_meta = {p['id']: p for p in snap['pumps']}
        pids = sorted(pumps_meta.keys())

        cur_t = 0.0
        while cur_t < duration - 1e-9:
            if cur_t in sample_times and not (policy == 'random' and cur_t == 0.0) and states_collected < max_states:
                states_collected += 1
                cands, _ = controllers.generate_candidates(
                    st, snap, rain_inter, cur_t, int(cur_t // 300) + parent_id,
                )
                cands = cands[:max_cands]
                base_cont, base_cat = extract_base_features(st, snap, rain_inter, cur_t)
                X_state = build_feature_matrix(base_cont, base_cat, cands, n_pumps)
                state_key = f'{parent_id}_{policy}_{int(cur_t)}'
                for ci, sched in enumerate(cands):
                    j_val = controllers.evaluate_candidate_horizon(st, snap, rain_inter, cur_t, sched)
                    rows.append({
                        'parent_scenario_id': parent_id,
                        'state_key': state_key,
                        'cont_dim': len(base_cont),
                        'x': X_state[ci],
                        'y': float(j_val),
                    })

            nxt_t = min(duration, cur_t + 300.0)
            for pid in pids:
                pm = pumps_meta[pid]
                ps = st['pumps'][pid]
                if policy == 'threshold':
                    des = network_engine.threshold_desired_state(pm, ps, st['nodes'][pm['source_channel_id']]['level_m'])
                else:
                    des = rng.random() < 0.5
                cmd, _ = network_engine.repair_pump_command(pm, ps, des)
                if cmd != ps['is_on']:
                    ps['is_on'] = cmd
                    ps['seconds_since_transition'] = 0.0

            while ev_i < len(pump_events) and pump_events[ev_i]['time_seconds'] <= nxt_t + 1e-9:
                ev = pump_events[ev_i]
                if ev['time_seconds'] > cur_t + 1e-9:
                    network_engine.run_step_substeps(st, snap, rain_inter, cur_t, ev['time_seconds'], internal_dt=60.0)
                    cur_t = ev['time_seconds']
                network_engine.apply_pump_event(st['pumps'][ev['pump_id']], ev['availability'], {})
                ev_i += 1
            if cur_t < nxt_t - 1e-9:
                network_engine.run_step_substeps(st, snap, rain_inter, cur_t, nxt_t, internal_dt=60.0)
            cur_t = nxt_t
    return rows


def generate_dataset(base_snapshot, seed=42, n_scenarios=12, max_states=3, max_cands=8):
    """Sinh dataset theo Spec.md §9.3: split 60/20/20 theo parent_scenario_id trước rollout."""
    rng = random.Random(seed)
    parent_ids = list(range(n_scenarios))
    rng.shuffle(parent_ids)
    n_train = max(1, int(round(0.6 * n_scenarios)))
    n_val = max(1, int(round(0.2 * n_scenarios)))
    split_map = {}
    for idx, pid in enumerate(parent_ids):
        if idx < n_train:
            split_map[pid] = 'train'
        elif idx < n_train + n_val:
            split_map[pid] = 'val'
        else:
            split_map[pid] = 'test'

    n_pumps = len(_pump_ids(base_snapshot))
    rows_by_split = {'train': [], 'val': [], 'test': []}

    tasks = []
    for parent_id in range(n_scenarios):
        include_fault = (parent_id % 5 == 0)  # 20% có sự cố một bơm
        snap = _sample_scenario_config(base_snapshot, rng, include_fault=include_fault)
        rain_inter = network_engine.precompute_rain_intersections(snap)
        rollout_seed = seed * 100003 + parent_id
        tasks.append((parent_id, snap, rain_inter, n_pumps, max_states, max_cands, rollout_seed))

    if n_scenarios >= 30:
        results = joblib.Parallel(n_jobs=-1)(
            joblib.delayed(_rollout_one_parent)(*t) for t in tasks
        )
    else:
        results = [_rollout_one_parent(*t) for t in tasks]

    for parent_id, p_rows in enumerate(results):
        rows_by_split[split_map[parent_id]].extend(p_rows)

    return rows_by_split, split_map


def _eval_by_state(rows, preds):
    """Tính MAE trung bình theo state và Spearman ranking theo Spec.md §9.3."""
    by_state = {}
    for r, p in zip(rows, preds):
        by_state.setdefault(r['state_key'], ([], []))[0].append(r['y'])
        by_state[r['state_key']][1].append(float(p))

    maes = []
    spearmans = []
    for yt, yp in by_state.values():
        yt_arr, yp_arr = np.array(yt), np.array(yp)
        maes.append(float(np.mean(np.abs(yt_arr - yp_arr))))
        if len(yt_arr) >= 2 and float(np.ptp(yt_arr)) > 1e-12 and float(np.ptp(yp_arr)) > 1e-12:
            rho = spearmanr(yt_arr, yp_arr).statistic
            if np.isfinite(rho):
                spearmans.append(float(rho))

    return {
        'state_mae': float(np.mean(maes)) if maes else 0.0,
        'state_spearman': float(np.mean(spearmans)) if spearmans else None,
        'n_states': len(by_state),
    }


def train_and_save_artifact(
    base_snapshot,
    topology_hash,
    seed=42,
    n_scenarios=12,
    max_states=3,
    max_cands=8,
    grid_configs=None,
):
    """Huấn luyện RandomForestRegressor offline, chọn hyperparameter trên val và lưu artifact."""
    rows_by_split, split_map = generate_dataset(
        base_snapshot, seed=seed, n_scenarios=n_scenarios, max_states=max_states, max_cands=max_cands
    )
    train_rows = rows_by_split['train']
    val_rows = rows_by_split['val']
    test_rows = rows_by_split['test']

    X_train = np.vstack([r['x'] for r in train_rows])
    y_train = np.array([r['y'] for r in train_rows], dtype=float)
    X_val = np.vstack([r['x'] for r in val_rows])
    X_test = np.vstack([r['x'] for r in test_rows]) if test_rows else X_val

    cont_dim = train_rows[0]['cont_dim']
    cont_train = X_train[:, :cont_dim]
    mins = np.min(cont_train, axis=0)
    maxs = np.max(cont_train, axis=0)
    spans = maxs - mins
    tols = np.maximum(1e-9, 0.01 * spans)
    b_min = mins - tols
    b_max = maxs + tols

    # Cho phép trọn vẹn [0.0, 1.0] cho timer_norm và eff_dt_norm (tránh fallback giả ở cuối run)
    n_nodes = len(_node_ids(base_snapshot))
    n_pumps = len(_pump_ids(base_snapshot))
    timer_start = 2 * n_nodes
    for idx in range(timer_start, timer_start + n_pumps):
        b_min[idx] = 0.0
        b_max[idx] = 1.0
    block_start = timer_start + n_pumps
    block_stride = 2 + n_nodes
    for b in range(HORIZON_BLOCKS):
        eff_idx = block_start + b * block_stride
        b_min[eff_idx] = 0.0
        b_max[eff_idx] = 1.0
        # Runoff padded = 0.0 luôn hợp lệ khi cuối run
        for ni in range(n_nodes):
            b_min[eff_idx + 2 + ni] = min(0.0, float(b_min[eff_idx + 2 + ni]))

    bounds = {'min': b_min.tolist(), 'max': b_max.tolist(), 'cont_dim': cont_dim}

    configs = grid_configs or [
        (100, 12, 3), (100, 12, 1), (100, None, 3), (100, None, 1),
        (300, 12, 3), (300, 12, 1), (300, None, 3), (300, None, 1),
    ]
    best_model, best_cfg, best_val = None, None, None
    for n_est, max_d, min_leaf in configs:
        m = RandomForestRegressor(n_estimators=n_est, max_depth=max_d, min_samples_leaf=min_leaf, random_state=seed, n_jobs=-1)
        m.fit(X_train, y_train)
        val_metrics = _eval_by_state(val_rows, m.predict(X_val))
        if best_val is None or val_metrics['state_mae'] < best_val['state_mae'] - 1e-12:
            best_model, best_cfg, best_val = m, (n_est, max_d, min_leaf), val_metrics

    test_metrics = _eval_by_state(test_rows or val_rows, best_model.predict(X_test))

    import hashlib
    h = hashlib.sha256()
    for split_name in ('train', 'val', 'test'):
        for r in rows_by_split[split_name]:
            h.update(f"{split_name}:{r['parent_scenario_id']}:{r['state_key']}:{r['y']:.8f};".encode('utf-8'))
    dataset_hash = h.hexdigest()

    parent_splits = {
        split_name: sorted({r['parent_scenario_id'] for r in rows_by_split[split_name]})
        for split_name in ('train', 'val', 'test')
    }

    os.makedirs(ARTIFACT_DIR, exist_ok=True)
    stem = make_artifact_stem(
        topology_hash,
        base_snapshot['dt_seconds'],
        base_snapshot['config']['objective_weights'],
        seed=seed,
    )
    artifact_path = os.path.join(ARTIFACT_DIR, f'{stem}.joblib')
    manifest_path = os.path.join(ARTIFACT_DIR, f'{stem}.manifest.json')

    artifact = {
        'model': best_model,
        'model_id': stem,
        'seed': int(seed),
        'topology_hash': topology_hash,
        'engine_version': network_engine.ENGINE_VERSION,
        'feature_schema_version': FEATURE_SCHEMA_VERSION,
        'dt_seconds': int(base_snapshot['dt_seconds']),
        'objective_weights': base_snapshot['config']['objective_weights'],
        'dataset_hash': dataset_hash,
        'dataset_params': {
            'n_scenarios': int(n_scenarios),
            'max_states': int(max_states),
            'max_cands': int(max_cands),
        },
        'parent_splits': parent_splits,
        'bounds': bounds,
        'status': 'Experimental',
        'hyperparams': {'n_estimators': best_cfg[0], 'max_depth': best_cfg[1], 'min_samples_leaf': best_cfg[2]},
        'val_metrics': best_val,
        'test_metrics': test_metrics,
        'split_counts': {k: len(v) for k, v in rows_by_split.items()},
    }
    joblib.dump(artifact, artifact_path)
    with open(manifest_path, 'w', encoding='utf-8') as f:
        json.dump({k: v for k, v in artifact.items() if k != 'model'}, f, indent=2, ensure_ascii=False)

    return artifact, artifact_path


def make_artifact_stem(topology_hash, dt_seconds, objective_weights, seed=42):
    """Tên artifact phân biệt topology, dt, objective weights và seed."""
    w = objective_weights or {}
    wf = str(w.get('flood', 100.0)).replace('.', 'p')
    we = str(w.get('energy', 1.0)).replace('.', 'p')
    ws = str(w.get('switching', w.get('switch', 0.1))).replace('.', 'p')
    return f"rf_{topology_hash[:12]}_dt{int(dt_seconds)}_f{wf}_e{we}_s{ws}_seed{int(seed)}"


def _resolve_matching_artifact_path(topology_hash, dt_seconds, objective_weights, artifact_path=None):
    """Tìm artifact khớp topology/dt/weights; ưu tiên tên đầy đủ rồi fallback tên cũ."""
    if artifact_path:
        return artifact_path if os.path.exists(artifact_path) else None
    if not os.path.isdir(ARTIFACT_DIR):
        return None
    preferred = os.path.join(ARTIFACT_DIR, f"{make_artifact_stem(topology_hash, dt_seconds, objective_weights, seed=42)}.joblib")
    if os.path.exists(preferred):
        return preferred
    prefix = f"rf_{topology_hash[:12]}_dt{int(dt_seconds)}_"
    for fname in sorted(os.listdir(ARTIFACT_DIR)):
        if fname.startswith(prefix) and fname.endswith('.joblib'):
            cand = os.path.join(ARTIFACT_DIR, fname)
            try:
                art = joblib.load(cand)
                if (
                    art.get('topology_hash') == topology_hash
                    and int(art.get('dt_seconds', -1)) == int(dt_seconds)
                    and art.get('objective_weights') == objective_weights
                ):
                    return cand
            except Exception:
                continue
    legacy = os.path.join(ARTIFACT_DIR, f'rf_{topology_hash[:12]}.joblib')
    return legacy if os.path.exists(legacy) else None


def make_ml_ranker(topology_hash, dt_seconds, objective_weights, artifact_path=None):
    """Tạo hàm ranker an toàn cho controllers.run_strategy; kiểm tra khớp version/topology/domain."""
    path = _resolve_matching_artifact_path(topology_hash, dt_seconds, objective_weights, artifact_path=artifact_path)
    if not path or not os.path.exists(path):
        return None
    artifact = joblib.load(path)
    model_id = os.path.splitext(os.path.basename(path))[0]

    def _ranker(state, snapshot, rain_intersections, t_now, candidates):
        if artifact.get('topology_hash') != topology_hash:
            raise ValueError('topology_mismatch')
        if artifact.get('engine_version') != network_engine.ENGINE_VERSION:
            raise ValueError('engine_version_mismatch')
        if artifact.get('feature_schema_version') != FEATURE_SCHEMA_VERSION:
            raise ValueError('feature_schema_mismatch')
        if int(artifact.get('dt_seconds', -1)) != int(dt_seconds):
            raise ValueError('dt_mismatch')
        if artifact.get('objective_weights') != objective_weights:
            raise ValueError('weights_mismatch')

        base_cont, base_cat = extract_base_features(state, snapshot, rain_intersections, t_now)
        bounds = artifact['bounds']
        b_min = np.asarray(bounds['min'], dtype=float)
        b_max = np.asarray(bounds['max'], dtype=float)
        if np.any(base_cont < b_min) or np.any(base_cont > b_max) or not np.all(np.isfinite(base_cont)):
            raise ValueError('out_of_domain')

        n_pumps = len(_pump_ids(snapshot))
        X = build_feature_matrix(base_cont, base_cat, candidates, n_pumps)
        preds = artifact['model'].predict(X)
        if not np.all(np.isfinite(preds)):
            raise ValueError('non_finite_prediction')

        paired = sorted(zip(preds, candidates), key=lambda item: (float(item[0]), item[1]))
        return [sc for _, sc in paired]

    _ranker.model_id = model_id
    _ranker.artifact_path = path
    return _ranker
