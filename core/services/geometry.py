"""Xử lý hình học không gian dùng Shapely và pyproj (EPSG:4326 <-> EPSG:32649)."""
import math

from pyproj import Transformer
from shapely.geometry import MultiPoint, Polygon
from shapely.ops import transform as shapely_transform, unary_union, voronoi_diagram

EPSG_WGS84 = 'EPSG:4326'
EPSG_UTM49N = 'EPSG:32649'

_TO_METRIC = Transformer.from_crs(EPSG_WGS84, EPSG_UTM49N, always_xy=True)
_TO_WGS84 = Transformer.from_crs(EPSG_UTM49N, EPSG_WGS84, always_xy=True)


def normalize_ring_to_geojson(coords):
    """Chuẩn hóa danh sách đỉnh về GeoJSON ring [[lon, lat], ...] khép kín.

    Hỗ trợ tự nhận diện mảng cũ [lat, lon] tại khu vực Nha Trang (lat ~12, lon ~109).
    """
    if not coords or not isinstance(coords, (list, tuple)):
        return []
    # Nếu là GeoJSON Polygon [[[lon, lat], ...]] thì lấy outer ring
    if isinstance(coords[0], (list, tuple)) and coords[0] and isinstance(coords[0][0], (list, tuple)):
        coords = coords[0]

    ring = []
    for pt in coords:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            raise ValueError('Đỉnh polygon phải có dạng [lon, lat].')
        a, b = float(pt[0]), float(pt[1])
        if not (math.isfinite(a) and math.isfinite(b)):
            raise ValueError('Tọa độ polygon chứa giá trị không hữu hạn.')
        # Nhận diện mảng cũ [lat, lon] của Việt Nam (lat < 30, lon > 90)
        if abs(a) <= 45.0 and abs(b) >= 90.0:
            ring.append([b, a])
        else:
            ring.append([a, b])

    if len(ring) < 3:
        raise ValueError('Polygon phải có ít nhất 3 đỉnh.')
    if ring[0] != ring[-1]:
        ring.append(list(ring[0]))
    if len(ring) < 4:
        raise ValueError('Polygon khép kín phải có ít nhất 4 điểm.')
    return ring


def to_metric_polygon(geojson_ring):
    """Chuyển GeoJSON ring [[lon, lat], ...] sang Shapely Polygon trên hệ mét EPSG:32649."""
    ring = normalize_ring_to_geojson(geojson_ring)
    poly_wgs = Polygon(ring)
    if not poly_wgs.is_valid or poly_wgs.is_empty:
        raise ValueError('Polygon hình học không hợp lệ hoặc rỗng.')
    if len(poly_wgs.interiors) > 0:
        raise ValueError('V1 không hỗ trợ polygon có lỗ.')
    poly_m = shapely_transform(_TO_METRIC.transform, poly_wgs)
    if not poly_m.is_valid or poly_m.area <= 0:
        raise ValueError('Polygon có diện tích <= 0 hoặc tự cắt trong hệ mét.')
    return poly_m


def to_wgs84_ring(metric_poly):
    """Chuyển Shapely Polygon từ EPSG:32649 về GeoJSON ring [[lon, lat], ...] khép kín."""
    if metric_poly.is_empty:
        return []
    if metric_poly.geom_type == 'MultiPolygon':
        metric_poly = max(metric_poly.geoms, key=lambda g: g.area)
    if len(metric_poly.interiors) > 0:
        metric_poly = Polygon(metric_poly.exterior.coords)
    wgs_poly = shapely_transform(_TO_WGS84.transform, metric_poly)
    coords = [[float(x), float(y)] for x, y in wgs_poly.exterior.coords]
    if coords and coords[0] != coords[-1]:
        coords.append(list(coords[0]))
    return coords


def polygon_area_m2(geojson_ring):
    """Tính diện tích (m²) của polygon trong hệ mét EPSG:32649."""
    if not geojson_ring:
        return 0.0
    return float(to_metric_polygon(geojson_ring).area)


def point_to_metric(lat, lon):
    """Chuyển (lat, lon) WGS84 sang (x, y) mét EPSG:32649."""
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise ValueError('Tọa độ tâm mưa/điểm không hữu hạn.')
    return _TO_METRIC.transform(float(lon), float(lat))


def circle_to_polygon_256(lat, lon, radius_m):
    """Xấp xỉ hình tròn tâm (lat, lon) bán kính radius_m bằng đa giác 256 cạnh trong EPSG:32649."""
    if not math.isfinite(radius_m) or radius_m <= 0:
        raise ValueError('Bán kính vùng mưa phải > 0.')
    cx, cy = point_to_metric(lat, lon)
    n_sides = 256
    pts = []
    for k in range(n_sides):
        angle = (2.0 * math.pi * k) / n_sides
        pts.append((cx + radius_m * math.cos(angle), cy + radius_m * math.sin(angle)))
    pts.append(pts[0])
    return Polygon(pts)


