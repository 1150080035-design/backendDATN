"""Mô hình miền thoát nước tập trung máy bơm cho FDSS Nha Trang.

Mô hình mạng lưới:
    DrainageChannel (cống) -> PumpStation (trạm bơm dưới đường cống)
                                 -> Pump (máy bơm)
                                 -> Gate (cửa xả đập chống triều)
"""
from django.db import models
from django.contrib.auth.hashers import make_password


class User(models.Model):
    ROLE_CHOICES = [
        ('Admin', 'Admin'),
        ('Officer', 'Officer'),
        ('Staff', 'Staff'),
        ('Citizen', 'Citizen'),
    ]

    username = models.CharField(max_length=50, unique=True)
    password = models.CharField(max_length=255)
    email = models.EmailField(unique=True)
    full_name = models.CharField(max_length=100)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    phone = models.CharField(max_length=20, blank=True, default='')
    address = models.CharField(max_length=255, blank=True, default='')
    is_active = models.BooleanField(default=True)
    approval_pending = models.BooleanField(default=False, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        if not self.password.startswith('pbkdf2_'):
            self.password = make_password(self.password)
        fields = kwargs.get('update_fields')
        activates_account = self.is_active and (fields is None or 'is_active' in fields)
        changes_from_officer = self.role != 'Officer' and (fields is None or 'role' in fields)
        if activates_account or changes_from_officer:
            self.approval_pending = False
            if fields is not None:
                kwargs['update_fields'] = {*fields, 'approval_pending'}
        super().save(*args, **kwargs)

    @property
    def is_authenticated(self):
        return True

    class Meta:
        db_table = 'Users'

    def __str__(self):
        return self.username


class DrainageZone(models.Model):
    """Khu vực (phường/học xá) trong phạm vi thành phố Nha Trang.

    Mỗi khu vực là một đơn vị quản lý: có các cống, trạm bơm và van xả riêng,
    được vẽ thành đa giác trên bản đồ để người vận hành theo dõi mực nước
    cống ngầm của từng khu vực.

    Ranh giới được sinh tự động bằng phép Voronoi trên lưới điểm neo đặt
    theo các trục đường chính của OSM, bảo đảm phủ đều toàn thành phố.
    """

    zone_code = models.CharField(max_length=20, unique=True)
    zone_name = models.CharField(max_length=120)
    description = models.TextField(blank=True, default='')

    # Ranh giới: danh sach [lat, lon] dang vong kin (CCW)
    boundary = models.JSONField(default=list, blank=True)
    # Truc cống ngầm chính của khu vực: danh sach [lat, lon]
    culvert_axis = models.JSONField(default=list, blank=True)
    # Tam trọng tam vung
    center_latitude = models.FloatField(default=0.0)
    center_longitude = models.FloatField(default=0.0)
    area_m2 = models.FloatField(default=0.0)

    # Thong so thuy vanh tong hop cua khu vuc
    total_catchment_area_m2 = models.FloatField(default=0.0)
    total_capacity_m3h = models.FloatField(default=0.0)
    channel_count = models.IntegerField(default=0)
    pump_count = models.IntegerField(default=0)

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'DrainageZones'
        ordering = ['zone_code']

    def __str__(self):
        return f'{self.zone_code} - {self.zone_name}'


class RainEvent(models.Model):
    """Cơn mưa do người dùng thả lên bản đồ để chạy thử phương án vận hành."""

    INTENSITY_CHOICES = [
        ('Light', 'Nhẹ'),
        ('Moderate', 'Vừa'),
        ('Heavy', 'Mạnh'),
        ('Extreme', 'Cực đại'),
    ]

    name = models.CharField(max_length=120, blank=True, default='')
    center_latitude = models.FloatField()
    center_longitude = models.FloatField()
    radius_m = models.FloatField(default=1000.0, help_text='Ban kinh vung mua (m)')
    rainfall_mm = models.FloatField(default=100.0, help_text='Cuong do mua (mm)')
    duration_minutes = models.IntegerField(default=60)
    intensity = models.CharField(max_length=20, choices=INTENSITY_CHOICES, default='Heavy')

    # Ket qua mo phong
    result_data = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='rain_events')

    class Meta:
        db_table = 'RainEvents'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.name or "Mua"} @ {self.center_latitude:.4f},{self.center_longitude:.4f}'


