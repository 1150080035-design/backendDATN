"""Khoanh vung thanh pho Nha Trang va phan bo may bom theo khu vuc.

Y tuong:
  1. Lay cac truc duong chinh tu OSM lam "xương" cua mang luoi (duong cong lon).
  2. Sinh luoi diem neo phu deu toan thanh pho (chua loi sang OSM).
  3. Dung phep Voronoi de moi khu vuc co ranh gioi chan khoang cach deu nhau,
     tuc la moi khu vuc phu deu mot phan cua Nha Trang.
  4. Moi khu vuc gan mot diem "cua" tren truc duong -> dat may bom duoi duong cong
     tai diem do, khong clustering lai sat nhau.
  5. Tinh nguong % tu dong bat may bom: muc nuoc bao cao theo % dung tich cong,
     nhung nguong duoc chon de "co du an toan" truoc khi tran qua mat duong.
"""
import math

# --- Tham so vat ly mac dinh (dong bo voi core.services.engine) ---
RAINFALL_RUNOFF_COEFF = 0.75   # He so chay doi
PUMP_EFFICIENCY = 0.75         # Hieu suat may bom

# --------------------------------------------------------------------------
# Tham so hinh hoc
# --------------------------------------------------------------------------

EARTH_RADIUS_M = 6371000.0

# Do phan gian toi thieu giua hai khu vuc (m) - dung de loai bo diem neo sat nhau
MIN_ANCHOR_SPACING_M = 900.0

# Ty le dien tich luu vuc ban phu cho moi khu vuc theo dien tich khu vuc
CATCHMENT_PER_ZONE_RATIO = 0.85

# Cong suat bom co so tren luu vuc (m3/h cho moi 10000 m2 luu vuc)
CAPACITY_PER_10K_CATCHMENT = 1200.0

# He so nhom theo vai tro cua cung trong khu vuc
ROLE_WEIGHT = {
    'Main': 1.35,       # cung chinh: gom nuoc tu ca khu vuc
    'Outfall': 1.25,    # dau ra: xa nuoc ra bien
    'Interceptor': 1.00,  # giu nuoc
    'Branch': 0.85,     # nhanh
}


# --------------------------------------------------------------------------
# Tien ich hinh hoc
# --------------------------------------------------------------------------

