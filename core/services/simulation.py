"""Mo phong what-if: chay kich ban mua/trieu va so sanh cac phuong an vat hanh."""
from datetime import timedelta

from django.utils import timezone

from core.models import DrainageChannel, Pump, Gate, ControlScenario
from core.services import engine


def build_default_rainfall_scenario(hours=24, peak_mm=120.0):
    """Tao kich ban mua mac dinh: dot mua man dan dan giam dan."""
    scenario = []
    for h in range(hours):
        # Dot mua man o gio 3, giam dan dan
        factor = max(0.0, 1.0 - abs(h - 3) / 8.0)
        scenario.append({
            'hours': h,
            'rainfall_mm': round(peak_mm * factor, 1),
            'duration_minutes': 60,
        })
    return scenario


def build_tide_scenario(hours=24, base_m=0.5, amplitude_m=1.3):
    """Tao kich ban trieu: chu ky 12 gi, cao nhat o gio 1 va 13."""
    import math
    scenario = []
    for h in range(hours):
        level = base_m + amplitude_m * math.sin((h - 1) * math.pi / 12)
        scenario.append({'hours': h, 'tide_level_m': round(level, 3)})
    return scenario


def run_simulation(scenario, pump_strategy=None):
    """Chay mo phong tren toan bo mang luoi voi kich ban da cho.

    pump_strategy: danh sach {pump_id, channel_id, action} de ep trang thai may bom.
      - None  -> dung quy tac dieu khien tu dong cua engine
      - []    -> phuong an "khong vận hành bom" (mo bom tat ca)
      - [...] -> phuong an ep trang thai theo danh sach
    """
    channels = engine.topological_sort_channels(list(DrainageChannel.objects.filter(is_active=True)))
    gates_by_channel = {}
    for gate in Gate.objects.filter(is_active=True):
        gates_by_channel.setdefault(gate.channel_id, []).append(gate)

    pumps_by_channel = {}
    for pump in Pump.objects.filter(station__is_active=True):
        pumps_by_channel.setdefault(pump.channel_id, []).append(pump)

    # Che do ep trang thai: chi dung khi pump_strategy khac None
    forced_mode = pump_strategy is not None
    forced = {}
    for item in (pump_strategy or []):
        forced.setdefault(item.get('channel_id'), []).append(item)

    rainfall = scenario.get('rainfall_scenario') or build_default_rainfall_scenario()
    tides = scenario.get('tide_scenario') or build_tide_scenario()

    # Muc nuoc khoi tao: doc tu cam bien neu co, ngam lai day cong
    levels = {}
    for channel in channels:
        reading = channel.readings.first()
        levels[channel.id] = reading.level_m if reading else (channel.invert_level_m or 0.0)

    # Trang thai may bom ban dau
    pump_status = {}
    for pump in Pump.objects.all():
        pump_status[pump.id] = pump.status

    timeline = []
    max_levels = {c.id: levels[c.id] for c in channels}
    total_overflow_steps = 0

    for step in rainfall:
        hours = step.get('hours', 0)
        rainfall_mm = step.get('rainfall_mm', 0.0)
        duration = step.get('duration_minutes', 60)

        tide = 0.0
        for t in tides:
            if t.get('hours') == hours:
                tide = t.get('tide_level_m', 0.0)
                break

        step_result = {'hours': hours, 'rainfall_mm': rainfall_mm, 'tide_level_m': tide,
                       'channels': []}
        downstream_inflows = {}

        for channel in channels:
            pumps = pumps_by_channel.get(channel.id, [])
            gates = gates_by_channel.get(channel.id, [])

            # Ap dung phuong an ep trang thai (neu co)
            override = forced.get(channel.id)
            if forced_mode:
                for pump in pumps:
                    # Mac dinh tat het cac bom, chi bat nhung bom duoc ep
                    pump.status = 'Standby'
                if override:
                    for item in override:
                        pump = next((p for p in pumps if p.id == item.get('pump_id')), None)
                        if pump:
                            pump.status = item.get('action', 'Running')

            result = engine.simulate_channel(
                channel, pumps, gates,
                rainfall_mm=rainfall_mm,
                duration_minutes=duration,
                initial_level_m=levels[channel.id],
                tide_level_m=tide,
                upstream_inflow_m3s=downstream_inflows.get(channel.id, 0.0),
            )
            if channel.downstream_channel_id and result.get('outflow_to_downstream_m3s', 0.0) > 0:
                ds_id = channel.downstream_channel_id
                downstream_inflows[ds_id] = downstream_inflows.get(ds_id, 0.0) + result['outflow_to_downstream_m3s']
            levels[channel.id] = result['level_m']
            max_levels[channel.id] = max(max_levels[channel.id], result['level_m'])
            if result['overflow']:
                total_overflow_steps += 1

            # Tu dong dieu khien may bom theo muc nuoc moi
            if not forced_mode:
                decision = engine.pumping_needed(
                    pumps, result['level_m'], channel.road_level_m or 1.5)
                for name in decision['start']:
                    pump = next((p for p in pumps if p.pump_name == name), None)
                    if pump and pump.status == 'Standby':
                        pump.status = 'Running'
                for name in decision['stop']:
                    pump = next((p for p in pumps if p.pump_name == name), None)
                    if pump and pump.status == 'Running':
                        pump.status = 'Standby'

            step_result['channels'].append({
                'channel_id': channel.id,
                'channel_name': channel.channel_name,
                'level_m': result['level_m'],
                'freeboard_m': result['freeboard_m'],
                'overflow': result['overflow'],
                'running_pumps': [p.pump_name for p in pumps if p.status == 'Running'],
            })

        timeline.append(step_result)

    # Khôi phục trạng thái máy bơm trong bộ nhớ (không ghi vào DB)
    for pump in pumps_by_channel.values():
        for p in pump:
            original = pump_status.get(p.id)
            if original:
                p.status = original

    summary = {
        'max_level_m': {str(cid): round(lv, 3) for cid, lv in max_levels.items()},
        'total_overflow_steps': total_overflow_steps,
        'overflow_channels': [
            ch.channel_name for ch in channels if max_levels[ch.id] >= (ch.road_level_m or 0)
        ],
        'peak_rainfall_mm': max((s.get('rainfall_mm', 0) for s in rainfall), default=0),
        'steps_simulated': len(rainfall),
    }

    return {'timeline': timeline, 'summary': summary}


def create_and_run(scenario_name, description='', rainfall_scenario=None,
                   tide_scenario=None, pump_strategy=None, created_by=None):
    """Tao ControlScenario, chay mo phong va luu ket qua."""
    scenario = ControlScenario.objects.create(
        scenario_name=scenario_name,
        description=description,
        rainfall_scenario=rainfall_scenario or build_default_rainfall_scenario(),
        tide_scenario=tide_scenario or build_tide_scenario(),
        pump_strategy=pump_strategy or [],
        status='Running',
        start_time=timezone.now(),
        created_by=created_by,
    )

    try:
        result = run_simulation(
            {
                'rainfall_scenario': scenario.rainfall_scenario,
                'tide_scenario': scenario.tide_scenario,
            },
            pump_strategy=pump_strategy,
        )
        scenario.result_data = result
        scenario.status = 'Completed'
    except Exception as exc:
        scenario.result_data = {'error': str(exc)}
        scenario.status = 'Failed'

    scenario.end_time = timezone.now()
    scenario.save()
    return scenario
