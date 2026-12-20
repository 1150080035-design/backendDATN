"""Bo sung them cong / tram bom / may bom / van xa o khu vuc phia bac Nha Trang.

Chi them moi, khong doi cac cong da co. Vi tri moi nam tren duong OSM trong
ranh gioi cac khu vuc phia bac (ZN-11, ZN-12), cach cac cong hien co it nhat
MIN_SEP_M de phu them vung kiem soat.

Chay:  cd FDSS_Project && .\\venv\\Scripts\\python.exe add_north_pumps.py [--apply]
"""
import os
import sys

sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fdss_backend.settings')
import django

django.setup()

from django.utils import timezone
from core.models import (
    DrainageZone, DrainageChannel, PumpStation, Pump, Gate,
    WaterLevelReading, RainfallRecord,
)
from core.services import osm_geo, zoning

NORTH_ZONES = ['ZN-11', 'ZN-12']
NEW_PER_ZONE = 2          # so cong moi cho moi khu vuc phia bac
MIN_SEP_M = 600.0         # cach cac cong da co it nhat 600 m
PUMP_UNIT_M3H = 600.0
PUMP_UNIT_KW = 55.0

# Tham so thiet ke (dong bo voi seed_zones.py)
DESIGN_RAIN_MM_H = 50.0
RESPONSE_MINUTES = 60.0
GATE_BLOCK_MINUTES = 180.0
SAFETY_HEAD_M = 0.15
MIN_START_HEAD_M = 0.80
MAX_START_PCT = 75.0
CATCHMENT_PER_CHANNEL_M2 = 15000.0
STORAGE_AREA_M2 = 1800.0
GATE_FLOW_M3S = 0.25


def point_in_polygon(pt, poly):
    lat, lon = pt
    inside = False
    n = len(poly)
    for i in range(n):
        y1, x1 = poly[i]
        y2, x2 = poly[(i + 1) % n]
        if (y1 > lat) != (y2 > lat):
            xin = x1 + (lat - y1) * (x2 - x1) / (y2 - y1)
            if lon < xin:
                inside = not inside
    return inside


def pick_points(zone, taken, count):
    """Chon cac diem tren duong OSM trong khu vuc, xa cac cong da co nhat."""
    poly = zone.boundary
    cands = []
    for feat in osm_geo.geometry().get('roads', []):
        for a, b in osm_geo._segments(feat['line']):
            for p in (a, b, ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)):
                if point_in_polygon(p, poly):
                    cands.append((p[0], p[1]))
    picked = []
    for _ in range(count):
        best = None
        for c in cands:
            sep = min(zoning.haversine_m(c[0], c[1], t[0], t[1]) for t in taken + picked)
            if best is None or sep > best[0]:
                best = (sep, c)
        if best is None or best[0] < MIN_SEP_M:
            break
        picked.append(best[1])
    return picked


def pick_points_near_center(zone, taken, count, radius_m=1500.0):
    """Du phong: khu vuc khong co duong ben trong -> chon diem tren duong OSM gan tam."""
    center = (zone.center_latitude, zone.center_longitude)
    cands = []
    for feat in osm_geo.geometry().get('roads', []):
        for a, b in osm_geo._segments(feat['line']):
            for p in (a, b):
                if zoning.haversine_m(center[0], center[1], p[0], p[1]) <= radius_m:
                    cands.append((p[0], p[1]))
    picked = []
    for _ in range(count):
        best = None
        for c in cands:
            sep = min(zoning.haversine_m(c[0], c[1], t[0], t[1]) for t in taken + picked)
            if sep < MIN_SEP_M:
                continue
            if best is None or sep > best[0]:
                best = (sep, c)
        if best is None:
            # Khong con diem du 600 m: lay diem xa nhat > 150 m de khong chong marker
            for c in cands:
                sep = min(zoning.haversine_m(c[0], c[1], t[0], t[1]) for t in taken + picked)
                if sep >= 150.0 and (best is None or sep > best[0]):
                    best = (sep, c)
        if best is None:
            break
        picked.append(best[1])
    return picked

