"""Engine thủy văn mạng lưới thuần dữ liệu theo Spec.md §3, §4.3, §9.1, §9.2 & §9.5.

Không dùng ORM, không HTTP, không ghi DB trong vòng lặp.
Mọi chiến lược (no_pump, threshold, network_mpc, ml_assisted_mpc) và mọi adapter
đều gọi cùng engine này.
"""
import math

from core.services import geometry

ENGINE_VERSION = '2.0.0'
MIN_DWELL_SECONDS = 300.0
DEFAULT_INTERNAL_DT = 7.5  # Substep xác định để bảo đảm hội tụ ở mọi dt (30/60/300s)


class BalanceError(Exception):
    """Lỗi vượt ngưỡng bảo toàn nước."""

    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


def interpolate_tide(tide_series, t_seconds):
    """Nội suy tuyến tính mực triều tại thời điểm t_seconds; giữ giá trị đầu/cuối ngoài miền."""
    if not tide_series:
        return 0.0
    if t_seconds <= tide_series[0]['time_seconds']:
        return float(tide_series[0]['level_m'])
    if t_seconds >= tide_series[-1]['time_seconds']:
        return float(tide_series[-1]['level_m'])
    for i in range(len(tide_series) - 1):
        t0, l0 = float(tide_series[i]['time_seconds']), float(tide_series[i]['level_m'])
        t1, l1 = float(tide_series[i + 1]['time_seconds']), float(tide_series[i + 1]['level_m'])
        if t0 <= t_seconds <= t1:
            if t1 == t0:
                return l0
            alpha = (t_seconds - t0) / (t1 - t0)
            return l0 + alpha * (l1 - l0)
    return float(tide_series[-1]['level_m'])


def precompute_rain_intersections(snapshot):
    """Tính sẵn diện tích giao (m²) giữa từng vùng mưa (đa giác 256 cạnh) và lưu vực từng cống."""
    nodes = snapshot['nodes']
    rain_events = snapshot['config'].get('rain_events', [])
    node_polys = {}
    for n in nodes:
        ring = n.get('catchment_boundary') or []
        if ring:
            node_polys[n['id']] = geometry.to_metric_polygon(ring)
        else:
            node_polys[n['id']] = None

    matrix = []
    for ev in rain_events:
        circle_m = geometry.circle_to_polygon_256(ev['latitude'], ev['longitude'], ev['radius_m'])
        row = {}
        for n in nodes:
            poly_m = node_polys[n['id']]
            if poly_m is not None:
                inter = poly_m.intersection(circle_m)
                row[n['id']] = float(inter.area) if not inter.is_empty else 0.0
            else:
                row[n['id']] = 0.0
        matrix.append(row)
    return matrix


def apply_pump_event(pump_state, availability, switch_counts):
    """Áp dụng một sự kiện Fault/Maintenance/Available lên trạng thái bơm (Spec.md §9.2)."""
    pid = pump_state['pump_id']
    if not pump_state.get('station_active', True) and availability == 'Available':
        return
    pump_state['availability'] = availability
    if availability in ('Fault', 'Maintenance'):
        if pump_state['is_on']:
            pump_state['is_on'] = False
            pump_state['seconds_since_transition'] = 0.0
            switch_counts[pid] = switch_counts.get(pid, 0) + 1
    # Available chỉ khôi phục khả dụng, không tự bật và giữ nguyên timer


def repair_pump_command(pump_meta, pump_state, desired_on):
    """Sửa lệnh điều khiển theo availability và thời gian bật/tắt tối thiểu 300s."""
    if not pump_meta.get('station_active', True) or pump_state['availability'] != 'Available':
        return False, pump_state['availability'].lower() if pump_state['availability'] != 'Available' else 'maintenance'

    is_on = pump_state['is_on']
    timer = pump_state['seconds_since_transition']
    if desired_on == is_on:
        return is_on, 'controller'
    if timer < MIN_DWELL_SECONDS:
        return is_on, 'min_dwell'
    return desired_on, 'controller'


