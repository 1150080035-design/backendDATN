"""Serializers cho mô hình miền thoát nước."""
from rest_framework import serializers

from core.models import (
    User, DrainageZone, RainEvent, DrainageChannel, PumpStation, Pump, Gate,
    WaterLevelReading, RainfallRecord, ControlDecision,
    ControlScenario, PumpOperationLog, Alert, WeatherSnapshot, Shelter, Report,
)


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = [
            'id', 'username', 'email', 'full_name', 'role',
            'phone', 'address', 'is_active', 'approval_pending', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'approval_pending', 'created_at', 'updated_at']

    def update(self, instance, validated_data):
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save(update_fields=[*validated_data, 'updated_at'])
        return instance


class UserCreateSerializer(serializers.ModelSerializer):
    password_confirm = serializers.CharField(write_only=True, required=True)

    class Meta:
        model = User
        fields = [
            'username', 'password', 'password_confirm', 'email',
            'full_name', 'role', 'phone', 'address',
        ]

    def validate(self, data):
        if data['password'] != data['password_confirm']:
            raise serializers.ValidationError({'password_confirm': 'Mật khẩu không khớp'})
        if self.context.get('public_register'):
            requested_role = data.get('role', 'Citizen')
            if requested_role not in ('Citizen', 'Officer'):
                raise serializers.ValidationError({'role': 'Không được phép tự đăng ký vai trò này.'})
        return data

    def create(self, validated_data):
        validated_data.pop('password_confirm')
        if self.context.get('public_register'):
            role = validated_data.get('role', 'Citizen')
            if role == 'Officer':
                # Tài khoản cán bộ đăng ký công khai cần Admin phê duyệt trước khi đăng nhập
                validated_data['is_active'] = False
                validated_data['approval_pending'] = True
            else:
                validated_data['role'] = 'Citizen'
                validated_data['is_active'] = True
        return User.objects.create(**validated_data)


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField(required=True)
    password = serializers.CharField(required=True, write_only=True)


