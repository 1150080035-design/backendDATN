"""Can bang lai vi tri cac cong: moi cong phai nam trong dung khu vuc cua no
(theo ranh gioi tren ban do leaflet), khong chong len nhau, va ten khop voi khu vuc.

Quy tac:
  - Cong nam ngoai ranh gioi khu vuc cua no  -> doi ve duong OSM ben trong khu vuc.
  - Cong cach cong khac < MIN_SEP_M           -> doi diem khac, phan bo deu.
  - Ten cong khong chua ten khu vuc           -> doi ten theo khu vuc, dong bo
                                                ten tram bom / may bom / van xa.
  - Cap nhat tram bam / may bom / van xa cua cong theo vi tri moi.

Chay:  cd FDSS_Project && .\\venv\\Scripts\\python.exe rebalance_channels.py [--apply]
"""
import os
import sys

sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fdss_backend.settings')
import django

django.setup()

from core.models import DrainageChannel
from core.services import osm_geo, zoning

MIN_SEP_M = 400.0       # khoang cach toi thieu giua hai cong (toan thanh pho)
MAX_ROAD_DIST = 0.0012   # ~130 m
FALLBACK_RADIUS_M = 1500.0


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


def road_candidates(poly, road_lines):
    cands = []
    for line in road_lines:
        for a, b in osm_geo._segments(line):
            for p in (a, b, ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)):
                if point_in_polygon(p, poly):
                    cands.append(p)
    return cands


def near_center_candidates(zone, road_lines, radius_m=FALLBACK_RADIUS_M):
    center = (zone.center_latitude, zone.center_longitude)
    cands = []
    for line in road_lines:
        for a, b in osm_geo._segments(line):
            for p in (a, b, ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)):
                if zoning.haversine_m(center[0], center[1], p[0], p[1]) <= radius_m:
                    cands.append(p)
    cands.sort(key=lambda p: zoning.haversine_m(center[0], center[1], p[0], p[1]))
    return cands


def boundary_candidates(poly, step_m=50.0):
    """Diem doc theo duong ranh gioi khu vuc (dung khi ben trong khong co duong OSM)."""
    pts = []
    n = len(poly)
    for i in range(n):
        a = poly[i]
        b = poly[(i + 1) % n]
        d = zoning.haversine_m(a[0], a[1], b[0], b[1])
        k = max(1, int(d / step_m))
        for j in range(k):
            t = j / k
            pts.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
    return pts