class DrainageChannel(models.Model):
    """Cống thoát nước chính dưới đường cống lớn."""

    CHANNEL_TYPE_CHOICES = [
        ('Main', 'Cống chính'),
        ('Branch', 'Cống nhánh'),
        ('Interceptor', 'Cống giữ nước'),
        ('Outfall', 'Cống đầu ra'),
    ]

    channel_name = models.CharField(max_length=120)
    channel_type = models.CharField(max_length=20, choices=CHANNEL_TYPE_CHOICES, default='Branch')
    description = models.TextField(blank=True, default='')

    latitude = models.FloatField()
    longitude = models.FloatField()

    zone = models.ForeignKey(DrainageZone, on_delete=models.SET_NULL,
                             null=True, blank=True, related_name='channels')
    downstream_channel = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='upstream_channels',
        help_text='Cống hạ lưu nhận nước từ cống này (mạng lưới liên thông)',
    )
    slope = models.FloatField(default=0.002, help_text='Độ dốc thủy lực dọc cống')
    catchment_boundary = models.JSONField(
        default=list, blank=True,
        help_text='GeoJSON Polygon [[lon, lat], ...] vòng khép kín lưu vực cống',
    )
    runoff_coefficient = models.FloatField(
        default=0.75,
        help_text='Hệ số dòng chảy giả định mô phỏng trong [0, 1]',
    )
    conductance_m2s = models.FloatField(
        default=1.0,
        help_text='Hệ số dẫn nước tự chảy (m2/s)',
    )

    invert_level_m = models.FloatField(default=0.0, help_text='Cao do day cong (m so với muc bien)')
    road_level_m = models.FloatField(default=1.5, help_text='Cao do mat duong (m so với muc bien)')
    capacity_m3s = models.FloatField(default=2.0, help_text='Suc chua toi da cua cong (m3/s)')

    # Nguong tu dong bat may bom theo % dung tich cong (xem core.services.zoning)
    pump_threshold_pct = models.FloatField(
        default=40.0,
        help_text='% chieu cao cong da chua nuoc tai do may bom tu bat (0-100)',
    )
    pump_threshold_m = models.FloatField(
        default=0.0, help_text='Muc nuoc tuong duong de may bom bat (m)')

    catchment_area_m2 = models.FloatField(default=50000.0, help_text='Dien tich luu vuc phuc vu cong')
    storage_area_m2 = models.FloatField(default=15000.0,
                                        help_text='Dien tich mat bang cat ngang luu nuoc trong cong (m2)')

    # Trang thai van hanh
    is_active = models.BooleanField(default=True)
    condition = models.CharField(max_length=20, default='Good',
                                  help_text='Good / Fair / Poor / Blocked')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'DrainageChannels'
        ordering = ['channel_name']

    def __str__(self):
        return self.channel_name


class PumpStation(models.Model):
    """Trạm bơm đặt dưới đường cống lớn."""

    station_name = models.CharField(max_length=120)
    channel = models.ForeignKey(DrainageChannel, on_delete=models.CASCADE,
                                related_name='stations', null=True, blank=True)
    location = models.CharField(max_length=255, blank=True, default='')
    latitude = models.FloatField()
    longitude = models.FloatField()

    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True, default='')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'PumpStations'
        ordering = ['station_name']

    def __str__(self):
        return self.station_name


class Pump(models.Model):
    """Máy bơm thuộc một trạm bơm."""

    STATUS_CHOICES = [
        ('Running', 'Dang chay'),
        ('Standby', 'Duong bi'),
        ('Maintenance', 'Bao tri'),
        ('Fault', 'Hong'),
    ]
    DESTINATION_TYPE_CHOICES = [
        ('Channel', 'Cống đích'),
        ('External', 'Thoát ra ngoài'),
        ('Unconfigured', 'Chưa cấu hình'),
    ]

    pump_name = models.CharField(max_length=100)
    station = models.ForeignKey(PumpStation, on_delete=models.CASCADE,
                                related_name='pumps', null=True, blank=True)
    channel = models.ForeignKey(DrainageChannel, on_delete=models.SET_NULL,
                                null=True, blank=True, related_name='pumps')
    destination_type = models.CharField(
        max_length=20, choices=DESTINATION_TYPE_CHOICES, default='Unconfigured',
    )
    destination_channel = models.ForeignKey(
        DrainageChannel, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='incoming_pumps',
    )

    location = models.CharField(max_length=255, blank=True, default='')
    latitude = models.FloatField()
    longitude = models.FloatField()

    capacity_m3h = models.FloatField(default=300.0, help_text='Cong suat toi da (m3/h)')
    power_kw = models.FloatField(default=30.0, help_text='Cong suat dien (kW)')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Standby')

    # Ngưỡng vận hành
    start_level_m = models.FloatField(default=1.0, help_text='Muc nuoc bat may bom (m)')
    stop_level_m = models.FloatField(default=0.5, help_text='Muc nuoc tat may bom (m)')

    last_maintenance = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'Pumps'
        ordering = ['pump_name']

    def __str__(self):
        return self.pump_name


