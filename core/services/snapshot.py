"""Xây dựng, kiểm tra hợp lệ và băm bất biến Snapshot cho SimulationRun (Spec.md §2 & §9.1)."""
import hashlib
import json
import math

from core.models import DrainageChannel, DrainageZone, Gate, Pump
from core.services import geometry

ENGINE_VERSION = '2.0.0'
SCHEMA_VERSION = 'fdss-snapshot-v2'
ALLOWED_STRATEGIES = {'no_pump', 'threshold', 'network_mpc', 'ml_assisted_mpc'}
SUPPORTED_DT_SECONDS = (30, 60)
MAX_DURATION_SECONDS = 86400
MAX_CHANNELS = 100
MAX_PUMPS = 100
MAX_RAIN_EVENTS = 20
DEFAULT_OBJECTIVE_WEIGHTS = {'flood': 100.0, 'energy': 1.0, 'switching': 0.1}


class SnapshotValidationError(Exception):
    """Lỗi validation có cấu trúc chuẩn Spec.md §9.1."""

    def __init__(self, fields, message='Cấu hình mô phỏng không hợp lệ.'):
        super().__init__(message)
        self.message = message
        self.fields = fields


def _is_finite(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def canonical_json(obj):
    """Serialize JSON chuẩn hóa để tính SHA-256 ổn định."""
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def compute_topology_hash(nodes, pumps, gates):
    """Hash cấu trúc vật lý mạng (không gồm state, timer hoặc lịch sự cố)."""
    topo = {
        'schema_version': SCHEMA_VERSION,
        'nodes': nodes,
        'pumps': pumps,
        'gates': gates,
    }
    return hashlib.sha256(canonical_json(topo).encode('utf-8')).hexdigest()


def compute_snapshot_hash(snapshot_dict):
    """Hash toàn bộ snapshot (gồm state, config, seed, dt; không gồm strategy hay hash)."""
    payload = {
        'schema_version': snapshot_dict['schema_version'],
        'engine_version': snapshot_dict['engine_version'],
        'nodes': snapshot_dict['nodes'],
        'pumps': snapshot_dict['pumps'],
        'gates': snapshot_dict['gates'],
        'initial_state': snapshot_dict['initial_state'],
        'config': snapshot_dict['config'],
        'seed': snapshot_dict['seed'],
        'dt_seconds': snapshot_dict['dt_seconds'],
    }
    if 'channel_display' in snapshot_dict:
        payload['channel_display'] = snapshot_dict['channel_display']
    return hashlib.sha256(canonical_json(payload).encode('utf-8')).hexdigest()


def _validate_and_normalize_config(raw_config, pump_ids, pumps_by_id, errors):
    if not isinstance(raw_config, dict):
        errors['config'] = ['config phải là một object JSON.']
        return {}

    allowed_keys = {'duration_seconds', 'rain_events', 'tide_series', 'pump_events', 'objective_weights'}
    unknown = set(raw_config.keys()) - allowed_keys
    if unknown:
        for k in sorted(unknown):
            errors[f'config.{k}'] = ['Trường không được hỗ trợ.']

    duration = raw_config.get('duration_seconds', 3600)
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration):
        errors['config.duration_seconds'] = ['duration_seconds phải là số nguyên dương.']
        duration = 3600
    else:
        duration = int(duration)
        if duration < 1 or duration > MAX_DURATION_SECONDS:
            errors['config.duration_seconds'] = [f'duration_seconds phải trong [1, {MAX_DURATION_SECONDS}].']

    # Rain events
    rain_events_raw = raw_config.get('rain_events')
    if rain_events_raw is None or not isinstance(rain_events_raw, list):
        errors['config.rain_events'] = ['config.rain_events là bắt buộc và phải là danh sách.']
        rain_events = []
    else:
        if len(rain_events_raw) > MAX_RAIN_EVENTS:
            errors['config.rain_events'] = [f'Tối đa {MAX_RAIN_EVENTS} vùng mưa mỗi lượt chạy.']
        rain_events = []
        for idx, ev in enumerate(rain_events_raw):
            if not isinstance(ev, dict):
                errors[f'config.rain_events.{idx}'] = ['Mỗi vùng mưa phải là object.']
                continue
            lat = ev.get('latitude')
            lon = ev.get('longitude')
            rad = ev.get('radius_m')
            intensity = ev.get('intensity_mm_h')
            start_s = ev.get('start_seconds', 0)
            dur_s = ev.get('duration_seconds', duration)
            if not (_is_finite(lat) and -90 <= lat <= 90):
                errors[f'config.rain_events.{idx}.latitude'] = ['latitude không hợp lệ.']
            if not (_is_finite(lon) and -180 <= lon <= 180):
                errors[f'config.rain_events.{idx}.longitude'] = ['longitude không hợp lệ.']
            if not (_is_finite(rad) and rad > 0):
                errors[f'config.rain_events.{idx}.radius_m'] = ['radius_m phải > 0.']
            if not (_is_finite(intensity) and intensity >= 0):
                errors[f'config.rain_events.{idx}.intensity_mm_h'] = ['intensity_mm_h phải >= 0.']
            if not (_is_finite(start_s) and 0 <= start_s < duration):
                errors[f'config.rain_events.{idx}.start_seconds'] = ['start_seconds phải trong [0, duration_seconds).']
            if not (_is_finite(dur_s) and dur_s > 0):
                errors[f'config.rain_events.{idx}.duration_seconds'] = ['duration_seconds phải > 0.']
            rain_events.append({
                'latitude': float(lat) if _is_finite(lat) else 0.0,
                'longitude': float(lon) if _is_finite(lon) else 0.0,
                'radius_m': float(rad) if _is_finite(rad) else 0.0,
                'intensity_mm_h': float(intensity) if _is_finite(intensity) else 0.0,
                'start_seconds': float(start_s) if _is_finite(start_s) else 0.0,
                'duration_seconds': float(dur_s) if _is_finite(dur_s) else 0.0,
            })

    # Tide series
    tide_raw = raw_config.get('tide_series', [{'time_seconds': 0, 'level_m': 0.0}])
    tide_series = []
    if not isinstance(tide_raw, list) or len(tide_raw) == 0:
        errors['config.tide_series'] = ['tide_series phải là danh sách không rỗng.']
    else:
        prev_t = None
        for idx, pt in enumerate(tide_raw):
            if not isinstance(pt, dict):
                errors[f'config.tide_series.{idx}'] = ['Mỗi điểm triều phải là object.']
                continue
            t_s = pt.get('time_seconds')
            lv = pt.get('level_m')
            if not (_is_finite(t_s) and t_s >= 0):
                errors[f'config.tide_series.{idx}.time_seconds'] = ['time_seconds phải >= 0.']
            elif prev_t is not None and t_s <= prev_t:
                errors[f'config.tide_series.{idx}.time_seconds'] = ['time_seconds phải tăng nghiêm ngặt.']
            if not _is_finite(lv):
                errors[f'config.tide_series.{idx}.level_m'] = ['level_m phải là số hữu hạn.']
            if _is_finite(t_s):
                prev_t = float(t_s)
            tide_series.append({
                'time_seconds': float(t_s) if _is_finite(t_s) else 0.0,
                'level_m': float(lv) if _is_finite(lv) else 0.0,
            })

    # Pump events (Spec.md §9.2): validate kiểu từng event TRƯỚC khi sort để tránh TypeError/500
    pump_events_raw = raw_config.get('pump_events', [])
    pump_events = []
    if not isinstance(pump_events_raw, list):
        errors['config.pump_events'] = ['pump_events phải là danh sách.']
    else:
        valid_events_indexed = []
        for idx, ev in enumerate(pump_events_raw):
            if not isinstance(ev, dict):
                errors[f'config.pump_events.{idx}'] = ['Sự kiện bơm phải là object.']
                continue
            t_s = ev.get('time_seconds')
            pid = ev.get('pump_id')
            avail = ev.get('availability')
            ev_ok = True
            if not (_is_finite(t_s) and 0 <= t_s < duration):
                errors[f'config.pump_events.{idx}.time_seconds'] = ['time_seconds phải trong [0, duration_seconds).']
                ev_ok = False
            if isinstance(pid, bool) or not isinstance(pid, int) or pid not in pump_ids:
                errors[f'config.pump_events.{idx}.pump_id'] = ['Bơm không thuộc mạng mô phỏng.']
                ev_ok = False
            if avail not in ('Available', 'Fault', 'Maintenance'):
                errors[f'config.pump_events.{idx}.availability'] = ['availability chỉ nhận Available, Fault hoặc Maintenance.']
                ev_ok = False
            if ev_ok:
                valid_events_indexed.append((idx, float(t_s), int(pid), avail))

        seen_pid_t = set()
        cur_avail = {pid: pumps_by_id[pid]['initial_availability'] for pid in pump_ids}
        for idx, t_val, pid_val, avail_val in sorted(valid_events_indexed, key=lambda x: (x[1], x[2], x[0])):
            pair = (pid_val, t_val)
            if pair in seen_pid_t:
                errors[f'config.pump_events.{idx}.time_seconds'] = ['Trùng thời điểm sự kiện cho cùng máy bơm.']
                continue
            seen_pid_t.add(pair)
            if cur_avail.get(pid_val) == avail_val:
                errors[f'config.pump_events.{idx}.availability'] = ['Sự kiện lặp lại trạng thái hiện tại, không có chuyển đổi.']
                continue
            cur_avail[pid_val] = avail_val
            pump_events.append({
                'time_seconds': t_val,
                'pump_id': pid_val,
                'availability': avail_val,
            })

    # Objective weights
    weights_raw = raw_config.get('objective_weights', DEFAULT_OBJECTIVE_WEIGHTS)
    weights = {}
    if not isinstance(weights_raw, dict):
        errors['config.objective_weights'] = ['objective_weights phải là object.']
    else:
        for key in ('flood', 'energy', 'switching'):
            w = weights_raw.get(key, DEFAULT_OBJECTIVE_WEIGHTS[key])
            if not (_is_finite(w) and w >= 0):
                errors[f'config.objective_weights.{key}'] = [f'Trọng số {key} phải >= 0 và hữu hạn.']
            else:
                weights[key] = float(w)

    return {
        'duration_seconds': duration,
        'rain_events': rain_events,
        'tide_series': tide_series,
        'pump_events': pump_events,
        'objective_weights': weights,
    }


