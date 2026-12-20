"""Lay du lieu thoi gian thuc tu cac nguon mien phi.

- Open-Meteo: thoi tiet, du bao mua 24h
- Open-Meteo Marine API: muc nuoc bien (thay the cho ham sin gia lap)

Du lieu duoc cache trong bo nho de tranh goi API lien tuc (API ngoai co the cham
~10s, gay treo UI).
"""
import logging
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from django.utils import timezone

logger = logging.getLogger(__name__)

# Toa do Nha Trang
NHA_TRANG_LAT = 12.2388
NHA_TRANG_LON = 109.1967

WEATHER_URL = 'https://api.open-meteo.com/v1/forecast'
MARINE_URL = 'https://marine-api.open-meteo.com/v1/marine'

# --- Cache don gian theo bo nho (process-level) ---
_CACHE = {}
_CACHE_LOCK = threading.Lock()
CACHE_TTL_SECONDS = 300  # 5 phut


def _cached(key, producer):
    """Tra ve gia tri tu cache, neu het han thi goi producer de lam moi."""
    now = time.time()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry and now - entry['ts'] < CACHE_TTL_SECONDS:
            return entry['value']

    value = producer()

    with _CACHE_LOCK:
        _CACHE[key] = {'ts': now, 'value': value}
    return value


def invalidate_cache():
    """Xoa cache (dung sau khi update_database_from_realtime)."""
    with _CACHE_LOCK:
        _CACHE.clear()


class WeatherDataFetcher:
    """Lay du lieu thoi tiet tu Open-Meteo (mien phi, khong can API key)."""

    @classmethod
    def fetch_current_weather(cls):
        try:
            params = {
                'latitude': NHA_TRANG_LAT,
                'longitude': NHA_TRANG_LON,
                'current': 'temperature_2m,relative_humidity_2m,precipitation,weather_code,wind_speed_10m',
                'timezone': 'Asia/Ho_Chi_Minh'
            }
            response = requests.get(WEATHER_URL, params=params, timeout=10)
            if response.status_code == 200:
                current = response.json().get('current', {})
                return {
                    'success': True,
                    'data': {
                        'temperature': current.get('temperature_2m'),
                        'humidity': current.get('relative_humidity_2m'),
                        'precipitation': current.get('precipitation'),
                        'weather_code': current.get('weather_code'),
                        'wind_speed': current.get('wind_speed_10m'),
                        'timestamp': current.get('time'),
                    }
                }
        except Exception as e:
            logger.error(f'Weather fetch error: {e}')
        return {'success': False, 'error': 'Khong lay duoc du lieu thoi tiet'}

    @classmethod
    def fetch_hourly_forecast(cls, hours=24):
        try:
            params = {
                'latitude': NHA_TRANG_LAT,
                'longitude': NHA_TRANG_LON,
                'hourly': 'precipitation,temperature_2m,weather_code,wind_speed_10m',
                'forecast_hours': hours,
                'timezone': 'Asia/Ho_Chi_Minh'
            }
            response = requests.get(WEATHER_URL, params=params, timeout=10)
            if response.status_code == 200:
                hourly = response.json().get('hourly', {})
                return {
                    'success': True,
                    'data': {
                        'times': hourly.get('time', []),
                        'precipitation': hourly.get('precipitation', []),
                        'temperature': hourly.get('temperature_2m', []),
                        'weather_codes': hourly.get('weather_code', []),
                        'wind_speed': hourly.get('wind_speed_10m', []),
                    }
                }
        except Exception as e:
            logger.error(f'Hourly forecast fetch error: {e}')
        return {'success': False, 'error': 'Khong lay duoc du bao'}

    @classmethod
    def fetch_rainfall_history(cls, days=3):
        try:
            params = {
                'latitude': NHA_TRANG_LAT,
                'longitude': NHA_TRANG_LON,
                'past_days': days,
                'hourly': 'precipitation',
                'timezone': 'Asia/Ho_Chi_Minh'
            }
            response = requests.get(WEATHER_URL, params=params, timeout=10)
            if response.status_code == 200:
                hourly = response.json().get('hourly', {})
                rainfall_data = []
                for t, p in zip(hourly.get('time', []), hourly.get('precipitation', [])):
                    if p and p > 0:
                        rainfall_data.append({'time': t, 'rainfall_mm': p})
                return {'success': True, 'data': rainfall_data}
        except Exception as e:
            logger.error(f'Rainfall history fetch error: {e}')
        return {'success': False, 'error': 'Khong lay duoc lich su mua'}


