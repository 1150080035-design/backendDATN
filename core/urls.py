from django.urls import path, include
from rest_framework.routers import DefaultRouter
from . import views

router = DefaultRouter()
router.register(r'users', views.UserViewSet, basename='user')
router.register(r'channels', views.DrainageChannelViewSet, basename='channel')
router.register(r'zones', views.DrainageZoneViewSet, basename='zone')
router.register(r'rain-events', views.RainEventViewSet, basename='rain-event')
router.register(r'stations', views.PumpStationViewSet, basename='station')
router.register(r'pumps', views.PumpViewSet, basename='pump')
router.register(r'gates', views.GateViewSet, basename='gate')
router.register(r'rainfall', views.RainfallRecordViewSet, basename='rainfall')
router.register(r'control-decisions', views.ControlDecisionViewSet, basename='control-decision')
router.register(r'scenarios', views.ControlScenarioViewSet, basename='scenario')
router.register(r'pump-logs', views.PumpOperationLogViewSet, basename='pump-log')
router.register(r'alerts', views.AlertViewSet, basename='alert')
router.register(r'weather', views.WeatherSnapshotViewSet, basename='weather')
router.register(r'dashboard', views.DashboardViewSet, basename='dashboard')
router.register(r'shelters', views.ShelterViewSet, basename='shelter')
router.register(r'reports', views.ReportViewSet, basename='report')
router.register(r'simulation-runs', views.SimulationRunViewSet, basename='simulation-run')

urlpatterns = [
    path('', include(router.urls)),

    # Auth
    path('auth/login/', views.LoginView.as_view(), name='login'),
    path('auth/register/', views.RegisterView.as_view(), name='register'),

    # Realtime
    path('realtime/', views.realtime_data, name='realtime-data'),
    path('realtime/update/', views.update_from_realtime, name='realtime-update'),

    # OSM dia ly
    path('osm/geometry/', views.osm_geometry, name='osm-geometry'),
    path('osm/snap/', views.osm_snap, name='osm-snap'),

    # MPC Optimizer & AI Forecast
    path('simulation/compare-mpc/', views.compare_mpc, name='simulation-compare-mpc'),
    path('ai/water-level-forecast/', views.water_level_forecast, name='ai-water-level-forecast'),

    # Public / Citizen Portal & OSRM Evacuation
    path('public/overview/', views.public_overview, name='public-overview'),
    path('public/shelters/', views.public_shelters, name='public-shelters'),
    path('public/evacuation-route/', views.public_evacuation_route, name='public-evacuation-route'),

    # Health
    path('health/', views.health_check, name='health-check'),
    path('info/', views.api_info, name='api-info'),
]