def threshold_desired_state(pump_meta, pump_state, node_level_m):
    """Chiến lược hysteresis threshold: bật khi H >= start, tắt khi H <= stop."""
    if not pump_meta.get('station_active', True) or pump_state['availability'] != 'Available':
        return False
    if pump_state['is_on']:
        return False if node_level_m <= pump_meta['stop_level_m'] else True
    return True if node_level_m >= pump_meta['start_level_m'] else False


def _ledger_tolerance(initial_s, runoff_s, ext_out_s, final_s):
    return max(1e-6, 1e-9 * (initial_s + runoff_s + ext_out_s + final_s))


def run_step_substeps(
    state,
    snapshot,
    rain_intersections,
    t_start,
    t_end,
    pump_reasons=None,
    internal_dt=DEFAULT_INTERNAL_DT,
):
    """Tích phân một đoạn [t_start, t_end] không chứa sự kiện ngắt, dùng substep xác định.

    Trả về dict tổng hợp của đoạn: transfers, pump_runtime, pump_energy, balance.
    """
    seg_total = t_end - t_start
    if seg_total <= 0:
        return {
            'transfers': {},
            'pump_runtime': {p['id']: 0.0 for p in snapshot['pumps']},
            'pump_energy': {p['id']: 0.0 for p in snapshot['pumps']},
            'dry_stops': [],
            'balance': {
                'initial_storage_m3': sum(n['volume_m3'] for n in state['nodes'].values()),
                'rainfall_runoff_m3': 0.0,
                'internal_transfer_m3': 0.0,
                'external_outflow_m3': 0.0,
                'final_storage_m3': sum(n['volume_m3'] for n in state['nodes'].values()),
                'error_m3': 0.0,
            },
        }

    n_sub = max(1, int(math.ceil(seg_total / internal_dt))) if internal_dt > 0 else 1
    sub_dt = seg_total / n_sub

    nodes_meta = {n['id']: n for n in snapshot['nodes']}
    pumps_meta = {p['id']: p for p in snapshot['pumps']}
    gates_meta = snapshot['gates']
    rain_events = snapshot['config'].get('rain_events', [])
    tide_series = snapshot['config'].get('tide_series', [])

    initial_storage_seg = sum(n['volume_m3'] for n in state['nodes'].values())
    total_runoff_seg = 0.0
    total_internal_seg = 0.0
    total_external_seg = 0.0
    max_substep_err = 0.0
    transfers_acc = {}
    pump_runtime_acc = {pid: 0.0 for pid in pumps_meta}
    pump_energy_acc = {pid: 0.0 for pid in pumps_meta}
    dry_stops = []

    for s_idx in range(n_sub):
        sub_dry_stops = set()
        st0 = t_start + s_idx * sub_dt
        st1 = st0 + sub_dt
        t_mid = 0.5 * (st0 + st1)
        tide_h = interpolate_tide(tide_series, t_mid)

        # 1. Lấy H, V đầu substep
        h_start = {nid: state['nodes'][nid]['level_m'] for nid in nodes_meta}
        v_start = {nid: state['nodes'][nid]['volume_m3'] for nid in nodes_meta}
        sub_initial_s = sum(v_start.values())

        # 2. Tính mưa vào trong substep [st0, st1]
        runoff_vol = {nid: 0.0 for nid in nodes_meta}
        for ev_idx, ev in enumerate(rain_events):
            ev_s = ev['start_seconds']
            ev_e = ev_s + ev['duration_seconds']
            eff_s = max(st0, ev_s)
            eff_e = min(st1, ev_e)
            if eff_e > eff_s:
                eff_dt = eff_e - eff_s
                inter_map = rain_intersections[ev_idx]
                for nid, nm in nodes_meta.items():
                    area = inter_map.get(nid, 0.0)
                    if area > 0 and ev['intensity_mm_h'] > 0:
                        runoff_vol[nid] += (
                            (ev['intensity_mm_h'] / 1000.0)
                            * area
                            * nm['runoff_coefficient']
                            * (eff_dt / 3600.0)
                        )

        # 3. Tính yêu cầu dòng ra từng cạnh từ state đầu bước
        outgoing_edges = {nid: [] for nid in nodes_meta}

        # 3a. Tự chảy (gravity)
        for nid, nm in nodes_meta.items():
            ds_id = nm.get('downstream_channel_id')
            if ds_id is not None and nm['capacity_m3s'] > 0 and nm['conductance_m2s'] > 0:
                dh = max(h_start[nid] - h_start[ds_id], 0.0)
                q = min(nm['capacity_m3s'], nm['conductance_m2s'] * dh)
                if q > 0:
                    outgoing_edges[nid].append({
                        'key': ('gravity', nid, nid, ds_id, 'Channel'),
                        'vol': q * sub_dt,
                        'internal': True,
                        'dest': ds_id,
                    })

        # 3b. Cửa xả ra ngoài (gate)
        for g in gates_meta:
            if not g.get('is_active', True):
                continue
            src = g['source_channel_id']
            hs = h_start[src]
            if hs > tide_h and hs >= g['open_threshold_m']:
                q = min(g['max_flow_m3s'], g['conductance_m2s'] * max(hs - tide_h, 0.0))
                if q > 0:
                    outgoing_edges[src].append({
                        'key': ('gate', g['id'], src, None, 'External'),
                        'vol': q * sub_dt,
                        'internal': False,
                        'dest': None,
                    })

        # 3c. Máy bơm
        for pid, pm in pumps_meta.items():
            ps = state['pumps'][pid]
            if ps['is_on'] and ps['availability'] == 'Available' and pm['capacity_m3h'] > 0:
                q = pm['capacity_m3h'] / 3600.0
                src = pm['source_channel_id']
                is_int = pm['destination_type'] == 'Channel'
                dest = pm['destination_channel_id'] if is_int else None
                outgoing_edges[src].append({
                    'key': ('pump', pid, src, dest, pm['destination_type']),
                    'vol': q * sub_dt,
                    'rated_flow': q,
                    'pump_id': pid,
                    'internal': is_int,
                    'dest': dest,
                })

        # 4. Cạnh tranh nước tại nguồn (không gồm nước nội bộ mới đến)
        inflow_int = {nid: 0.0 for nid in nodes_meta}
        out_int = {nid: 0.0 for nid in nodes_meta}
        out_ext = {nid: 0.0 for nid in nodes_meta}

        for nid in nodes_meta:
            edges = outgoing_edges[nid]
            avail = v_start[nid] + runoff_vol[nid]
            req_total = sum(e['vol'] for e in edges)
            scale = 1.0
            if req_total > avail and req_total > 0:
                scale = max(0.0, avail / req_total)

            for e in edges:
                actual_vol = e['vol'] * scale
                if e['internal']:
                    out_int[nid] += actual_vol
                    inflow_int[e['dest']] += actual_vol
                    total_internal_seg += actual_vol
                else:
                    out_ext[nid] += actual_vol
                    total_external_seg += actual_vol

                k = e['key']
                transfers_acc[k] = transfers_acc.get(k, 0.0) + actual_vol

                if e['key'][0] == 'pump':
                    pid = e['pump_id']
                    pm = pumps_meta[pid]
                    ps = state['pumps'][pid]
                    rated_q = e['rated_flow']
                    actual_rt = (actual_vol / rated_q) if rated_q > 0 else 0.0
                    actual_rt = min(sub_dt, max(0.0, actual_rt))
                    pump_runtime_acc[pid] += actual_rt
                    pump_energy_acc[pid] += pm['power_kw'] * (actual_rt / 3600.0)
                    if scale < 1.0 - 1e-12:
                        if ps['is_on']:
                            ps['is_on'] = False
                            # Bơm dừng sau actual_rt giây trong substep -> đã tắt được (sub_dt - actual_rt) giây
                            ps['seconds_since_transition'] = max(0.0, sub_dt - actual_rt)
                            dry_stops.append(pid)
                            sub_dry_stops.add(pid)
                            if pump_reasons is not None:
                                pump_reasons[pid] = 'dry_source'
                    else:
                        ps['seconds_since_transition'] += sub_dt

        # Cộng timer cho các bơm không chạy trong substep này
        for pid, ps in state['pumps'].items():
            if pid in sub_dry_stops:
                continue
            if not (ps['is_on'] and ps['availability'] == 'Available' and pumps_meta[pid]['capacity_m3h'] > 0):
                ps['seconds_since_transition'] += sub_dt

        # 5. Cập nhật đồng bộ tất cả node
        sub_runoff = 0.0
        sub_ext = 0.0
        for nid, nm in nodes_meta.items():
            sub_runoff += runoff_vol[nid]
            sub_ext += out_ext[nid]
            total_runoff_seg += runoff_vol[nid]
            v_new = v_start[nid] + runoff_vol[nid] - out_int[nid] - out_ext[nid] + inflow_int[nid]
            if v_new < 0.0 and v_new > -1e-12:
                v_new = 0.0
            if v_new < -1e-9:
                raise BalanceError(f'Âm thể tích tại cống {nid}', {'channel_id': nid, 'volume_m3': v_new})
            v_new = max(0.0, v_new)
            h_new = nm['invert_level_m'] + v_new / nm['storage_area_m2']
            state['nodes'][nid]['volume_m3'] = v_new
            state['nodes'][nid]['level_m'] = h_new

        sub_final_s = sum(n['volume_m3'] for n in state['nodes'].values())
        sub_err = (sub_initial_s + sub_runoff - sub_ext) - sub_final_s
        sub_tol = _ledger_tolerance(sub_initial_s, sub_runoff, sub_ext, sub_final_s)
        max_substep_err = max(max_substep_err, abs(sub_err))
        if abs(sub_err) > sub_tol:
            raise BalanceError(
                f'Sai số cân bằng nước substep vượt ngưỡng: {sub_err:.6e} > {sub_tol:.6e}',
                {'error_m3': sub_err, 'tolerance_m3': sub_tol, 't_start': st0, 't_end': st1},
            )

    final_storage_seg = sum(n['volume_m3'] for n in state['nodes'].values())
    balance_err = (initial_storage_seg + total_runoff_seg - total_external_seg) - final_storage_seg
    tol = _ledger_tolerance(initial_storage_seg, total_runoff_seg, total_external_seg, final_storage_seg)
    if abs(balance_err) > tol:
        raise BalanceError(
            f'Sai số cân bằng nước vượt ngưỡng: {balance_err:.6e} > {tol:.6e}',
            {'error_m3': balance_err, 'tolerance_m3': tol, 't_start': t_start, 't_end': t_end},
        )

    return {
        'transfers': transfers_acc,
        'pump_runtime': pump_runtime_acc,
        'pump_energy': pump_energy_acc,
        'dry_stops': dry_stops,
        'max_substep_balance_error_m3': max_substep_err,
        'balance': {
            'initial_storage_m3': initial_storage_seg,
            'rainfall_runoff_m3': total_runoff_seg,
            'internal_transfer_m3': total_internal_seg,
            'external_outflow_m3': total_external_seg,
            'final_storage_m3': final_storage_seg,
            'error_m3': balance_err,
        },
    }


