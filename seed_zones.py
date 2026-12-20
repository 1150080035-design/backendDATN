"""Khoanh vung thanh pho Nha Trang + phan bo may bom phu deu.

Quy trinh:
  1. Nap geometry OSM (duong, song) tu cache.
  2. Sinh luoi diem neo phu deu toan thanh pho.
  3. Gan diem neo vao duong OSM (may bom nam duoi duong cong).
  4. Voronoi hoa -> ranh gioi khu vuc, moi khu vuc mot "phuong" cua Nha Trang.
  5. Moi khu vuc: 1+ cung (diem tren truc duong), 1 tram bom, may bom phan bo
     theo cong suat, va van xa.
  6. Tinh nguong % tu dong bat may bom cho tung cung.

Chay:  cd FDSS_Project && .\\venv\\Scripts\\python.exe seed_zones.py [--apply]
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

# --------------------------------------------------------------------------
# Tham so khoanh vung
# --------------------------------------------------------------------------

# Pham vi thanh pho Nha Trang (theo OSM + hanh chinh)
CITY_BOUNDS = (12.1950, 12.2700, 109.1550, 109.2150)

# So khu vuc mong muon
ZONE_COUNT = 12

# Ten khu vuc theo vi tri (nam -> bac)
ZONE_NAMES = [
    ('ZN-01', 'Vinh Hai'),
    ('ZN-02', 'Xom Con'),
    ('ZN-03', 'Phuong 1 - Quang truong'),
    ('ZN-04', 'Phuong 2 - Tran Phu'),
    ('ZN-05', 'Phuong 4 - Da Tuong'),
    ('ZN-06', 'Phuong 5 - Hung Vuong'),
    ('ZN-07', 'Phuong 6 - Le Thanh Ton'),
    ('ZN-08', 'Phuong 7 - Nguyen Tat Thanh'),
    ('ZN-09', 'Phuong 8 - Vo Van Kiet'),
    ('ZN-10', 'Phuong 10 - Nguyen Van Huong'),
    ('ZN-11', 'Phuong 12 - Binh Huong Hoa'),
    ('ZN-12', 'Phuong Yen Son - Ho Yen Son'),
]

# --- Quy mo thuc te cua cong ngam do thi ---
# Mot cong ngam duoi duong phuc vu mot dai kinh nho (be mat lang thu),
# khong phai ca khu vuc quan ly. Day la thuoc tinh "duong cong".
CATCHMENT_PER_CHANNEL_M2 = 15000.0     # 1.5 ha / cong ngam (dai lang thu ven duong)

# Dien tich luu tru (m2): mat duong + he nganh + vung tu ven cong - noi nuoc
# dam lai khi van xa bi chan. Day la "dung tich an toan" cua cong ngam.
STORAGE_AREA_M2 = {'Main': 2800.0, 'Outfall': 3200.0,
                   'Branch': 1800.0, 'Interceptor': 2200.0}

# Mot khu vuc quan ly rong ~ X km2 thi can ~Y cong de phu deu
CHANNELS_PER_ZONE_KM2 = 3.5           # 1 cong moi ~3.5 km2

# Muong luong mua thiet ke (mm/h trong 1 gio) cho cong ngam do thi
DESIGN_RAIN_MM_H = 50.0

# Thoi gian phan ung cho phep (phut)
RESPONSE_MINUTES = 60.0

# Thoi gian van xa bi keo do trieu cao (phut)
GATE_BLOCK_MINUTES = 180.0

# Luu do an toan tren mat duong (m)
SAFETY_HEAD_M = 0.15

# Khoang cach an toan toi thieu giua muc nguong bat bom va mat duong (m)
MIN_START_HEAD_M = 0.80

# Bom phai bat som hon ty le nay % chieu cao cong
MAX_START_PCT = 75.0

# Cong suat toi da cua 1 may bom (m3/h) - dung de chia thanh don vi van hanh
PUMP_UNIT_M3H = 600.0
PUMP_UNIT_KW = 55.0

# He so: cong suat bom = luong luong thiet ke * he so nay / hieu suat bom
CAPACITY_DESIGN_FACTOR = 1.15

# Cong suat tram bom theo loai cong (m3/h) - cong suat thiet bi co dinh.
# Cong chinh: 1200 m3/h (2 bom x 600); cong nhanh: 600 m3/h (1 bom).
PUMP_CAPACITY_M3H = {'Main': 1200.0, 'Outfall': 1200.0,
                      'Branch': 600.0, 'Interceptor': 600.0}

# Cong suat toi da cho 1 cung (m3/h) - tran de tranh thoi phong
MAX_CHANNEL_CAPACITY_M3H = 2400.0

# Luu luong toi da qua van xa (m3/s) - theo loai cong
# Cong chinh xa ra bien: 0.5 m3/s; cong nhanh: 0.25 m3/s
GATE_FLOW_M3S = {'Main': 0.50, 'Outfall': 0.60, 'Branch': 0.25, 'Interceptor': 0.25}

# Dien tich mat cang (m2) cho 1 cong ngam: be rong x chieu dai
# Cong chinh: 1.6 m x 60 m = 96 m2; cong nhanh: 1.2 m x 40 m = 48 m2
STORAGE_AREA_M2 = {'Main': 2800.0, 'Outfall': 3200.0,
                   'Branch': 1800.0, 'Interceptor': 2200.0}


class _ChannelLike:
    """Doi tuong gia lap DrainageChannel de tinh nguong."""

    def __init__(self, ch):
        self.invert_level_m = ch['invert']
        self.road_level_m = ch['road']
        self.storage_area_m2 = ch['storage']
        self.catchment_area_m2 = ch['catchment']


def build_zone_geometry():
    """Sinh luoi diem neo + ranh gioi Voronoi cho cac khu vuc."""
    print('1. Nap geometry OSM...')
    osm = osm_geo.geometry()
    road_lines = [f['line'] for f in osm.get('roads', [])]
    print('   %d duong OSM' % len(road_lines))

    print('2. Sinh luoi diem neo phu deu...')
    lat_span = zoning.haversine_m(CITY_BOUNDS[0], CITY_BOUNDS[2],
                                  CITY_BOUNDS[1], CITY_BOUNDS[2])
    lon_span = zoning.haversine_m(CITY_BOUNDS[0], CITY_BOUNDS[2],
                                  CITY_BOUNDS[0], CITY_BOUNDS[3])
    target_area = lat_span * lon_span / ZONE_COUNT
    spacing = max(700.0, target_area ** 0.5)
    anchors = zoning.generate_anchor_grid(CITY_BOUNDS, spacing)
    print('   %d diem neo, khoang cach %.0f m' % (len(anchors), spacing))

    print('3. Gan diem neo vao duong OSM...')
    major = [f['line'] for f in osm.get('roads', []) if f.get('name') and len(f['line']) > 4]
    snapped = zoning.snap_points_to_roads(anchors, major, max_dist=0.005)
    # Nhieu diem luoi co the gan vao cung mot diem tren duong -> tao o Voronoi
    # trung nhau (0 dien tich) va may bom chong len nhau. Loai bo diem sat nhau.
    snapped = zoning.thin_points(snapped, zoning.MIN_ANCHOR_SPACING_M)
    print('   %d diem da gan' % len(snapped))

    print('4. Voronoi hoa...')
    boundary = [
        [CITY_BOUNDS[0], CITY_BOUNDS[2]],
        [CITY_BOUNDS[0], CITY_BOUNDS[3]],
        [CITY_BOUNDS[1], CITY_BOUNDS[3]],
        [CITY_BOUNDS[1], CITY_BOUNDS[2]],
    ]
    cells = zoning.voronoi_cells(snapped, boundary)
    print('   %d o Voronoi' % len(cells))

    # Giu ZONE_COUNT o lon nhat, sap xep theo vi tri nam -> bac
    pairs = list(zip(cells, snapped))
    pairs.sort(key=lambda cs: -zoning.polygon_area_m2(cs[0]))
    pairs = pairs[:ZONE_COUNT]
    pairs.sort(key=lambda cs: cs[1][0])
    return pairs


def assign_zone_names(pairs):
    """Gan ten khu vuc theo thu tu vi tri (nam -> bac)."""
    out = []
    for i, (cell, site) in enumerate(pairs):
        if i < len(ZONE_NAMES):
            code, name = ZONE_NAMES[i]
        else:
            code, name = 'ZN-%02d' % (i + 1), 'Khu vuc %d' % (i + 1)
        out.append((code, name, cell, site))
    return out


def build_channels_for_zone(name, cell, site, n_channels, height_offset=0.0):
    """Tao cac cung trong khu vuc, trai deu tren truc duong.

    Cac cung deu nam tren duong OSM tai cac diem khac nhau trong khu vuc,
    nen may bom khong clustering sat nhau.
    """
    MIN_SEP_M = 500.0

    # Diem chinh: trong tam o Voronoi (da gan vao duong OSM)
    points = [site]

    # Cac diem con lai: chon tu cac dinh cua da giac (nam tren duong),
    # uu tien diem xa nhat truoc, bo qua qua gan site
    candidates = sorted(cell,
                        key=lambda p: -zoning.haversine_m(p[0], p[1], site[0], site[1]))
    for pt in candidates:
        if len(points) >= n_channels:
            break
        if all(zoning.haversine_m(pt[0], pt[1], q[0], q[1]) >= MIN_SEP_M for q in points):
            points.append(pt)

    # Du phong: diem phu tan deu tren duong (noi suy giua cac dinh)
    if len(points) < n_channels:
        verts = list(cell)
        for i in range(len(verts)):
            a = verts[i]
            b = verts[(i + 1) % len(verts)]
            for t in (0.25, 0.5, 0.75):
                pt = [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]
                if len(points) >= n_channels:
                    break
                if all(zoning.haversine_m(pt[0], pt[1], q[0], q[1]) >= MIN_SEP_M for q in points):
                    points.append(pt)
            if len(points) >= n_channels:
                break

    channels = []
    road_lines = [f['line'] for f in osm_geo.geometry().get('roads', [])]
    for i, pt in enumerate(points[:n_channels]):
        # Ep cong nam tren duong (dat lieu), khong roi ra bien
        snapped = zoning.snap_points_to_roads([pt], road_lines, max_dist=0.02)
        if snapped:
            pt = snapped[0]
        is_main = (i == 0)
        # Chieu cao cong ngam va muc mat duong khac nhau theo vi tri:
        # vung trung tam ven bien rut nuoc nhanh -> cong sau, mat duong thap;
        # vung tren cao -> cong nong, mat duong cao.
        if is_main:
            road = 2.2 + height_offset
            invert = 0.0
            cap = 3.0
        else:
            road = 1.8 + height_offset * 0.6
            invert = 0.3
            cap = 2.0
        channels.append({
            'name': ('Cong chinh %s' % name) if is_main else ('Cong nhanh %s %d' % (name, i + 1)),
            'type': 'Main' if is_main else 'Branch',
            'lat': pt[0], 'lng': pt[1],
            'invert': invert,
            'road': round(road, 2),
            'capacity': cap,
        })
    return channels


def main():
    apply = '--apply' in sys.argv
    print('=' * 84)
    print('KHOANH VUNG THANH PHO + PHAN BO MAY BOM  (%s)'
          % ('GHI VAO CSDL' if apply else 'DRY-RUN'))
    print('=' * 84)

    pairs = build_zone_geometry()
    zones = assign_zone_names(pairs)

    print('\n5. Phan bo cong suat theo so luong cong moi khu vuc...')
    # So cong moi khu vuc: ty le voi dien tich
    areas = {code: zoning.polygon_area_m2(cell) for code, name, cell, site in zones}
    total_area = sum(areas.values())
    n_per_zone = {}
    for code, area in areas.items():
        n = int(round(area / 1e6 / CHANNELS_PER_ZONE_KM2))
        n_per_zone[code] = max(2, min(6, n))

    print('   %d cong tren toan thanh pho' % sum(n_per_zone.values()))

    print('\n6. Tao cung, tram bom, may bom, van xa...')
    now = timezone.now()
    summary = []

    for (code, name, cell, site) in zones:
        area = areas[code]

        # Chieu cao mat duong khac nhau theo vi tri trong thanh pho:
        # nam (ven bien) thap, bac (cao nguyen) cao. Cho ngung % khac nhau.
        height_offset = round((site[0] - 12.195) * 6.0, 2)

        ch_defs = build_channels_for_zone(name, cell, site, n_per_zone[code],
                                          height_offset=height_offset)

        # He so mat do: khu vuc mat day -> luu vuc nho, dung tich cong be
        # (nguon: khu vuc duong bien / trung tam rut nuoc nhanh)
        density_factor = 0.6 if area / 1e6 < 3.0 else (1.0 if area / 1e6 < 4.8 else 1.4)

        # Luu vuc thuc te cua moi cong ngam + dung tich cong (dien tich mat cang)
        # Dien tich mat cang phu thuoc be rong va chieu dai cong, khong phai
        # dien tich luu vuc. Dung cap nhat: cong nam trong khu vuc mat day
        # -> luu vuc nho, cong be rong, dung tich lon.
        for ch in ch_defs:
            ch['catchment'] = CATCHMENT_PER_CHANNEL_M2 * density_factor
            ch['storage'] = STORAGE_AREA_M2[ch['type']] * density_factor

        # Cong suat bom: dat theo quy mo thuc te, KHONG theo luong luong thiet ke.
        # Ly do: mot tram bom duy nhat phuc vu ca cung ngam co cong suat co dinh
        # (theo thiet bi da lap dat). Bo bom thieu luong -> nguong bat se phai
        # thap de con thoi gian phan ung -> nguong % khac nhau giua cac khu vuc.
        for ch in ch_defs:
            q_in = (zoning.RAINFALL_RUNOFF_COEFF * (DESIGN_RAIN_MM_H / 1000.0)
                    * ch['catchment'] / ((RESPONSE_MINUTES / 60.0) * 3600.0))
            ch['q_in_m3s'] = q_in
            # Cong suat tram bom theo loai cong (m3/h)
            ch['capacity_m3h'] = PUMP_CAPACITY_M3H[ch['type']]

        # So may bom moi cung
        for ch in ch_defs:
            ch['n_pumps'] = max(1, int(round(ch['capacity_m3h'] / PUMP_UNIT_M3H)))

        zone_cap = sum(c['capacity_m3h'] for c in ch_defs)

        for ch in ch_defs:
            threshold, pct, info = zoning.compute_pump_threshold(
                _ChannelLike(ch),
                design_rain_mm_h=DESIGN_RAIN_MM_H,
                response_minutes=RESPONSE_MINUTES,
                gate_block_minutes=GATE_BLOCK_MINUTES,
                safety_head_m=SAFETY_HEAD_M,
                min_start_head_m=MIN_START_HEAD_M,
                max_start_pct=MAX_START_PCT,
                n_pumps_total=ch['n_pumps'],
                catchment_area_m2=ch['catchment'],
                total_capacity_m3h=ch['capacity_m3h'])
            ch['threshold_m'] = threshold
            ch['threshold_pct'] = pct
            ch['threshold_info'] = info

        summary.append((code, name, cell, site, area, zone_cap, ch_defs))

    # ---- Bang tong hop ----
    print('\n%-7s %-28s %-10s %-5s %-10s %-9s %-6s %s'
          % ('MA', 'TEN', 'DIEN TICH', 'CUNG', 'CONG SUAT', 'NGUONG', '%', 'GHI CHU'))
    total_cap = 0
    for code, name, cell, site, area, cap, ch_defs in summary:
        total_cap += cap
        for i, ch in enumerate(ch_defs):
            print('%-7s %-28s %-10s %-5s %-10s %-9s %-6s %s'
                  % (code if i == 0 else '', name if i == 0 else '',
                     '%.2f km2' % (area / 1e6) if i == 0 else '',
                     len(ch_defs) if i == 0 else '',
                     '%.0f m3/h' % cap if i == 0 else '',
                     '%.2f m' % ch['threshold_m'], ch['threshold_pct'],
                     ch['threshold_info']['rule'][:34]))
    print('\n   Tong cong suat bom toan mang luoi: %.0f m3/h' % total_cap)

    if not apply:
        print('\n' + '=' * 84)
        print('DRY-RUN: chua ghi gi. Chay lai voi --apply de cap nhat CSDL.')
        print('=' * 84)
        return

    # ---- Ghi vao CSDL ----
    print('\n7. Ghi vao CSDL...')
    total_channels = total_pumps = total_gates = 0

    # ---- Don rac truoc khi tao moi ----
    # Xoa toan bo may bom / tram bom / van xa cu cua cac cung co khu vuc
    # (tu cac lan seed truoc) de tranh trung ten.
    stale_channels = DrainageChannel.objects.exclude(zone__isnull=True)
    Pump.objects.filter(channel__in=stale_channels).delete()
    PumpStation.objects.filter(channel__in=stale_channels).delete()
    Gate.objects.filter(channel__in=stale_channels).delete()
    WaterLevelReading.objects.filter(channel__in=stale_channels).delete()
    RainfallRecord.objects.filter(channel__in=stale_channels).delete()
    PumpStation.objects.filter(channel__isnull=True).delete()
    Pump.objects.filter(channel__isnull=True).delete()
    Gate.objects.filter(channel__isnull=True).delete()

    for code, name, cell, site, area, cap, ch_defs in summary:
        zone, _ = DrainageZone.objects.update_or_create(            zone_code=code,
            defaults={
                'zone_name': name,
                'description': 'Khu vuc quan ly %s - thuoc phuong nam cua thanh pho Nha Trang' % name,
                'boundary': [[round(p[0], 6), round(p[1], 6)] for p in cell],
                'center_latitude': round(site[0], 6),
                'center_longitude': round(site[1], 6),
                'area_m2': round(area, 1),
                'total_catchment_area_m2': round(sum(c['catchment'] for c in ch_defs), 1),
                'total_capacity_m3h': round(cap, 1),
                'is_active': True,
            },
        )

        for ch in ch_defs:
            channel, _ = DrainageChannel.objects.update_or_create(
                channel_name=ch['name'],
                defaults={
                    'channel_type': ch['type'],
                    'description': 'Cong %s thuoc khu vuc %s' % (ch['type'], name),
                    'latitude': round(ch['lat'], 6),
                    'longitude': round(ch['lng'], 6),
                    'zone': zone,
                    'invert_level_m': ch['invert'],
                    'road_level_m': ch['road'],
                    'capacity_m3s': ch['capacity'],
                    'pump_threshold_pct': ch['threshold_pct'],
                    'pump_threshold_m': round(ch['threshold_m'], 3),
                    'catchment_area_m2': round(ch['catchment'], 1),
                    'storage_area_m2': round(ch['storage'], 1),
                    'condition': 'Good',
                    'is_active': True,
                },
            )
            total_channels += 1

            n_pumps = ch.get('n_pumps') or max(1, int(ch['capacity_m3h'] // PUMP_UNIT_M3H))
            unit_cap = ch['capacity_m3h'] / n_pumps
            station_name = 'Tram bom %s' % ch['name'].replace('Cong ', '')

            station, _ = PumpStation.objects.update_or_create(
                station_name=station_name,
                defaults={
                    'channel': channel,
                    'location': '%s - %s' % (name, station_name),
                    'latitude': round(ch['lat'], 6),
                    'longitude': round(ch['lng'], 6),
                    'is_active': True,
                    'notes': 'Dat duong cong ngam tai %s' % name,
                },
            )

            for i in range(1, n_pumps + 1):
                Pump.objects.update_or_create(
                    pump_name='%s #%d' % (station_name, i) if n_pumps > 1 else station_name,
                    defaults={
                        'station': station,
                        'channel': channel,
                        'location': station_name,
                        'latitude': round(ch['lat'], 6),
                        'longitude': round(ch['lng'], 6),
                        'capacity_m3h': round(unit_cap, 1),
                        'power_kw': PUMP_UNIT_KW,
                        'status': 'Standby',
                        'start_level_m': round(ch['threshold_m'], 3),
                        'stop_level_m': round(max(0.0, ch['threshold_m'] - 0.25), 3),
                        'last_maintenance': None,
                    },
                )
                total_pumps += 1

            gate_name = 'Van xa %s' % ch['name'].replace('Cong ', '')
            # Luu luong toi da qua van: gioi han theo khoang mat cang thu thuc te.
            # Phai nho hon luong mua thiet ke de cong ngam co the dua nuoc.
            gate_flow = GATE_FLOW_M3S[ch['type']]
            Gate.objects.update_or_create(
                gate_name=gate_name,
                defaults={
                    'channel': channel,
                    'gate_type': 'Tide' if ch['type'] in ('Main', 'Outfall') else 'Flap',
                    'latitude': round(ch['lat'], 6),
                    'longitude': round(ch['lng'], 6),
                    'open_threshold_m': round(ch['road'] * 0.85, 2),
                    'close_threshold_m': round(ch['road'] * 0.55, 2),
                    'max_flow_m3s': gate_flow,
                    'invert_level_m': ch['invert'],
                    'is_active': True,
                },
            )
            total_gates += 1

        zone.channel_count = DrainageChannel.objects.filter(zone=zone).count()
        zone.pump_count = Pump.objects.filter(channel__zone=zone).count()
        zone.total_capacity_m3h = round(
            sum(p.capacity_m3h for p in Pump.objects.filter(channel__zone=zone)), 1)
        zone.save()

        for channel in DrainageChannel.objects.filter(zone=zone):
            # Doc lai muc nuoc khoi tao: 25% chieu cao cong (muc thap,
            # trang thai binh thuong) de mo phong con mua co bien thi.
            if not channel.readings.exists():
                WaterLevelReading.objects.create(
                    channel=channel,
                    level_m=round((channel.invert_level_m or 0.0)
                                  + ((channel.road_level_m or 1.5)
                                     - (channel.invert_level_m or 0.0)) * 0.25, 3),
                    recorded_at=now,
                    source='Estimated',
                )

    # ---- Xoa du lieu cu (mang luoi 8 cong cu) ----
    old = DrainageChannel.objects.filter(zone__isnull=True)
    old_names = list(old.values_list('channel_name', flat=True))
    if old_names:
        Pump.objects.filter(channel__in=old).delete()
        PumpStation.objects.filter(channel__in=old).delete()
        Gate.objects.filter(channel__in=old).delete()
        WaterLevelReading.objects.filter(channel__in=old).delete()
        RainfallRecord.objects.filter(channel__in=old).delete()
        old.delete()
        print('   Da xoa %d cong cu: %s' % (len(old_names), old_names))

    # Xoa cac cung co ten khong con dung (sai ten)
    valid_names = [ch['name'] for _, _, _, _, _, _, ch_defs in summary for ch in ch_defs]
    stale = DrainageChannel.objects.exclude(channel_name__in=valid_names)
    n_stale = stale.count()
    if n_stale:
        stale_names = list(stale.values_list('channel_name', flat=True))
        Pump.objects.filter(channel__in=stale).delete()
        PumpStation.objects.filter(channel__in=stale).delete()
        Gate.objects.filter(channel__in=stale).delete()
        WaterLevelReading.objects.filter(channel__in=stale).delete()
        RainfallRecord.objects.filter(channel__in=stale).delete()
        stale.delete()
        print('   Da xoa %d cong thua (sai ten): %s' % (n_stale, stale_names))
    print('\n   Khu vuc: %d | Cong: %d | Tram bom: %d | May bom: %d | Van xa: %d'
          % (DrainageZone.objects.count(),
             DrainageChannel.objects.count(),
             PumpStation.objects.count(),
             Pump.objects.count(),
             Gate.objects.count()))
    print('=' * 84)


if __name__ == '__main__':
    main()
