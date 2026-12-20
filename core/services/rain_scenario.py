"""Mo phong con mua do nguoi dung tha len ban do.

Kich ban su dung:
  1. Nguoi van hanh bam icon "hat mua" tren bang do.
  2. Con tro chuot di chuyen -> hien thi vong tron bao phu mot khu vuc.
  3. Click -> tao mot RainEvent (mua to tai vi tri do, ban kinh R).
  4. Backend mo phong luu thuy vanh tren TOAN BO mang luoi, voi luong mua
     khac nhau theo khoang cach den tam bao mua (mua giam dan ra ngoai).
  5. Tra ve muc nuoc du kien sau kich ban cho tung cung + khu vuc,
     kem thong tin may bom nao se tu dong bat khi muc nuoc cham nguong.

Vai tro khac biet so voi simulation.py co san:
  - Mua co phan bo khong gian (ban kinh), khong ap dung deu ca mang luoi.
  - ``rainfall_mm`` duoc hieu la CUONG DO (mm/h) cua con mua, khong phai
    tong luong mua. Moi buoc thoi gian, luong mua roi luong vao cong duoc
    tinh lai tu cuong do do.
  - Dung nguong % dung tich cong da tinh san cho tung cung (pump_threshold_pct).
  - Tra kem bang "du doan muc nuoc" cho giao dien hien thi ngay tren ban do.
"""
import math

from django.utils import timezone

from core.models import (
    DrainageChannel, DrainageZone, Gate, Pump, RainEvent,
    WaterLevelReading, ControlDecision,
)
from core.services import engine, zoning

# So buoc thoi gian mo phong
DEFAULT_STEPS = 12
DEFAULT_DT_SECONDS = 300.0     # 5 phut / buoc

# Khoang cach an toan toi thieu (m) giua muc nguong bat bom va mat duong
MIN_START_HEAD_M = 0.80


def _pump_threshold_m(channel):
    """Muc nuoc nguong bat bom cua cung (m)."""
    if channel.pump_threshold_m:
        return channel.pump_threshold_m
    pct = channel.pump_threshold_pct or 40.0
    return zoning.pct_to_level(channel, pct)


def _initial_level(channel):
    """Muc nuoc khoi tao cua cung (m)."""
    reading = channel.readings.first()
    if reading:
        return reading.level_m
    invert = channel.invert_level_m or 0.0
    road = channel.road_level_m if channel.road_level_m is not None else 1.5
    # Mac dinh: muc nuoc thap (25% chieu cao cong) - trang thai khoi dau
    return invert + (road - invert) * 0.25


