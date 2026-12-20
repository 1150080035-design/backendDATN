"""Engine thoat nuoc: chuyen mua thanh dong chao, phan bo va dieu khien may bom.

Moi cong la mot node cua mang luoi. Engine chay theo buoc thoi gian (time step)
va tai moi buoc:
  1. Tinh luong mua -> luong xay vao cong (runoff)
  2. Luong vao cong bi giu lai (storage) truoc ngan
  3. Bom rut nuoc -> dong chao qua may bom
  4. Xa qua cong/van -> chuyen nuoc sang cong ke tiep hoac ra bien
  5. Canh bao khi muc nuoc vuot nguong mat duong
"""
import math

# --- Tham so vat ly mac dinh ---
RAINFALL_RUNOFF_COEFF = 0.75   # He so chay doi: phan mua thanh dong chao
STORAGE_AREA_RATIO = 0.9       # He so dung cho luu vuc (m2) khi tinh dung tich
GATE_DISCHARGE_COEFF = 0.6     # He so luu luong qua van (Chezy don gian)
PUMP_EFFICIENCY = 0.75        # Hieu suat may bom
DT_SECONDS = 3600.0            # Buoc thoi gian 1 gio


def runoff_from_rainfall(rainfall_mm, duration_minutes, catchment_area_m2):
    """Chuyen luong mua (mm) thanh luu luong vao cong (m3/s).

    Luong mua mm/h -> met bien -> the tich vuot luu vuc -> chia cho thoi gian.
    """
    if rainfall_mm <= 0 or catchment_area_m2 <= 0:
        return 0.0

    hours = max(duration_minutes, 1) / 60.0
    rainfall_m = rainfall_mm / 1000.0
    volume_m3 = rainfall_m * catchment_area_m2 * RAINFALL_RUNOFF_COEFF
    return volume_m3 / (hours * 3600.0)


def pump_flow_m3s(capacity_m3h):
    """Chuyen cong suat (m3/h) sang luu luong (m3/s)."""
    return max(capacity_m3h, 0.0) / 3600.0


def gate_flow_m3s(head_m, gate_max_flow_m3s, gate_open):
    """Luu luong xa qua van xa ra bien.

    head_m: chenh lech muc nuoc giua cong va muc bien. Neu am -> khong xa duoc
    (van flap dong lai, nuoc bien chan nguoc).
    """
    if not gate_open or head_m <= 0:
        return 0.0
    # Chezy don gian: Q = C * sqrt(head) * max_flow
    return GATE_DISCHARGE_COEFF * math.sqrt(head_m) * gate_max_flow_m3s


def can_discharge(level_m, tide_level_m, gate):
    """Kiem tra van xa co xa duoc nuoc ra bien khong.

    Nguyen tac:
      - Van flap tu dong dong khi muc bien >= muc nuoc trong cong (chong chan nguoc)
      - Van trieu / van xa nhac chi mo khi muc bien thap hon nguong mo
    """
    if level_m <= tide_level_m:
        return False

    gate_type = getattr(gate, 'gate_type', 'Flap')
    threshold = getattr(gate, 'open_threshold_m', None)

    # Nuoc trong cong phai cao den mui van moi xa duoc.
    # Truoc muc nay cong ngam day nuoc (van chua/mo chua xa).
    if threshold is not None and level_m < threshold:
        return False

    if gate_type == 'Flap':
        # Van mot chieu: neu muc bien cao hon thi khong xa duoc
        return tide_level_m < (threshold if threshold is not None else level_m)

    # Van trieu: chi xa duoc khi trieu thap hon nguong mo
    return tide_level_m < threshold if threshold is not None else True


def pumping_needed(pumps, level_m, road_level_m, target_freeboard_m=0.15):
    """Chon may bom nao can bat dua tren muc nuoc hien tai.

    Quy tac dieu khien:
      - Bat may bom khi muc nuoc > start_level_m va muc nuoc < road_level - freeboard
      - Tat may bom khi muc nuoc <= stop_level_m
      - Uu tien bat may bom cong suat lon truoc (xa nuoc nhanh nhat)
    """
    start_actions = []
    stop_actions = []
    reason = []

    # Sap xep theo cong suat giam dan: may bom lon chay truoc
    ordered = sorted(pumps, key=lambda p: (p.capacity_m3h or 0), reverse=True)

    for pump in ordered:
        if pump.status in ('Fault', 'Maintenance'):
            continue

        start_level = pump.start_level_m if pump.start_level_m is not None else 1.0
        stop_level = pump.stop_level_m if pump.stop_level_m is not None else 0.5

        if pump.status == 'Running':
            # Dang chay: tat neu da rut duoc nuoc xuong nguong tat
            if level_m <= stop_level:
                stop_actions.append(pump.pump_name)
                reason.append(
                    f'{pump.pump_name}: muc nuoc {level_m:.2f}m <= nguong tat {stop_level:.2f}m -> tat')
        else:
            # Dang dung: bat neu muc nuoc vuot nguong bat
            # Chi bat neu chua sat mat duong (khong bat khi da ngap)
            if level_m >= start_level and level_m < (road_level_m or 0) - target_freeboard_m:
                start_actions.append(pump.pump_name)
                reason.append(
                    f'{pump.pump_name}: muc nuoc {level_m:.2f}m >= nguong bat {start_level:.2f}m -> bat')

    return {
        'start': start_actions,
        'stop': stop_actions,
        'reason': '; '.join(reason),
        'status': 'Emergency' if level_m >= (road_level_m or 0) else ('Running' if start_actions else 'Standby'),
    }