def main():
    apply = '--apply' in sys.argv
    road_lines = [f['line'] for f in osm_geo.geometry().get('roads', [])]

    channels = list(DrainageChannel.objects.select_related('zone').order_by('id'))
    pos = {ch.id: (ch.latitude, ch.longitude) for ch in channels}
    taken = {}

    # Khu vuc nao co duong ben trong ranh gioi thi moi xet "ngoai khu vuc"
    interior = {}
    for ch in channels:
        if ch.zone_id not in interior:
            poly = ch.zone.boundary if ch.zone_id and ch.zone.boundary else None
            interior[ch.zone_id] = bool(poly and road_candidates(poly, road_lines))

    for ch in channels:
        zone = ch.zone
        poly = zone.boundary if zone else None
        cur = pos[ch.id]

        # Cong nay co "xau" khong: ngoai khu vuc / trung / xa duong
        bad_reason = None
        if poly and interior.get(ch.zone_id) and not point_in_polygon(cur, poly):
            bad_reason = 'ngoai khu vuc'
        for other_id, op in taken.items():
            if zoning.haversine_m(cur[0], cur[1], op[0], op[1]) < MIN_SEP_M:
                bad_reason = 'trung voi cong %d' % other_id
                break

        if not bad_reason:
            taken[ch.id] = cur
            continue

        cands = road_candidates(poly, road_lines) if poly else []
        from_center = not cands
        if from_center and poly:
            # Khong co duong ben trong: dung duong ranh gioi khu vuc
            cands = boundary_candidates(poly)
        if not cands:
            from_center = True
            cands = near_center_candidates(zone, road_lines)
            # Bo diem quanh vi tri hien tai cua cong nay va cua cac cong khac
            # (tranh chon diem cua cong khac roi hoan doi qua lai giua cac lan chay)
            avoid = list(taken.values()) + [cur]
            cands = [c for c in cands
                     if min(zoning.haversine_m(c[0], c[1], p[0], p[1])
                            for p in avoid) > 200]

        best = None
        for c in cands:
            sep = min((zoning.haversine_m(c[0], c[1], t[0], t[1])
                       for t in taken.values()), default=1e9)
            if sep < MIN_SEP_M:
                continue
            if from_center:
                # Uu tien diem gan tam khu vuc (bao quat dung vung)
                score = -zoning.haversine_m(c[0], c[1], zone.center_latitude,
                                            zone.center_longitude)
            else:
                # Uu tien diem phu kin: xa cac cong da co nhat
                score = sep
            if best is None or score > best[0]:
                best = (score, c, sep)
        if best is None:
            # Khong con diem du 400 m: lay diem xa nhat nhung >= 150 m
            for c in cands:
                sep = min((zoning.haversine_m(c[0], c[1], t[0], t[1])
                           for t in taken.values()), default=1e9)
                if sep >= 150.0 and (best is None or sep > best[2]):
                    best = (sep, c, sep)
        if best is None:
            print('  [!] khong tim duoc diem cho %s' % ch.channel_name)
            taken[ch.id] = cur
            continue

        new = (round(best[1][0], 6), round(best[1][1], 6))
        print('  %2d %-46s (%.6f,%.6f) -> (%.6f,%.6f)  %s, cach gan nhat %.0fm'
              % (ch.id, ch.channel_name, cur[0], cur[1], new[0], new[1],
                 bad_reason, best[2]))
        pos[ch.id] = new
        taken[ch.id] = new

        if apply:
            ch.latitude, ch.longitude = new
            ch.save(update_fields=['latitude', 'longitude', 'updated_at'])
            for obj in list(ch.stations.all()) + list(ch.pumps.all()) + list(ch.gates.all()):
                obj.latitude, obj.longitude = new
                obj.save(update_fields=['latitude', 'longitude', 'updated_at'])

    print('\nTong cong can doi: %d'
          % sum(1 for ch in channels
                if pos[ch.id] != (ch.latitude, ch.longitude)))

    # Doi ten cho khop khu vuc (ten hien tren ban do/popup)
    renames = []
    for zone in sorted({ch.zone for ch in channels if ch.zone}, key=lambda z: z.zone_code):
        zchs = sorted([ch for ch in channels if ch.zone_id == zone.id],
                      key=lambda c: c.id)
        for k, ch in enumerate(zchs):
            if zone.zone_name in ch.channel_name:
                continue
            new_name = ('Cong chinh %s' % zone.zone_name if k == 0
                        else 'Cong nhanh %s %d' % (zone.zone_name, k + 1))
            renames.append((ch, new_name))

    if renames:
        print('\nDoi ten %d cong cho khop khu vuc:' % len(renames))
        for ch, new_name in renames:
            print('  %2d %-46s -> %s' % (ch.id, ch.channel_name, new_name))

    if apply:
        for ch, new_name in renames:
            old_name = ch.channel_name
            ch.channel_name = new_name
            ch.save(update_fields=['channel_name', 'updated_at'])
            for st in ch.stations.all():
                st.station_name = st.station_name.replace(old_name.split(' ', 2)[-1],
                                                          new_name.split(' ', 2)[-1])
                st.save(update_fields=['station_name', 'updated_at'])
                for k, p in enumerate(st.pumps.order_by('id'), 1):
                    p.pump_name = '%s #%d' % (st.station_name, k)
                    p.save(update_fields=['pump_name', 'updated_at'])
            for g in ch.gates.all():
                g.gate_name = 'Van xa %s' % new_name
                g.save(update_fields=['gate_name', 'updated_at'])

    if not apply:
        print('\nDRY-RUN: chua ghi gi. Them --apply de cap nhat CSDL.')


if __name__ == '__main__':
    main()