def main():
    apply = '--apply' in sys.argv
    now = timezone.now()

    for code in NORTH_ZONES:
        zone = DrainageZone.objects.filter(zone_code=code).first()
        if not zone:
            print('Khong tim thay khu vuc', code)
            continue

        channels = list(zone.channels.all())
        taken = [(c.latitude, c.longitude) for c in channels]
        short = zone.zone_name.split(' - ')[0]
        base = len([c for c in channels if not c.channel_name.startswith('Cong bac')])
        slots = [i for i in range(1, NEW_PER_ZONE + 1)
                 if not DrainageChannel.objects.filter(
                     channel_name='Cong bac %s %d' % (short, base + i)).exists()]
        points = pick_points(zone, taken, len(slots))
        if len(points) < len(slots):
            points += pick_points_near_center(zone, taken + points,
                                              len(slots) - len(points))
        print('\n%s (%s): them %d cong' % (code, zone.zone_name, len(points)))

        for slot, pt in zip(slots, points):
            name = 'Cong bac %s %d' % (short, base + slot)
            height = max(1.2, 2.0 + (pt[0] - 12.195) * 6.0)
            road = round(height, 2)
            invert = 0.3
            catchment = CATCHMENT_PER_CHANNEL_M2
            storage = STORAGE_AREA_M2
            n_pumps = 2
            cap_m3h = PUMP_UNIT_M3H * n_pumps

            class _Ch:
                invert_level_m = invert
                road_level_m = road
                storage_area_m2 = storage
                catchment_area_m2 = catchment

            threshold, pct, info = zoning.compute_pump_threshold(
                _Ch(), design_rain_mm_h=DESIGN_RAIN_MM_H,
                response_minutes=RESPONSE_MINUTES,
                gate_block_minutes=GATE_BLOCK_MINUTES,
                safety_head_m=SAFETY_HEAD_M,
                min_start_head_m=MIN_START_HEAD_M,
                max_start_pct=MAX_START_PCT,
                n_pumps_total=n_pumps,
                catchment_area_m2=catchment,
                total_capacity_m3h=cap_m3h)

            print('  %s @ (%.6f, %.6f)  nguong %.2f m (%.0f%%)  %d bom x %.0f m3/h  van %.2f m3/s'
                  % (name, pt[0], pt[1], threshold, pct, n_pumps, PUMP_UNIT_M3H, GATE_FLOW_M3S))

            if not apply:
                continue

            channel, _ = DrainageChannel.objects.update_or_create(
                channel_name=name,
                defaults={
                    'channel_type': 'Branch',
                    'description': 'Cong bo sung khu vuc phia bac - %s' % zone.zone_name,
                    'latitude': round(pt[0], 6),
                    'longitude': round(pt[1], 6),
                    'zone': zone,
                    'invert_level_m': invert,
                    'road_level_m': round(road, 2),
                    'capacity_m3s': 2.0,
                    'pump_threshold_pct': pct,
                    'pump_threshold_m': round(threshold, 3),
                    'catchment_area_m2': catchment,
                    'storage_area_m2': storage,
                    'condition': 'Good',
                    'is_active': True,
                },
            )

            station, _ = PumpStation.objects.update_or_create(
                station_name='Tram bom %s' % name,
                defaults={
                    'channel': channel,
                    'location': '%s - Tram bom %s' % (zone.zone_name, name),
                    'latitude': round(pt[0], 6),
                    'longitude': round(pt[1], 6),
                    'is_active': True,
                    'notes': 'Bo sung khu vuc phia bac Nha Trang',
                },
            )
            for k in range(1, n_pumps + 1):
                Pump.objects.update_or_create(
                    pump_name='%s #%d' % (station.station_name, k),
                    defaults={
                        'station': station,
                        'channel': channel,
                        'location': station.station_name,
                        'latitude': round(pt[0], 6),
                        'longitude': round(pt[1], 6),
                        'capacity_m3h': PUMP_UNIT_M3H,
                        'power_kw': PUMP_UNIT_KW,
                        'status': 'Standby',
                        'start_level_m': round(threshold, 3),
                        'stop_level_m': round(max(0.0, threshold - 0.25), 3),
                    },
                )

            Gate.objects.update_or_create(
                gate_name='Van xa %s' % name,
                defaults={
                    'channel': channel,
                    'gate_type': 'Flap',
                    'latitude': round(pt[0], 6),
                    'longitude': round(pt[1], 6),
                    'open_threshold_m': round(road * 0.85, 2),
                    'close_threshold_m': round(road * 0.55, 2),
                    'max_flow_m3s': GATE_FLOW_M3S,
                    'invert_level_m': invert,
                    'is_active': True,
                },
            )

            if not channel.readings.exists():
                WaterLevelReading.objects.create(
                    channel=channel,
                    level_m=round(invert + (road - invert) * 0.25, 3),
                    recorded_at=now,
                    source='Estimated',
                )
            RainfallRecord.objects.filter(channel=channel).delete()

        if apply:
            zone.channel_count = DrainageChannel.objects.filter(zone=zone).count()
            zone.pump_count = Pump.objects.filter(channel__zone=zone).count()
            zone.total_capacity_m3h = round(
                sum(p.capacity_m3h for p in Pump.objects.filter(channel__zone=zone)), 1)
            zone.save()

    if apply:
        print('\nDA THEM. Tong: %d cong | %d tram | %d may bom | %d van xa'
              % (DrainageChannel.objects.count(), PumpStation.objects.count(),
                 Pump.objects.count(), Gate.objects.count()))
    else:
        print('\nDRY-RUN: chua ghi gi. Them --apply de cap nhat CSDL.')


if __name__ == '__main__':
    main()
