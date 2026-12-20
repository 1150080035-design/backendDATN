"""Bộ điều khiển tối ưu Model Predictive Control (MPC) cho hệ thống bơm thoát nước.

Sử dụng SciPy (L-BFGS-B) tối ưu hóa tỷ lệ công suất bơm u[t] in [0, 1] trên chân trời
dự báo H bước thời gian dựa trên dự báo mưa và thủy triều, cân bằng giữa:
  1. Giảm thiểu độ sâu ngập & số bước tràn mặt đường
  2. Duy trì khoảng hở an toàn (freeboard)
  3. Tiết kiệm điện năng và giảm đóng/ngắt bơm liên tục
"""
import numpy as np
from scipy.optimize import minimize

from core.models import DrainageChannel, Gate, Pump
from core.services import engine, simulation

ENERGY_KWH_PER_1000M3H = 18.5  # Ước lượng công suất điện tiêu thụ trung bình (kW / 1000 m3/h)


def _channel_state_snapshot(channels):
    """Lấy mực nước khởi tạo hiện tại của từng cống."""
    levels = {}
    for ch in channels:
        reading = ch.readings.first()
        levels[ch.id] = reading.level_m if reading else (ch.invert_level_m or 0.0)
    return levels


def _simulate_single_channel_with_fraction(channel, available_pumps, gates, rainfall_seq,
                                           tide_seq, initial_level, u_seq, dt_seconds=engine.DT_SECONDS):
    """Mô phỏng nhanh một cống theo chuỗi tỷ lệ công suất bơm u_seq[t] in [0, 1]."""
    max_pump_cap = sum(
        (p.capacity_m3h or 0.0) for p in available_pumps if p.status not in ('Fault', 'Maintenance')
    )
    catchment = channel.catchment_area_m2 or 50000.0
    storage_area = channel.storage_area_m2 or 15000.0
    invert = channel.invert_level_m or 0.0
    road_level = channel.road_level_m if channel.road_level_m is not None else 1.5

    level = initial_level
    levels = []
    for t, step in enumerate(rainfall_seq):
        rain_mm = step.get('rainfall_mm', 0.0)
        duration = step.get('duration_minutes', 60)
        tide = tide_seq[t].get('tide_level_m', 0.0) if t < len(tide_seq) else 0.0

        inflow = engine.runoff_from_rainfall(rain_mm, duration, catchment)
        u = float(np.clip(u_seq[t], 0.0, 1.0))
        pumping = engine.pump_flow_m3s(max_pump_cap * u) * engine.PUMP_EFFICIENCY

        discharge = 0.0
        for gate in gates:
            if engine.can_discharge(level, tide, gate):
                discharge += engine.gate_flow_m3s(level - tide, gate.max_flow_m3s or 0.0, True)

        if discharge > inflow + pumping:
            discharge = inflow + pumping

        net_vol = (inflow - pumping - discharge) * dt_seconds
        level = max(invert, level + (net_vol / storage_area if storage_area > 0 else 0.0))
        levels.append(level)
    return levels, road_level


def optimize_channel_schedule(channel, available_pumps, gates, rainfall_seq, tide_seq, initial_level):
    """Tìm chuỗi điều khiển u* tối ưu bằng L-BFGS-B và ánh xạ sang danh sách máy bơm cần bật."""
    horizon = len(rainfall_seq)
    if horizon == 0:
        return [0.0], []

    usable_pumps = sorted(
        [p for p in available_pumps if p.status not in ('Fault', 'Maintenance')],
        key=lambda p: (p.capacity_m3h or 0.0),
        reverse=True,
    )
    if not usable_pumps:
        return [0.0] * horizon, [[] for _ in range(horizon)]

    road_level = channel.road_level_m if channel.road_level_m is not None else 1.5
    safe_level = road_level - 0.15

    def objective(u_vec):
        levels, _ = _simulate_single_channel_with_fraction(
            channel, usable_pumps, gates, rainfall_seq, tide_seq, initial_level, u_vec
        )
        cost = 0.0
        for t, lv in enumerate(levels):
            overflow = max(0.0, lv - road_level)
            freeboard_violation = max(0.0, lv - safe_level)
            cost += 1200.0 * (overflow ** 2) + 60.0 * (freeboard_violation ** 2)
            cost += 0.08 * float(u_vec[t])
            if t > 0:
                cost += 0.4 * float((u_vec[t] - u_vec[t - 1]) ** 2)
        return cost

    u0 = np.full(horizon, 0.35, dtype=float)
    bounds = [(0.0, 1.0)] * horizon
    res = minimize(objective, u0, method='L-BFGS-B', bounds=bounds, options={'maxiter': 60})
    u_opt = np.clip(res.x, 0.0, 1.0)

    total_cap = sum((p.capacity_m3h or 0.0) for p in usable_pumps) or 1.0
    schedule_pumps = []
    for u in u_opt:
        target_cap = u * total_cap
        chosen = []
        acc = 0.0
        if u >= 0.08:
            for p in usable_pumps:
                chosen.append(p)
                acc += (p.capacity_m3h or 0.0)
                if acc >= target_cap:
                    break
        schedule_pumps.append(chosen)

    return [round(float(x), 3) for x in u_opt], schedule_pumps


