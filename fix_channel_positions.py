"""Phan bo lai cac cong bi trung toa do / nam ngoai duong, deu trong khu vuc cua no.

Voi moi khu vuc (zone):
  - Giu nguyen cac cong dang nam tren duong va khong trung nhau.
  - Cac cong bi trung toa do hoac cach duong qua xa (roi xuong song/bien) duoc
    doi sang diem khac tren duong OSM trong ranh gioi khu vuc, cach cac cong
    con lai it nhat MIN_SEP_M, va uu tien diem xa nhat de phu kin khu vuc.
  - Dong bo tram bom / may bom / van xa theo cong.

Chay:  cd FDSS_Project && .\\venv\\Scripts\\python.exe fix_channel_positions.py [--apply]
"""
import os
import sys

sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fdss_backend.settings')
import django

django.setup()

from core.models import DrainageChannel
from core.services import osm_geo, zoning

MIN_SEP_M = 500.0        # khoang cach toi thieu giua 2 cong trong cung khu vuc
MAX_ROAD_DIST = 0.0012    # ~130 m: xa hon coi nhu roi khoi duong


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


def nearest_road_dist(pt, road_lines):
    best = None
    for line in road_lines:
        for a, b in osm_geo._segments(line):
            d, proj = osm_geo._point_to_segment(pt, a, b)
            if best is None or d < best[0]:
                best = (d, proj)
    return best


def sync_children(ch, new, apply):
    sts = list(ch.stations.all())
    pumps = list(ch.pumps.all())
    gates = list(ch.gates.all())
    if apply:
        ch.latitude, ch.longitude = new
        ch.save(update_fields=['latitude', 'longitude', 'updated_at'])
        for obj in sts + pumps + gates:
            obj.latitude, obj.longitude = new
            obj.save(update_fields=['latitude', 'longitude', 'updated_at'])
    return len(sts), len(pumps), len(gates)


def main():
    apply = '--apply' in sys.argv
    data = osm_geo.geometry()
    road_lines = [f['line'] for f in data.get('roads', [])]

    total_moved = 0
    zone_codes = sorted(set(DrainageChannel.objects.exclude(zone__isnull=True)
                            .values_list('zone__zone_code', flat=True)))
    # Trung toa do phai xet tren toan thanh pho, khong chi trong 1 khu vuc
    seen = {}
    for ch in DrainageChannel.objects.order_by('id'):
        seen.setdefault((round(ch.latitude, 6), round(ch.longitude, 6)), ch.id)
    for zone in zone_codes:
        channels = list(DrainageChannel.objects.filter(zone__zone_code=zone).order_by('id'))
        poly = channels[0].zone.boundary if channels else None
        if not poly:
            print('%s: khong co ranh gioi, bo qua' % zone)
            continue

        taken = []
        bad = []
        for ch in channels:
            key = (round(ch.latitude, 6), round(ch.longitude, 6))
            d = nearest_road_dist(key, road_lines)[0]
            if seen.get(key) != ch.id or d > MAX_ROAD_DIST:
                bad.append(ch)
            else:
                taken.append(key)

        # Ung vien: cac tuyen duong nam trong ranh gioi khu vuc
        # (dinh + trung diem doan de co du diem trong o nho)
        cands = []
        for line in road_lines:
            for a, b in osm_geo._segments(line):
                for p in (a, b, ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)):
                    if point_in_polygon(p, poly):
                        cands.append((p[0], p[1]))

        print('\n%s (%s): %d cong, %d can doi' % (
            zone, channels[0].zone.zone_name, len(channels), len(bad)))
        for ch in bad:
            best = None
            fallback = None
            for c in cands:
                sep = min((zoning.haversine_m(c[0], c[1], t[0], t[1]) for t in taken),
                          default=1e9)
                if fallback is None or sep > fallback[0]:
                    fallback = (sep, c)
                if sep < MIN_SEP_M:
                    continue
                # uu tien diem phu kin: xa cac cong da co nhat
                if best is None or sep > best[0]:
                    best = (sep, c)
            if best is None:
                # Khu vuc khong co duong ben trong: gan vao duong OSM gan tam khu vuc nhat
                center = (ch.zone.center_latitude, ch.zone.center_longitude)
                near = nearest_road_dist(center, road_lines)
                if near is not None:
                    best = (zoning.haversine_m(center[0], center[1], near[1][0], near[1][1]),
                            near[1])
            if best is None:
                print('  [!] %s: khong tim duoc diem phu hop' % ch.channel_name)
                continue
            new = (round(best[1][0], 6), round(best[1][1], 6))
            taken.append(new)
            old = (ch.latitude, ch.longitude)
            nst, npump, ngate = sync_children(ch, new, apply)
            print('  %-50s (%.6f,%.6f) -> (%.6f,%.6f)  cach %0.fm  [%d tram, %d bom, %d van]'
                  % (ch.channel_name, old[0], old[1], new[0], new[1], best[0],
                     nst, npump, ngate))
            total_moved += 1

    print('\nTong cong can doi: %d' % total_moved)
    if not apply:
        print('DRY-RUN: chua ghi gi. Them --apply de cap nhat CSDL.')


if __name__ == '__main__':
    main()