class DrainageZoneSerializer(serializers.ModelSerializer):
    """Khu vuc quan ly - ranh gioi va thong so tong hop."""

    channel_count = serializers.SerializerMethodField()
    pump_count = serializers.SerializerMethodField()

    def get_channel_count(self, obj):
        return getattr(obj, 'live_channel_count', obj.channel_count)

    def get_pump_count(self, obj):
        return getattr(obj, 'live_pump_count', obj.pump_count)

    class Meta:
        model = DrainageZone
        fields = [
            'id', 'zone_code', 'zone_name', 'description',
            'boundary', 'culvert_axis',
            'center_latitude', 'center_longitude', 'area_m2',
            'total_catchment_area_m2', 'total_capacity_m3h',
            'channel_count', 'pump_count', 'is_active',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class RainEventSerializer(serializers.ModelSerializer):
    """Con mua do nguoi dung tha tren ban do."""

    created_by_name = serializers.CharField(source='created_by.full_name', read_only=True)

    class Meta:
        model = RainEvent
        fields = [
            'id', 'name', 'center_latitude', 'center_longitude',
            'radius_m', 'rainfall_mm', 'duration_minutes', 'intensity',
            'result_data', 'created_by', 'created_by_name', 'created_at',
        ]
        read_only_fields = ['id', 'result_data', 'created_at']


class DrainageChannelSerializer(serializers.ModelSerializer):
    channel_type_display = serializers.CharField(
        source='get_channel_type_display', read_only=True)
    station_count = serializers.IntegerField(read_only=True)
    pump_count = serializers.IntegerField(read_only=True)
    latest_level_m = serializers.SerializerMethodField()
    zone_name = serializers.CharField(source='zone.zone_name', read_only=True)
    level_pct = serializers.SerializerMethodField()

    class Meta:
        model = DrainageChannel
        fields = [
            'id', 'channel_name', 'channel_type', 'channel_type_display',
            'description', 'latitude', 'longitude',
            'zone', 'zone_name', 'downstream_channel', 'slope',
            'invert_level_m', 'road_level_m', 'capacity_m3s', 'conductance_m2s',
            'pump_threshold_pct', 'pump_threshold_m',
            'catchment_area_m2', 'catchment_boundary', 'runoff_coefficient',
            'storage_area_m2', 'is_active', 'condition',
            'station_count', 'pump_count', 'latest_level_m', 'level_pct',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        level_fields = ('invert_level_m', 'road_level_m')
        if self.instance is None or any(field in attrs for field in level_fields):
            invert, road = (
                attrs[field] if field in attrs else (
                    getattr(self.instance, field) if self.instance is not None
                    else DrainageChannel._meta.get_field(field).get_default()
                )
                for field in level_fields
            )
            if road <= invert:
                raise serializers.ValidationError({
                    'road_level_m': 'Cao độ mặt đường phải lớn hơn cao độ đáy cống.',
                })
        return attrs

    def get_latest_level_m(self, obj):
        reading = obj.readings.first()
        return reading.level_m if reading else None

    def get_level_pct(self, obj):
        """Phan tram (%) muc nuoc hien tai so voi chieu cao cong."""
        from core.services import zoning
        reading = obj.readings.first()
        if not reading:
            return None
        return zoning.level_to_pct(obj, reading.level_m)


class DrainageChannelBriefSerializer(serializers.ModelSerializer):
    pump_count = serializers.IntegerField(read_only=True)
    station_count = serializers.IntegerField(read_only=True)
    zone_code = serializers.CharField(source='zone.zone_code', read_only=True)
    zone_name = serializers.CharField(source='zone.zone_name', read_only=True)

    class Meta:
        model = DrainageChannel
        fields = [
            'id', 'channel_name', 'channel_type', 'latitude', 'longitude',
            'zone', 'zone_code', 'zone_name',
            'invert_level_m', 'road_level_m', 'capacity_m3s',
            'pump_threshold_pct', 'pump_threshold_m',
            'catchment_area_m2', 'storage_area_m2', 'is_active',
            'pump_count', 'station_count',
        ]


class PumpStationSerializer(serializers.ModelSerializer):
    channel_name = serializers.CharField(source='channel.channel_name', read_only=True)
    pump_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = PumpStation
        fields = [
            'id', 'station_name', 'channel', 'channel_name',
            'location', 'latitude', 'longitude',
            'is_active', 'notes', 'pump_count',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class PumpSerializer(serializers.ModelSerializer):
    station_name = serializers.CharField(source='station.station_name', read_only=True)
    channel_name = serializers.CharField(source='channel.channel_name', read_only=True)
    destination_channel_name = serializers.CharField(source='destination_channel.channel_name', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = Pump
        fields = [
            'id', 'pump_name', 'station', 'station_name',
            'channel', 'channel_name',
            'destination_type', 'destination_channel', 'destination_channel_name',
            'location', 'latitude', 'longitude', 'capacity_m3h', 'power_kw',
            'status', 'status_display', 'start_level_m', 'stop_level_m',
            'last_maintenance', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


    def validate(self, attrs):
        topology_fields = ('channel', 'destination_type', 'destination_channel')
        if any(field in attrs for field in topology_fields):
            source, destination_type, destination = (
                attrs.get(field, getattr(self.instance, field, None))
                for field in topology_fields
            )
            if destination_type == 'Channel' and source is not None and source == destination:
                raise serializers.ValidationError({
                    'destination_channel': 'Cống đích phải khác cống nguồn.',
                })
        return attrs


class GateSerializer(serializers.ModelSerializer):
    channel_name = serializers.CharField(source='channel.channel_name', read_only=True)
    gate_type_display = serializers.CharField(source='get_gate_type_display', read_only=True)

    class Meta:
        model = Gate
        fields = [
            'id', 'gate_name', 'channel', 'channel_name', 'gate_type',
            'gate_type_display', 'latitude', 'longitude',
            'open_threshold_m', 'close_threshold_m', 'max_flow_m3s', 'conductance_m2s',
            'invert_level_m', 'is_active', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class WaterLevelReadingSerializer(serializers.ModelSerializer):
    channel_name = serializers.CharField(source='channel.channel_name', read_only=True)

    class Meta:
        model = WaterLevelReading
        fields = [
            'id', 'channel', 'channel_name', 'level_m',
            'recorded_at', 'source', 'created_at',
        ]
        read_only_fields = ['id', 'created_at']


class RainfallRecordSerializer(serializers.ModelSerializer):
    channel_name = serializers.CharField(source='channel.channel_name', read_only=True)

    class Meta:
        model = RainfallRecord
        fields = [
            'id', 'channel', 'channel_name', 'recorded_at', 'rainfall_mm',
            'duration_minutes', 'intensity', 'source', 'created_at',
        ]
        read_only_fields = ['id', 'created_at']


class ControlDecisionSerializer(serializers.ModelSerializer):
    channel_name = serializers.CharField(source='channel.channel_name', read_only=True)
    station_name = serializers.CharField(source='station.station_name', read_only=True)
    decided_by_name = serializers.CharField(source='decided_by.full_name', read_only=True)

    class Meta:
        model = ControlDecision
        fields = [
            'id', 'decision_type', 'channel', 'channel_name',
            'station', 'station_name', 'action', 'reason',
            'rainfall_1h_mm', 'rainfall_24h_mm', 'water_level_m',
            'road_level_m', 'tide_level_m', 'freeboard_m',
            'pumps_started', 'pumps_stopped', 'gates_opened',
            'decided_by', 'decided_by_name', 'decided_at',
        ]
        read_only_fields = ['id', 'decided_at']


class ControlScenarioSerializer(serializers.ModelSerializer):
    created_by_name = serializers.CharField(source='created_by.full_name', read_only=True)

    class Meta:
        model = ControlScenario
        fields = [
            'id', 'scenario_name', 'description', 'rainfall_scenario',
            'tide_scenario', 'pump_strategy', 'result_data', 'status',
            'start_time', 'end_time', 'created_by', 'created_by_name',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']


class ControlScenarioCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = ControlScenario
        fields = [
            'scenario_name', 'description', 'rainfall_scenario',
            'tide_scenario', 'pump_strategy', 'created_by',
        ]


class PumpOperationLogSerializer(serializers.ModelSerializer):
    pump_name = serializers.CharField(source='pump.pump_name', read_only=True)
    channel_name = serializers.CharField(source='channel.channel_name', read_only=True)
    logged_by_name = serializers.CharField(source='logged_by.full_name', read_only=True)

    class Meta:
        model = PumpOperationLog
        fields = [
            'id', 'pump', 'pump_name', 'action', 'channel', 'channel_name',
            'water_level_m', 'rainfall_mm', 'reason',
            'logged_by', 'logged_by_name', 'logged_at',
        ]
        read_only_fields = ['id', 'logged_at']


class AlertSerializer(serializers.ModelSerializer):
    channel_name = serializers.CharField(source='channel.channel_name', read_only=True)
    issued_by_name = serializers.CharField(source='issued_by.full_name', read_only=True)

    class Meta:
        model = Alert
        fields = [
            'id', 'channel', 'channel_name', 'alert_type', 'title',
            'message', 'severity_level', 'is_active',
            'issued_by', 'issued_by_name', 'issued_at', 'expires_at',
        ]
        read_only_fields = ['id', 'issued_at']


class ShelterSerializer(serializers.ModelSerializer):
    shelter_type_display = serializers.CharField(source='get_shelter_type_display', read_only=True)

    class Meta:
        model = Shelter
        fields = [
            'id', 'name', 'shelter_type', 'shelter_type_display', 'address',
            'latitude', 'longitude', 'capacity', 'elevation_m', 'priority',
            'contact_phone', 'is_active', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class ReportSerializer(serializers.ModelSerializer):
    report_type_display = serializers.CharField(source='get_report_type_display', read_only=True)
    zone_name = serializers.CharField(source='zone.zone_name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.full_name', read_only=True)

    class Meta:
        model = Report
        fields = [
            'id', 'title', 'report_type', 'report_type_display', 'content',
            'zone', 'zone_name', 'created_by', 'created_by_name',
            'summary_data', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_by', 'summary_data', 'created_at', 'updated_at']


class WeatherSnapshotSerializer(serializers.ModelSerializer):
    class Meta:
        model = WeatherSnapshot
        fields = [
            'id', 'recorded_at', 'temperature_c', 'humidity',
            'precipitation_mm', 'wind_speed_kmh', 'tide_level_m',
            'is_high_tide', 'created_at',
        ]
        read_only_fields = ['id', 'created_at']
