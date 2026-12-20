"""Bộ điều phối mạng lưới thoát nước theo Spec.md §4 & §9.2:
- no_pump
- threshold (hysteresis + min_dwell=300s)
- network_mpc (receding horizon 1800s, bước quyết định 300s, 128 ứng viên nhị phân)
- ml_assisted_mpc (cùng candidate generator, ML xếp hạng, engine kiểm chứng shortlist)
"""
import random
import time

from core.services import network_engine

DECISION_INTERVAL_SECONDS = 300.0
HORIZON_BLOCKS = 6
HORIZON_SECONDS = DECISION_INTERVAL_SECONDS * HORIZON_BLOCKS
MAX_CANDIDATES = 128
MAX_ATTEMPTS = 1280
SHORTLIST_TOP_K = 8


def repair_schedule_for_horizon(init_state, snapshot, raw_matrix):
    """Sửa chuỗi bit điều khiển cho toàn horizon [B x P] theo availability & min_dwell=300s.

    Không nhìn thấy pump_events tương lai; chỉ dùng availability hiện tại trong init_state.
    """
    pumps_meta = {p['id']: p for p in snapshot['pumps']}
    pump_ids = sorted(pumps_meta.keys())
    sim_pumps = {pid: dict(init_state['pumps'][pid]) for pid in pump_ids}

    repaired = []
    for row in raw_matrix:
        out_row = []
        for idx, pid in enumerate(pump_ids):
            desired = bool(row[idx])
            cmd, _ = network_engine.repair_pump_command(pumps_meta[pid], sim_pumps[pid], desired)
            if cmd != sim_pumps[pid]['is_on']:
                sim_pumps[pid]['is_on'] = cmd
                sim_pumps[pid]['seconds_since_transition'] = 0.0
            sim_pumps[pid]['seconds_since_transition'] += DECISION_INTERVAL_SECONDS
            out_row.append(1 if cmd else 0)
        repaired.append(tuple(out_row))
    return tuple(repaired)


def build_threshold_schedule(init_state, snapshot, rain_intersections, t_now, n_blocks):
    """Sinh lịch tham chiếu threshold cho n_blocks để làm seed candidate."""
    pumps_meta = {p['id']: p for p in snapshot['pumps']}
    pump_ids = sorted(pumps_meta.keys())
    st = network_engine.clone_state(init_state)
    duration = float(snapshot['config']['duration_seconds'])

    sched = []
    for b in range(n_blocks):
        bt0 = t_now + b * DECISION_INTERVAL_SECONDS
        bt1 = min(duration, bt0 + DECISION_INTERVAL_SECONDS)
        if bt1 <= bt0:
            break
        row = []
        for pid in pump_ids:
            pm = pumps_meta[pid]
            ps = st['pumps'][pid]
            h_src = st['nodes'][pm['source_channel_id']]['level_m']
            desired = network_engine.threshold_desired_state(pm, ps, h_src)
            cmd, _ = network_engine.repair_pump_command(pm, ps, desired)
            if cmd != ps['is_on']:
                ps['is_on'] = cmd
                ps['seconds_since_transition'] = 0.0
            row.append(1 if cmd else 0)
        sched.append(tuple(row))
        network_engine.run_step_substeps(
            st, snapshot, rain_intersections, bt0, bt1, internal_dt=60.0
        )
    return tuple(sched)