def simulate_rain_event(event, steps=DEFAULT_STEPS, dt_seconds=DEFAULT_DT_SECONDS,
                        tide_level_m=0.0, apply=False):
    """Mo phong con mua va tra ve du doan muc nuoc cho tung cung.

    Args:
        event: RainEvent da duoc tao
        steps: so buoc thoi gian
        dt_seconds: buoc thoi gian (giay)
        tide_level_m: muc trieu
        apply: True -> ghi muc nuoc moi vao DB va cap nhat trang thai bom

    Returns:
        dict {channels: [...], zones: [...], timeline: [...], summary: {...}}
    """
    channels = list(
        DrainageChannel.objects.filter(is_active=True).select_related('zone')
        .prefetch_related('pumps__station', 'gates'))

    # So buoc thoi gian: bao dam tong thoi luong cua con mua duoc mo phong.
    # Buoc thoi gian co dinh 5 phut; tong so buoc = thoi luong / 5 phut.
    if not steps:
        steps = max(1, int(round(event.duration_minutes * 60.0 / dt_seconds)))

    # Muc nuoc khoi tao
    levels = {ch.id: _initial_level(ch) for ch in channels}

    # Trang thai bom ban dau (de khoi phuc neu khong apply)
    original_status = {p.id: p.status for p in Pump.objects.all()}

    peak_levels = dict(levels)
    peak_pct = {}
    timeline = []
    running_count = 0
    overflow_count = 0

    for step in range(steps):
        # Cuong do mua giam dan theo thoi gian: cao nhat o buoc dau
        decay = 1.0 if step == 0 else max(0.0, 1.0 - step / (steps * 0.8))
        intensity_mm_h = event.rainfall_mm * decay

        # Luong mua roi trong 1 buoc (mm)
        rain_step_mm = intensity_mm_h * (dt_seconds / 3600.0)

        step_result = {
            'step': step,
            'minutes': round(step * dt_seconds / 60.0),
            'intensity_mm_h': round(intensity_mm_h, 1),
            'rainfall_mm': round(rain_step_mm, 2),
            'channels': [],
        }

        for ch in channels:
            pumps = [p for p in ch.pumps.all() if p.station is None or p.station.is_active]
            gates = list(ch.gates.all())

            # He so pho mua theo khoang cach den tam bao mua
            dist = zoning.haversine_m(ch.latitude, ch.longitude,
                                      event.center_latitude, event.center_longitude)
            reach = zoning.rainfall_reach_factor(dist, event.radius_m)
            rain_local = rain_step_mm * reach

            # Luong vao ke cua cong trong buoc nay
            catchment = ch.catchment_area_m2 or 20000.0
            volume_in = (rain_local / 1000.0) * catchment * engine.RAINFALL_RUNOFF_COEFF
            inflow = volume_in / dt_seconds if dt_seconds > 0 else 0.0

            # Luong bom dang chay
            pumping = 0.0
            for p in pumps:
                if p.status == 'Running':
                    pumping += (p.capacity_m3h / 3600.0) * engine.PUMP_EFFICIENCY

            # Luong xa qua van (bi chan khi trieu cao)
            discharge = 0.0
            for g in gates:
                if engine.can_discharge(levels[ch.id], tide_level_m, g):
                    head = levels[ch.id] - tide_level_m
                    discharge += engine.gate_flow_m3s(head, g.max_flow_m3s or 0.0, True)
            # Khong xa duoc nhieu hon muc nuoc dang co
            discharge = min(discharge, inflow + pumping)

            # Cap nhat muc nuoc
            storage = ch.storage_area_m2 or 5000.0
            net_volume = (inflow - pumping - discharge) * dt_seconds
            new_level = levels[ch.id] + (net_volume / storage if storage > 0 else 0.0)
            new_level = max(new_level, ch.invert_level_m or 0.0)
            levels[ch.id] = new_level

            peak_levels[ch.id] = max(peak_levels[ch.id], new_level)

            # --- TU DONG DIEU KHIEN MAY BOM theo nguong % da tinh san ---
            threshold = _pump_threshold_m(ch)
            road = ch.road_level_m if ch.road_level_m is not None else 1.5
            for p in pumps:
                if p.status in ('Fault', 'Maintenance'):
                    continue
                if p.status == 'Running':
                    # Dung khi muc nuoc xuong duoi nguong - hysteresis 0.25 m
                    if new_level <= threshold - 0.25:
                        p.status = 'Standby'
                else:
                    # Bat khi muc nuoc cham nguong (nguong da duoc tinh de
                    # luon nho hon mat duong it nhat MIN_START_HEAD_M)
                    if new_level >= threshold and new_level < road:
                        p.status = 'Running'

            pct = zoning.level_to_pct(ch, new_level)
            if ch.id not in peak_pct or pct > peak_pct[ch.id]:
                peak_pct[ch.id] = pct

            running_now = [p.pump_name for p in pumps if p.status == 'Running']

            step_result['channels'].append({
                'channel_id': ch.id,
                'zone_code': ch.zone.zone_code if ch.zone else None,
                'zone_name': ch.zone.zone_name if ch.zone else None,
                'level_m': round(new_level, 3),
                'level_pct': pct,
                'threshold_pct': ch.pump_threshold_pct,
                'threshold_m': round(_pump_threshold_m(ch), 3),
                'freeboard_m': round(road - new_level, 3),
                'overflow': new_level >= road,
                'inflow_m3s': round(inflow, 4),
                'running_pumps': running_now,
            })

        timeline.append(step_result)

    # ---- Tong hop theo cung ----
    channel_data = []
    for ch in channels:
        pumps = [p for p in ch.pumps.all() if p.station is None or p.station.is_active]
        running = [p.pump_name for p in pumps if p.status == 'Running']
        peak = peak_levels[ch.id]
        road = ch.road_level_m if ch.road_level_m is not None else 1.5
        channel_data.append({
            'channel_id': ch.id,
            'channel_name': ch.channel_name,
            'zone_code': ch.zone.zone_code if ch.zone else None,
            'zone_name': ch.zone.zone_name if ch.zone else None,
            'latitude': ch.latitude,
            'longitude': ch.longitude,
            'initial_level_m': round(_initial_level(ch), 3),
            'initial_level_pct': zoning.level_to_pct(ch, _initial_level(ch)),
            'peak_level_m': round(peak, 3),
            'peak_level_pct': peak_pct.get(ch.id, 0.0),
            'threshold_pct': ch.pump_threshold_pct,
            'threshold_m': round(_pump_threshold_m(ch), 3),
            'road_level_m': road,
            'freeboard_m': round(road - peak, 3),
            'overflow': peak >= road,
            'pumps_running': running,
            'pumps_total': len(pumps),
            'capacity_m3h': sum(p.capacity_m3h for p in pumps),
        })

    # ---- Tong hop theo khu vuc ----
    zone_data = []
    for zone in DrainageZone.objects.filter(is_active=True):
        zchs = [c for c in channel_data if c['zone_code'] == zone.zone_code]
        if not zchs:
            continue
        worst = max(zchs, key=lambda c: c['peak_level_pct'])
        zone_data.append({
            'zone_code': zone.zone_code,
            'zone_name': zone.zone_name,
            'center_latitude': zone.center_latitude,
            'center_longitude': zone.center_longitude,
            'boundary': zone.boundary,
            'channel_count': len(zchs),
            'avg_level_pct': round(sum(c['peak_level_pct'] for c in zchs) / len(zchs), 1),
            'max_level_pct': worst['peak_level_pct'],
            'max_level_m': worst['peak_level_m'],
            'initial_level_pct': round(
                sum(c['initial_level_pct'] for c in zchs) / len(zchs), 1),
            'freeboard_m': worst['freeboard_m'],
            'overflow': any(c['overflow'] for c in zchs),
            'pumps_running': sum(len(c['pumps_running']) for c in zchs),
            'pumps_total': sum(c['pumps_total'] for c in zchs),
        })

    running_count = sum(len(c['pumps_running']) for c in channel_data)
    overflow_count = len([c for c in channel_data if c['overflow']])

    summary = {
        'rainfall_mm_h': event.rainfall_mm,
        'radius_m': event.radius_m,
        'duration_minutes': event.duration_minutes,
        'steps': steps,
        'dt_seconds': dt_seconds,
        'total_channels': len(channel_data),
        'total_zones': len(zone_data),
        'channels_overflow': overflow_count,
        'pumps_running': running_count,
        'pumps_total': sum(c['pumps_total'] for c in channel_data),
        'worst_zone': max(zone_data, key=lambda z: z['max_level_pct'])['zone_name']
        if zone_data else None,
    }

    result = {
        'event_id': event.id,
        'channels': channel_data,
        'zones': zone_data,
        'timeline': timeline,
        'summary': summary,
    }

    # Khôi phục trạng thái bơm trong bộ nhớ (mô phỏng không ghi ngược DB vận hành)
    for pumps_list in pumps_by_channel.values():
        for p in pumps_list:
            if p.id in original_status:
                p.status = original_status[p.id]

    return result