class Gate(models.Model):
    """Cửa xả đập (van điều tiểu) chống nước biển dâng."""

    GATE_TYPE_CHOICES = [
        ('Flap', 'Van một chiều'),
        ('Sluice', 'Cửa xả nhật'),
        ('Tide', 'Van trieu'),
    ]

    gate_name = models.CharField(max_length=120)
    channel = models.ForeignKey(DrainageChannel, on_delete=models.CASCADE,
                                related_name='gates', null=True, blank=True)
    gate_type = models.CharField(max_length=20, choices=GATE_TYPE_CHOICES, default='Flap')

    latitude = models.FloatField()
    longitude = models.FloatField()

    # Tham so van: nguong dong / mo, luu luong qua van
    open_threshold_m = models.FloatField(default=1.8, help_text='Muc nuoc mo van (m)')
    close_threshold_m = models.FloatField(default=1.2, help_text='Muc nuoc dong van (m)')
    max_flow_m3s = models.FloatField(default=6.0, help_text='Luu luong toi da qua van (m3/s)')
    conductance_m2s = models.FloatField(default=1.0, help_text='He so dan qua cua xa (m2/s)')
    invert_level_m = models.FloatField(default=0.0)

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'Gates'
        ordering = ['gate_name']

    def __str__(self):
        return self.gate_name


class WaterLevelReading(models.Model):
    """Ghi nhan muc nuoc do duoc tai cong (tu cam bien hoac uoc luong)."""

    SOURCE_CHOICES = [
        ('Sensor', 'Cam bien IoT'),
        ('Manual', 'Nhap tay'),
        ('Estimated', 'Uoc luong tu mo hinh'),
    ]

    channel = models.ForeignKey(DrainageChannel, on_delete=models.CASCADE,
                                related_name='readings')
    level_m = models.FloatField(help_text='Muc nuoc trong cong (m)')
    recorded_at = models.DateTimeField()
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='Sensor')

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'WaterLevelReadings'
        ordering = ['-recorded_at']

    def __str__(self):
        return f'{self.channel.channel_name} @ {self.level_m}m'


class RainfallRecord(models.Model):
    """Luong mua theo thoi gian dung cho mo hinh thoat nuoc."""

    INTENSITY_CHOICES = [
        ('Light', 'Light'),
        ('Moderate', 'Moderate'),
        ('Heavy', 'Heavy'),
        ('Extreme', 'Extreme'),
    ]

    channel = models.ForeignKey(DrainageChannel, on_delete=models.CASCADE,
                                related_name='rainfall_records')
    recorded_at = models.DateTimeField()
    rainfall_mm = models.FloatField(help_text='Luong mua (mm)')
    duration_minutes = models.IntegerField(default=60)
    intensity = models.CharField(max_length=20, choices=INTENSITY_CHOICES, default='Light')
    source = models.CharField(max_length=100, blank=True, default='Open-Meteo API')

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'RainfallRecords'
        ordering = ['-recorded_at']

    def __str__(self):
        return f'{self.rainfall_mm}mm @ {self.recorded_at}'


