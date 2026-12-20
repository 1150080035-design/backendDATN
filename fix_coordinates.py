"""Sua toa do cac cong / tram bom / van xa theo duong that tu OSM.

Nguon su: OpenStreetMap (ODbL). Vi tri cua moi tuyen cong duoc gan vao
duong OSM tuong ung (vi tri cong hop nam duoi long duong), va duoc doi chieu
voi tuyen nuoc gan nhat de kiem chung.

Dung:  cd FDSS_Project && .\\venv\\Scripts\\python.exe fix_coordinates.py [--apply]

Mac dinh chi bao cao (dry-run). Them --apply de ghi vao CSDL.
"""
import os
import sys

sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fdss_backend.settings')
import django

django.setup()

from core.models import DrainageChannel
from core.services import osm_geo

# road  : ten duong OSM ma cong nam duoi
# water : tuyen nuoc OSM de doi chieu (neu rong: tu tim tuyen nuoc gan nhat)
CHANNEL_OSM = {
    'Cống hộ tống sông Cái': {
        'road': 'Trần Phú', 'water': 'Sông Cái',
        'anchor': (12.2617, 109.1991),
    },
    'Cống giữ nước Quảng trường 2/4': {
        'road': 'Trần Phú', 'water': None,
        'anchor': (12.23795, 109.19694),
    },
    'Cống nhánh Phạm Văn Đồng': {
        'road': 'Phạm Văn Đồng', 'water': 'Sông Cái',
        'anchor': (12.2637, 109.1998),
    },
    'Cống xả Xóm Vung': {
        'road': 'Xóm Cồn', 'water': 'Sông Cái',
        'anchor': (12.2586, 109.1947),
    },
    'Cống ven biển Nguyễn Tất Thành': {
        'road': 'Nguyễn Tất Thành', 'water': 'Sông Tắc',
        'anchor': (12.2033, 109.1838),
    },
    'Cống giữ nước Phước Hải': {
        'road': 'Đường Ngô Gia Tự', 'water': None,
        'anchor': (12.23944, 109.18674),
    },
    'Cống nhánh Đường 2/4': {
        'road': '2 Tháng 4', 'water': 'Sông Cái',
        'anchor': (12.2598, 109.1896),
    },
    'Cống đầu ra hồ Yên Sơn': {
        'road': 'Thủy Xưởng', 'water': None,
        'anchor': (12.2530, 109.1774),
    },
}

# Do lech nho cho vi tri tram bom / van xa de khong chong marker tren ban do
STATION_OFFSET = 0.00012


def resolve(spec):
    """Tra ve ((lat, lon), nguon, thong tin doi chieu) cho 1 cong theo OSM."""
    point = None
    source = ''

    # 1) Uu tien: giao diem cua duong voi tuyen nuoc da biet (vi tri cong that)
    if spec.get('water'):
        crossings = osm_geo.road_crossings(spec['road'], spec['water'],
                                           anchor=spec['anchor'], max_distance=0.0012)
        if crossings:
            best = crossings[0]
            point = (best['lat'], best['lon'])
            source = 'giao %s x %s' % (spec['road'], spec['water'])

    # 2) Neu chua co: gan vao duong OSM
    if point is None:
        snapped = osm_geo.snap_to_osm(spec['anchor'][0], spec['anchor'][1],
                                      max_dist=0.01, prefer=[spec['road']])
        if snapped:
            point = (snapped['lat'], snapped['lng'])
            source = 'tren duong %s' % spec['road']
        else:
            return spec['anchor'], 'diem neo (khong tim thay duong OSM)', {}

    info = {}
    near = osm_geo.nearest_water_point(point[0], point[1], max_dist=0.02)
    if near:
        info['tuyen_nuoc'] = near['name'] or 'khong ten trong OSM'
        info['dist_tu_nuoc_m'] = round(near['distance'] * 111320, 1)

    return point, source, info


def main():
    apply = '--apply' in sys.argv

    print('=' * 78)
    print('SUA TOA DO THEO OSM  (che do: %s)' % ('GHI VAO CSDL' if apply else 'DRY-RUN'))
    print('=' * 78)

    changes = []
    for name, spec in CHANNEL_OSM.items():
        channel = DrainageChannel.objects.filter(channel_name=name).first()
        if not channel:
            print('\n%s\n   [!] Khong tim thay cong' % name)
            continue
        current = (channel.latitude, channel.longitude)
        new, method, info = resolve(spec)
        moved = ((new[0] - current[0]) ** 2 + (new[1] - current[1]) ** 2) ** 0.5
        print('\n%s' % name)
        print('   cu   : %.6f, %.6f' % current)
        print('   moi  : %.6f, %.6f   (%s)' % (new[0], new[1], method))
        print('   lech : %.0f m' % (moved * 111320))
        if info:
            print('   doi chieu: %s' % ', '.join(
                '%s=%s' % (k, v) for k, v in info.items()))
        changes.append((channel, current, new))

        if apply:
            channel.latitude = round(new[0], 6)
            channel.longitude = round(new[1], 6)
            channel.save(update_fields=['latitude', 'longitude'])

            for station in channel.stations.all():
                station.latitude = round(new[0] - STATION_OFFSET, 6)
                station.longitude = round(new[1] - STATION_OFFSET, 6)
                station.save(update_fields=['latitude', 'longitude'])
                for pump in station.pumps.all():
                    pump.latitude = station.latitude
                    pump.longitude = station.longitude
                    pump.save(update_fields=['latitude', 'longitude'])

            for gate in channel.gates.all():
                gate.latitude = round(new[0], 6)
                gate.longitude = round(new[1], 6)
                gate.save(update_fields=['latitude', 'longitude'])

    print('\n' + '=' * 78)
    if apply:
        print('DA CAP NHAT %d cong (keo theo tram bom, may bom, van xa).' % len(changes))
    else:
        print('DRY-RUN: chua ghi gi. Chay lai voi --apply de cap nhat CSDL.')
    print('=' * 78)


if __name__ == '__main__':
    main()