class TideDataFetcher:
    """Lay muc nuoc bien (thuy trieu) that tu Open-Meteo Marine API.

    Thay the ham sin gia lap cua phien ban truoc bang du lieu do that.
    API tra muc nuoc bien so voi muc trung bình (mean sea level).
    """

    @classmethod
    def fetch_tide_data(cls):
        try:
            params = {
                'latitude': NHA_TRANG_LAT,
                'longitude': NHA_TRANG_LON,
                'hourly': 'sea_level_height_msl',
                'forecast_days': 2,
                'timezone': 'Asia/Ho_Chi_Minh'
            }
            response = requests.get(MARINE_URL, params=params, timeout=10)
            if response.status_code == 200:
                hourly = response.json().get('hourly', {})
                times = hourly.get('time', [])
                levels = hourly.get('sea_level_height_msl', [])

                if not times or not levels:
                    return cls._fallback_tide()

                # Lay gia tri gan nhat thoi diem hien tai (Open-Meteo tra gio Asia/Ho_Chi_Minh)
                vn_tz = ZoneInfo('Asia/Ho_Chi_Minh')
                now_vn = timezone.now().astimezone(vn_tz)
                best_idx, best_diff = 0, None
                for i, t in enumerate(times):
                    try:
                        ts = datetime.fromisoformat(t)
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=vn_tz)
                        diff = abs((ts - now_vn).total_seconds())
                    except Exception:
                        continue
                    if best_diff is None or diff < best_diff:
                        best_diff, best_idx = diff, i

                level = levels[best_idx]
                if level is None:
                    return cls._fallback_tide()

                return {
                    'success': True,
                    'data': {
                        'tide_level': round(float(level), 2),
                        'is_high_tide': float(level) > 1.0,
                        'warning': 'Trieu cao' if float(level) > 1.0 else 'Binh thuong',
                        'timestamp': times[best_idx],
                        'location': 'Nha Trang',
                        'source': 'Open-Meteo Marine API',
                    }
                }
        except Exception as e:
            logger.error(f'Tide fetch error: {e}')
        return cls._fallback_tide()

    @classmethod
    def _fallback_tide(cls):
        """Du phong khi API that bai - dung chu ky trieu 12 gio."""
        from math import sin, pi
        now = timezone.now()
        hour = now.hour + now.minute / 60
        level = 0.5 + 1.3 * sin((hour - 1) * pi / 12)
        return {
            'success': True,
            'data': {
                'tide_level': round(level, 2),
                'is_high_tide': level > 1.0,
                'warning': 'Trieu cao' if level > 1.0 else 'Binh thuong',
                'timestamp': now.isoformat(),
                'location': 'Nha Trang',
                'source': 'Du phong (chu ky 12h)',
            }
        }


def get_all_realtime_data():
    """Lay tat ca du lieu thoi gian thuc (co cache 5 phut)."""
    return _cached('all_realtime', lambda: {
        'success': True,
        'timestamp': timezone.now().isoformat(),
        'location': {
            'name': 'Nha Trang',
            'lat': NHA_TRANG_LAT,
            'lon': NHA_TRANG_LON,
        },
        'weather': WeatherDataFetcher.fetch_current_weather().get('data'),
        'forecast': WeatherDataFetcher.fetch_hourly_forecast(24).get('data'),
        'rainfall_history': WeatherDataFetcher.fetch_rainfall_history(3).get('data', []),
        'tide': TideDataFetcher.fetch_tide_data().get('data'),
    })


def update_database_from_realtime():
    """Cap nhat database: luu snapshot thoi tiet + luong mua theo cong."""
    from core.models import WeatherSnapshot, RainfallRecord, DrainageChannel

    result = get_all_realtime_data()
    if not result.get('success'):
        return {'success': False, 'message': 'Failed to fetch data'}

    weather = result.get('weather') or {}
    tide = result.get('tide') or {}

    snapshot, _ = WeatherSnapshot.objects.update_or_create(
        recorded_at=timezone.now(),
        defaults={
            'temperature_c': weather.get('temperature'),
            'humidity': weather.get('humidity'),
            'precipitation_mm': weather.get('precipitation') or 0.0,
            'wind_speed_kmh': weather.get('wind_speed'),
            'tide_level_m': tide.get('tide_level') or 0.0,
            'is_high_tide': bool(tide.get('is_high_tide')),
        },
    )

    # Luu luong mua cho tung cong
    channels = list(DrainageChannel.objects.filter(is_active=True))
    created = 0
    now = timezone.now()
    for item in result.get('rainfall_history', [])[-24:]:
        try:
            recorded_at = datetime.fromisoformat(item['time'])
        except Exception:
            continue
        for channel in channels:
            exists = RainfallRecord.objects.filter(
                channel=channel,
                recorded_at__date=recorded_at.date(),
                recorded_at__hour=recorded_at.hour,
            ).exists()
            if exists:
                continue
            mm = item['rainfall_mm']
            RainfallRecord.objects.create(
                channel=channel,
                recorded_at=recorded_at,
                rainfall_mm=mm,
                duration_minutes=60,
                intensity='Heavy' if mm >= 10 else ('Moderate' if mm >= 4 else 'Light'),
                source='Open-Meteo API',
            )
            created += 1

    return {
        'success': True,
        'message': f'Updated {created} rainfall records across {len(channels)} channels',
        'weather': weather,
        'tide': tide,
    }


def refresh_realtime_cache():
    """Xoa cache va goi lai API de lay du lieu moi nhat."""
    invalidate_cache()
    return get_all_realtime_data()
