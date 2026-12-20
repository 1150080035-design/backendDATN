"""Nguon du lieu dia ly OSM cho mang luoi thoat nuoc Nha Trang.

Cung cap:
  - ``geometry()``: duong song/ho/bo bien/duong rut gon tu OSM (WGS84) cho frontend.
  - ``snap_to_osm()``: snap mot diem (lat, lng) vao duong/son tu khoang cach.
  - ``road_crossings()``: diem cua duong gan nhat voi duong song/bo bien.

Nguon du lieu: OpenStreetMap (ODbL). Du lieu duoc tai mot lan va cache tai
``core/data/osm/`` de he thong khong phai goi ra ngoai khi khoi dong.
"""
import json
import math
import os

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'osm')
GEOMETRY_FILE = os.path.join(DATA_DIR, 'nhatrang_water_roads.json')

_cache = None


def _load():
    """Nap geometry tu cache dia phuong, dung lai neu file doi."""
    global _cache
    if not os.path.exists(GEOMETRY_FILE):
        return {'water': [], 'roads': [], 'coast': []}
    stat = os.path.getmtime(GEOMETRY_FILE)
    if _cache is None or _cache['mtime'] != stat:
        with open(GEOMETRY_FILE, encoding='utf-8') as f:
            raw = json.load(f)
        _cache = {'mtime': stat, **raw}
    return _cache


# --------------------------------------------------------------------------
# Hinh hoc
# --------------------------------------------------------------------------

def _segments(line):
    """Tach polyline thanh danh sach doan thang [[lat, lon], ...]."""
    return [(line[i], line[i + 1]) for i in range(len(line) - 1)]


def _point_to_segment(pt, a, b):
    """Khoang cach tu diem pt den doan thang a-b, kem diem chi xuong."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    l2 = dx * dx + dy * dy
    if l2 == 0:
        return math.hypot(pt[0] - a[0], pt[1] - a[1]), a
    t = max(0.0, min(1.0, ((pt[0] - a[0]) * dx + (pt[1] - a[1]) * dy) / l2))
    proj = (a[0] + t * dx, a[1] + t * dy)
    return math.hypot(pt[0] - proj[0], pt[1] - proj[1]), proj


def _snap_to_lines(pt, lines, max_dist):
    """Gan diem pt vao duong thang gan nhat trong danh sach lines."""
    best = None
    for line in lines:
        for a, b in _segments(line):
            d, proj = _point_to_segment(pt, a, b)
            if d < max_dist and (best is None or d < best[0]):
                best = (d, proj)
    return best


def _lines_of(features):
    return [f['line'] for f in features]


# --------------------------------------------------------------------------
# API cong khai
# --------------------------------------------------------------------------

def geometry():
    """Toan bo geometry OSM dang luu (lat/lon) cho frontend ve ve."""
    return _load()


def snap_to_osm(lat, lng, max_dist=0.004, prefer=None):
    """Snap (lat, lng) vao duong/son OSM.

    Args:
        max_dist: ban kinh toi da (do lon; 0.001 ~ 111 m).
        prefer: danh sach ten duong/song uu tien.
    Returns:
        dict {'lat','lng','distance'} hoac None.
    """
    data = _load()
    pt = (lat, lng)
    candidates = []
    if prefer:
        for name in prefer:
            for feat in data.get('water', []) + data.get('roads', []) + data.get('coast', []):
                if feat['name'] == name:
                    candidates.append(feat['line'])
    if not candidates:
        candidates = (_lines_of(data.get('water', []))
                      + _lines_of(data.get('roads', []))
                      + _lines_of(data.get('coast', [])))
    snapped = _snap_to_lines(pt, candidates, max_dist)
    if not snapped:
        return None
    dist, (slat, slon) = snapped
    return {'lat': round(slat, 6), 'lng': round(slon, 6), 'distance': round(dist, 6)}


def road_crossings(road_name, water_name=None, anchor=None, max_results=20,
                   max_distance=None, target='water'):
    """Diem tren duong ``road_name`` gan nhat voi duong song / ho / bo bien.

    Args:
        road_name: ten duong trong OSM, vd '2 Tháng 4'.
        water_name: ten tuyen nuoc, vd 'Sông Cái'. Neu rong: dung target de chon.
        anchor: (lat, lon) de chon diem phu hop nhat neu duong cat nhieu tuyen nuoc.
        max_distance: gioi han khoang cach toi da (do lon) giua duong va tuyen nuoc.
        target: 'water' (mac dinh) hoac 'coast' de dung bo bien.
    Returns:
        danh sach [{'lat','lon','distance','water','road'}]
    """
    data = _load()
    road_feats = [f for f in data.get('roads', []) if f['name'] == road_name]
    if not road_feats:
        return []

    if water_name:
        targets = [f for f in data.get('water', []) if f['name'] == water_name]
        if not targets:
            targets = [f for f in data.get('water', []) + data.get('coast', [])
                       if not f['name'] or water_name in f['name']]
    elif target == 'coast':
        targets = data.get('coast', [])
    else:
        targets = [f for f in data.get('water', []) if not f['name']]
        if not targets:
            targets = data.get('water', []) + data.get('coast', [])
    if not targets:
        return []

    results = []
    for ri, rf in enumerate(road_feats):
        for ti, tf in enumerate(targets):
            for a, b in _segments(rf['line']):
                for p in (a, b):
                    for c, d in _segments(tf['line']):
                        dist, proj = _point_to_segment(p, c, d)
                        if max_distance and dist > max_distance:
                            continue
                        results.append({
                            'lat': round(proj[0], 6),
                            'lon': round(proj[1], 6),
                            'distance': round(dist, 6),
                            'road': road_name,
                            'water': tf['name'] or tf.get('kind', ''),
                            '_key': (ri, ti),
                        })

    # Giu lai diem gan nhat cho moi cap (duong, tuyen nuoc) de khong bi trung
    best_by_pair = {}
    for r in results:
        key = r['_key']
        if key not in best_by_pair or r['distance'] < best_by_pair[key]['distance']:
            best_by_pair[key] = r
    for r in best_by_pair.values():
        r.pop('_key', None)

    uniq = []
    for r in sorted(best_by_pair.values(), key=lambda x: x['distance']):
        if not any(math.hypot(r['lat'] - u['lat'], r['lon'] - u['lon']) < 0.0004 for u in uniq):
            uniq.append(r)

    if anchor:
        anchor = (anchor[0], anchor[1])
        uniq.sort(key=lambda r: (r['lat'] - anchor[0]) ** 2 + (r['lon'] - anchor[1]) ** 2)

    return uniq[:max_results]


def nearest_water_point(lat, lng, max_dist=0.01):
    """Diem tren duong song/ho gan nhat voi (lat, lng)."""
    data = _load()
    best = None
    for feat in data.get('water', []):
        for p in feat['line']:
            d = math.hypot(p[0] - lat, p[1] - lng)
            if d < max_dist and (best is None or d < best[0]):
                best = (d, p, feat['name'])
    if not best:
        return None
    return {'lat': round(best[1][0], 6), 'lng': round(best[1][1], 6),
            'distance': round(best[0], 6), 'name': best[2]}