def generate_candidates(init_state, snapshot, rain_intersections, t_now, decision_index, prev_best=None):
    """Sinh tối đa 128 lịch nhị phân khả thi có seed xác định (Spec.md §4.2)."""
    pump_ids = sorted(p['id'] for p in snapshot['pumps'])
    n_pumps = len(pump_ids)
    duration = float(snapshot['config']['duration_seconds'])
    rem = max(0.0, duration - t_now)
    n_blocks = max(1, min(HORIZON_BLOCKS, int((rem + DECISION_INTERVAL_SECONDS - 1e-9) // DECISION_INTERVAL_SECONDS) or 1))
    if n_pumps == 0:
        return [tuple(() for _ in range(n_blocks))], {}

    rng = random.Random(int(snapshot.get('seed', 42)) + int(decision_index))

    all_off = repair_schedule_for_horizon(
        init_state, snapshot, [[0] * n_pumps for _ in range(n_blocks)]
    )
    thresh_sched = build_threshold_schedule(init_state, snapshot, rain_intersections, t_now, n_blocks)
    if prev_best and len(prev_best) >= 1:
        shifted_raw = list(prev_best[1:]) + [prev_best[-1]]
        shifted_raw = shifted_raw[:n_blocks]
        while len(shifted_raw) < n_blocks:
            shifted_raw.append(shifted_raw[-1])
        shifted = repair_schedule_for_horizon(init_state, snapshot, shifted_raw)
    else:
        shifted = thresh_sched

    seen = set()
    candidates = []
    for base in (all_off, thresh_sched, shifted):
        if base not in seen:
            seen.add(base)
            candidates.append(base)

    base_for_mut = shifted
    attempts = 0
    while len(candidates) < MAX_CANDIDATES and attempts < MAX_ATTEMPTS:
        attempts += 1
        use_mutation = (attempts % 2 == 1)
        if use_mutation:
            raw = [
                [1 - bit if rng.random() < 0.1 else bit for bit in row]
                for row in base_for_mut
            ]
        else:
            raw = [
                [1 if rng.random() < 0.5 else 0 for _ in range(n_pumps)]
                for _ in range(n_blocks)
            ]
        rep = repair_schedule_for_horizon(init_state, snapshot, raw)
        if rep not in seen:
            seen.add(rep)
            candidates.append(rep)

    return candidates, {'all_off': all_off, 'threshold': thresh_sched, 'shifted': shifted}


def evaluate_candidate_horizon(
    init_state, snapshot, rain_intersections, t_now, schedule,
    internal_dt=network_engine.DEFAULT_INTERNAL_DT,
):
    """Đánh giá chi phí J của một lịch trên horizon bằng cùng độ phân giải & hàm objective với run thật."""
    nodes_meta = {n['id']: n for n in snapshot['nodes']}
    pumps_meta = {p['id']: p for p in snapshot['pumps']}
    pump_ids = sorted(pumps_meta.keys())
    duration = float(snapshot['config']['duration_seconds'])
    dt_out = float(snapshot['dt_seconds'])
    weights = snapshot['config'].get('objective_weights', {'flood': 100.0, 'energy': 1.0, 'switching': 0.1})

    st = network_engine.clone_state(init_state)
    t_eff_total = 0.0
    total_kwh = 0.0
    switches = 0
    step_flood_records = []

    for b, row in enumerate(schedule):
        bt0 = t_now + b * DECISION_INTERVAL_SECONDS
        bt1 = min(duration, bt0 + DECISION_INTERVAL_SECONDS)
        if bt1 <= bt0:
            break

        for idx, pid in enumerate(pump_ids):
            desired = bool(row[idx])
            ps = st['pumps'][pid]
            cmd, _ = network_engine.repair_pump_command(pumps_meta[pid], ps, desired)
            if cmd != ps['is_on']:
                ps['is_on'] = cmd
                ps['seconds_since_transition'] = 0.0
                switches += 1

        # Tích phân theo từng frame dt_out dùng cùng internal_dt như run thật
        cur = bt0
        while cur < bt1 - 1e-9:
            nxt = min(bt1, cur + dt_out)
            step_s = nxt - cur
            t_eff_total += step_s
            seg_res = network_engine.run_step_substeps(
                st, snapshot, rain_intersections, cur, nxt, internal_dt=internal_dt
            )
            total_kwh += sum(seg_res['pump_energy'].values())
            switches += len(seg_res['dry_stops'])
            step_flood_records.append((
                step_s,
                {nid: max(0.0, st['nodes'][nid]['level_m'] - nm['road_level_m']) for nid, nm in nodes_meta.items()},
            ))
            cur = nxt

    j_val, _ = network_engine.compute_objective(
        step_flood_records, nodes_meta, pumps_meta, t_eff_total, total_kwh, switches, weights
    )
    return j_val


def _percentile(values, pct):
    if not values:
        return 0.0
    s = sorted(values)
    idx = (len(s) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(len(s) - 1, lo + 1)
    frac = idx - lo
    return s[lo] * (1.0 - frac) + s[hi] * frac


def run_strategy(snapshot, strategy=None, ml_ranker=None, should_abort=None):
    """Chạy mô phỏng end-to-end cho chiến lược đã chọn trên snapshot bất biến."""
    strat = strategy or snapshot.get('strategy', 'network_mpc')
    pump_ids = sorted(p['id'] for p in snapshot['pumps'])
    latencies_ms = []
    ml_info = {
        'requested': strat == 'ml_assisted_mpc',
        'used': False,
        'model_id': getattr(ml_ranker, 'model_id', None) if ml_ranker is not None else None,
        'fallback_count': 0,
        'fallback_reasons': [],
    }

    if strat == 'no_pump':
        def controller_fn(t_now, step_dt, state, snap, rain_inter):
            if should_abort is not None and should_abort():
                raise RuntimeError('LEASE_LOST')
            return {}
    elif strat == 'threshold':
        pumps_meta = {p['id']: p for p in snapshot['pumps']}

        def controller_fn(t_now, step_dt, state, snap, rain_inter):
            if should_abort is not None and should_abort():
                raise RuntimeError('LEASE_LOST')
            t_start = time.perf_counter()
            out = {}
            for pid, pm in pumps_meta.items():
                h_src = state['nodes'][pm['source_channel_id']]['level_m']
                out[pid] = network_engine.threshold_desired_state(pm, state['pumps'][pid], h_src)
            latencies_ms.append((time.perf_counter() - t_start) * 1000.0)
            return out

    else:
        # Receding horizon MPC (network_mpc hoặc ml_assisted_mpc)
        cache = {'last_decision_block': -1, 'current_cmd': {pid: False for pid in pump_ids}, 'prev_best': None}

        def controller_fn(t_now, step_dt, state, snap, rain_inter):
            if should_abort is not None and should_abort():
                raise RuntimeError('LEASE_LOST')
            block_idx = int((t_now + 1e-9) // DECISION_INTERVAL_SECONDS)
            if block_idx != cache['last_decision_block']:
                t_start = time.perf_counter()
                candidates, baselines = generate_candidates(
                    state, snap, rain_inter, t_now, block_idx, prev_best=cache['prev_best']
                )

                eval_pool = candidates
                if strat == 'ml_assisted_mpc':
                    if ml_ranker is not None:
                        try:
                            ranked = ml_ranker(state, snap, rain_inter, t_now, candidates)
                            shortlist = list(ranked[:SHORTLIST_TOP_K])
                            for b in baselines.values():
                                if b not in shortlist:
                                    shortlist.append(b)
                            eval_pool = shortlist
                            ml_info['used'] = True
                        except Exception as exc:
                            ml_info['fallback_count'] += 1
                            reason = str(exc) or 'ml_error'
                            if reason not in ml_info['fallback_reasons']:
                                ml_info['fallback_reasons'].append(reason)
                    else:
                        ml_info['fallback_count'] += 1
                        if 'missing_model' not in ml_info['fallback_reasons']:
                            ml_info['fallback_reasons'].append('missing_model')

                best_sched = min(
                    eval_pool,
                    key=lambda sc: (
                        evaluate_candidate_horizon(state, snap, rain_inter, t_now, sc),
                        sc,
                    ),
                )
                cache['prev_best'] = best_sched
                cache['last_decision_block'] = block_idx
                cache['current_cmd'] = {
                    pid: bool(best_sched[0][idx]) for idx, pid in enumerate(pump_ids)
                }
                latencies_ms.append((time.perf_counter() - t_start) * 1000.0)

            return dict(cache['current_cmd'])

    sim_out = network_engine.run_simulation_from_snapshot(snapshot, controller_fn=controller_fn)
    sim_out['metrics']['decision_latency_ms_median'] = round(_percentile(latencies_ms, 50), 3)
    sim_out['metrics']['decision_latency_ms_p95'] = round(_percentile(latencies_ms, 95), 3)
    sim_out['ml'] = ml_info
    return sim_out
