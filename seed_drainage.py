"""Seed du lieu mang luoi thoat nuoc Nha Trang.

Chay: cd FDSS_Project && .\\venv\\Scripts\\python.exe seed_drainage.py
"""
import os
import sys
from datetime import timedelta

sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fdss_backend.settings')
import django

django.setup()

from django.utils import timezone
from core.models import (
    DrainageChannel, PumpStation, Pump, Gate, User,
    WaterLevelReading, RainfallRecord, WeatherSnapshot,
)

# Cong: ten, loai, lat, lng, day, mat duong, suc chua, luu vuc
CHANNELS = [
    ('Cống hộ tống sông Cái', 'Main', 12.2400, 109.1970, 0.20, 2.10, 6.0, 45000, 6000),
    ('Cống giữ nước Quảng trường 2/4', 'Interceptor', 12.2355, 109.1950, 0.60, 2.00, 3.0, 22000, 3000),
    ('Cống nhánh Phạm Văn Đồng', 'Branch', 12.2295, 109.1925, 0.10, 1.80, 2.5, 28000, 3400),
    ('Cống xả Xóm Vung', 'Outfall', 12.2205, 109.1885, 0.00, 1.60, 3.5, 18000, 2600),
    ('Cống ven biển Nguyễn Tất Thành', 'Main', 12.2155, 109.1955, 0.30, 2.30, 5.0, 38000, 5200),
    ('Cống giữ nước Phước Hải', 'Interceptor', 12.2450, 109.2050, 0.80, 2.40, 2.8, 32000, 4000),
    ('Cống nhánh Đường 2/4', 'Branch', 12.2330, 109.1880, 0.50, 1.90, 2.0, 16000, 2200),
    ('Cống đầu ra hồ Yên Sơn', 'Outfall', 12.2600, 109.1800, 0.00, 2.60, 7.0, 60000, 8000),
]

# Tram bom: ten, ten cong, lat, lng, so bom, cong suat moi bom (m3/h), kW
STATIONS = [
    ('Trạm bơm Cầu sông Cái', 'Cống hộ tống sông Cái', 12.2402, 109.1972, 2, 1800, 160),
    ('Trạm bơm Quảng trường', 'Cống giữ nước Quảng trường 2/4', 12.2353, 109.1948, 1, 1200, 110),
    ('Trạm bơm Phạm Văn Đồng', 'Cống nhánh Phạm Văn Đồng', 12.2297, 109.1927, 2, 2000, 180),
    ('Trạm bơm Xóm Vung', 'Cống xả Xóm Vung', 12.2207, 109.1887, 1, 1400, 130),
    ('Trạm bơm Nguyễn Tất Thành', 'Cống ven biển Nguyễn Tất Thành', 12.2157, 109.1957, 2, 1500, 140),
    ('Trạm bơm Đường 2/4', 'Cống nhánh Đường 2/4', 12.2332, 109.1882, 2, 1400, 120),
    ('Trạm bơm dự phòng Yên Sơn', 'Cống đầu ra hồ Yên Sơn', 12.2602, 109.1802, 2, 3000, 280),
    ('Trạm bơm Phước Hải', 'Cống giữ nước Phước Hải', 12.2452, 109.2052, 2, 2000, 175),
]

# Van xa: ten, ten cong, loai, lat, lng, nguong mo, nguong dong, luu luong toi da
GATES = [
    ('Van xa đập sông Cái', 'Cống hộ tống sông Cái', 'Tide', 12.2405, 109.1975, 1.80, 1.20, 8.0),
    ('Van triều Quảng trường', 'Cống giữ nước Quảng trường 2/4', 'Flap', 12.2358, 109.1953, 1.60, 1.00, 4.0),
    ('Van xa hồ Yên Sơn', 'Cống đầu ra hồ Yên Sơn', 'Sluice', 12.2605, 109.1797, 2.00, 1.40, 12.0),
    ('Van nhật Phước Hải', 'Cống giữ nước Phước Hải', 'Flap', 12.2452, 109.2052, 1.90, 1.30, 5.0),
]