class ControlDecision(models.Model):
    """Quyet dinh dieu khien may bom do he thong dua ra."""

    TRIGGER_CHOICES = [
        ('Auto', 'Tu dong'),
        ('Manual', 'Thuong'),
        ('Scenario', 'Kich ban mo phong'),
    ]

    decision_type = models.CharField(max_length=20, choices=TRIGGER_CHOICES, default='Auto')

    channel = models.ForeignKey(DrainageChannel, on_delete=models.CASCADE,
                                related_name='decisions', null=True, blank=True)
    station = models.ForeignKey(PumpStation, on_delete=models.CASCADE,
                                related_name='decisions', null=True, blank=True)

    action = models.CharField(max_length=20, help_text='Bat / Tat / Giu nguyen')
    reason = models.TextField(blank=True, default='')

    # Thong so dung de quyet dinh
    rainfall_1h_mm = models.FloatField(default=0.0)
    rainfall_24h_mm = models.FloatField(default=0.0)
    water_level_m = models.FloatField(default=0.0)
    road_level_m = models.FloatField(default=0.0)
    tide_level_m = models.FloatField(default=0.0)
    freeboard_m = models.FloatField(default=0.0, help_text='Chenh lech muc nuoc so voi mat duong')

    pumps_started = models.JSONField(default=list, blank=True)
    pumps_stopped = models.JSONField(default=list, blank=True)
    gates_opened = models.JSONField(default=list, blank=True)

    decided_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='control_decisions')

    class Meta:
        db_table = 'ControlDecisions'
        ordering = ['-decided_at']

    def __str__(self):
        return f'{self.action} @ {self.decided_at}'


class ControlScenario(models.Model):
    """Kich ban what-if: uoc luong tac dong cua lich vat hanh may bom."""

    STATUS_CHOICES = [
        ('Pending', 'Cho chay'),
        ('Running', 'Dang chay'),
        ('Completed', 'Hoan thanh'),
        ('Failed', 'That bai'),
    ]

    scenario_name = models.CharField(max_length=120)
    description = models.TextField(blank=True, default='')

    # Keich ban mua: danh sach {hours_offset, rainfall_mm}
    rainfall_scenario = models.JSONField(default=list, blank=True)
    tide_scenario = models.JSONField(default=list, blank=True)

    # Keich bao may bom: danh sach {pump_id, action}
    pump_strategy = models.JSONField(default=list, blank=True)

    result_data = models.JSONField(null=True, blank=True)
    schema_version = models.CharField(max_length=32, default='fdss-scenario-v1')
    config_json = models.JSONField(default=dict, blank=True)
    parent_run_id = models.BigIntegerField(null=True, blank=True)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Pending')
    start_time = models.DateTimeField(null=True, blank=True)
    end_time = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='control_scenarios')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'ControlScenarios'
        ordering = ['-created_at']

    def __str__(self):
        return self.scenario_name


class PumpOperationLog(models.Model):
    """Nhat ky vat hanh may bom - dung cho bao cao va hieu chinh."""

    ACTION_CHOICES = [
        ('Start', 'Bat'),
        ('Stop', 'Tat'),
        ('Fault', 'Hong'),
        ('Maintenance', 'Bao tri'),
    ]

    pump = models.ForeignKey(Pump, on_delete=models.CASCADE, related_name='logs')
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    channel = models.ForeignKey(DrainageChannel, on_delete=models.SET_NULL,
                                null=True, blank=True, related_name='pump_logs')

    water_level_m = models.FloatField(default=0.0)
    rainfall_mm = models.FloatField(default=0.0)
    reason = models.TextField(blank=True, default='')

    logged_at = models.DateTimeField(auto_now_add=True)
    logged_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='pump_logs')

    class Meta:
        db_table = 'PumpOperationLogs'
        ordering = ['-logged_at']

    def __str__(self):
        return f'{self.pump.pump_name} {self.action}'


class Alert(models.Model):
    """Canh bao he thong phat sinh khi muc nuoc vuot nguong."""

    ALERT_TYPE_CHOICES = [
        ('Warning', 'Canh bao'),
        ('Danger', 'Nguy hiem'),
        ('Emergency', 'Khan cap'),
        ('Info', 'Thong tin'),
    ]

    channel = models.ForeignKey(DrainageChannel, on_delete=models.CASCADE,
                                related_name='alerts', null=True, blank=True)
    alert_type = models.CharField(max_length=50, choices=ALERT_TYPE_CHOICES)
    title = models.CharField(max_length=200)
    message = models.TextField()
    severity_level = models.IntegerField(default=1)
    is_active = models.BooleanField(default=True)
    issued_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='issued_alerts')
    issued_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'Alerts'
        ordering = ['-issued_at']

    def __str__(self):
        return self.title


class WeatherSnapshot(models.Model):
    """Snapshot thoi tiet / trieu luu tai thoi diem mo phong."""

    recorded_at = models.DateTimeField(unique=True)
    temperature_c = models.FloatField(null=True, blank=True)
    humidity = models.FloatField(null=True, blank=True)
    precipitation_mm = models.FloatField(default=0.0)
    wind_speed_kmh = models.FloatField(null=True, blank=True)
    tide_level_m = models.FloatField(default=0.0)
    is_high_tide = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'WeatherSnapshots'
        ordering = ['-recorded_at']

    def __str__(self):
        return f'{self.recorded_at} rain={self.precipitation_mm}mm'