def _apply_result(event, channel_data):
    """Ghi muc nuoc moi + quyet dinh dieu khien vao CSDL."""
    now = timezone.now()
    by_id = {c['channel_id']: c for c in channel_data}

    for ch in DrainageChannel.objects.filter(is_active=True):
        c = by_id.get(ch.id)
        if not c:
            continue
        WaterLevelReading.objects.create(
            channel=ch,
            level_m=c['peak_level_m'],
            recorded_at=now,
            source='Estimated',
        )
        ControlDecision.objects.create(
            channel=ch,
            decision_type='Scenario',
            action='Start' if c['pumps_running'] else 'Hold',
            reason='Con mua %.0f mm/h tai (%.4f, %.4f) ban kinh %.0f m' % (
                event.rainfall_mm, event.center_latitude,
                event.center_longitude, event.radius_m),
            rainfall_1h_mm=event.rainfall_mm,
            water_level_m=c['peak_level_m'],
            road_level_m=c['road_level_m'],
            freeboard_m=c['freeboard_m'],
            pumps_started=c['pumps_running'],
            pumps_stopped=[],
            gates_opened=[],
        )

    event.result_data = {
        'summary': {
            'channels_overflow': len([c for c in channel_data if c['overflow']]),
            'pumps_running': sum(len(c['pumps_running']) for c in channel_data),
            'worst_zone': max(channel_data, key=lambda c: c['peak_level_pct'])['channel_name']
            if channel_data else None,
        },
        'channels': channel_data,
    }
    event.save(update_fields=['result_data'])