def make_initial_state(snapshot):
    """Tạo state làm việc thuần dict từ snapshot['initial_state']."""
    pumps_meta = {p['id']: p for p in snapshot['pumps']}
    nodes = {}
    for ns in snapshot['initial_state']['nodes']:
        nodes[ns['channel_id']] = {
            'channel_id': ns['channel_id'],
            'volume_m3': float(ns['volume_m3']),
            'level_m': float(ns['level_m']),
        }
    pumps = {}
    for ps in snapshot['initial_state']['pumps']:
        pid = ps['pump_id']
        pumps[pid] = {
            'pump_id': pid,
            'availability': ps['availability'],
            'is_on': bool(ps['is_on']),
            'seconds_since_transition': float(ps['seconds_since_transition']),
            'station_active': bool(pumps_meta[pid].get('station_active', True)),
        }
    return {'nodes': nodes, 'pumps': pumps}


def clone_state(state):
    return {
        'nodes': {k: dict(v) for k, v in state['nodes'].items()},
        'pumps': {k: dict(v) for k, v in state['pumps'].items()},
    }


def compute_objective(
    step_flood_records,
    nodes_meta,
    pumps_meta,
    duration_s,
    total_energy_kwh,
    switch_count,
    weights,
    available_pump_ids=None,
):
    """Hàm objective J = w_F*F + w_E*E + w_S*S dùng chung cho cả Run và Planner/ML (Spec.md §4.3).

    step_flood_records: list tuple (step_seconds, {channel_id: flood_depth_m})
    """
    a_total = sum(n['storage_area_m2'] for n in nodes_meta.values()) or 1.0
    t_eff = max(float(duration_s), 1e-9)
    f_term = 0.0
    for s_dt, depths_map in step_flood_records:
        for cid, fd in depths_map.items():
            area = nodes_meta[cid]['storage_area_m2']
            f_term += area * (fd ** 2) * s_dt
    f_norm = f_term / (a_total * 1.0 * t_eff)

    if available_pump_ids is None:
        avail_pumps = [p for p in pumps_meta.values() if p.get('station_active', True)]
    else:
        avail_set = set(available_pump_ids)
        avail_pumps = [p for pid, p in pumps_meta.items() if pid in avail_set and p.get('station_active', True)]

    avail_power = sum(p['power_kw'] for p in avail_pumps)
    e_ref = max(avail_power * (t_eff / 3600.0), 1e-9)
    e_norm = total_energy_kwh / e_ref

    n_blocks = max(1.0, t_eff / 300.0)
    s_ref = max(1.0, len(avail_pumps) * n_blocks)
    s_norm = switch_count / s_ref

    objective = (
        weights.get('flood', 100.0) * f_norm
        + weights.get('energy', 1.0) * e_norm
        + weights.get('switching', 0.1) * s_norm
    )
    return objective, {'F': f_norm, 'E': e_norm, 'S': s_norm}