def seed():
    now = timezone.now()

    for name, ctype, lat, lng, inv, road, cap, area, storage in CHANNELS:
        DrainageChannel.objects.update_or_create(
            channel_name=name,
            defaults={
                'channel_type': ctype,
                'latitude': lat,
                'longitude': lng,
                'invert_level_m': inv,
                'road_level_m': road,
                'capacity_m3s': cap,
                'catchment_area_m2': area,
                'storage_area_m2': storage,
                'condition': 'Good',
                'is_active': True,
            },
        )

    print(f'Cong: {DrainageChannel.objects.count()}')

    for sname, cname, lat, lng, count, capacity, kw in STATIONS:
        channel = DrainageChannel.objects.get(channel_name=cname)
        station, _ = PumpStation.objects.update_or_create(
            station_name=sname,
            defaults={
                'channel': channel,
                'location': cname,
                'latitude': lat,
                'longitude': lng,
                'is_active': True,
            },
        )
        for i in range(1, count + 1):
            suffix = '' if count == 1 else f' #{i}'
            Pump.objects.update_or_create(
                pump_name=f'{sname}{suffix}',
                defaults={
                    'station': station,
                    'channel': channel,
                    'location': cname,
                    'latitude': lat,
                    'longitude': lng,
                    'capacity_m3h': capacity,
                    'power_kw': kw,
                    'status': 'Standby',
                    'start_level_m': round(inv + 0.35, 2),
                    'stop_level_m': round(inv + 0.15, 2),
                },
            )

    print(f'Tram bom: {PumpStation.objects.count()} | May bom: {Pump.objects.count()}')

    for gname, cname, gtype, lat, lng, o_th, c_th, flow in GATES:
        channel = DrainageChannel.objects.get(channel_name=cname)
        Gate.objects.update_or_create(
            gate_name=gname,
            defaults={
                'channel': channel,
                'gate_type': gtype,
                'latitude': lat,
                'longitude': lng,
                'open_threshold_m': o_th,
                'close_threshold_m': c_th,
                'max_flow_m3s': flow,
                'invert_level_m': channel.invert_level_m,
                'is_active': True,
            },
        )

    print(f'Van xa: {Gate.objects.count()}')

    # Muc nuoc mac dinh: cong nao dang o gan day cong
    for channel in DrainageChannel.objects.all():
        if not channel.readings.exists():
            WaterLevelReading.objects.create(
                channel=channel,
                level_m=round(channel.invert_level_m + 0.25, 2),
                recorded_at=now,
                source='Estimated',
            )

    # Luong mua 24h gan nhat (gia lap theo du bao)
    for channel in DrainageChannel.objects.all():
        for h in range(24, 0, -1):
            ts = now - timedelta(hours=h)
            if RainfallRecord.objects.filter(channel=channel, recorded_at__hour=ts.hour).exists():
                continue
            mm = round(max(0.0, 18 - abs(12 - h) * 2.2), 1)
            if mm <= 0:
                continue
            RainfallRecord.objects.create(
                channel=channel,
                recorded_at=ts,
                rainfall_mm=mm,
                duration_minutes=60,
                intensity='Heavy' if mm >= 10 else 'Moderate',
                source='Open-Meteo API',
            )

    WeatherSnapshot.objects.update_or_create(
        recorded_at=now,
        defaults={
            'temperature_c': 29.5,
            'humidity': 82.0,
            'precipitation_mm': 12.4,
            'wind_speed_kmh': 18.0,
            'tide_level_m': 1.35,
            'is_high_tide': True,
        },
    )

    # Tai khoan quan tri
    if not User.objects.filter(username='admin').exists():
        User.objects.create(
            username='admin',
            password='admin123',
            email='admin@fdss.vn',
            full_name='Quản trị hệ thống',
            role='Admin',
        )
        print('Da tao tai khoan admin / admin123')

    print(f'Do muc nuoc: {WaterLevelReading.objects.count()} | Luong mua: {RainfallRecord.objects.count()}')


if __name__ == '__main__':
    seed()
    print('=== Done ===')