def build_and_validate_snapshot(
    config,
    strategy='network_mpc',
    seed=42,
    dt_seconds=60,
    initial_levels_m=None,
    initial_pumps=None,
    channels_qs=None,
    pumps_qs=None,
    gates_qs=None,
    supported_dt=SUPPORTED_DT_SECONDS,
):
    """Resolve DB network -> snapshot bất biến, validate toàn bộ theo Spec.md §2 & §9.1."""
    errors = {}

    if strategy not in ALLOWED_STRATEGIES:
        errors['strategy'] = [f'strategy phải thuộc {sorted(ALLOWED_STRATEGIES)}.']
    if isinstance(seed, bool) or not isinstance(seed, int):
        errors['seed'] = ['seed phải là số nguyên.']
    if isinstance(dt_seconds, bool) or dt_seconds not in supported_dt:
        errors['dt_seconds'] = [f'dt_seconds phải thuộc {list(supported_dt)}.']

    channels = list(
        (channels_qs if channels_qs is not None else DrainageChannel.objects.filter(is_active=True))
        .order_by('id')
    )
    if not channels:
        errors['network'] = ['Mạng lưới chưa có cống nào đang hoạt động.']
    if len(channels) > MAX_CHANNELS:
        errors['network'] = [f'Số cống hoạt động vượt giới hạn ({MAX_CHANNELS}).']

    active_channel_ids = {c.id for c in channels}
    channels_by_id = {c.id: c for c in channels}

    # Validate nodes
    nodes = []
    zone_catchments = {}
    for ch in channels:
        if not _is_finite(ch.invert_level_m) or not _is_finite(ch.road_level_m):
            errors[f'channels.{ch.id}.level'] = ['Cao độ đáy/mặt đường phải hữu hạn.']
        elif ch.road_level_m <= ch.invert_level_m:
            errors[f'channels.{ch.id}.road_level_m'] = ['road_level_m phải > invert_level_m.']

        if not _is_finite(ch.storage_area_m2) or ch.storage_area_m2 <= 0:
            errors[f'channels.{ch.id}.storage_area_m2'] = ['storage_area_m2 phải > 0.']
        if not _is_finite(ch.runoff_coefficient) or not (0.0 <= ch.runoff_coefficient <= 1.0):
            errors[f'channels.{ch.id}.runoff_coefficient'] = ['runoff_coefficient phải trong [0, 1].']
        if not _is_finite(ch.capacity_m3s) or ch.capacity_m3s < 0:
            errors[f'channels.{ch.id}.capacity_m3s'] = ['capacity_m3s phải >= 0.']
        if not _is_finite(ch.conductance_m2s) or ch.conductance_m2s < 0:
            errors[f'channels.{ch.id}.conductance_m2s'] = ['conductance_m2s phải >= 0.']

        if ch.downstream_channel_id is not None:
            if ch.downstream_channel_id == ch.id:
                errors[f'channels.{ch.id}.downstream_channel'] = ['Cống không được tự nối vào chính nó.']
            elif ch.downstream_channel_id not in active_channel_ids:
                errors[f'channels.{ch.id}.downstream_channel'] = ['Cống hạ lưu không tồn tại hoặc không hoạt động.']

        ring = []
        has_rain = isinstance(config, dict) and bool(config.get('rain_events'))
        if ch.catchment_boundary:
            try:
                ring = geometry.normalize_ring_to_geojson(ch.catchment_boundary)
                geometry.to_metric_polygon(ring)
                zone_catchments.setdefault(ch.zone_id, []).append((ch.id, ring))
            except ValueError as exc:
                errors[f'channels.{ch.id}.catchment_boundary'] = [str(exc)]
        elif has_rain:
            errors[f'channels.{ch.id}.catchment_boundary'] = ['Cống hoạt động chưa có polygon lưu vực (catchment_boundary) khi mô phỏng mưa.']

        nodes.append({
            'id': ch.id,
            'zone_id': ch.zone_id,
            'invert_level_m': float(ch.invert_level_m),
            'road_level_m': float(ch.road_level_m),
            'storage_area_m2': float(ch.storage_area_m2),
            'runoff_coefficient': float(ch.runoff_coefficient),
            'catchment_boundary': ring,
            'downstream_channel_id': ch.downstream_channel_id,
            'capacity_m3s': float(ch.capacity_m3s),
            'conductance_m2s': float(ch.conductance_m2s),
        })

    # Kiểm tra polygon lưu vực trong từng khu vực không vượt ranh giới / không chồng lấn
    zones_by_id = {z.id: z for z in DrainageZone.objects.filter(id__in=[zid for zid in zone_catchments if zid])}
    for zid, pairs in zone_catchments.items():
        z_bound = zones_by_id[zid].boundary if zid and zid in zones_by_id else None
        try:
            geometry.validate_catchments_for_zone(z_bound, pairs)
        except ValueError as exc:
            errors[f'zones.{zid or "none"}.catchments'] = [str(exc)]

    # Validate pumps
    pumps_list = list(
        (pumps_qs if pumps_qs is not None else Pump.objects.select_related('station').all()).order_by('id')
    )
    active_pumps = [p for p in pumps_list if p.channel_id in active_channel_ids]
    if len(active_pumps) > MAX_PUMPS:
        errors['pumps'] = [f'Số bơm vượt giới hạn ({MAX_PUMPS}).']

    pumps_snap = []
    pumps_meta_by_id = {}
    for p in active_pumps:
        if p.destination_type == 'Unconfigured':
            errors[f'pumps.{p.id}.destination_type'] = [f'Bơm "{p.pump_name}" chưa cấu hình đích (Unconfigured).']
        elif p.destination_type == 'Channel':
            if p.destination_channel_id is None:
                errors[f'pumps.{p.id}.destination_channel'] = ['Bơm kiểu Channel phải có cống đích.']
            elif p.destination_channel_id == p.channel_id:
                errors[f'pumps.{p.id}.destination_channel'] = ['Cống đích của bơm không được trùng cống nguồn.']
            elif p.destination_channel_id not in active_channel_ids:
                errors[f'pumps.{p.id}.destination_channel'] = ['Cống đích của bơm không tồn tại hoặc không hoạt động.']
        elif p.destination_type == 'External':
            if p.destination_channel_id is not None:
                errors[f'pumps.{p.id}.destination_channel'] = ['Bơm External phải để trống destination_channel.']
        else:
            errors[f'pumps.{p.id}.destination_type'] = ['destination_type không hợp lệ.']

        if not _is_finite(p.capacity_m3h) or p.capacity_m3h < 0:
            errors[f'pumps.{p.id}.capacity_m3h'] = ['capacity_m3h phải >= 0.']
        if not _is_finite(p.power_kw) or p.power_kw < 0:
            errors[f'pumps.{p.id}.power_kw'] = ['power_kw phải >= 0.']

        ch_src = channels_by_id[p.channel_id]
        if not (_is_finite(p.start_level_m) and _is_finite(p.stop_level_m)):
            errors[f'pumps.{p.id}.levels'] = ['start_level_m và stop_level_m phải hữu hạn.']
        elif not (p.start_level_m > p.stop_level_m >= ch_src.invert_level_m):
            errors[f'pumps.{p.id}.levels'] = ['Yêu cầu start_level_m > stop_level_m >= invert_level_m của cống nguồn.']

        station_active = bool(p.station.is_active) if p.station else True
        if not station_active:
            init_avail = 'Maintenance'
        elif p.status in ('Fault', 'Maintenance'):
            init_avail = p.status
        else:
            init_avail = 'Available'

        pumps_meta_by_id[p.id] = {'initial_availability': init_avail}
        pumps_snap.append({
            'id': p.id,
            'source_channel_id': p.channel_id,
            'destination_type': p.destination_type,
            'destination_channel_id': p.destination_channel_id,
            'capacity_m3h': float(p.capacity_m3h),
            'power_kw': float(p.power_kw),
            'start_level_m': float(p.start_level_m),
            'stop_level_m': float(p.stop_level_m),
            'station_active': station_active,
        })

    # Validate gates
    gates_list = list(
        (gates_qs if gates_qs is not None else Gate.objects.filter(is_active=True)).order_by('id')
    )
    gates_snap = []
    for g in gates_list:
        if g.channel_id not in active_channel_ids:
            continue
        if not _is_finite(g.max_flow_m3s) or g.max_flow_m3s < 0:
            errors[f'gates.{g.id}.max_flow_m3s'] = ['max_flow_m3s phải >= 0.']
        if not _is_finite(g.conductance_m2s) or g.conductance_m2s < 0:
            errors[f'gates.{g.id}.conductance_m2s'] = ['conductance_m2s phải >= 0.']
        gates_snap.append({
            'id': g.id,
            'source_channel_id': g.channel_id,
            'gate_type': g.gate_type,
            'open_threshold_m': float(g.open_threshold_m),
            'max_flow_m3s': float(g.max_flow_m3s),
            'conductance_m2s': float(g.conductance_m2s),
            'is_active': bool(g.is_active),
        })

    # Initial levels
    init_levels_map = initial_levels_m or {}
    if not isinstance(init_levels_map, dict):
        errors['initial_levels_m'] = ['initial_levels_m phải là object {channel_id: level_m}.']
        init_levels_map = {}
    else:
        for k, v in init_levels_map.items():
            try:
                cid = int(k)
            except (TypeError, ValueError):
                errors[f'initial_levels_m.{k}'] = ['ID cống không hợp lệ.']
                continue
            if cid not in active_channel_ids:
                errors[f'initial_levels_m.{k}'] = ['Cống không thuộc mạng hoạt động.']
                continue
            if not _is_finite(v):
                errors[f'initial_levels_m.{k}'] = ['Mực nước đầu phải hữu hạn.']
            elif float(v) < channels_by_id[cid].invert_level_m:
                errors[f'initial_levels_m.{k}'] = ['Mực nước đầu không được thấp hơn đáy cống.']

    node_states = []
    for ch in channels:
        raw_lv = init_levels_map.get(str(ch.id), init_levels_map.get(ch.id, ch.invert_level_m))
        lv = float(raw_lv) if _is_finite(raw_lv) else float(ch.invert_level_m)
        vol = max(0.0, lv - float(ch.invert_level_m)) * float(ch.storage_area_m2)
        node_states.append({'channel_id': ch.id, 'volume_m3': vol, 'level_m': lv})

    # Initial pump states
    if initial_pumps is not None:
        pump_states = initial_pumps
    else:
        pump_states = [
            {
                'pump_id': ps['id'],
                'availability': pumps_meta_by_id[ps['id']]['initial_availability'],
                'is_on': False,
                'seconds_since_transition': 300.0,
            }
            for ps in pumps_snap
        ]

    normalized_config = _validate_and_normalize_config(
        config, set(pumps_meta_by_id.keys()), pumps_meta_by_id, errors
    )

    if errors:
        raise SnapshotValidationError(errors)

    topology_hash = compute_topology_hash(nodes, pumps_snap, gates_snap)
    snapshot = {
        'schema_version': SCHEMA_VERSION,
        'engine_version': ENGINE_VERSION,
        'nodes': nodes,
        'channel_display': [
            {'id': ch.id, 'channel_name': ch.channel_name, 'latitude': ch.latitude, 'longitude': ch.longitude}
            for ch in channels
        ],
        'pumps': pumps_snap,
        'gates': gates_snap,
        'initial_state': {
            'time_seconds': 0,
            'nodes': node_states,
            'pumps': pump_states,
        },
        'config': normalized_config,
        'seed': int(seed),
        'dt_seconds': int(dt_seconds),
    }
    snapshot_hash = compute_snapshot_hash(snapshot)

    return {
        'snapshot': snapshot,
        'topology_hash': topology_hash,
        'snapshot_hash': snapshot_hash,
        'engine_version': ENGINE_VERSION,
    }