def run_mpc_simulation(scenario):
    """Chạy mô phỏng mạng lưới với lịch bơm tối ưu từ MPC."""
    channels = engine.topological_sort_channels(list(DrainageChannel.objects.filter(is_active=True)))
    gates_by_channel = {}
    for gate in Gate.objects.filter(is_active=True):
        gates_by_channel.setdefault(gate.channel_id, []).append(gate)

    pumps_by_channel = {}
    for pump in Pump.objects.filter(station__is_active=True):
        pumps_by_channel.setdefault(pump.channel_id, []).append(pump)

    rainfall = scenario.get('rainfall_scenario') or simulation.build_default_rainfall_scenario()
    tides = scenario.get('tide_scenario') or simulation.build_tide_scenario(hours=len(rainfall))

    init_levels = _channel_state_snapshot(channels)
    schedules = {}
    for ch in channels:
        _, sched = optimize_channel_schedule(
            ch,
            pumps_by_channel.get(ch.id, []),
            gates_by_channel.get(ch.id, []),
            rainfall,
            tides,
            init_levels[ch.id],
        )
        schedules[ch.id] = sched

    levels = dict(init_levels)
    max_levels = dict(init_levels)
    timeline = []
    total_overflow_steps = 0
    total_pump_hours = 0
    total_energy_kwh = 0.0
    max_overflow_depth = 0.0

    for t, step in enumerate(rainfall):
        hours = step.get('hours', t)
        rain_mm = step.get('rainfall_mm', 0.0)
        duration = step.get('duration_minutes', 60)
        tide = tides[t].get('tide_level_m', 0.0) if t < len(tides) else 0.0

        downstream_inflows = {}
        step_channels = []
        for ch in channels:
            pumps = pumps_by_channel.get(ch.id, [])
            gates = gates_by_channel.get(ch.id, [])
            chosen_ids = {p.id for p in schedules.get(ch.id, [[]])[t]}

            # Tạm thời thiết lập trạng thái trong bộ nhớ (không lưu DB)
            saved = {p.id: p.status for p in pumps}
            for p in pumps:
                if p.status not in ('Fault', 'Maintenance'):
                    p.status = 'Running' if p.id in chosen_ids else 'Standby'
                    if p.status == 'Running':
                        total_pump_hours += 1
                        total_energy_kwh += ((p.capacity_m3h or 0.0) / 1000.0) * ENERGY_KWH_PER_1000M3H * (duration / 60.0)

            res = engine.simulate_channel(
                ch, pumps, gates,
                rainfall_mm=rain_mm,
                duration_minutes=duration,
                initial_level_m=levels[ch.id],
                tide_level_m=tide,
                upstream_inflow_m3s=downstream_inflows.get(ch.id, 0.0),
            )
            for p in pumps:
                p.status = saved[p.id]

            if ch.downstream_channel_id and res.get('outflow_to_downstream_m3s', 0.0) > 0:
                ds_id = ch.downstream_channel_id
                downstream_inflows[ds_id] = downstream_inflows.get(ds_id, 0.0) + res['outflow_to_downstream_m3s']

            levels[ch.id] = res['level_m']
            max_levels[ch.id] = max(max_levels[ch.id], res['level_m'])
            road = ch.road_level_m if ch.road_level_m is not None else 1.5
            max_overflow_depth = max(max_overflow_depth, max(0.0, res['level_m'] - road))
            if res['overflow']:
                total_overflow_steps += 1

            step_channels.append({
                'channel_id': ch.id,
                'channel_name': ch.channel_name,
                'level_m': res['level_m'],
                'freeboard_m': res['freeboard_m'],
                'overflow': res['overflow'],
                'running_pumps': [p.pump_name for p in schedules.get(ch.id, [[]])[t]],
            })

        timeline.append({'hours': hours, 'rainfall_mm': rain_mm, 'tide_level_m': tide, 'channels': step_channels})

    return {
        'timeline': timeline,
        'summary': {
            'max_level_m': {str(cid): round(lv, 3) for cid, lv in max_levels.items()},
            'max_overflow_depth_m': round(max_overflow_depth, 4),
            'total_overflow_steps': total_overflow_steps,
            'overflow_channels': [
                ch.channel_name for ch in channels if max_levels[ch.id] >= (ch.road_level_m or 0)
            ],
            'pump_hours': total_pump_hours,
            'estimated_energy_kwh': round(total_energy_kwh, 2),
            'steps_simulated': len(rainfall),
        },
    }


