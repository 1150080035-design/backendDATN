"""API views cho he thong dieu khien thoat nuoc FDSS Nha Trang."""
from datetime import timedelta
from math import isfinite

from django.contrib.auth.hashers import check_password
from django.db.models import Count, Q, Sum
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action, api_view, authentication_classes, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.auth import (
    IsAdminRole,
    IsOfficerOrAdmin,
    IsStaffCreateReadOrOfficer,
    IsStaffReadOnlyOrOfficer,
    IsStaffReadUpdateOrOfficer,
    create_access_token,
)

from core.models import (
    User, DrainageZone, RainEvent, DrainageChannel, PumpStation, Pump, Gate, Alert,
    WaterLevelReading, RainfallRecord, ControlDecision,
    ControlScenario, PumpOperationLog, WeatherSnapshot, Shelter, Report, SimulationRun,
)
from core.serializers import (
    UserSerializer, UserCreateSerializer, LoginSerializer,
    DrainageChannelSerializer, DrainageChannelBriefSerializer,
    PumpStationSerializer, PumpSerializer, GateSerializer,
    WaterLevelReadingSerializer, RainfallRecordSerializer,
    ControlDecisionSerializer, ControlScenarioSerializer,
    ControlScenarioCreateSerializer, PumpOperationLogSerializer,
    AlertSerializer, WeatherSnapshotSerializer,
    DrainageZoneSerializer, RainEventSerializer,
    ShelterSerializer, ReportSerializer,
)
from core.services import osm_geo


# ==================== AUTH VIEWS ====================

class LoginView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        username = serializer.validated_data['username']
        password = serializer.validated_data['password']

        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            return Response(
                {'success': False, 'message': 'Tài khoản không tồn tại'},
                status=status.HTTP_404_NOT_FOUND)

        if not check_password(password, user.password):
            return Response(
                {'success': False, 'message': 'Mật khẩu không đúng'},
                status=status.HTTP_401_UNAUTHORIZED)

        if not user.is_active:
            if user.approval_pending is True:
                message = 'Tài khoản cán bộ đang chờ Admin phê duyệt.'
            elif user.approval_pending is None:
                message = 'Tài khoản chưa được kích hoạt. Vui lòng liên hệ Admin để kiểm tra.'
            else:
                message = 'Tài khoản đã bị khóa. Vui lòng liên hệ Admin.'
            return Response(
                {'success': False, 'message': message},
                status=status.HTTP_403_FORBIDDEN)

        access_token = create_access_token(user)
        return Response({
            'success': True,
            'message': 'Đăng nhập thành công',
            'access_token': access_token,
            'token_type': 'Bearer',
            'user': UserSerializer(user).data,
        })


class RegisterView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = UserCreateSerializer(data=request.data, context={'public_register': True})
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        user = serializer.save()
        msg = (
            'Đăng ký thành công. Tài khoản cán bộ đang chờ quản trị viên phê duyệt.'
            if not user.is_active
            else 'Đăng ký thành công'
        )
        return Response({
            'success': True,
            'message': msg,
            'user': UserSerializer(user).data,
        }, status=status.HTTP_201_CREATED)


class UserViewSet(viewsets.ModelViewSet):
    queryset = User.objects.all()
    serializer_class = UserSerializer
    permission_classes = [IsAdminRole]

    def get_queryset(self):
        queryset = super().get_queryset()
        return queryset.exclude(role='Admin') if self.action == 'list' else queryset

    def update(self, request, *args, **kwargs):
        if self.get_object().role == 'Admin':
            return Response({'detail': 'Không thể sửa tài khoản quản trị.'}, status=status.HTTP_403_FORBIDDEN)
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        if self.get_object().role == 'Admin':
            return Response({'detail': 'Không thể xóa tài khoản quản trị.'}, status=status.HTTP_403_FORBIDDEN)
        return super().destroy(request, *args, **kwargs)

    def get_serializer_class(self):
        if self.action == 'create':
            return UserCreateSerializer
        return UserSerializer

    def _pending_officers(self):
        return self.get_queryset().filter(role='Officer', is_active=False, approval_pending=True)

    @action(detail=False, methods=['get'], url_path='pending-officers')
    def pending_officers(self, request):
        pending = self._pending_officers().order_by('created_at', 'pk')
        return Response(self.get_serializer(pending, many=True).data)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        user = self.get_object()
        updated = self._pending_officers().filter(pk=user.pk).update(
            is_active=True, approval_pending=False, updated_at=timezone.now(),
        )
        if not updated:
            return Response(
                {'detail': 'Tài khoản này không còn chờ duyệt.'},
                status=status.HTTP_409_CONFLICT,
            )
        user.refresh_from_db()
        return Response(self.get_serializer(user).data)

    @action(detail=True, methods=['post'])
    def toggle_active(self, request, pk=None):
        """Phê duyệt hoặc tạm khóa tài khoản người dùng."""
        user = self.get_object()
        if user.role == 'Admin':
            return Response({'detail': 'Không thể khóa tài khoản quản trị.'}, status=status.HTTP_403_FORBIDDEN)
        user.is_active = not user.is_active
        user.approval_pending = False
        user.save(update_fields=['is_active', 'approval_pending', 'updated_at'])
        return Response(UserSerializer(user).data)


# ==================== DRAINAGE CHANNEL VIEWS ====================

