"""Dich vu dieu phoi: thu thap du lieu, chay engine, ra quyet dinh dieu khien may bom."""
from datetime import timedelta

from django.utils import timezone

from core.models import (
    DrainageChannel, PumpStation, Pump, Gate, Alert,
    WaterLevelReading, RainfallRecord, ControlDecision,
)
from core.services import engine

# Nguong mac dinh
DEFAULT_FREEBOARD_M = 0.15      # Chenh lech an toan toi thieu tren mat duong
ALERT_WARNING_RATIO = 0.75      # 75% khoang cach den mat duong -> canh bao
ALERT_DANGER_RATIO = 0.90       # 90% -> nguy hiem


def get_latest_level(channel):
    """Lay muc nuoc moi nhat do duoc cua mot cong (neu co)."""
    reading = channel.readings.first()
    return reading.level_m if reading else (channel.invert_level_m or 0.0)


def get_rainfall_window(channel, hours=1):
    """Tong luong mua trong khoang thoi gian gan nhat (mm)."""
    cutoff = timezone.now() - timedelta(hours=hours)
    records = RainfallRecord.objects.filter(channel=channel, recorded_at__gte=cutoff)
    return sum(r.rainfall_mm for r in records)


def get_realtime_rainfall_mm():
    """Lay luong mua hien tai tu snapshot thoi tiet gan nhat (mm/h)."""
    from core.models import WeatherSnapshot
    snapshot = WeatherSnapshot.objects.first()
    return snapshot.precipitation_mm if snapshot else 0.0


def get_tide_level_m():
    """Lay muc trieu hien tai (m)."""
    from core.models import WeatherSnapshot
    snapshot = WeatherSnapshot.objects.first()
    return snapshot.tide_level_m if snapshot else 0.0


def assess_channel(channel, rainfall_mm=None, duration_minutes=60, tide_level_m=None):
    """Danh gia trang thai mot cong va dua ra quyet dinh dieu khien.

    Tra ve dict chua muc nuoc, freeboard, canh bao va danh sach may bom can bat/tat.
    """
    pumps = list(Pump.objects.filter(channel=channel, station__is_active=True))
    gates = list(Gate.objects.filter(channel=channel, is_active=True))

    if rainfall_mm is None:
        rainfall_mm = get_rainfall_window(channel, hours=1)
    if tide_level_m is None:
        tide_level_m = get_tide_level_m()

    level = get_latest_level(channel)
    road_level = channel.road_level_m if channel.road_level_m is not None else 1.5
    freeboard = road_level - level

    decision = engine.pumping_needed(
        pumps, level, road_level, target_freeboard_m=DEFAULT_FREEBOARD_M)

    # Phan loai canh bao theo khoang cach den mat duong
    span = road_level - (channel.invert_level_m or 0.0)
    alert_type = None
    severity = 1
    if span > 0:
        used = (level - (channel.invert_level_m or 0.0)) / span
        if used >= ALERT_DANGER_RATIO:
            alert_type, severity = 'Danger', 4
        elif used >= ALERT_WARNING_RATIO:
            alert_type, severity = 'Warning', 2

    # Trang thai van hanh cua may bom trong cong
    running = [p.pump_name for p in pumps if p.status == 'Running']
    standby = [p.pump_name for p in pumps if p.status == 'Standby']
    faulted = [p.pump_name for p in pumps if p.status in ('Fault', 'Maintenance')]

    return {
        'channel': channel,
        'level_m': round(level, 3),
        'road_level_m': road_level,
        'freeboard_m': round(freeboard, 3),
        'overflow': level >= road_level,
        'rainfall_mm': round(rainfall_mm, 2),
        'tide_level_m': round(tide_level_m, 3),
        'alert_type': alert_type,
        'severity_level': severity,
        'pumps_running': running,
        'pumps_standby': standby,
        'pumps_unavailable': faulted,
        'total_capacity_m3h': sum(p.capacity_m3h or 0 for p in pumps),
        'decision': decision,
    }


def evaluate_all_channels(*, zone_id=None):
    """Danh gia toan bo mang luoi cong, tra ve danh sach ket qua theo muc do nguy hiem."""
    results = []
    channels = DrainageChannel.objects.filter(is_active=True)
    if zone_id is not None:
        channels = channels.filter(zone_id=zone_id)
    for channel in channels:
        results.append(assess_channel(channel))

    results.sort(key=lambda r: r['freeboard_m'])
    return results


def apply_decision(channel, decision, decided_by=None, decision_type='Auto'):
    """Ghi nhan quyet dinh vao DB va cap nhat trang thai may bom."""
    pumps = list(Pump.objects.filter(channel=channel))
    by_name = {p.pump_name: p for p in pumps}

    started, stopped = [], []
    for name in decision.get('start', []):
        pump = by_name.get(name)
        if pump and pump.status == 'Standby':
            pump.status = 'Running'
            pump.save(update_fields=['status', 'updated_at'])
            started.append(name)

    for name in decision.get('stop', []):
        pump = by_name.get(name)
        if pump and pump.status == 'Running':
            pump.status = 'Standby'
            pump.save(update_fields=['status', 'updated_at'])
            stopped.append(name)

    assessment = assess_channel(channel)
    record = ControlDecision.objects.create(
        decision_type=decision_type,
        channel=channel,
        station=PumpStation.objects.filter(channel=channel).first(),
        action=decision.get('status', 'Standby'),
        reason=decision.get('reason', ''),
        rainfall_1h_mm=assessment['rainfall_mm'],
        rainfall_24h_mm=get_rainfall_window(channel, hours=24),
        water_level_m=assessment['level_m'],
        road_level_m=assessment['road_level_m'],
        tide_level_m=assessment['tide_level_m'],
        freeboard_m=assessment['freeboard_m'],
        pumps_started=started,
        pumps_stopped=stopped,
        gates_opened=[],
        decided_by=decided_by,
    )
    return record, started, stopped


def raise_alert_if_needed(channel, assessment):
    """Sinh canh bao neu muc nuoc vuot nguong va chua co canh bao trung giong."""
    if not assessment['alert_type']:
        return None

    existing = Alert.objects.filter(
        channel=channel,
        alert_type=assessment['alert_type'],
        is_active=True,
    ).first()
    if existing:
        return existing

    level = assessment['level_m']
    road = assessment['road_level_m']
    if assessment['alert_type'] == 'Danger':
        title = f'Nguy hiem ngap lut tai {channel.channel_name}'
        message = (f'Muc nuoc {level:.2f}m da vuot nguong an toan, mat duong tai {road:.2f}m. '
                   f'Chenh lech con {assessment["freeboard_m"]:.2f}m. Canh bao mo bien.')
    else:
        title = f'Canh bao muc nuoc tang tai {channel.channel_name}'
        message = (f'Muc nuoc {level:.2f}m, mat duong {road:.2f}m, chenh lech {assessment["freeboard_m"]:.2f}m. '
                   f'Chua vuot nguong nhung can theo doi sat.')

    return Alert.objects.create(
        channel=channel,
        alert_type=assessment['alert_type'],
        title=title,
        message=message,
        severity_level=assessment['severity_level'],
    )