def _extract_metrics_from_simulation(sim_result, channels_by_id):
    """Tính các chỉ số định lượng chuẩn từ kết quả mô phỏng của simulation.py."""
    pump_hours = 0
    energy_kwh = 0.0
    max_overflow_depth = 0.0
    pumps_map = {p.pump_name: (p.capacity_m3h or 0.0) for p in Pump.objects.all()}

    for step in sim_result.get('timeline', []):
        for ch_res in step.get('channels', []):
            ch = channels_by_id.get(ch_res['channel_id'])
            road = (ch.road_level_m if ch and ch.road_level_m is not None else 1.5)
            max_overflow_depth = max(max_overflow_depth, max(0.0, ch_res['level_m'] - road))
            for pname in ch_res.get('running_pumps', []):
                pump_hours += 1
                energy_kwh += (pumps_map.get(pname, 0.0) / 1000.0) * ENERGY_KWH_PER_1000M3H

    summary = sim_result.get('summary', {})
    return {
        'total_overflow_steps': summary.get('total_overflow_steps', 0),
        'overflow_channels_count': len(summary.get('overflow_channels', [])),
        'overflow_channels': summary.get('overflow_channels', []),
        'max_overflow_depth_m': round(max_overflow_depth, 4),
        'pump_hours': pump_hours,
        'estimated_energy_kwh': round(energy_kwh, 2),
    }


def compare_strategies(rainfall_scenario=None, tide_scenario=None):
    """Chạy đối chứng 3 phương án: Không bơm vs Rule-based vs MPC Optimizer."""
    rainfall = rainfall_scenario or simulation.build_default_rainfall_scenario()
    tides = tide_scenario or simulation.build_tide_scenario(hours=len(rainfall))
    scenario = {'rainfall_scenario': rainfall, 'tide_scenario': tides}

    channels_by_id = {c.id: c for c in DrainageChannel.objects.filter(is_active=True)}

    no_pump_res = simulation.run_simulation(scenario, pump_strategy=[])
    rule_based_res = simulation.run_simulation(scenario, pump_strategy=None)
    mpc_res = run_mpc_simulation(scenario)

    no_pump_metrics = _extract_metrics_from_simulation(no_pump_res, channels_by_id)
    rule_metrics = _extract_metrics_from_simulation(rule_based_res, channels_by_id)
    mpc_metrics = {
        'total_overflow_steps': mpc_res['summary']['total_overflow_steps'],
        'overflow_channels_count': len(mpc_res['summary']['overflow_channels']),
        'overflow_channels': mpc_res['summary']['overflow_channels'],
        'max_overflow_depth_m': mpc_res['summary']['max_overflow_depth_m'],
        'pump_hours': mpc_res['summary']['pump_hours'],
        'estimated_energy_kwh': mpc_res['summary']['estimated_energy_kwh'],
    }

    base_steps = max(no_pump_metrics['total_overflow_steps'], 1)
    mpc_reduction_pct = round(
        (no_pump_metrics['total_overflow_steps'] - mpc_metrics['total_overflow_steps']) / base_steps * 100.0, 2
    )
    rule_reduction_pct = round(
        (no_pump_metrics['total_overflow_steps'] - rule_metrics['total_overflow_steps']) / base_steps * 100.0, 2
    )

    return {
        'scenario': scenario,
        'strategies': {
            'no_pump': no_pump_metrics,
            'rule_based': {**rule_metrics, 'flood_reduction_vs_baseline_pct': rule_reduction_pct},
            'mpc_optimizer': {**mpc_metrics, 'flood_reduction_vs_baseline_pct': mpc_reduction_pct},
        },
        'timelines': {
            'no_pump': no_pump_res['timeline'],
            'rule_based': rule_based_res['timeline'],
            'mpc_optimizer': mpc_res['timeline'],
        },
    }