class DrainageChannelViewSet(viewsets.ModelViewSet):
    queryset = DrainageChannel.objects.all()
    serializer_class = DrainageChannelSerializer
    permission_classes = [IsStaffReadOnlyOrOfficer]

    def get_queryset(self):
        return DrainageChannel.objects.annotate(
            station_count=Count('stations', distinct=True),
            pump_count=Count('pumps', distinct=True),
        )

    def get_serializer_class(self):
        if self.action == 'list':
            return DrainageChannelBriefSerializer
        return DrainageChannelSerializer

    @action(detail=False, methods=['get'])
    def overview(self, request):
        """Tong quan toan bo mang luoi thoat nuoc: muc nuoc, freeboard, trang thai bom."""
        from core.services import control
        results = control.evaluate_all_channels()

        data = []
        for item in results:
            channel = item['channel']
            data.append({
                'channel_id': channel.id,
                'channel_name': channel.channel_name,
                'channel_type': channel.get_channel_type_display(),
                'latitude': channel.latitude,
                'longitude': channel.longitude,
                'level_m': item['level_m'],
                'road_level_m': item['road_level_m'],
                'freeboard_m': item['freeboard_m'],
                'overflow': item['overflow'],
                'alert_type': item['alert_type'],
                'severity_level': item['severity_level'],
                'rainfall_mm': item['rainfall_mm'],
                'tide_level_m': item['tide_level_m'],
                'pumps_running': item['pumps_running'],
                'pumps_standby': item['pumps_standby'],
                'pumps_unavailable': item['pumps_unavailable'],
                'total_capacity_m3h': item['total_capacity_m3h'],
            })

        return Response({
            'channels': data,
            'summary': {
                'total_channels': len(data),
                'overflowing': len([d for d in data if d['overflow']]),
                'critical': len([d for d in data if d['alert_type'] == 'Danger']),
                'pumps_running': sum(len(d['pumps_running']) for d in data),
                'pumps_unavailable': sum(len(d['pumps_unavailable']) for d in data),
            },
        })

    @action(detail=True, methods=['get'])
    def status(self, request, pk=None):
        """Trang thai chi tiet cua mot cong: muc nuoc, bom, van, quyet dinh gan nhat."""
        from core.services import control
        channel = self.get_object()
        assessment = control.assess_channel(channel)
        decision = assessment['decision']

        return Response({
            'channel_id': channel.id,
            'channel_name': channel.channel_name,
            'level_m': assessment['level_m'],
            'road_level_m': assessment['road_level_m'],
            'freeboard_m': assessment['freeboard_m'],
            'overflow': assessment['overflow'],
            'rainfall_mm': assessment['rainfall_mm'],
            'tide_level_m': assessment['tide_level_m'],
            'alert_type': assessment['alert_type'],
            'pumps_running': assessment['pumps_running'],
            'pumps_standby': assessment['pumps_standby'],
            'pumps_unavailable': assessment['pumps_unavailable'],
            'total_capacity_m3h': assessment['total_capacity_m3h'],
            'recommended_action': decision['status'],
            'reason': decision['reason'],
            'pumps_to_start': decision['start'],
            'pumps_to_stop': decision['stop'],
            'last_decision': ControlDecisionSerializer(
                channel.decisions.first()).data if channel.decisions.exists() else None,
        })

    @action(detail=True, methods=['post'], permission_classes=[IsStaffCreateReadOrOfficer])
    def reading(self, request, pk=None):
        """Ghi nhan muc nuoc do duoc cho cong."""
        channel = self.get_object()
        level = request.data.get('level_m')
        if level is None:
            return Response(
                {'error': 'Thiếu giá trị level_m'},
                status=status.HTTP_400_BAD_REQUEST)

        reading = WaterLevelReading.objects.create(
            channel=channel,
            level_m=float(level),
            recorded_at=timezone.now(),
            source=request.data.get('source', 'Sensor'),
        )
        return Response(WaterLevelReadingSerializer(reading).data,
                        status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'])
    def readings(self, request, pk=None):
        """Chuoi du lieu muc nuoc cua cong."""
        channel = self.get_object()
        hours = int(request.query_params.get('hours', 24))
        cutoff = timezone.now() - timedelta(hours=hours)
        data = channel.readings.filter(recorded_at__gte=cutoff)
        return Response(WaterLevelReadingSerializer(data, many=True).data)


# ==================== DRAINAGE ZONE VIEWS ====================

class DrainageZoneViewSet(viewsets.ModelViewSet):
    """Khu vuc quan ly thoat nuoc cua thanh pho."""

    queryset = DrainageZone.objects.all()
    serializer_class = DrainageZoneSerializer
    permission_classes = [IsStaffReadOnlyOrOfficer]

    def get_queryset(self):
        return DrainageZone.objects.annotate(
            live_channel_count=Count('channels', distinct=True),
            live_pump_count=Count('channels__pumps', distinct=True),
        ).prefetch_related('channels')

    @action(detail=False, methods=['get'], permission_classes=[IsAuthenticated])
    def map(self, request):
        """Du lieu ve cho ban do: ranh gioi khu vuc + trang thai tung cung."""
        from core.services import control, zoning

        results = control.evaluate_all_channels()
        by_channel = {item['channel'].id: item for item in results}

        channels = []
        for ch in DrainageChannel.objects.filter(is_active=True).select_related('zone'):
            item = by_channel.get(ch.id)
            reading = ch.readings.first()
            level = reading.level_m if reading else (ch.invert_level_m or 0.0)
            road = ch.road_level_m if ch.road_level_m is not None else 1.5
            pumps = list(ch.pumps.filter(station__is_active=True))
            channels.append({
                'id': ch.id,
                'channel_name': ch.channel_name,
                'channel_type': ch.channel_type,
                'zone_code': ch.zone.zone_code if ch.zone else None,
                'zone_name': ch.zone.zone_name if ch.zone else None,
                'latitude': ch.latitude,
                'longitude': ch.longitude,
                'level_m': round(level, 3),
                'level_pct': zoning.level_to_pct(ch, level),
                'threshold_pct': ch.pump_threshold_pct,
                'threshold_m': round(
                    ch.pump_threshold_m or zoning.pct_to_level(ch, ch.pump_threshold_pct or 40), 3),
                'road_level_m': road,
                'freeboard_m': round(road - level, 3),
                'alert_type': item['alert_type'] if item else None,
                'pumps_running': [p.pump_name for p in pumps if p.status == 'Running'],
                'pumps_standby': [p.pump_name for p in pumps if p.status == 'Standby'],
                'pumps_faulted': [p.pump_name for p in pumps
                                  if p.status in ('Fault', 'Maintenance')],
                'capacity_m3h': sum(p.capacity_m3h for p in pumps),
            })

        zones = []
        for z in DrainageZone.objects.filter(is_active=True):
            zchs = [c for c in channels if c['zone_code'] == z.zone_code]
            worst = max(zchs, key=lambda c: c['level_pct']) if zchs else None
            zones.append({
                'zone_code': z.zone_code,
                'zone_name': z.zone_name,
                'description': z.description,
                'boundary': z.boundary,
                'center_latitude': z.center_latitude,
                'center_longitude': z.center_longitude,
                'area_m2': z.area_m2,
                'total_capacity_m3h': z.total_capacity_m3h,
                'channel_count': len(zchs),
                'pump_count': sum(len(c['pumps_running']) + len(c['pumps_standby'])
                                  + len(c['pumps_faulted']) for c in zchs),
                'avg_level_pct': round(
                    sum(c['level_pct'] for c in zchs) / len(zchs), 1) if zchs else 0,
                'max_level_pct': worst['level_pct'] if worst else 0,
                'max_level_m': worst['level_m'] if worst else 0,
                'freeboard_m': worst['freeboard_m'] if worst else 0,
                'overflow': any(c['level_m'] >= c['road_level_m'] for c in zchs),
            })

        return Response({
            'zones': zones,
            'channels': channels,
            'summary': {
                'total_zones': len(zones),
                'total_channels': len(channels),
                'overflowing_zones': len([z for z in zones if z['overflow']]),
            },
        })

    @action(detail=True, methods=['post'], permission_classes=[IsOfficerOrAdmin])
    def voronoi_preview(self, request, pk=None):
        """Preview lưu vực Voronoi cho các cống trong khu vực mà không ghi đè DB."""
        from core.services import geometry
        zone = DrainageZone.objects.filter(pk=pk).first()
        if not zone:
            return Response({'detail': 'Không tìm thấy khu vực.'}, status=status.HTTP_404_NOT_FOUND)
        channels = list(DrainageChannel.objects.filter(zone=zone, is_active=True).order_by('id'))
        try:
            preview = geometry.voronoi_catchments_preview(zone.boundary, channels)
        except ValueError as exc:
            return Response({'error': {'code': 'VALIDATION_ERROR', 'message': str(exc)}}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'zone_id': zone.id, 'zone_name': zone.zone_name, 'preview': preview})

    @action(detail=True, methods=['post'], permission_classes=[IsOfficerOrAdmin])
    def voronoi_apply(self, request, pk=None):
        """Lưu lưu vực Voronoi đã được người dùng xác nhận vào DB."""
        from django.db import transaction
        from core.services import geometry
        zone = DrainageZone.objects.filter(pk=pk).first()
        if not zone:
            return Response({'detail': 'Không tìm thấy khu vực.'}, status=status.HTTP_404_NOT_FOUND)
        channels = list(DrainageChannel.objects.filter(zone=zone, is_active=True).order_by('id'))
        try:
            preview = geometry.voronoi_catchments_preview(zone.boundary, channels)
        except ValueError as exc:
            return Response({'error': {'code': 'VALIDATION_ERROR', 'message': str(exc)}}, status=status.HTTP_400_BAD_REQUEST)
        by_id = {c.id: c for c in channels}
        with transaction.atomic():
            for item in preview:
                ch = by_id[item['channel_id']]
                ch.catchment_boundary = item['catchment_boundary']
                ch.catchment_area_m2 = item['catchment_area_m2']
                ch.save(update_fields=['catchment_boundary', 'catchment_area_m2', 'updated_at'])
        return Response({'zone_id': zone.id, 'updated_channels': len(preview), 'preview': preview})


# ==================== RAIN EVENT VIEWS ====================