class SystemSetting(models.Model):
    """Cau hinh he thong: nguong canh bao, tham so mo hinh."""

    setting_key = models.CharField(max_length=100, unique=True)
    setting_value = models.CharField(max_length=255)
    description = models.CharField(max_length=255, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'SystemSettings'

    def __str__(self):
        return f'{self.setting_key}={self.setting_value}'


class Shelter(models.Model):
    """Điểm trú ẩn an toàn phục vụ sơ tán khi ngập lụt."""

    SHELTER_TYPE_CHOICES = [
        ('School', 'Trường học'),
        ('Hospital', 'Bệnh viện / Y tế'),
        ('Community', 'Nhà văn hóa / Thể thao'),
        ('Government', 'Cơ quan nhà nước'),
        ('Other', 'Khác'),
    ]

    name = models.CharField(max_length=150)
    shelter_type = models.CharField(max_length=30, choices=SHELTER_TYPE_CHOICES, default='School')
    address = models.CharField(max_length=255, blank=True, default='')
    latitude = models.FloatField()
    longitude = models.FloatField()
    capacity = models.IntegerField(default=500)
    elevation_m = models.FloatField(default=5.0)
    priority = models.IntegerField(default=2, help_text='1 (Cao nhất) - 4 (Thấp)')
    contact_phone = models.CharField(max_length=30, blank=True, default='')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'Shelters'
        ordering = ['priority', 'name']

    def __str__(self):
        return self.name


class Report(models.Model):
    """Báo cáo tình hình ngập lụt, vận hành bơm và cảnh báo (UC-RPT)."""

    REPORT_TYPE_CHOICES = [
        ('Flood', 'Báo cáo ngập lụt'),
        ('Pump', 'Báo cáo vận hành bơm'),
        ('Alert', 'Báo cáo cảnh báo'),
        ('Summary', 'Báo cáo tổng hợp'),
    ]

    title = models.CharField(max_length=200)
    report_type = models.CharField(max_length=30, choices=REPORT_TYPE_CHOICES, default='Summary')
    content = models.TextField()
    zone = models.ForeignKey(
        DrainageZone, on_delete=models.SET_NULL, null=True, blank=True, related_name='reports'
    )
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reports'
    )
    summary_data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'Reports'
        ordering = ['-created_at']

    def __str__(self):
        return self.title


class SimulationRun(models.Model):
    """Lượt chạy mô phỏng bất biến theo Spec.md §2.3 & §9.4."""

    STRATEGY_CHOICES = [
        ('no_pump', 'Không bơm'),
        ('threshold', 'Ngưỡng tự động'),
        ('network_mpc', 'MPC toàn mạng'),
        ('ml_assisted_mpc', 'MPC có ML xếp hạng'),
    ]
    STATUS_CHOICES = [
        ('Pending', 'Chờ xử lý'),
        ('Running', 'Đang chạy'),
        ('Completed', 'Hoàn thành'),
        ('Failed', 'Thất bại'),
    ]

    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='simulation_runs'
    )
    comparison_group = models.UUIDField(null=True, blank=True, db_index=True)
    parent_run = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='derived_runs'
    )
    strategy = models.CharField(max_length=30, choices=STRATEGY_CHOICES)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Pending', db_index=True)

    snapshot = models.JSONField(default=dict)
    config = models.JSONField(default=dict)
    result = models.JSONField(null=True, blank=True)

    error_code = models.CharField(max_length=64, blank=True, default='')
    error_message = models.TextField(blank=True, default='')
    error_details = models.JSONField(null=True, blank=True)

    engine_version = models.CharField(max_length=32, default='2.0.0')
    snapshot_hash = models.CharField(max_length=64, db_index=True)
    topology_hash = models.CharField(max_length=64, db_index=True)

    is_published = models.BooleanField(default=False, db_index=True)
    published_at = models.DateTimeField(null=True, blank=True)

    # Fencing token & worker lease (nội bộ, không xuất ra API)
    claim_token = models.UUIDField(null=True, blank=True)
    worker_id = models.CharField(max_length=100, blank=True, default='')
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'SimulationRuns'
        ordering = ['-created_at']

    def __str__(self):
        return f'Run #{self.id} ({self.strategy}, {self.status})'