def run_simulation_from_snapshot(snapshot, controller_fn=None, internal_dt=DEFAULT_INTERNAL_DT):
    """Chạy toàn bộ mô phỏng theo Spec.md §3.2, §9.1 & §9.2 từ snapshot bất biến.

    controller_fn(t_now, step_dt, state, snapshot, rain_intersections) -> dict {pump_id: bool}
    Nếu controller_fn là None, chạy theo fixed_schedule hoặc no_pump.
    """
    cfg = snapshot['config']
    duration = float(cfg['duration_seconds'])
    dt_out = float(snapshot['dt_seconds'])
    nodes_meta = {n['id']: n for n in snapshot['nodes']}
    pumps_meta = {p['id']: p for p in snapshot['pumps']}
    rain_intersections = precompute_rain_intersections(snapshot)
    pump_events = sorted(cfg.get('pump_events', []), key=lambda e: (e['time_seconds'], e['pump_id']))

    state = make_initial_state(snapshot)
    switch_count = 0
    pump_switch_counts = {pid: 0 for pid in pumps_meta}
    total_energy_kwh = 0.0
    total_runtime_s = 0.0
    total_external_outflow_m3 = 0.0
    max_abs_balance_error_m3 = 0.0

    # Xử lý sự kiện ở t=0 trước frame đầu
    ev_idx = 0
    events_at_0 = []
    while ev_idx < len(pump_events) and pump_events[ev_idx]['time_seconds'] <= 0.0:
        ev = pump_events[ev_idx]
        apply_pump_event(state['pumps'][ev['pump_id']], ev['availability'], pump_switch_counts)
        events_at_0.append(ev)
        ev_idx += 1

    def _node_frame(nid):
        nm = nodes_meta[nid]
        ns = state['nodes'][nid]
        fd = max(0.0, ns['level_m'] - nm['road_level_m'])
        return {
            'channel_id': nid,
            'volume_m3': ns['volume_m3'],
            'level_m': ns['level_m'],
            'flood_depth_m': fd,
            'excess_volume_m3': nm['storage_area_m2'] * fd,
        }

    def _pump_frame(pid, runtime_s=0.0, energy_kwh=0.0, reason='controller'):
        ps = state['pumps'][pid]
        return {
            'pump_id': pid,
            'availability': ps['availability'],
            'is_on': ps['is_on'],
            'seconds_since_transition': ps['seconds_since_transition'],
            'actual_runtime_seconds': runtime_s,
            'energy_kwh': energy_kwh,
            'reason': reason,
        }

    init_total_v = sum(n['volume_m3'] for n in state['nodes'].values())
    frames = [{
        'time_seconds': 0.0,
        'step_seconds': 0.0,
        'nodes': [_node_frame(nid) for nid in sorted(nodes_meta)],
        'transfers': [],
        'pumps': [_pump_frame(pid) for pid in sorted(pumps_meta)],
        'events': events_at_0,
        'balance': {
            'initial_storage_m3': init_total_v,
            'rainfall_runoff_m3': 0.0,
            'internal_transfer_m3': 0.0,
            'external_outflow_m3': 0.0,
            'final_storage_m3': init_total_v,
            'error_m3': 0.0,
        },
    }]

    # Tracking metrics toàn run
    max_flood_depth_m = max(
        (max(0.0, state['nodes'][nid]['level_m'] - nodes_meta[nid]['road_level_m']) for nid in nodes_meta),
        default=0.0,
    )
    peak_excess_volume_m3 = sum(
        nodes_meta[nid]['storage_area_m2'] * max(0.0, state['nodes'][nid]['level_m'] - nodes_meta[nid]['road_level_m'])
        for nid in nodes_meta
    )
    flooded_seconds_per_node = {nid: 0.0 for nid in nodes_meta}

    # Tạo lưới mốc thời gian xuất [0, ..., duration]
    out_times = []
    cur = 0.0
    while cur < duration - 1e-9:
        nxt = min(duration, cur + dt_out)
        out_times.append((cur, nxt))
        cur = nxt

    for t0, t1 in out_times:
        step_dt = t1 - t0
        pump_reasons = {pid: 'controller' for pid in pumps_meta}

        # Lựa chọn điều khiển ở đầu bước
        desired_map = controller_fn(t0, step_dt, state, snapshot, rain_intersections) if controller_fn else {}
        for pid, pm in pumps_meta.items():
            ps = state['pumps'][pid]
            if ps['availability'] != 'Available':
                pump_reasons[pid] = ps['availability'].lower()
                continue
            desired = bool(desired_map.get(pid, False))
            repaired, reason = repair_pump_command(pm, ps, desired)
            pump_reasons[pid] = reason
            if repaired != ps['is_on']:
                ps['is_on'] = repaired
                ps['seconds_since_transition'] = 0.0
                switch_count += 1
                pump_switch_counts[pid] += 1

        # Tìm các sự kiện pump_event rơi vào (t0, t1]
        sub_points = [t0]
        step_events = []
        while ev_idx < len(pump_events) and pump_events[ev_idx]['time_seconds'] <= t1 + 1e-9:
            ev = pump_events[ev_idx]
            if ev['time_seconds'] > t0 + 1e-9:
                sub_points.append(float(ev['time_seconds']))
            step_events.append(ev)
            ev_idx += 1
        if sub_points[-1] < t1 - 1e-9:
            sub_points.append(t1)
        sub_points = sorted(set(sub_points))

        # Chạy từng đoạn con; áp dụng sự kiện đúng thời điểm xảy ra
        frame_init_s = sum(n['volume_m3'] for n in state['nodes'].values())
        frame_runoff = 0.0
        frame_int = 0.0
        frame_ext = 0.0
        frame_transfers = {}
        frame_runtime = {pid: 0.0 for pid in pumps_meta}
        frame_energy = {pid: 0.0 for pid in pumps_meta}
        frame_events_applied = []

        for k in range(len(sub_points) - 1):
            sa, sb = sub_points[k], sub_points[k + 1]
            seg_res = run_step_substeps(
                state, snapshot, rain_intersections, sa, sb,
                pump_reasons=pump_reasons, internal_dt=internal_dt,
            )
            frame_runoff += seg_res['balance']['rainfall_runoff_m3']
            frame_int += seg_res['balance']['internal_transfer_m3']
            frame_ext += seg_res['balance']['external_outflow_m3']
            for tk, tv in seg_res['transfers'].items():
                frame_transfers[tk] = frame_transfers.get(tk, 0.0) + tv
            for pid in pumps_meta:
                frame_runtime[pid] += seg_res['pump_runtime'][pid]
                frame_energy[pid] += seg_res['pump_energy'][pid]
            for ds_pid in seg_res['dry_stops']:
                switch_count += 1
                pump_switch_counts[ds_pid] += 1

            # Áp dụng sự kiện ở đúng mốc sb
            for ev in step_events:
                if abs(ev['time_seconds'] - sb) <= 1e-9:
                    before_on = state['pumps'][ev['pump_id']]['is_on']
                    apply_pump_event(state['pumps'][ev['pump_id']], ev['availability'], pump_switch_counts)
                    if before_on and ev['availability'] in ('Fault', 'Maintenance'):
                        switch_count += 1
                        pump_reasons[ev['pump_id']] = ev['availability'].lower()
                    frame_events_applied.append(ev)

        frame_final_s = sum(n['volume_m3'] for n in state['nodes'].values())
        frame_err = (frame_init_s + frame_runoff - frame_ext) - frame_final_s
        max_abs_balance_error_m3 = max(max_abs_balance_error_m3, abs(frame_err))

        total_external_outflow_m3 += frame_ext
        total_energy_kwh += sum(frame_energy.values())
        total_runtime_s += sum(frame_runtime.values())

        # Metrics ngập ở cuối frame
        step_excess = 0.0
        for nid, nm in nodes_meta.items():
            fd = max(0.0, state['nodes'][nid]['level_m'] - nm['road_level_m'])
            max_flood_depth_m = max(max_flood_depth_m, fd)
            step_excess += nm['storage_area_m2'] * fd
            if fd > 0:
                flooded_seconds_per_node[nid] += step_dt
        peak_excess_volume_m3 = max(peak_excess_volume_m3, step_excess)

        transfers_list = [
            {
                'edge_type': tk[0],
                'edge_id': tk[1],
                'source_channel_id': tk[2],
                'destination_channel_id': tk[3],
                'destination_type': tk[4],
                'volume_m3': vol,
                'flow_m3s': vol / step_dt if step_dt > 0 else 0.0,
            }
            for tk, vol in sorted(frame_transfers.items())
            if vol > 0
        ]

        frames.append({
            'time_seconds': t1,
            'step_seconds': step_dt,
            'nodes': [_node_frame(nid) for nid in sorted(nodes_meta)],
            'transfers': transfers_list,
            'pumps': [
                _pump_frame(pid, frame_runtime[pid], frame_energy[pid], pump_reasons[pid])
                for pid in sorted(pumps_meta)
            ],
            'events': frame_events_applied,
            'balance': {
                'initial_storage_m3': frame_init_s,
                'rainfall_runoff_m3': frame_runoff,
                'internal_transfer_m3': frame_int,
                'external_outflow_m3': frame_ext,
                'final_storage_m3': frame_final_s,
                'error_m3': frame_err,
            },
        })

    # Tính objective J chuẩn hóa theo hàm dùng chung Spec.md §4.3
    weights = cfg.get('objective_weights', {'flood': 100.0, 'energy': 1.0, 'switching': 0.1})
    step_flood_records = [
        (fr['step_seconds'], {nf['channel_id']: nf['flood_depth_m'] for nf in fr['nodes']})
        for fr in frames[1:]
    ]
    objective, obj_comp = compute_objective(
        step_flood_records, nodes_meta, pumps_meta, duration, total_energy_kwh, switch_count, weights
    )

    metrics = {
        'max_flood_depth_m': max_flood_depth_m,
        'flooded_channel_minutes': sum(v / 60.0 for v in flooded_seconds_per_node.values()),
        'flooded_minutes_by_node': {str(k): v / 60.0 for k, v in flooded_seconds_per_node.items()},
        'peak_excess_volume_m3': peak_excess_volume_m3,
        'external_outflow_m3': total_external_outflow_m3,
        'energy_kwh': total_energy_kwh,
        'pump_hours': total_runtime_s / 3600.0,
        'switch_count': switch_count,
        'objective': objective,
        'objective_components': obj_comp,
        'max_abs_balance_error_m3': max_abs_balance_error_m3,
        'internal_dt_seconds': internal_dt,
    }

    return {'frames': frames, 'metrics': metrics}