class RainEventViewSet(viewsets.ModelViewSet):
    """Con mua do nguoi dung tha len ban do de chay thu."""

    queryset = RainEvent.objects.all()
    serializer_class = RainEventSerializer
    permission_classes = [IsOfficerOrAdmin]

    @action(detail=False, methods=['post'])
    def simulate(self, request):
        """Tao con mua va mo phong ngay.

        Body: {
            "latitude": 12.24, "longitude": 109.19,
            "radius_m": 1200, "rainfall_mm": 120, "duration_minutes": 60,
            "apply": false
        }
        """
        from core.services import snapshot as snap_svc

        try:
            lat = float(request.data.get('latitude'))
            lng = float(request.data.get('longitude'))
        except (TypeError, ValueError):
            return Response({'error': 'Thiếu hoặc sai tọa độ'},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            radius = float(request.data.get('radius_m', 1000))
            rainfall = float(request.data.get('rainfall_mm', 100))
            duration = int(request.data.get('duration_minutes', 60))
            dt_seconds = int(request.data.get('dt_seconds', 60))
            seed = int(request.data.get('seed', 42))
        except (TypeError, ValueError):
            return Response({'error': 'Tham số mưa/bước thời gian không hợp lệ.'},
                            status=status.HTTP_400_BAD_REQUEST)

        apply_result = request.data.get('apply', False)
        if apply_result is True or str(apply_result).lower() == 'true':
            return Response(
                {'error': 'apply=true không còn được hỗ trợ; hãy tạo SimulationRun mới từ final state.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if radius <= 0 or rainfall <= 0 or duration <= 0:
            return Response({'error': 'Bán kính, lượng mưa và thời lượng phải lớn hơn 0'},
                            status=status.HTTP_400_BAD_REQUEST)

        strategy = request.data.get('strategy', 'network_mpc')
        dur_sec = max(60, duration * 60)
        intensity_mm_h = rainfall * 60.0 / float(duration)
        cfg = {
            'duration_seconds': dur_sec,
            'rain_events': [{
                'start_seconds': 0,
                'duration_seconds': dur_sec,
                'latitude': lat,
                'longitude': lng,
                'radius_m': radius,
                'intensity_mm_h': intensity_mm_h,
            }],
            'tide_series': request.data.get('tide_series') or [{'time_seconds': 0, 'level_m': 0.0}],
            'pump_events': request.data.get('pump_events') or [],
        }

        try:
            built = snap_svc.build_and_validate_snapshot(
                cfg, strategy=strategy, seed=seed, dt_seconds=dt_seconds,
                initial_levels_m=request.data.get('initial_levels_m'),
            )
        except snap_svc.SnapshotValidationError as exc:
            return Response(
                {'error': {'code': 'VALIDATION_ERROR', 'message': exc.message, 'fields': exc.fields}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = request.user if getattr(request.user, 'id', None) else None
        run = SimulationRun.objects.create(
            created_by=user,
            strategy=strategy,
            status='Pending',
            snapshot=built['snapshot'],
            config=built['snapshot']['config'],
            snapshot_hash=built['snapshot_hash'],
            topology_hash=built['topology_hash'],
            engine_version=built['engine_version'],
        )

        event = RainEvent.objects.create(
            name=request.data.get('name', ''),
            center_latitude=lat,
            center_longitude=lng,
            radius_m=radius,
            rainfall_mm=rainfall,
            duration_minutes=duration,
            intensity=_intensity_of(intensity_mm_h),
            result_data={
                'run_id': run.id,
                'simulation': True,
                'adapter': 'simulation_run',
                'intensity_mm_h': intensity_mm_h,
            },
        )

        return Response({
            'run_id': run.id,
            'status': run.status,
            'status_url': f'/api/simulation-runs/{run.id}/',
            'timeline_url': f'/api/simulation-runs/{run.id}/timeline/',
            'event': RainEventSerializer(event).data,
            'simulation': True,
        }, status=status.HTTP_202_ACCEPTED)

    @action(detail=False, methods=['get'])
    def latest(self, request):
        """Ket qua mo phong gan nhat."""
        event = self.queryset.first()
        if not event:
            return Response({'event': None, 'channels': [], 'zones': []})
        return Response({
            'event': RainEventSerializer(event).data,
            **(event.result_data or {'channels': [], 'zones': []}),
        })


def _intensity_of(rainfall_mm):
    """Phan loai cuong do mua theo thang muc (mm/h)."""
    if rainfall_mm >= 100:
        return 'Extreme'
    if rainfall_mm >= 50:
        return 'Heavy'
    if rainfall_mm >= 15:
        return 'Moderate'
    return 'Light'


# ==================== PUMP STATION VIEWS ====================

class PumpStationViewSet(viewsets.ModelViewSet):
    queryset = PumpStation.objects.all()
    serializer_class = PumpStationSerializer
    permission_classes = [IsStaffReadOnlyOrOfficer]

    def get_queryset(self):
        return PumpStation.objects.annotate(
            pump_count=Count('pumps', distinct=True)).select_related('channel')


# ==================== PUMP VIEWS ====================

class PumpViewSet(viewsets.ModelViewSet):
    queryset = Pump.objects.all()
    serializer_class = PumpSerializer
    permission_classes = [IsStaffReadUpdateOrOfficer]

    STAFF_ALLOWED_FIELDS = {'location', 'last_maintenance'}

    def get_queryset(self):
        return Pump.objects.select_related('station', 'channel')

    def update(self, request, *args, **kwargs):
        from rest_framework.exceptions import PermissionDenied
        user = getattr(request, 'user', None)
        if user and getattr(user, 'role', None) == 'Staff':
            sent_fields = set(request.data.keys())
            forbidden = sent_fields - self.STAFF_ALLOWED_FIELDS
            if forbidden or request.method == 'PUT':
                raise PermissionDenied(
                    'Nhân viên thực địa không có quyền sửa cấu hình kỹ thuật/topology/trạng thái máy bơm.'
                )
        return super().update(request, *args, **kwargs)

    @action(detail=False, methods=['get'])
    def running(self, request):
        pumps = self.get_queryset().filter(status='Running')
        return Response(PumpSerializer(pumps, many=True).data)

    @action(detail=False, methods=['get'])
    def by_channel(self, request):
        channel_id = request.query_params.get('channel_id')
        if not channel_id:
            return Response(
                {'error': 'Thiếu channel_id'},
                status=status.HTTP_400_BAD_REQUEST)
        pumps = self.get_queryset().filter(channel_id=channel_id)
        return Response(PumpSerializer(pumps, many=True).data)

    @action(detail=True, methods=['post'], permission_classes=[IsOfficerOrAdmin])
    def control(self, request, pk=None):
        """Dieu khien thu cong mot may bom: bat / tat."""
        pump = self.get_object()
        action_name = request.data.get('action')
        if action_name not in ('Start', 'Stop'):
            return Response(
                {'error': 'action phai la Start hoac Stop'},
                status=status.HTTP_400_BAD_REQUEST)

        if action_name == 'Start':
            if pump.status in ('Fault', 'Maintenance'):
                return Response(
                    {'error': f'Máy bơm đang ở trạng thái {pump.get_status_display()}, không thể bật'},
                    status=status.HTTP_400_BAD_REQUEST)
            if pump.status == 'Running':
                return Response(
                    {'error': 'Máy bơm đang chạy'},
                    status=status.HTTP_400_BAD_REQUEST)
            pump.status = 'Running'
        else:
            if pump.status != 'Running':
                return Response(
                    {'error': 'Máy bơm không chạy'},
                    status=status.HTTP_400_BAD_REQUEST)
            pump.status = 'Standby'

        pump.save(update_fields=['status', 'updated_at'])

        logged_by = request.user if getattr(request.user, 'id', None) else None
        log = PumpOperationLog.objects.create(
            pump=pump,
            action=action_name,
            channel=pump.channel,
            water_level_m=request.data.get('water_level_m', 0.0) or 0.0,
            reason=request.data.get('reason', 'Điều khiển thủ công'),
            logged_by=logged_by,
        )

        return Response({
            'pump': PumpSerializer(pump).data,
            'log': PumpOperationLogSerializer(log).data,
        })


# ==================== GATE VIEWS ====================

class GateViewSet(viewsets.ModelViewSet):
    queryset = Gate.objects.all()
    serializer_class = GateSerializer
    permission_classes = [IsStaffReadOnlyOrOfficer]

    def get_queryset(self):
        return Gate.objects.select_related('channel')

    @action(detail=False, methods=['get'])
    def by_channel(self, request):
        channel_id = request.query_params.get('channel_id')
        if not channel_id:
            return Response(
                {'error': 'Thiếu channel_id'},
                status=status.HTTP_400_BAD_REQUEST)
        gates = self.get_queryset().filter(channel_id=channel_id)
        return Response(GateSerializer(gates, many=True).data)


# ==================== RAINFALL VIEWS ====================

class RainfallRecordViewSet(viewsets.ModelViewSet):
    queryset = RainfallRecord.objects.all()
    serializer_class = RainfallRecordSerializer
    permission_classes = [IsStaffCreateReadOrOfficer]

    @action(detail=False, methods=['get'])
    def recent(self, request):
        hours = int(request.query_params.get('hours', 24))
        cutoff = timezone.now() - timedelta(hours=hours)
        data = self.queryset.filter(recorded_at__gte=cutoff)
        return Response(RainfallRecordSerializer(data, many=True).data)

    @action(detail=False, methods=['get'])
    def by_channel(self, request):
        channel_id = request.query_params.get('channel_id')
        if not channel_id:
            return Response(
                {'error': 'Thiếu channel_id'},
                status=status.HTTP_400_BAD_REQUEST)
        data = self.queryset.filter(channel_id=channel_id)
        return Response(RainfallRecordSerializer(data, many=True).data)


# ==================== CONTROL DECISION VIEWS ====================

class ControlDecisionViewSet(viewsets.ModelViewSet):
    queryset = ControlDecision.objects.all()
    serializer_class = ControlDecisionSerializer
    permission_classes = [IsOfficerOrAdmin]

    @action(detail=False, methods=['get'])
    def latest(self, request):
        limit = int(request.query_params.get('limit', 20))
        data = self.queryset.select_related('channel', 'station')[:limit]
        return Response(ControlDecisionSerializer(data, many=True).data)

    @action(detail=False, methods=['post'])
    def evaluate(self, request):
        """Chay engine tren toan bo mang luoi va ghi nhan quyet dinh."""
        from core.services import control

        records = []
        for channel in DrainageChannel.objects.filter(is_active=True):
            assessment = control.assess_channel(channel)
            if assessment['decision']['start'] or assessment['decision']['stop']:
                record, started, stopped = control.apply_decision(
                    channel, assessment['decision'], decision_type='Auto')
                control.raise_alert_if_needed(channel, assessment)
                records.append({
                    'channel_id': channel.id,
                    'channel_name': channel.channel_name,
                    'action': record.action,
                    'pumps_started': started,
                    'pumps_stopped': stopped,
                    'reason': record.reason,
                })
            else:
                control.raise_alert_if_needed(channel, assessment)

        return Response({
            'evaluated': len(DrainageChannel.objects.filter(is_active=True)),
            'decisions': records,
            'timestamp': timezone.now().isoformat(),
        })


# ==================== SCENARIO (WHAT-IF) VIEWS ====================

class ControlScenarioViewSet(viewsets.ModelViewSet):
    queryset = ControlScenario.objects.all()
    serializer_class = ControlScenarioSerializer
    permission_classes = [IsOfficerOrAdmin]

    def get_serializer_class(self):
        if self.action == 'create':
            return ControlScenarioCreateSerializer
        return ControlScenarioSerializer

    @action(detail=True, methods=['post'])
    def run(self, request, pk=None):
        """Adapter chuyển đổi ControlScenario sang SimulationRun trên hàng đợi worker."""
        from core.services import snapshot as snap_svc

        scenario = self.get_object()
        req_payload = {
            'scenario_id': scenario.id,
            'strategy': request.data.get('strategy', 'network_mpc'),
            'dt_seconds': request.data.get('dt_seconds', 60),
            'seed': request.data.get('seed', 42),
        }
        if 'initial_levels_m' in request.data:
            req_payload['initial_levels_m'] = request.data['initial_levels_m']

        try:
            built, strategy = _resolve_run_request(req_payload, require_strategy=True)
        except snap_svc.SnapshotValidationError as exc:
            return Response(
                {'error': {'code': 'VALIDATION_ERROR', 'message': exc.message, 'fields': exc.fields}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = request.user if getattr(request.user, 'id', None) else None
        run = SimulationRun.objects.create(
            created_by=user,
            strategy=strategy,
            status='Pending',
            snapshot=built['snapshot'],
            config=built['snapshot']['config'],
            snapshot_hash=built['snapshot_hash'],
            topology_hash=built['topology_hash'],
            engine_version=built['engine_version'],
        )
        scenario.parent_run_id = run.id
        scenario.status = 'Pending'
        scenario.start_time = timezone.now()
        scenario.save(update_fields=['parent_run_id', 'status', 'start_time'])

        return Response({
            'run_id': run.id,
            'status': run.status,
            'status_url': f'/api/simulation-runs/{run.id}/',
            'timeline_url': f'/api/simulation-runs/{run.id}/timeline/',
            'scenario': ControlScenarioSerializer(scenario).data,
        }, status=status.HTTP_202_ACCEPTED)

    @action(detail=False, methods=['post'])
    def compare(self, request):
        """Adapter so sánh phương án vận hành qua SimulationRun comparison_group."""
        import uuid
        from django.db import transaction
        from core.services import snapshot as snap_svc

        try:
            if request.data.get('config') is not None or request.data.get('scenario_id') is not None:
                built, _ = _resolve_run_request(request.data, require_strategy=False)
            else:
                cfg = _legacy_rainfall_to_config(
                    request.data.get('rainfall_scenario'),
                    request.data.get('tide_scenario'),
                )
                built = snap_svc.build_and_validate_snapshot(
                    cfg,
                    strategy='network_mpc',
                    seed=int(request.data.get('seed', 42)),
                    dt_seconds=int(request.data.get('dt_seconds', 60)),
                    initial_levels_m=request.data.get('initial_levels_m'),
                )
        except snap_svc.SnapshotValidationError as exc:
            return Response(
                {'error': {'code': 'VALIDATION_ERROR', 'message': exc.message, 'fields': exc.fields}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        group_id = uuid.uuid4()
        user = request.user if getattr(request.user, 'id', None) else None
        strategies = ['no_pump', 'threshold', 'network_mpc', 'ml_assisted_mpc']
        runs = []
        with transaction.atomic():
            for strat in strategies:
                r = SimulationRun.objects.create(
                    created_by=user,
                    comparison_group=group_id,
                    strategy=strat,
                    status='Pending',
                    snapshot=built['snapshot'],
                    config=built['snapshot']['config'],
                    snapshot_hash=built['snapshot_hash'],
                    topology_hash=built['topology_hash'],
                    engine_version=built['engine_version'],
                )
                runs.append({'run_id': r.id, 'strategy': r.strategy, 'status': r.status})

        return Response({
            'comparison_group': str(group_id),
            'runs': runs,
            'adapter': 'simulation_run',
        }, status=status.HTTP_202_ACCEPTED)


# ==================== PUMP LOG VIEWS ====================

class PumpOperationLogViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = PumpOperationLog.objects.all()
    serializer_class = PumpOperationLogSerializer
    permission_classes = [IsOfficerOrAdmin]

    @action(detail=False, methods=['get'])
    def by_channel(self, request):
        channel_id = request.query_params.get('channel_id')
        if not channel_id:
            return Response(
                {'error': 'Thiếu channel_id'},
                status=status.HTTP_400_BAD_REQUEST)
        data = self.queryset.filter(channel_id=channel_id).select_related('pump')
        return Response(PumpOperationLogSerializer(data, many=True).data)


# ==================== ALERT VIEWS ====================

def _active_alerts_qs():
    """Cảnh báo đang bật và chưa hết hạn (expires_at > now hoặc null)."""
    now = timezone.now()
    return Alert.objects.filter(is_active=True).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=now)
    )


class AlertViewSet(viewsets.ModelViewSet):
    queryset = Alert.objects.all()
    serializer_class = AlertSerializer
    permission_classes = [IsStaffReadOnlyOrOfficer]

    @action(detail=False, methods=['get'])
    def active(self, request):
        alerts = _active_alerts_qs().select_related('channel')
        return Response(AlertSerializer(alerts, many=True).data)

    @action(detail=False, methods=['get'])
    def by_channel(self, request):
        channel_id = request.query_params.get('channel_id')
        if not channel_id:
            return Response(
                {'error': 'Thiếu channel_id'},
                status=status.HTTP_400_BAD_REQUEST)
        alerts = self.queryset.filter(channel_id=channel_id)
        return Response(AlertSerializer(alerts, many=True).data)


# ==================== WEATHER VIEWS ====================

class WeatherSnapshotViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = WeatherSnapshot.objects.all()
    serializer_class = WeatherSnapshotSerializer
    permission_classes = [IsStaffReadOnlyOrOfficer]

    @action(detail=False, methods=['get'])
    def latest(self, request):
        snapshot = self.queryset.first()
        if not snapshot:
            return Response({'message': 'Chưa có dữ liệu thời tiết'}, status=404)
        return Response(WeatherSnapshotSerializer(snapshot).data)


# ==================== DASHBOARD ====================

class DashboardViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = WeatherSnapshot.objects.all()
    serializer_class = WeatherSnapshotSerializer
    permission_classes = [IsStaffReadOnlyOrOfficer]

    @action(detail=False, methods=['get'])
    def summary(self, request):
        """Tong quan he thong dieu khien thoat nuoc."""
        from core.services import control

        channels = DrainageChannel.objects.filter(is_active=True)
        pumps = Pump.objects.all()
        last_24h = timezone.now() - timedelta(hours=24)

        results = control.evaluate_all_channels()
        overflowing = [r for r in results if r['overflow']]
        critical = [r for r in results if r['alert_type'] == 'Danger']

        snapshot = WeatherSnapshot.objects.first()

        summary = {
            'total_channels': channels.count(),
            'overflowing_channels': len(overflowing),
            'critical_channels': len(critical),
            'total_pumps': pumps.count(),
            'pumps_running': pumps.filter(status='Running').count(),
            'pumps_standby': pumps.filter(status='Standby').count(),
            'pumps_unavailable': pumps.filter(status__in=['Fault', 'Maintenance']).count(),
            'total_capacity_m3h': pumps.aggregate(Sum('capacity_m3h'))['capacity_m3h__sum'] or 0,
            'active_alerts': _active_alerts_qs().count(),
            'total_rainfall_24h': RainfallRecord.objects.filter(
                recorded_at__gte=last_24h).aggregate(
                Sum('rainfall_mm'))['rainfall_mm__sum'] or 0,
            'tide_level_m': snapshot.tide_level_m if snapshot else 0.0,
            'is_high_tide': snapshot.is_high_tide if snapshot else False,
            'precipitation_mm': snapshot.precipitation_mm if snapshot else 0.0,
            'temperature_c': snapshot.temperature_c if snapshot else None,
            'updated_at': snapshot.recorded_at.isoformat() if snapshot else None,
        }
        return Response(summary)

    @action(detail=False, methods=['get'])
    def critical_channels(self, request):
        """Danh sach cong dang canh bao nguy hiem - uu tien xu ly."""
        from core.services import control

        results = control.evaluate_all_channels()
        critical = [r for r in results if r['alert_type'] in ('Danger', 'Emergency')]
        data = [{
            'channel_id': r['channel'].id,
            'channel_name': r['channel'].channel_name,
            'level_m': r['level_m'],
            'road_level_m': r['road_level_m'],
            'freeboard_m': r['freeboard_m'],
            'alert_type': r['alert_type'],
            'pumps_running': r['pumps_running'],
            'pumps_unavailable': r['pumps_unavailable'],
            'reason': r['decision']['reason'],
        } for r in critical]
        return Response(data)


# ==================== REALTIME DATA ====================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def realtime_data(request):
    """Lay du lieu thoi gian thuc tu Open-Meteo (thoi tiet + trieu)."""
    from core.services.realtime_data import get_all_realtime_data
    return Response(get_all_realtime_data())


@api_view(['POST'])
@permission_classes([IsOfficerOrAdmin])
def update_from_realtime(request):
    """Cap nhat database tu du lieu thoi gian thuc."""
    from core.services.realtime_data import update_database_from_realtime, refresh_realtime_cache
    result = update_database_from_realtime()
    refresh_realtime_cache()
    code = status.HTTP_200_OK if result.get('success') else status.HTTP_500_INTERNAL_SERVER_ERROR
    return Response(result, status=code)


# ==================== OSM DIA LY ====================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def osm_geometry(request):
    """Geometry OSM (song, ho, bo bien, duong) de frontend ve nen dia ly that."""
    data = osm_geo.geometry()
    return Response({
        'water': [{'name': f['name'], 'line': f['line']} for f in data.get('water', [])],
        'coast': [{'name': f['name'], 'line': f['line']} for f in data.get('coast', [])],
        'roads': [{'name': f['name'], 'line': f['line']} for f in data.get('roads', [])],
        'source': 'OpenStreetMap (ODbL)',
    })


@api_view(['POST'])
@permission_classes([IsOfficerOrAdmin])
def osm_snap(request):
    """Snap toa do nguoi dung vao duong/song OSM gan nhat."""
    try:
        lat = float(request.data.get('latitude'))
        lng = float(request.data.get('longitude'))
    except (TypeError, ValueError):
        return Response({'detail': 'Thieu toa do hop le.'}, status=status.HTTP_400_BAD_REQUEST)

    max_dist = request.data.get('max_distance')
    try:
        max_dist = float(max_dist) if max_dist is not None else 0.004
    except (TypeError, ValueError):
        max_dist = 0.004

    prefer = request.data.get('prefer') or None
    snapped = osm_geo.snap_to_osm(lat, lng, max_dist=max_dist, prefer=prefer)
    if not snapped:
        return Response({'snapped': False, 'latitude': lat, 'longitude': lng,
                         'detail': 'Khong tim thay duong/song OSM gan vi tri nay.'})
    return Response({
        'snapped': True,
        'latitude': snapped['lat'],
        'longitude': snapped['lng'],
        'distance_m': round(snapped['distance'] * 111320, 1),
    })


# ==================== HEALTH CHECK ====================

@api_view(['GET'])
@permission_classes([AllowAny])
def health_check(request):
    return Response({
        'status': 'ok',
        'service': 'FDSS - He thong dieu khien thoat nuoc',
        'version': '2.0.0',
        'timestamp': timezone.now().isoformat(),
    })


@api_view(['GET'])
@permission_classes([AllowAny])
def api_info(request):
    return Response({
        'name': 'FDSS API',
        'description': 'He thong ho tro ra quyet dinh dieu khien thoat nuoc - Nha Trang',
        'endpoints': {
            'auth': {
                'login': '/api/auth/login/',
                'register': '/api/auth/register/',
            },
            'resources': {
                'channels': '/api/channels/',
                'channels_overview': '/api/channels/overview/',
                'stations': '/api/stations/',
                'pumps': '/api/pumps/',
                'gates': '/api/gates/',
                'rainfall': '/api/rainfall/',
                'control_decisions': '/api/control-decisions/',
                'control_evaluate': '/api/control-decisions/evaluate/',
                'scenarios': '/api/scenarios/',
                'scenarios_compare': '/api/scenarios/compare/',
                'simulation_compare_mpc': '/api/simulation/compare-mpc/',
                'ai_water_level_forecast': '/api/ai/water-level-forecast/',
                'pump_logs': '/api/pump-logs/',
                'alerts': '/api/alerts/',
                'weather': '/api/weather/',
                'dashboard': '/api/dashboard/summary/',
            }
        }
    })


# ==================== MPC OPTIMIZER & AI FORECAST ====================

@api_view(['POST'])
@permission_classes([IsOfficerOrAdmin])
def compare_mpc(request):
    """Adapter đối chứng phương án (No-pump, Threshold, Network MPC, ML-assisted) qua SimulationRun."""
    import uuid
    from django.db import transaction
    from core.services import simulation, snapshot as snap_svc

    try:
        if request.data.get('config') is not None or request.data.get('scenario_id') is not None:
            built, _ = _resolve_run_request(request.data, require_strategy=False)
        else:
            peak_mm = request.data.get('peak_rainfall_mm')
            hours = int(request.data.get('hours', 12))
            rainfall = request.data.get('rainfall_scenario')
            if not rainfall and peak_mm is not None:
                rainfall = simulation.build_default_rainfall_scenario(hours=hours, peak_mm=float(peak_mm))
            elif not rainfall:
                rainfall = simulation.build_default_rainfall_scenario(hours=hours, peak_mm=120.0)
            tides = request.data.get('tide_scenario') or simulation.build_tide_scenario(hours=len(rainfall))
            cfg = _legacy_rainfall_to_config(rainfall, tides)
            built = snap_svc.build_and_validate_snapshot(
                cfg,
                strategy='network_mpc',
                seed=int(request.data.get('seed', 42)),
                dt_seconds=int(request.data.get('dt_seconds', 60)),
            )
    except (TypeError, ValueError) as exc:
        return Response({'error': {'code': 'VALIDATION_ERROR', 'message': str(exc)}}, status=status.HTTP_400_BAD_REQUEST)
    except snap_svc.SnapshotValidationError as exc:
        return Response(
            {'error': {'code': 'VALIDATION_ERROR', 'message': exc.message, 'fields': exc.fields}},
            status=status.HTTP_400_BAD_REQUEST,
        )

    group_id = uuid.uuid4()
    user = request.user if getattr(request.user, 'id', None) else None
    strategies = ['no_pump', 'threshold', 'network_mpc', 'ml_assisted_mpc']
    runs = []
    with transaction.atomic():
        for strat in strategies:
            r = SimulationRun.objects.create(
                created_by=user,
                comparison_group=group_id,
                strategy=strat,
                status='Pending',
                snapshot=built['snapshot'],
                config=built['snapshot']['config'],
                snapshot_hash=built['snapshot_hash'],
                topology_hash=built['topology_hash'],
                engine_version=built['engine_version'],
            )
            runs.append({'run_id': r.id, 'strategy': r.strategy, 'status': r.status})

    return Response({
        'comparison_group': str(group_id),
        'runs': runs,
        'adapter': 'simulation_run',
    }, status=status.HTTP_202_ACCEPTED)


@api_view(['GET', 'POST'])
@permission_classes([IsOfficerOrAdmin])
def water_level_forecast(request):
    """[DEPRECATED] Luồng dự báo cũ — dùng /api/simulation-runs/compare/ với ml_assisted_mpc."""
    return Response({
        'deprecated': True,
        'message': 'API dự báo cũ đã ngừng hỗ trợ train-in-request. Vui lòng dùng /api/simulation-runs/compare/ (ml_assisted_mpc).',
        'replacement_url': '/api/simulation-runs/compare/',
    }, status=status.HTTP_410_GONE)


# ==================== SIMULATION RUN API (Spec.md §6 & §9.1) ====================

def _serialize_run_status(run):
    res = run.result or {}
    metrics = res.get('metrics') if run.status == 'Completed' else None
    ml_info = res.get('ml') if run.status == 'Completed' else None
    error_obj = None
    if run.status == 'Failed':
        error_obj = {
            'code': run.error_code or 'ENGINE_ERROR',
            'message': run.error_message or 'Lượt chạy thất bại.',
            'details': run.error_details or {},
        }
    return {
        'run_id': run.id,
        'status': run.status,
        'strategy': run.strategy,
        'simulation': True,
        'engine_version': run.engine_version,
        'snapshot_hash': run.snapshot_hash,
        'topology_hash': run.topology_hash,
        'comparison_group': str(run.comparison_group) if run.comparison_group else None,
        'is_published': run.is_published,
        'published_at': run.published_at.isoformat() if run.published_at else None,
        'created_at': run.created_at.isoformat() if run.created_at else None,
        'started_at': run.started_at.isoformat() if run.started_at else None,
        'finished_at': run.finished_at.isoformat() if run.finished_at else None,
        'metrics': metrics,
        'ml': ml_info,
        'error': error_obj,
    }


def _legacy_rainfall_to_config(rainfall_scenario, tide_scenario=None):
    """Quy đổi dữ liệu rainfall_scenario/tide_scenario cũ sang config_json một cách xác định."""
    import math
    from core.services import snapshot as snap_svc

    if not isinstance(rainfall_scenario, list) or not rainfall_scenario:
        raise snap_svc.SnapshotValidationError({
            'scenario_id': ['Kịch bản cũ chưa có config_json hoặc rainfall_scenario hợp lệ; hãy cập nhật kịch bản.']
        })

    channels = list(DrainageChannel.objects.filter(is_active=True))
    coords = [
        (float(c.latitude), float(c.longitude))
        for c in channels
        if c.latitude is not None and c.longitude is not None
    ]
    if not coords:
        raise snap_svc.SnapshotValidationError({
            'scenario_id': ['Không có tọa độ cống hoạt động để quy đổi mưa toàn mạng từ kịch bản cũ.']
        })

    center_lat = sum(c[0] for c in coords) / len(coords)
    center_lng = sum(c[1] for c in coords) / len(coords)
    max_dist = max(
        (math.hypot((lat - center_lat) * 111320.0, (lng - center_lng) * 111320.0) for lat, lng in coords),
        default=0.0,
    )
    radius_m = max(5000.0, max_dist + 2000.0)

    rain_events = []
    max_end_sec = 0
    for idx, item in enumerate(rainfall_scenario):
        if isinstance(item, dict):
            h = float(item.get('hours', idx))
            mm = float(item.get('rainfall_mm', 0.0))
            dur_min = float(item.get('duration_minutes', 60))
        elif isinstance(item, (int, float)):
            h = float(idx)
            mm = float(item)
            dur_min = 60.0
        else:
            raise snap_svc.SnapshotValidationError({
                'rainfall_scenario': [f'Phần tử mưa cũ tại vị trí {idx} không đúng định dạng.']
            })
        if dur_min <= 0:
            raise snap_svc.SnapshotValidationError({
                'rainfall_scenario': [f'duration_minutes tại vị trí {idx} phải > 0.']
            })
        start_sec = int(round(h * 3600))
        dur_sec = max(60, int(round(dur_min * 60)))
        max_end_sec = max(max_end_sec, start_sec + dur_sec)
        if mm > 0:
            rain_events.append({
                'start_seconds': start_sec,
                'duration_seconds': dur_sec,
                'latitude': center_lat,
                'longitude': center_lng,
                'radius_m': radius_m,
                'intensity_mm_h': mm * 60.0 / dur_min,
            })

    if not rain_events:
        raise snap_svc.SnapshotValidationError({
            'scenario_id': ['Kịch bản cũ không có bước mưa dương nào; từ chối tạo run khô âm thầm.']
        })

    tide_series = []
    if isinstance(tide_scenario, list) and tide_scenario:
        for idx, t in enumerate(tide_scenario):
            if isinstance(t, dict):
                th = float(t.get('hours', idx))
                lvl = float(t.get('tide_level_m', t.get('level_m', 0.0)))
                tide_series.append({'time_seconds': int(round(th * 3600)), 'level_m': lvl})
            elif isinstance(t, (int, float)):
                tide_series.append({'time_seconds': idx * 3600, 'level_m': float(t)})
    if not tide_series:
        tide_series = [{'time_seconds': 0, 'level_m': 0.0}]

    return {
        'duration_seconds': max(60, max_end_sec),
        'rain_events': rain_events,
        'tide_series': tide_series,
        'pump_events': [],
    }


def _resolve_run_request(data, require_strategy=True):
    from core.services import snapshot as snap_svc

    allowed = {'strategy', 'seed', 'dt_seconds', 'initial_levels_m', 'config', 'scenario_id'}
    if not require_strategy:
        allowed.discard('strategy')
    unknown = set(data.keys()) - allowed
    if unknown:
        fields = {k: ['Trường không được hỗ trợ.'] for k in sorted(unknown)}
        raise snap_svc.SnapshotValidationError(fields)

    has_cfg = 'config' in data and data['config'] is not None
    has_scen = 'scenario_id' in data and data['scenario_id'] is not None
    if has_cfg == has_scen:
        raise snap_svc.SnapshotValidationError({'config': ['Phải truyền đúng một trong hai: config hoặc scenario_id.']})

    if has_scen:
        scen = ControlScenario.objects.filter(id=data['scenario_id']).first()
        if not scen:
            raise snap_svc.SnapshotValidationError({'scenario_id': ['Không tìm thấy scenario.']})
        if scen.config_json:
            cfg = scen.config_json
        else:
            cfg = _legacy_rainfall_to_config(scen.rainfall_scenario, scen.tide_scenario)
    else:
        cfg = data['config']

    strategy = data.get('strategy', 'network_mpc') if require_strategy else 'network_mpc'
    seed = data.get('seed', 42)
    dt_seconds = data.get('dt_seconds', 60)
    if dt_seconds == 300:
        raise snap_svc.SnapshotValidationError({'dt_seconds': ['UNSUPPORTED_TIMESTEP: dt=300 đã tắt theo cổng kiểm tra.']})
    initial_levels = data.get('initial_levels_m')
    built = snap_svc.build_and_validate_snapshot(
        cfg, strategy=strategy, seed=seed, dt_seconds=dt_seconds, initial_levels_m=initial_levels
    )
    return built, strategy


class SimulationRunViewSet(viewsets.GenericViewSet):
    queryset = SimulationRun.objects.all()
    permission_classes = [IsStaffCreateReadOrOfficer]

    def get_permissions(self):
        if self.action in ('create', 'compare', 'publish'):
            return [IsOfficerOrAdmin()]
        return [IsStaffCreateReadOrOfficer()]

    def list(self, request):
        runs = SimulationRun.objects.all()[:50]
        return Response([_serialize_run_status(r) for r in runs])

    def create(self, request):
        from core.services import snapshot as snap_svc
        try:
            built, strategy = _resolve_run_request(request.data, require_strategy=True)
        except snap_svc.SnapshotValidationError as exc:
            return Response(
                {'error': {'code': 'VALIDATION_ERROR', 'message': exc.message, 'fields': exc.fields}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = request.user if getattr(request.user, 'id', None) else None
        run = SimulationRun.objects.create(
            created_by=user,
            strategy=strategy,
            status='Pending',
            snapshot=built['snapshot'],
            config=built['snapshot']['config'],
            snapshot_hash=built['snapshot_hash'],
            topology_hash=built['topology_hash'],
            engine_version=built['engine_version'],
        )
        return Response({
            'run_id': run.id,
            'status': run.status,
            'status_url': f'/api/simulation-runs/{run.id}/',
            'timeline_url': f'/api/simulation-runs/{run.id}/timeline/',
        }, status=status.HTTP_202_ACCEPTED)

    def retrieve(self, request, pk=None):
        run = self.get_object()
        return Response(_serialize_run_status(run))

    @action(detail=True, methods=['get'])
    def timeline(self, request, pk=None):
        run = self.get_object()
        if run.status != 'Completed':
            return Response(
                {'run_id': run.id, 'status': run.status, 'detail': 'Run chưa hoàn thành.'},
                status=status.HTTP_409_CONFLICT,
            )
        frames = (run.result or {}).get('frames', [])
        try:
            offset = max(0, int(request.query_params.get('offset', 0)))
            limit = min(500, max(1, int(request.query_params.get('limit', 100))))
        except ValueError:
            return Response({'error': 'offset/limit không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
        sliced = frames[offset: offset + limit]
        next_offset = offset + limit if offset + limit < len(frames) else None
        return Response({
            'run_id': run.id,
            'count': len(frames),
            'offset': offset,
            'limit': limit,
            'next_offset': next_offset,
            'results': sliced,
        })

    @action(detail=True, methods=['get'], url_path='snapshot')
    def snapshot_detail(self, request, pk=None):
        run = self.get_object()
        return Response({
            'run_id': run.id,
            'snapshot_hash': run.snapshot_hash,
            'topology_hash': run.topology_hash,
            'snapshot': run.snapshot,
        })

    @action(detail=True, methods=['get'])
    def export(self, request, pk=None):
        import csv
        import io
        from django.http import HttpResponse
        run = self.get_object()
        if run.status != 'Completed':
            return Response({'detail': 'Run chưa hoàn thành.'}, status=status.HTTP_409_CONFLICT)
        fmt = request.query_params.get('output', 'json').lower()
        if fmt == 'csv':
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(['time_seconds', 'channel_id', 'volume_m3', 'level_m', 'flood_depth_m', 'excess_volume_m3'])
            for fr in (run.result or {}).get('frames', []):
                for nf in fr.get('nodes', []):
                    w.writerow([fr['time_seconds'], nf['channel_id'], nf['volume_m3'], nf['level_m'], nf['flood_depth_m'], nf['excess_volume_m3']])
            resp = HttpResponse(buf.getvalue(), content_type='text/csv; charset=utf-8')
            resp['Content-Disposition'] = f'attachment; filename="run-{run.id}.csv"'
            return resp
        return Response({'run': _serialize_run_status(run), 'result': run.result})

    @action(detail=False, methods=['post'])
    def compare(self, request):
        import uuid
        from django.db import transaction
        from core.services import snapshot as snap_svc
        try:
            built, _ = _resolve_run_request(request.data, require_strategy=False)
        except snap_svc.SnapshotValidationError as exc:
            return Response(
                {'error': {'code': 'VALIDATION_ERROR', 'message': exc.message, 'fields': exc.fields}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        group_id = uuid.uuid4()
        user = request.user if getattr(request.user, 'id', None) else None
        strategies = ['no_pump', 'threshold', 'network_mpc', 'ml_assisted_mpc']
        runs = []
        with transaction.atomic():
            for strat in strategies:
                r = SimulationRun.objects.create(
                    created_by=user,
                    comparison_group=group_id,
                    strategy=strat,
                    status='Pending',
                    snapshot=built['snapshot'],
                    config=built['snapshot']['config'],
                    snapshot_hash=built['snapshot_hash'],
                    topology_hash=built['topology_hash'],
                    engine_version=built['engine_version'],
                )
                runs.append({'run_id': r.id, 'strategy': r.strategy, 'status': r.status})

        return Response({
            'comparison_group': str(group_id),
            'runs': runs,
        }, status=status.HTTP_202_ACCEPTED)

    @action(detail=False, methods=['get'], url_path=r'comparisons/(?P<group_id>[^/.]+)')
    def comparisons(self, request, group_id=None):
        runs = list(SimulationRun.objects.filter(comparison_group=group_id).order_by('id'))
        if not runs:
            return Response({'detail': 'Không tìm thấy nhóm so sánh.'}, status=status.HTTP_404_NOT_FOUND)
        is_complete = all(r.status in ('Completed', 'Failed') for r in runs)
        return Response({
            'comparison_group': str(group_id),
            'snapshot_hash': runs[0].snapshot_hash,
            'is_complete': is_complete,
            'runs': [_serialize_run_status(r) for r in runs],
        })

    @action(detail=True, methods=['post'])
    def publish(self, request, pk=None):
        from django.db import transaction
        run = self.get_object()
        if run.status != 'Completed':
            return Response({'detail': 'Chỉ được công bố run đã Completed.'}, status=status.HTTP_409_CONFLICT)
        now = timezone.now()
        with transaction.atomic():
            SimulationRun.objects.filter(is_published=True).update(is_published=False)
            run.is_published = True
            run.published_at = now
            run.save(update_fields=['is_published', 'published_at'])
        return Response(_serialize_run_status(run))


# ==================== PUBLIC / CITIZEN & OSRM EVACUATION ====================

NHA_TRANG_DEFAULT_SHELTERS = [
    {
        'name': 'Trường Đại học Nha Trang',
        'shelter_type': 'School',
        'address': '02 Nguyễn Đình Chiểu, Vĩnh Thọ, Nha Trang',
        'latitude': 12.2681,
        'longitude': 109.2022,
        'capacity': 1500,
        'elevation_m': 14.5,
        'priority': 1,
    },
    {
        'name': 'Trường THPT Lý Tự Trọng',
        'shelter_type': 'School',
        'address': '02 Lý Tự Trọng, Lộc Thọ, Nha Trang',
        'latitude': 12.2442,
        'longitude': 109.1932,
        'capacity': 900,
        'elevation_m': 4.8,
        'priority': 2,
    },
    {
        'name': 'Bệnh viện Đa khoa Tỉnh Khánh Hòa',
        'shelter_type': 'Hospital',
        'address': '19 Yersin, Lộc Thọ, Nha Trang',
        'latitude': 12.2489,
        'longitude': 109.1912,
        'capacity': 1200,
        'elevation_m': 5.2,
        'priority': 1,
    },
    {
        'name': 'Nhà Thi đấu Thể thao Tỉnh Khánh Hòa',
        'shelter_type': 'Community',
        'address': '33 Phan Chu Trinh, Vạn Thạnh, Nha Trang',
        'latitude': 12.2535,
        'longitude': 109.1905,
        'capacity': 2000,
        'elevation_m': 4.5,
        'priority': 2,
    },
    {
        'name': 'UBND Phường Phước Long',
        'shelter_type': 'Government',
        'address': '158 Võ Thị Sáu, Phước Long, Nha Trang',
        'latitude': 12.2155,
        'longitude': 109.1938,
        'capacity': 700,
        'elevation_m': 6.0,
        'priority': 3,
    },
]


def _legacy_shelter_text(value):
    # Tái tạo dạng sai dấu quan sát được khi đọc UTF-8 theo Windows-1258.
    # Byte không có ánh xạ Windows-1258 được giữ dưới dạng ký tự điều khiển.
    return ''.join(bytes([byte]).decode('cp1258', errors='replace')
                   if byte not in _UNDEFINED_CP1258 else chr(byte)
                   for byte in value.encode('utf-8'))


_UNDEFINED_CP1258 = frozenset(
    byte for byte in range(128, 256) if bytes([byte]).decode('cp1258', errors='replace') == '\ufffd'
)
_LEGACY_SHELTER_LABELS = {
    _legacy_shelter_text(item[field]): item[field]
    for item in NHA_TRANG_DEFAULT_SHELTERS
    for field in ('name', 'address')
}


def _public_shelter_data(shelter):
    data = ShelterSerializer(shelter).data
    for field in ('name', 'address'):
        data[field] = _LEGACY_SHELTER_LABELS.get(data[field], data[field])
    return data


def _ensure_default_shelters():
    if Shelter.objects.count() == 0:
        for item in NHA_TRANG_DEFAULT_SHELTERS:
            Shelter.objects.create(**item)


class ShelterViewSet(viewsets.ModelViewSet):
    """CRUD Điểm trú ẩn an toàn (Admin / Officer; Staff chỉ xem)."""
    queryset = Shelter.objects.all()
    serializer_class = ShelterSerializer
    permission_classes = [IsStaffReadOnlyOrOfficer]

    def list(self, request, *args, **kwargs):
        _ensure_default_shelters()
        return super().list(request, *args, **kwargs)


class ReportViewSet(viewsets.ModelViewSet):
    """Quản lý & xuất Báo cáo ngập lụt (Admin / Officer / Staff)."""
    queryset = Report.objects.select_related('zone', 'created_by').all()
    serializer_class = ReportSerializer
    permission_classes = [IsStaffCreateReadOrOfficer]

    def _build_summary(self, zone):
        from core.services import control
        results = control.evaluate_all_channels(zone_id=zone.pk if zone else None)
        running_pumps = Pump.objects.filter(status='Running')
        alerts = _active_alerts_qs()
        if zone is not None:
            running_pumps = running_pumps.filter(channel__zone=zone)
            alerts = alerts.filter(channel__zone=zone)
        return {
            'total_channels': len(results),
            'overflowing': len([r for r in results if r['overflow']]),
            'critical': len([r for r in results if r['alert_type'] == 'Danger']),
            'pumps_running': running_pumps.count(),
            'active_alerts': alerts.count(),
        }

    def perform_create(self, serializer):
        user = self.request.user if getattr(self.request.user, 'id', None) else None
        serializer.save(created_by=user, summary_data=self._build_summary(serializer.validated_data.get('zone')))

    def perform_update(self, serializer):
        if (serializer.instance.summary_data or {}).get('simulation'):
            raise ValidationError({'error': 'Báo cáo đã tạo là bản ghi cố định; hãy tạo báo cáo mới từ lượt chạy.'})
        old_zone = serializer.instance.zone
        zone = serializer.validated_data.get('zone', old_zone)
        if zone != old_zone:
            serializer.save(summary_data=self._build_summary(zone))
        else:
            serializer.save()

    @action(detail=False, methods=['post'], url_path='from-simulation')
    def from_simulation(self, request):
        """Create a report from immutable SimulationRun results, not live device state."""
        from django.db import transaction
        try:
            run_id = int(request.data.get('run_id'))
            if run_id <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return Response({'error': 'run_id không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)

        run = SimulationRun.objects.filter(pk=run_id).first()
        if run is None:
            return Response({'error': 'Không tìm thấy lượt chạy.'}, status=status.HTTP_404_NOT_FOUND)
        metrics = (run.result or {}).get('metrics') or {}
        if run.status != 'Completed' or not metrics:
            return Response({'error': 'Lượt chạy chưa có kết quả hoàn chỉnh.'}, status=status.HTTP_409_CONFLICT)

        config = run.config or {}
        rain_events = config.get('rain_events') or []
        frames = (run.result or {}).get('frames') or []
        comparison = []
        if run.comparison_group:
            peers = SimulationRun.objects.filter(comparison_group=run.comparison_group).order_by('id')
            if peers.count() == 4 and all(peer.status == 'Completed' for peer in peers):
                comparison = [
                    {
                        'run_id': peer.id,
                        'strategy': peer.strategy,
                        'objective': (peer.result or {}).get('metrics', {}).get('objective'),
                        'max_flood_depth_m': (peer.result or {}).get('metrics', {}).get('max_flood_depth_m'),
                    }
                    for peer in peers
                ]

        summary = {
            'simulation': True,
            'run_id': run.id,
            'strategy': run.strategy,
            'engine_version': run.engine_version,
            'snapshot_hash': run.snapshot_hash,
            'comparison_group': str(run.comparison_group) if run.comparison_group else None,
            'comparison': comparison,
            'simulation_time_seconds': frames[-1].get('time_seconds', config.get('duration_seconds', 0)) if frames else config.get('duration_seconds', 0),
            'metrics': metrics,
        }
        rain_text = '; '.join(
            f"{event.get('intensity_mm_h', 0)} mm/h trong {event.get('duration_seconds', 0)} giây, "
            f"bán kính {event.get('radius_m', 0)} m"
            for event in rain_events
        ) or 'Không có sự kiện mưa.'
        with transaction.atomic():
            SimulationRun.objects.select_for_update().get(pk=run_id)
            existing = Report.objects.filter(
                summary_data__simulation=True, summary_data__run_id=run_id,
            ).order_by('created_at', 'id').first()
            if existing:
                return Response(ReportSerializer(existing).data, status=status.HTTP_200_OK)
            report = Report.objects.create(
                title=f'Lượt chạy #{run.id} — {run.get_strategy_display()}',
                report_type='Flood',
                content=(
                    f'Mưa thiết lập: {rain_text}\n'
                    f'Triều thiết lập: {len(config.get("tide_series") or [])} mốc thời gian.\n'
                    'Phương án được ghi nhận để so sánh và công bố khi cán bộ chọn.'
                ),
                created_by=request.user,
                summary_data=summary,
            )
        return Response(ReportSerializer(report).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        """Xuất báo cáo dạng văn bản Markdown/Text có cấu trúc để tải về."""
        from django.http import HttpResponse
        report = self.get_object()
        s = report.summary_data or {}
        if s.get('simulation'):
            metrics = s.get('metrics') or {}
            title = report.title.replace('Mô phỏng #', 'Lượt chạy #').replace('Kịch bản #', 'Lượt chạy #')
            content = (report.content
                       .replace('Kết quả chỉ áp dụng cho kịch bản mô phỏng, không phải số liệu ngập thực đo.\n', '')
                       .replace('Kết quả chỉ áp dụng cho kịch bản giả lập, không phải số liệu ngập thực đo.\n', '')
                       .replace('Mưa giả lập', 'Mưa thiết lập')
                       .replace('Triều giả lập', 'Triều thiết lập'))
            lines = [
                f'# {title}',
                f"- Lượt chạy: #{s.get('run_id', '-')}",
                f"- Chiến lược: {dict(SimulationRun.STRATEGY_CHOICES).get(s.get('strategy'), s.get('strategy', '-'))}",
                f"- Engine: {s.get('engine_version', '-')}",
                f"- Snapshot hash: {s.get('snapshot_hash', '-')}",
                f"- Thời gian chạy: {s.get('simulation_time_seconds', '-')} giây",
                '',
                '## Chỉ số',
                f"- Ngập lớn nhất: {metrics.get('max_flood_depth_m', '-')} m",
                f"- Tổng phút cống ngập: {metrics.get('flooded_channel_minutes', '-')}",
                f"- Điện năng: {metrics.get('energy_kwh', '-')} kWh",
                f"- Số lần bật/tắt: {metrics.get('switch_count', '-')}",
                f"- Điểm J: {metrics.get('objective', '-')}",
            ]
            if s.get('comparison'):
                lines.extend(['', '## So sánh phương án'])
                for peer in s['comparison']:
                    label = dict(SimulationRun.STRATEGY_CHOICES).get(peer['strategy'], peer['strategy'])
                    lines.append(f"- Run #{peer['run_id']} · {label}: J={peer['objective']}; ngập max={peer['max_flood_depth_m']} m")
            lines.extend(['', '## Nội dung', content])
            body = '\n'.join(lines)
            resp = HttpResponse(body, content_type='text/markdown; charset=utf-8')
            resp['Content-Disposition'] = f'attachment; filename="fdss-report-{report.id}.md"'
            return resp
        lines = [
            f"# {report.title}",
            f"- Loại báo cáo: {report.get_report_type_display()}",
            f"- Khu vực: {report.zone.zone_name if report.zone else 'Toàn TP. Nha Trang'}",
            f"- Người lập: {report.created_by.full_name if report.created_by else 'Hệ thống'}",
            f"- Thời gian: {report.created_at.strftime('%Y-%m-%d %H:%M:%S')}",
            "",
            "## Thống kê tại thời điểm lập báo cáo",
            f"- Tổng số cống theo dõi: {s.get('total_channels', '-')}",
            f"- Số điểm tràn: {s.get('overflowing', '-')}",
            f"- Số điểm nguy hiểm: {s.get('critical', '-')}",
            f"- Máy bơm đang chạy: {s.get('pumps_running', '-')}",
            f"- Cảnh báo hiệu lực: {s.get('active_alerts', '-')}",
            "",
            "## Nội dung báo cáo",
            report.content,
        ]
        body = "\n".join(lines)
        resp = HttpResponse(body, content_type='text/markdown; charset=utf-8')
        resp['Content-Disposition'] = f'attachment; filename="fdss-report-{report.id}.md"'
        return resp


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def public_shelters(request):
    """Danh sách các điểm trú ẩn an toàn tại TP. Nha Trang."""
    _ensure_default_shelters()
    shelters = Shelter.objects.filter(is_active=True)
    return Response([_public_shelter_data(shelter) for shelter in shelters])


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def public_evacuation_route(request):
    """Tìm điểm trú ẩn gần nhất và định tuyến đường đi qua OSRM (fallback Haversine)."""
    import requests as http_requests
    from core.services import zoning

    try:
        lat = float(request.data.get('latitude'))
        lng = float(request.data.get('longitude'))
    except (TypeError, ValueError):
        return Response({'detail': 'Tọa độ không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
    if not (isfinite(lat) and isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180):
        return Response({'detail': 'Tọa độ không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)

    _ensure_default_shelters()
    active_shelters = list(Shelter.objects.filter(is_active=True))
    shelter_id = request.data.get('shelter_id')
    if shelter_id is not None:
        try:
            shelter_id = int(str(shelter_id))
        except (TypeError, ValueError):
            return Response({'detail': 'Điểm trú ẩn không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
        shelter_obj = next((s for s in active_shelters if s.id == shelter_id), None)
    elif active_shelters:
        shelter_obj = min(
            active_shelters,
            key=lambda s: (zoning.haversine_m(lat, lng, s.latitude, s.longitude), s.priority, s.id),
        )
    else:
        shelter_obj = None

    if not shelter_obj:
        return Response({'detail': 'Không tìm thấy điểm trú ẩn.'}, status=status.HTTP_404_NOT_FOUND)

    shelter = _public_shelter_data(shelter_obj)
    vehicle = request.data.get('vehicle') or request.data.get('profile') or 'car'
    vehicle_map = {
        'car': ('driving', 35.0),
        'driving': ('driving', 35.0),
        'motorcycle': ('cycling', 25.0),
        'cycling': ('cycling', 25.0),
        'walking': ('walking', 5.0),
    }
    profile, speed_kmh = vehicle_map.get(vehicle, ('driving', 35.0))

    route_coords = [[lat, lng], [shelter['latitude'], shelter['longitude']]]
    distance_m = zoning.haversine_m(lat, lng, shelter['latitude'], shelter['longitude'])
    duration_min = round((distance_m / 1000.0) / speed_kmh * 60.0, 1)
    source = 'Haversine Fallback'

    try:
        osrm_url = (
            f"https://router.project-osrm.org/route/v1/{profile}/"
            f"{lng},{lat};{shelter['longitude']},{shelter['latitude']}"
            f"?overview=full&geometries=geojson"
        )
        resp = http_requests.get(osrm_url, timeout=5)
        if resp.status_code == 200:
            data = resp.json()
            routes = data.get('routes') or []
            if routes:
                r0 = routes[0]
                coords = r0.get('geometry', {}).get('coordinates') or []
                if len(coords) >= 2:
                    osrm_coords = [[c[1], c[0]] for c in coords]
                    osrm_distance = float(r0['distance'])
                    osrm_duration = float(r0['duration'])
                    route_coords = osrm_coords
                    distance_m = osrm_distance
                    duration_min = round(osrm_duration / 60.0, 1)
                    source = 'OSRM'
    except Exception:
        pass

    return Response({
        'origin': {'latitude': lat, 'longitude': lng},
        'shelter': shelter,
        'distance_m': round(distance_m, 1),
        'duration_min': duration_min,
        'route_coordinates': route_coords,
        'source': source,
    })


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def public_overview(request):
    """Cổng thông tin công cộng: chỉ lấy dữ liệu từ SimulationRun đã công bố (không tự suy diễn an toàn)."""
    weather = WeatherSnapshot.objects.first()
    weather_data = WeatherSnapshotSerializer(weather).data if weather else None
    if weather_data is not None:
        weather_data['reference_only'] = True

    zones = [
        {
            'id': z.id,
            'zone_code': z.zone_code,
            'zone_name': z.zone_name,
            'boundary': z.boundary,
            'center_latitude': z.center_latitude,
            'center_longitude': z.center_longitude,
        }
        for z in DrainageZone.objects.filter(is_active=True)
    ]

    pub_run = SimulationRun.objects.filter(is_published=True, status='Completed').order_by('-published_at').first()
    if not pub_run or not pub_run.result:
        return Response({
            'status': 'no_published_simulation',
            'simulation': True,
            'run_id': None,
            'channels': [],
            'alerts': [],
            'zones': zones,
            'weather': weather_data,
            'summary': {
                'total_channels': 0,
                'overflowing': 0,
                'danger_count': 0,
                'warning_count': 0,
                'active_alerts': 0,
            },
        })

    frames = pub_run.result.get('frames', [])
    last_frame = frames[-1] if frames else {'nodes': [], 'time_seconds': 0}
    nodes_meta = {n['id']: n for n in pub_run.snapshot.get('nodes', [])}
    channel_display = {c['id']: c for c in pub_run.snapshot.get('channel_display', [])}

    channels = []
    sim_alerts = []
    for nf in last_frame.get('nodes', []):
        cid = nf['channel_id']
        meta = nodes_meta.get(cid, {})
        road = meta.get('road_level_m', 1.5)
        inv = meta.get('invert_level_m', 0.0)
        lv = nf['level_m']
        fd = nf['flood_depth_m']
        span = max(road - inv, 0.1)
        used = (lv - inv) / span
        alert_type = 'Danger' if fd > 0 or used >= 0.9 else ('Warning' if used >= 0.75 else None)
        display = channel_display.get(cid, {})
        cname = display.get('channel_name', f'Cống #{cid}')
        channels.append({
            'channel_id': cid,
            'channel_name': cname,
            'latitude': display.get('latitude'),
            'longitude': display.get('longitude'),
            'level_m': round(lv, 3),
            'road_level_m': road,
            'freeboard_m': round(road - lv, 3),
            'overflow': fd > 0,
            'alert_type': alert_type,
            'severity_level': 4 if alert_type == 'Danger' else (2 if alert_type == 'Warning' else 1),
        })
        if alert_type:
            sim_alerts.append({
                'id': cid,
                'alert_type': alert_type,
                'title': f'Cảnh báo: {cname}',
                'message': f'Mực nước đạt {lv:.2f}m (ngưỡng mặt đường {road:.2f}m) tại t={int(last_frame.get("time_seconds", 0))}s.',
                'channel_name': cname,
                'simulation': True,
                'run_id': pub_run.id,
            })

    return Response({
        'status': 'published',
        'simulation': True,
        'run_id': pub_run.id,
        'strategy': pub_run.strategy,
        'published_at': pub_run.published_at.isoformat() if pub_run.published_at else None,
        'simulation_time_seconds': last_frame.get('time_seconds', 0),
        'channels': channels,
        'alerts': sim_alerts,
        'zones': zones,
        'weather': weather_data,
        'summary': {
            'total_channels': len(channels),
            'overflowing': len([c for c in channels if c['overflow']]),
            'danger_count': len([c for c in channels if c['alert_type'] == 'Danger']),
            'warning_count': len([c for c in channels if c['alert_type'] == 'Warning']),
            'active_alerts': len(sim_alerts),
        },
    })