def topological_sort_channels(channels):
    """Sắp xếp topo mạng lưới cống từ thượng lưu đến hạ lưu (Kahn's algorithm)."""
    by_id = {c.id: c for c in channels}
    in_degree = {c.id: 0 for c in channels}
    for c in channels:
        ds_id = getattr(c, 'downstream_channel_id', None)
        if ds_id and ds_id in by_id and ds_id != c.id:
            in_degree[ds_id] += 1

    queue = [cid for cid, deg in in_degree.items() if deg == 0]
    ordered = []
    while queue:
        cid = queue.pop(0)
        node = by_id[cid]
        ordered.append(node)
        ds_id = getattr(node, 'downstream_channel_id', None)
        if ds_id and ds_id in in_degree:
            in_degree[ds_id] -= 1
            if in_degree[ds_id] == 0:
                queue.append(ds_id)

    # Nếu có chu trình dữ liệu, bổ sung các node còn lại để không bỏ sót
    if len(ordered) < len(channels):
        seen = {c.id for c in ordered}
        ordered.extend(c for c in channels if c.id not in seen)
    return ordered


def simulate_channel(channel, pumps, gates, rainfall_mm, duration_minutes,
                     initial_level_m, dt_seconds=DT_SECONDS,
                     tide_level_m=0.0, target_freeboard_m=0.15,
                     upstream_inflow_m3s=0.0):
    """Chay mo phong thuy vanh trong mot buoc thoi gian cho mot cong (co xet dong chay thuong luu).

    Returns dict voi muc nuoc moi, luu luong vao, luu luong bom, luu luong xa va dong chuyen ha luu.
    """
    catchment = channel.catchment_area_m2 or 50000.0
    invert = channel.invert_level_m or 0.0
    road_level = channel.road_level_m if channel.road_level_m is not None else 1.5
    slope = max(getattr(channel, 'slope', 0.002) or 0.002, 0.0001)

    # 1. Luong mua + dong chay tu cong thuong luu -> tong luu luong vao
    inflow = runoff_from_rainfall(rainfall_mm, duration_minutes, catchment) + max(0.0, upstream_inflow_m3s)

    # 2. Luu truoc ngan (storage) - dung tich chua nuoc trong cong
    storage_area = channel.storage_area_m2 or 15000.0
    level = initial_level_m

    # 3. Luu luong bom (may bom dang chay)
    pumping = 0.0
    for pump in pumps:
        if pump.status == 'Running':
            pumping += pump_flow_m3s(pump.capacity_m3h) * PUMP_EFFICIENCY

    # 4. Luu luong xa qua van/cong ra bien hoac tu chay xuong cong ha luu
    discharge = 0.0
    for gate in gates:
        head = level - tide_level_m
        if can_discharge(level, tide_level_m, gate):
            discharge += gate_flow_m3s(head, gate.max_flow_m3s or 0.0, True)

    gravity_to_downstream = 0.0
    if getattr(channel, 'downstream_channel_id', None) and level > invert:
        # Lưu lượng tự chảy tỷ lệ với độ đầy tương đối và căn bậc hai độ dốc (Manning đơn giản hóa)
        span = max(road_level - invert, 0.1)
        fill_ratio = min(max((level - invert) / span, 0.0), 1.5)
        cap = getattr(channel, 'capacity_m3s', 2.0) or 2.0
        gravity_to_downstream = cap * (fill_ratio ** (5.0 / 3.0)) * min(1.0, math.sqrt(slope / 0.002))

    # Khong xa qua tong luong co san trong buoc thoi gian
    max_available_outflow = inflow + max(0.0, (level - invert) * storage_area / max(dt_seconds, 1.0))
    if discharge + gravity_to_downstream > max_available_outflow:
        scale = max_available_outflow / max(discharge + gravity_to_downstream, 1e-9)
        discharge *= scale
        gravity_to_downstream *= scale

    # 5. Cap nhat muc nuoc
    net_volume = (inflow - pumping - discharge - gravity_to_downstream) * dt_seconds
    level = level + net_volume / storage_area if storage_area > 0 else level

    # Khong duoi muc nuoc xuong duoi day cong
    level = max(level, invert)

    return {
        'channel_id': channel.id,
        'channel_name': channel.channel_name,
        'level_m': round(level, 4),
        'inflow_m3s': round(inflow, 4),
        'upstream_inflow_m3s': round(upstream_inflow_m3s, 4),
        'pumping_m3s': round(pumping, 4),
        'discharge_m3s': round(discharge, 4),
        'outflow_to_downstream_m3s': round(gravity_to_downstream, 4),
        'freeboard_m': round(road_level - level, 4),
        'overflow': level >= road_level,
    }