def haversine_m(lat1, lon1, lat2, lon2):
    """Khoang cach (m) giua hai diem WGS84."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlam / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def polygon_area_m2(polygon):
    """Dien tich (m2) cua da giac lat/lon, xap xi bang phuong phuc toan cuc."""
    if len(polygon) < 3:
        return 0.0
    # Chuyen sang met (phuong phuc Equirectangular, du cho quy mo thành pho)
    lat0 = math.radians(sum(p[0] for p in polygon) / len(polygon))
    pts = [(math.radians(lon) * EARTH_RADIUS_M * math.cos(lat0),
            math.radians(lat) * EARTH_RADIUS_M) for lat, lon in polygon]
    total = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        total += x1 * y2 - x2 * y1
    return abs(total) / 2.0


def polygon_centroid(polygon):
    """Toa do trong tam da giac."""
    if not polygon:
        return (0.0, 0.0)
    return (sum(p[0] for p in polygon) / len(polygon),
            sum(p[1] for p in polygon) / len(polygon))


# --------------------------------------------------------------------------
# Voronoi
# --------------------------------------------------------------------------

def _clip_halfplane(poly, a, b, c):
    """Cat da giac voi nua mat phang A*x + B*y <= C.

    Toa do x = lon, y = lat (xac x) cho phuong phuc toan cuc.
    """
    if not poly:
        return []

    def f(p):
        return a * p[1] + b * p[0] - c

    out = []
    for i in range(len(poly)):
        cur = poly[i]
        prev = poly[i - 1]
        fc = f(cur)
        fp = f(prev)
        cur_in = fc <= 1e-12
        prev_in = fp <= 1e-12

        if cur_in != prev_in:
            den = fp - fc
            if abs(den) > 1e-18:
                t = fp / den
                out.append((prev[0] + t * (cur[0] - prev[0]),
                            prev[1] + t * (cur[1] - prev[1])))
        if cur_in:
            out.append(cur)
    return out


def voronoi_cells(sites, boundary):
    """Phan chia mat phang thanh cac o Voronoi.

    Args:
        sites: danh sach diem neo [[lat, lon], ...]
        boundary: da giac bao phu toan bo vung [[lat, lon], ...]
    Returns:
        danh sach da giac, moi phan tuong ung voi 1 site.
    """
    cells = []
    n = len(sites)
    for i in range(n):
        cell = list(boundary)
        xi, yi = sites[i][1], sites[i][0]
        for j in range(n):
            if i == j:
                continue
            xj, yj = sites[j][1], sites[j][0]
            # |P-si|^2 <= |P-sj|^2  <=>  2(xj-xi)x + 2(yj-yi)y <= xj^2+yj^2-xi^2-yi^2
            a = 2.0 * (xj - xi)
            b = 2.0 * (yj - yi)
            c = xj * xj + yj * yj - xi * xi - yi * yi
            cell = _clip_halfplane(cell, a, b, c)
            if len(cell) < 3:
                break
        cells.append(cell)
    return cells


# --------------------------------------------------------------------------
# Sinh luoi diem neo
# --------------------------------------------------------------------------

def generate_anchor_grid(bounds, spacing_m):
    """Sinh luoi diem neo phu deu mot vung hinh chu nhat.

    Args:
        bounds: (min_lat, max_lat, min_lon, max_lon)
        spacing_m: khoang cach giua cac diem neo (m)
    Returns:
        danh sach [lat, lon]
    """
    min_lat, max_lat, min_lon, max_lon = bounds
    lat_span = haversine_m(min_lat, min_lon, max_lat, min_lon)
    lon_span = haversine_m(min_lat, min_lon, min_lat, max_lon)

    n_lat = max(1, int(round(lat_span / spacing_m)))
    n_lon = max(1, int(round(lon_span / spacing_m)))

    points = []
    for i in range(n_lat + 1):
        for j in range(n_lon + 1):
            lat = min_lat + (max_lat - min_lat) * i / n_lat
            lon = min_lon + (max_lon - min_lon) * j / n_lon
            points.append([lat, lon])
    return points


def snap_points_to_roads(points, road_lines, max_dist=0.006):
    """Gan diem neo vao duong OSM gan nhat de may bom nam dung duong cong."""
    out = []
    for lat, lon in points:
        best = None
        for line in road_lines:
            for i in range(len(line) - 1):
                a = line[i]
                b = line[i + 1]
                d, proj = _point_to_segment((lat, lon), a, b)
                if best is None or d < best[0]:
                    best = (d, proj)
        if best and best[0] <= max_dist:
            out.append(best[1])
        else:
            out.append([lat, lon])
    return out


def _point_to_segment(pt, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    l2 = dx * dx + dy * dy
    if l2 == 0:
        return math.hypot(pt[0] - a[0], pt[1] - a[1]), a
    t = max(0.0, min(1.0, ((pt[0] - a[0]) * dx + (pt[1] - a[1]) * dy) / l2))
    proj = (a[0] + t * dx, a[1] + t * dy)
    return math.hypot(pt[0] - proj[0], pt[1] - proj[1]), proj


def thin_points(points, min_spacing_m):
    """Loai bo cac diem neo sat nhau qua min_spacing_m (lay theo thu tu uu tien)."""
    kept = []
    for p in points:
        if all(haversine_m(p[0], p[1], q[0], q[1]) >= min_spacing_m for q in kept):
            kept.append(p)
    return kept


# --------------------------------------------------------------------------
# Phan bo may bom
# --------------------------------------------------------------------------

def distribute_capacity(total_capacity_m3h, zones_weights):
    """Chia tong cong suat bom theo trong so tung khu vuc.

    Args:
        total_capacity_m3h: tong cong suat can phan bo
        zones_weights: danh sach (zone_key, weight)
    Returns:
        dict {zone_key: capacity_m3h}
    """
    total_weight = sum(w for _, w in zones_weights)
    if total_weight <= 0:
        return {k: 0.0 for k, _ in zones_weights}

    raw = {k: total_capacity_m3h * w / total_weight for k, w in zones_weights}
    # Lam tron xuong boi so nguyen, phan du chuyen cho khu vuc lon nhat
    floors = {k: int(v // 100) * 100 for k, v in raw.items()}
    remainders = sorted(
        ((raw[k] - floors[k], k) for k in raw), key=lambda x: -x[0])
    leftover = total_capacity_m3h - sum(floors.values())
    for i in range(int(leftover // 100)):
        floors[remainders[i % len(remainders)][1]] += 100
    return floors


def compute_pump_threshold(channel, design_rain_mm_h=50.0, response_minutes=60.0,
                            gate_block_minutes=180.0, safety_head_m=0.15,
                            catchment_area_m2=None, total_capacity_m3h=None):
    """Tinh nguong muc nuoc de may bom bat, theo % dung tich cong.

    Bai toan an toan: nguong phai dam bao muc nuoc KHONG BAO GIO tran qua mat
    duong, ke ca khi van xa dang kha (trieu cao) va khong xay duoc nuoc ra bien.

    Ky su diep:
      1. Luong vao lon nhat khi mua thiet ke:
             Q_in = C_doi * P * A / (t * 3600)                       [m3/s]
      2. Luong bom:
             Q_pump = Cong_suat * hieu_suat / 3600                    [m3/s]
      3. Tinh nguong theo 2 khu vuc an toan:

         (a) Khu vuc phan ung (van xa van hoat dong, bom bat):
             Trong thoi gian phan ung T_resp, muc nuoc tang toc do
             (Q_in - Q_pump)/S. De con thoi gian canh bao + bao ve, can:
                 threshold <= road_level - safety - rise_resp

         (b) Khu vuc keo van xa (trieu cao, van xa kha, KHONG xay duoc):
             Trong T_block gio, nuoc chi duoc rut ra bang bom:
                 threshold + rise_block <= road_level - safety
             => threshold <= road_level - safety - rise_block

         Nguong chon la min(cua (a) va (b)), nhung khong duoc thap hon 20%
         chieu cao cong (de may bom khong chay can, va de muc nuoc duoc
         phong hoat dong nhanh khi bom bat).

    Returns:
        (threshold_m, threshold_pct, info)
    """
    invert = channel.invert_level_m or 0.0
    road = channel.road_level_m if channel.road_level_m is not None else 1.5
    height = max(road - invert, 0.1)
    storage = channel.storage_area_m2 or 15000.0
    catchment = catchment_area_m2 if catchment_area_m2 is not None else (
        channel.catchment_area_m2 or 50000.0)

    # 1. Luong vao lon nhat
    hours = max(response_minutes, 1) / 60.0
    q_in = (RAINFALL_RUNOFF_COEFF * (design_rain_mm_h / 1000.0) * catchment
            / (hours * 3600.0))

    # 2. Luong bom
    q_pump = 0.0
    if total_capacity_m3h:
        q_pump = total_capacity_m3h * PUMP_EFFICIENCY / 3600.0

    # 3. Tang muc nuoc
    def rise(q_net, minutes):
        return max(0.0, q_net) * (minutes * 60.0) / storage if storage > 0 else 0.0

    # (a) Khu vuc phan ung
    rise_resp = rise(q_in - q_pump, response_minutes)
    limit_a = road - safety_head_m - rise_resp

    # (b) Khu vuc keo van xa
    rise_block = rise(q_in - q_pump, gate_block_minutes)
    limit_b = road - safety_head_m - rise_block

def compute_pump_threshold(channel, design_rain_mm_h=50.0, response_minutes=60.0,
                            gate_block_minutes=180.0, safety_head_m=0.15,
                            min_start_head_m=0.80, max_start_pct=75.0,
                            n_pumps_total=None, catchment_area_m2=None,
                            total_capacity_m3h=None):
    """Tinh nguong muc nuoc de may bom bat, theo % dung tich cong.

    Bai toan an toan: nguong phai dam bao muc nuoc KHONG BAO GIO tran qua mat
    duong, ke ca khi van xa dang kha (trieu cao) va khong xay duoc nuoc ra bien.

    Ky su diep:
      1. Luong vao lon nhat khi mua thiet ke:
             Q_in = C_doi * P * A / (t * 3600)                       [m3/s]
      2. Luong bom theo kich ban N-1 (mot may bom lon nhat suy hong):
             Q_pump = Cong_suat * hieu_suat * (n-1)/n / 3600          [m3/s]
      3. Tinh nguong theo 3 khu vuc an toan:

         (a) Khu vuc phan ung (van xa van hoat dong):
             Trong T_resp, muc nuoc tang toc do (Q_in - Q_pump)/S. Can:
                 threshold <= road_level - rise_resp

         (b) Khu vuc keo van xa (trieu cao, van xa kha, KHONG xay duoc):
             Trong T_block gio, nuoc chi duoc rut bang bom:
                 threshold <= road_level - rise_block

         (c) Chat khoang cach an toan co dinh: bom phai bat truoc mat duong
             it nhat min_start_head_m, va som hon max_start_pct chieu cao cong.

    Returns:
        (threshold_m, threshold_pct, info)
    """
    invert = channel.invert_level_m or 0.0
    road = channel.road_level_m if channel.road_level_m is not None else 1.5
    height = max(road - invert, 0.1)
    storage = channel.storage_area_m2 or 15000.0
    catchment = catchment_area_m2 if catchment_area_m2 is not None else (
        channel.catchment_area_m2 or 50000.0)

    # 1. Luong vao lon nhat
    hours = max(response_minutes, 1) / 60.0
    q_in = (RAINFALL_RUNOFF_COEFF * (design_rain_mm_h / 1000.0) * catchment
            / (hours * 3600.0))

    # 2. Luong bom - kich ban N-1 (mot may bom lon nhat suy hong)
    q_pump = 0.0
    if total_capacity_m3h:
        q_pump = total_capacity_m3h * PUMP_EFFICIENCY / 3600.0
        if n_pumps_total and n_pumps_total > 1:
            q_pump *= (n_pumps_total - 1) / n_pumps_total

    # 3. Tang muc nuoc
    def rise(q_net, minutes):
        return max(0.0, q_net) * (minutes * 60.0) / storage if storage > 0 else 0.0

    rise_resp = rise(q_in - q_pump, response_minutes)
    limit_resp = road - rise_resp

    rise_block = rise(q_in - q_pump, gate_block_minutes)
    limit_block = road - rise_block

    # (c) Khoang cach an toan co dinh
    limit_safe = road - min_start_head_m

    raw_limit = min(limit_resp, limit_block, limit_safe)

    # Gioi han tren (khong bat qua som) va duoi (khong bao gio qua mat duong)
    max_limit = invert + height * (max_start_pct / 100.0)
    min_limit = invert + height * 0.20

    threshold = max(min_limit, min(raw_limit, max_limit))
    pct = (threshold - invert) / height * 100.0
    pct = max(10.0, min(95.0, pct))

    if q_pump >= q_in:
        rule = 'Bom du (N-1 van kip) -> bat som o %.0f%%' % pct
    else:
        binding = 'keo van xa' if limit_block <= limit_resp else 'phan ung'
        rule = 'Bom thieu %.0f%% luong vao (N-1) -> gioi han theo %s' % (
            (1 - q_pump / q_in) * 100, binding)

    info = {
        'q_in_m3s': round(q_in, 4),
        'q_pump_m3s': round(q_pump, 4),
        'deficit_pct': round(max(0.0, (1 - q_pump / q_in)) * 100, 1) if q_in else 0.0,
        'rise_response_m': round(rise_resp, 3),
        'rise_gate_block_m': round(rise_block, 3),
        'binding_limit_m': round(raw_limit, 3),
        'rule': rule,
        'design_rain_mm_h': design_rain_mm_h,
        'response_minutes': response_minutes,
        'gate_block_minutes': gate_block_minutes,
        'safety_head_m': safety_head_m,
        'min_start_head_m': min_start_head_m,
    }
    return threshold, round(pct, 1), info


def level_to_pct(channel, level_m):
    """Chuyen muc nuoc thanh phan tram (%) dung tich cong."""
    invert = channel.invert_level_m or 0.0
    road = channel.road_level_m if channel.road_level_m is not None else 1.5
    height = max(road - invert, 0.1)
    return round(max(0.0, min(100.0, (level_m - invert) / height * 100.0)), 1)


def pct_to_level(channel, pct):
    """Chuyen phan tram (%) thanh muc nuoc (m)."""
    invert = channel.invert_level_m or 0.0
    road = channel.road_level_m if channel.road_level_m is not None else 1.5
    height = max(road - invert, 0.1)
    return round(invert + height * max(0.0, min(100.0, pct)) / 100.0, 3)


def rainfall_reach_factor(distance_m, radius_m):
    """He so pho mua cho 1 cung: 1.0 trong tam, giam dan ra ngoai.

    Dung de pho mua theo ban kinh khong dung danh sach cung chay het.
    """
    if distance_m >= radius_m:
        return 0.0
    r = distance_m / radius_m
    return (1.0 - r * r) ** 2


def weighted_rainfall_for_channel(channel, rain_event):
    """Luong mua quy doi cho 1 cung, dua tren khoang cach den tam bao mua."""
    if rain_event is None:
        return 0.0
    d = haversine_m(channel.latitude, channel.longitude,
                    rain_event.center_latitude, rain_event.center_longitude)
    factor = rainfall_reach_factor(d, rain_event.radius_m)
    return rain_event.rainfall_mm * factor
