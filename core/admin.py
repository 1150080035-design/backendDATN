from django.contrib import admin
from .models import (
    User, DrainageChannel, PumpStation, Pump, Gate, Alert,
    WaterLevelReading, RainfallRecord, ControlDecision,
    ControlScenario, PumpOperationLog, WeatherSnapshot,
)


@admin.register(User)
class UserAdmin(admin.ModelAdmin):
    readonly_fields = ['approval_pending']
    list_display = ['username', 'email', 'full_name', 'role', 'is_active', 'created_at']
    list_filter = ['role', 'is_active']
    search_fields = ['username', 'email', 'full_name']


@admin.register(DrainageChannel)
class DrainageChannelAdmin(admin.ModelAdmin):
    list_display = ['channel_name', 'channel_type', 'condition', 'road_level_m',
                    'capacity_m3s', 'is_active']
    list_filter = ['channel_type', 'condition', 'is_active']
    search_fields = ['channel_name']


@admin.register(PumpStation)
class PumpStationAdmin(admin.ModelAdmin):
    list_display = ['station_name', 'channel', 'location', 'is_active']
    list_filter = ['is_active']
    search_fields = ['station_name', 'location']


@admin.register(Pump)
class PumpAdmin(admin.ModelAdmin):
    list_display = ['pump_name', 'station', 'channel', 'status',
                    'capacity_m3h', 'power_kw']
    list_filter = ['status', 'channel']
    search_fields = ['pump_name', 'location']


@admin.register(Gate)
class GateAdmin(admin.ModelAdmin):
    list_display = ['gate_name', 'channel', 'gate_type', 'max_flow_m3s', 'is_active']
    list_filter = ['gate_type', 'is_active']


@admin.register(WaterLevelReading)
class WaterLevelReadingAdmin(admin.ModelAdmin):
    list_display = ['channel', 'level_m', 'recorded_at', 'source']
    list_filter = ['source', 'channel']


@admin.register(RainfallRecord)
class RainfallRecordAdmin(admin.ModelAdmin):
    list_display = ['channel', 'recorded_at', 'rainfall_mm', 'intensity', 'source']
    list_filter = ['intensity', 'channel']


@admin.register(ControlDecision)
class ControlDecisionAdmin(admin.ModelAdmin):
    list_display = ['channel', 'action', 'water_level_m', 'freeboard_m',
                    'decision_type', 'decided_at']
    list_filter = ['decision_type', 'action', 'channel']


@admin.register(ControlScenario)
class ControlScenarioAdmin(admin.ModelAdmin):
    list_display = ['scenario_name', 'status', 'created_by', 'created_at']
    list_filter = ['status']


@admin.register(PumpOperationLog)
class PumpOperationLogAdmin(admin.ModelAdmin):
    list_display = ['pump', 'action', 'channel', 'water_level_m', 'logged_at']
    list_filter = ['action', 'channel']


@admin.register(Alert)
class AlertAdmin(admin.ModelAdmin):
    list_display = ['title', 'channel', 'alert_type', 'severity_level',
                    'is_active', 'issued_at']
    list_filter = ['alert_type', 'severity_level', 'is_active']


@admin.register(WeatherSnapshot)
class WeatherSnapshotAdmin(admin.ModelAdmin):
    list_display = ['recorded_at', 'temperature_c', 'precipitation_mm',
                    'tide_level_m', 'is_high_tide']
    list_filter = ['is_high_tide']
