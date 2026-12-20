"""Sua vi tri duy nhat cong 'Cong nhanh Phuong 1 - Quang truong 2' (dang nam ngoai bien).

Ep toa do ve duong OSM gan nhat (tren dat lieu), roi dong bo tram bom / may bom / van xa
cua cong do. Chi dong cong nay, khong dong cac cong khac.

Chay:  cd FDSS_Project && .\\venv\\Scripts\\python.exe fix_one_channel.py [--apply]
"""
import os
import sys

sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fdss_backend.settings')
import django

django.setup()

from core.models import DrainageChannel, Gate
from core.services import osm_geo, zoning

NAME = 'Cong nhanh Phuong 1 - Quang truong 2'


def main():
    apply = '--apply' in sys.argv
    names = [a for a in sys.argv[1:] if not a.startswith('--')]
    name = names[0] if names else NAME
    ch = DrainageChannel.objects.filter(channel_name=name).first()
    if not ch:
        print('Khong tim thay cong:', name)
        return

    old = (ch.latitude, ch.longitude)
    road_lines = [f['line'] for f in osm_geo.geometry().get('roads', [])]
    snapped = zoning.snap_points_to_roads([[old[0], old[1]]], road_lines, max_dist=0.02)[0]
    new = (round(snapped[0], 6), round(snapped[1], 6))
    moved_m = zoning.haversine_m(old[0], old[1], new[0], new[1])

    print('Cong: %s' % ch.channel_name)
    print('  cu  : %.6f, %.6f' % old)
    print('  moi : %.6f, %.6f  (lech %.0f m, da gan vao duong)' % (new[0], new[1], moved_m))

    stations = list(ch.stations.all())
    pumps = list(ch.pumps.all())
    gates = list(ch.gates.all())
    for st in stations:
        print('  tram : %s  %.6f, %.6f -> %.6f, %.6f' % (
            st.station_name, st.latitude, st.longitude, new[0], new[1]))
    for p in pumps:
        print('  bom  : %s  %.6f, %.6f -> %.6f, %.6f' % (
            p.pump_name, p.latitude, p.longitude, new[0], new[1]))
    for g in gates:
        print('  van  : %s  %.6f, %.6f -> %.6f, %.6f' % (
            g.gate_name, g.latitude, g.longitude, new[0], new[1]))

    if not apply:
        print('DRY-RUN: chua ghi gi. Them --apply de cap nhat CSDL.')
        return

    ch.latitude, ch.longitude = new
    ch.save(update_fields=['latitude', 'longitude', 'updated_at'])
    for st in stations:
        st.latitude, st.longitude = new
        st.save(update_fields=['latitude', 'longitude', 'updated_at'])
    for p in pumps:
        p.latitude, p.longitude = new
        p.save(update_fields=['latitude', 'longitude', 'updated_at'])
    for g in gates:
        g.latitude, g.longitude = new
        g.save(update_fields=['latitude', 'longitude', 'updated_at'])
    print('DA CAP NHAT CSDL: 1 cong, %d tram, %d may bom, %d van xa.'
          % (len(stations), len(pumps), len(gates)))


if __name__ == '__main__':
    main()