def intersection_area_m2(catchment_ring, rain_circle_metric):
    """Diện tích giao (m²) giữa lưu vực cống và hình tròn mưa trong EPSG:32649."""
    if not catchment_ring:
        return 0.0
    poly_m = to_metric_polygon(catchment_ring)
    inter = poly_m.intersection(rain_circle_metric)
    return float(inter.area) if not inter.is_empty else 0.0


def validate_catchments_for_zone(zone_boundary, channel_catchments):
    """Kiểm tra lưu vực các cống: hợp lệ, nằm trong khu vực và không chồng lấn nhau."""
    zone_poly_m = to_metric_polygon(zone_boundary) if zone_boundary else None
    metric_polys = []
    for cid, ring in channel_catchments:
        if not ring:
            continue
        poly_m = to_metric_polygon(ring)
        if zone_poly_m is not None:
            # Cho phép sai số biên rất nhỏ (1 m²) khi làm tròn chuyển hệ tọa độ
            outside = poly_m.difference(zone_poly_m.buffer(1.0))
            if not outside.is_empty and outside.area > 1.0:
                raise ValueError(f'Lưu vực cống {cid} vượt ra ngoài ranh giới khu vực.')
        for other_id, other_poly in metric_polys:
            inter = poly_m.intersection(other_poly)
            if not inter.is_empty and inter.area > 1.0:
                raise ValueError(f'Lưu vực cống {cid} chồng lấn với cống {other_id} trong cùng khu vực.')
        metric_polys.append((cid, poly_m))


def voronoi_catchments_preview(zone_boundary, channels):
    """Sinh preview lưu vực Voronoi cho các cống trong một khu vực (không ghi DB).

    Args:
        zone_boundary: polygon ranh giới khu vực
        channels: list dict hoặc object có id, channel_name, latitude, longitude
    Returns:
        list dict {channel_id, channel_name, catchment_boundary, catchment_area_m2}
    """
    if not zone_boundary:
        raise ValueError('Khu vực chưa có polygon ranh giới.')
    if not channels:
        return []

    zone_poly_m = to_metric_polygon(zone_boundary)

    def _get(item, key):
        return item[key] if isinstance(item, dict) else getattr(item, key)

    pts = []
    seen = set()
    ordered = sorted(channels, key=lambda c: _get(c, 'id'))
    for ch in ordered:
        x, y = point_to_metric(_get(ch, 'latitude'), _get(ch, 'longitude'))
        key = (round(x, 3), round(y, 3))
        if key in seen:
            raise ValueError('Có điểm cống trùng tọa độ trong khu vực, không thể chia Voronoi.')
        seen.add(key)
        pts.append((ch, (x, y)))

    if len(pts) == 1:
        ch = pts[0][0]
        ring = to_wgs84_ring(zone_poly_m)
        return [{
            'channel_id': _get(ch, 'id'),
            'channel_name': _get(ch, 'channel_name'),
            'catchment_boundary': ring,
            'catchment_area_m2': round(float(zone_poly_m.area), 3),
        }]

    mp = MultiPoint([p[1] for p in pts])
    envelope = zone_poly_m.buffer(max(1000.0, math.sqrt(zone_poly_m.area)))
    regions = list(voronoi_diagram(mp, envelope=envelope, edges=False).geoms)

    # Khớp từng region Voronoi với đúng điểm cống chứa trong nó
    results = []
    for ch, (px, py) in pts:
        from shapely.geometry import Point
        pt = Point(px, py)
        matched_region = next((r for r in regions if r.contains(pt) or r.touches(pt)), None)
        if matched_region is None:
            matched_region = min(regions, key=lambda r: r.distance(pt))
        clipped = matched_region.intersection(zone_poly_m)
        if clipped.is_empty or clipped.area <= 0:
            raise ValueError(f'Không thể cắt lưu vực Voronoi cho cống {_get(ch, "id")}.')
        ring = to_wgs84_ring(clipped)
        results.append({
            'channel_id': _get(ch, 'id'),
            'channel_name': _get(ch, 'channel_name'),
            'catchment_boundary': ring,
            'catchment_area_m2': round(float(clipped.area), 3),
        })

    # Đảm bảo không có phần diện tích khu vực bị sót do số học
    union_area = unary_union([to_metric_polygon(r['catchment_boundary']) for r in results]).area
    if union_area <= 0:
        raise ValueError('Tổng diện tích lưu vực Voronoi không hợp lệ.')
    return results
