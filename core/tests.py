"""Bộ kiểm thử tự động cho FDSS Nha Trang (Thủy văn, MPC, ML & Bảo mật JWT)."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from django.conf import settings
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Alert, DrainageChannel, DrainageZone, Pump, PumpStation, Report, Shelter, SimulationRun, User
from core.services import engine, ml_predictor, optimizer


class RoleChecklistRegressionTests(TestCase):
    def test_simulation_report_uses_run_results_and_keeps_live_summary_separate(self):
        staff = User.objects.create(username='simulation_report_staff', role='Staff', email='simulation-report@example.invalid')
        client = APIClient()
        client.force_authenticate(staff)
        run = SimulationRun.objects.create(
            strategy='network_mpc', status='Completed', engine_version='2.0.0', snapshot_hash='snapshot-test',
            config={'duration_seconds': 120, 'rain_events': [
                {'intensity_mm_h': 80, 'duration_seconds': 120, 'radius_m': 1000},
            ], 'tide_series': [{'time_seconds': 0, 'level_m': 0}]},
            result={'frames': [{'time_seconds': 120}], 'metrics': {
                'max_flood_depth_m': 0.25, 'flooded_channel_minutes': 2.0,
                'energy_kwh': 1.5, 'switch_count': 2, 'objective': 4.2,
            }},
        )
        response = client.post('/api/reports/from-simulation/', {'run_id': run.pk}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        summary = response.data['summary_data']
        self.assertEqual(summary['run_id'], run.pk)
        self.assertTrue(summary['simulation'])
        self.assertEqual(summary['metrics']['objective'], 4.2)
        self.assertEqual(summary['simulation_time_seconds'], 120)
        self.assertNotIn('pumps_running', summary)
        self.assertFalse(SimulationRun.objects.get(pk=run.pk).is_published)
        download = client.get(f"/api/reports/{response.data['id']}/download/")
        self.assertEqual(download.status_code, 200)
        self.assertIn('Ngập lớn nhất: 0.25 m', download.content.decode('utf-8'))
        self.assertIn('80 mm/h', download.content.decode('utf-8'))
        self.assertEqual(client.patch(f"/api/reports/{response.data['id']}/", {'content': 'Changed'}, format='json').status_code, 400)
        repeated = client.post('/api/reports/from-simulation/', {'run_id': run.pk}, format='json')
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.data['id'], response.data['id'])
        self.assertEqual(Report.objects.count(), 1)

        run.status = 'Pending'
        run.save(update_fields=['status'])
        self.assertEqual(client.post('/api/reports/from-simulation/', {'run_id': run.pk}, format='json').status_code, 409)
        self.assertEqual(client.post('/api/reports/from-simulation/', {'run_id': 'invalid'}, format='json').status_code, 400)
        citizen = User.objects.create(username='simulation_report_citizen', role='Citizen')
        client.force_authenticate(citizen)
        self.assertEqual(client.post('/api/reports/from-simulation/', {'run_id': run.pk}, format='json').status_code, 403)

    def test_completed_run_downloads_csv_and_json(self):
        admin = User.objects.create(username='export_admin', role='Admin', email='export@example.invalid')
        self.client = APIClient()
        self.client.force_authenticate(admin)
        run = SimulationRun.objects.create(strategy='no_pump', status='Completed', result={'frames': [
            {'time_seconds': 60, 'nodes': [
                {'channel_id': 8, 'volume_m3': 10, 'level_m': 0.5, 'flood_depth_m': 0, 'excess_volume_m3': 0},
            ]},
        ]})
        url = f'/api/simulation-runs/{run.pk}/export/'
        csv = self.client.get(url, {'output': 'csv'})
        self.assertEqual(csv.status_code, 200)
        self.assertTrue(csv['Content-Type'].startswith('text/csv'))
        self.assertIn(f'run-{run.pk}.csv', csv['Content-Disposition'])
        self.assertIn(b'60,8,10,0.5,0,0', csv.content)
        self.assertEqual(self.client.get(url).json()['run']['run_id'], run.pk)
        run.status = 'Pending'
        run.save(update_fields=['status'])
        self.assertEqual(self.client.get(url, {'output': 'csv'}).status_code, 409)

    def test_staff_report_is_scoped_and_generated_summary_is_read_only(self):
        staff = User.objects.create(username='report_staff', role='Staff', email='staff-report@example.invalid')
        client = APIClient()
        client.force_authenticate(staff)
        zones = [DrainageZone.objects.create(zone_code=f'Z{i}', zone_name=f'Zone {i}') for i in (1, 2)]
        for zone in zones:
            channel = DrainageChannel.objects.create(
                channel_name='Sample', zone=zone, latitude=12.24, longitude=109.19,
            )
            Alert.objects.create(channel=channel, title='Fixture alert')
            station = PumpStation.objects.create(
                station_name='Sample station', channel=channel, latitude=12.24, longitude=109.19,
            )
            Pump.objects.create(
                pump_name='Sample pump', station=station, channel=channel,
                latitude=12.24, longitude=109.19, status='Running',
            )
        response = client.post('/api/reports/', {
            'title': 'UI-TEST-REPORT', 'zone': zones[0].pk, 'report_type': 'Summary', 'content': 'Fixture',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        summary = response.data['summary_data']
        for field in ('total_channels', 'pumps_running', 'active_alerts'):
            self.assertEqual(summary[field], 1)

        report_id = response.data['id']
        url = f'/api/reports/{report_id}/'
        patch_response = client.patch(url, {'summary_data': {'total_channels': 42}, 'content': 'Updated'}, format='json')
        self.assertEqual(patch_response.status_code, 200)
        self.assertEqual(Report.objects.get(pk=report_id).summary_data, summary)
        self.assertEqual(patch_response.data['content'], 'Updated')
        download = client.get(url + 'download/')
        self.assertEqual(download.status_code, 200)
        self.assertNotIn(b'42', download.content)
        self.assertEqual(client.delete(url).status_code, 403)

        city_report = client.patch(url, {'zone': None}, format='json')
        self.assertEqual(city_report.status_code, 200)
        for field in ('total_channels', 'pumps_running', 'active_alerts'):
            self.assertEqual(city_report.data['summary_data'][field], 2)


class CitizenPublicRegressionTests(TestCase):
    @patch('requests.get')
    def test_legacy_shelter_names_are_corrected_in_list_and_route(self, osrm_get):
        osrm_get.return_value.status_code = 503
        legacy = Shelter.objects.create(
            name='TrÆ°á»\u009dng THPT LĂ½ Tá»± Trá»\u008dng',
            address='02 LĂ½ Tá»± Trá»\u008dng, Lá»™c Thá»\u008d, Nha Trang',
            latitude=12.2442, longitude=109.1932,
        )
        custom = Shelter.objects.create(
            name='Nhà cộng đồng – khu A', address='12 Đường Mới',
            latitude=12.2, longitude=109.19,
        )
        shelters = {item['id']: item for item in self.client.get('/api/public/shelters/').json()}
        route = self.client.post('/api/public/evacuation-route/', {
            'latitude': 12.24, 'longitude': 109.19, 'shelter_id': legacy.id,
        }, content_type='application/json').json()
        for item in (shelters[legacy.id], route['shelter']):
            self.assertEqual(item['name'], 'Trường THPT Lý Tự Trọng')
            self.assertEqual(item['address'], '02 Lý Tự Trọng, Lộc Thọ, Nha Trang')
        self.assertEqual(shelters[custom.id]['name'], custom.name)
        self.assertEqual(shelters[custom.id]['address'], custom.address)
        self.assertEqual(Shelter.objects.get(pk=legacy.id).name, legacy.name)

    @patch('requests.get')
    def test_evacuation_rejects_invalid_coordinates_before_routing(self, osrm_get):
        for latitude, longitude in [('NaN', 109), (12, 'Infinity'), (91, 181), (-91, 109), (12, -181)]:
            with self.subTest(latitude=latitude, longitude=longitude):
                response = self.client.post('/api/public/evacuation-route/', {
                    'latitude': latitude, 'longitude': longitude,
                }, content_type='application/json')
                self.assertEqual(response.status_code, 400)
        osrm_get.assert_not_called()

    @patch('requests.get')
    def test_public_endpoints_and_new_session_ignore_expired_token(self, osrm_get):
        osrm_get.return_value.status_code = 503
        token = jwt.encode({'user_id': 1, 'exp': timezone.now() - timedelta(minutes=1)},
                           settings.SECRET_KEY, algorithm='HS256')
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
        self.assertEqual(client.get('/api/public/overview/').status_code, 200)
        self.assertEqual(client.get('/api/public/shelters/').status_code, 200)
        self.assertEqual(client.post('/api/public/evacuation-route/', {
            'latitude': 12.24, 'longitude': 109.19,
        }, format='json').status_code, 200)
        registration = client.post('/api/auth/register/', {
            'username': 'citizen_fresh_session', 'password': 'citizen-test-123',
            'password_confirm': 'citizen-test-123', 'email': 'citizen-fresh@example.invalid',
            'full_name': 'Citizen fixture', 'role': 'Citizen',
        }, format='json')
        self.assertEqual(registration.status_code, 201, registration.data)
        login = client.post('/api/auth/login/', {
            'username': registration.data['user']['username'], 'password': 'citizen-test-123',
        }, format='json')
        self.assertEqual(login.status_code, 200)
        self.assertEqual(client.get('/api/channels/').status_code, 401)


class HydraulicEngineTests(TestCase):
    def test_topological_sort_orders_upstream_before_downstream(self):
        c_down = SimpleNamespace(id=2, downstream_channel_id=None)
        c_up = SimpleNamespace(id=1, downstream_channel_id=2)
        ordered = engine.topological_sort_channels([c_down, c_up])
        self.assertEqual([c.id for c in ordered], [1, 2])

    def test_flap_gate_closes_when_tide_exceeds_channel_level(self):
        gate = SimpleNamespace(gate_type='Flap', open_threshold_m=0.4, max_flow_m3s=3.0)
        self.assertFalse(engine.can_discharge(level_m=0.8, tide_level_m=1.1, gate=gate))
        self.assertTrue(engine.can_discharge(level_m=1.2, tide_level_m=0.3, gate=gate))

    def test_simulate_channel_routes_flow_downstream(self):
        ch = SimpleNamespace(
            id=1, channel_name='Upstream', catchment_area_m2=50000.0,
            storage_area_m2=10000.0, invert_level_m=0.0, road_level_m=1.5,
            capacity_m3s=2.0, slope=0.002, downstream_channel_id=99,
        )
        res = engine.simulate_channel(
            ch, pumps=[], gates=[], rainfall_mm=60.0, duration_minutes=60,
            initial_level_m=0.8, tide_level_m=0.2, upstream_inflow_m3s=0.3,
        )
        self.assertGreater(res['outflow_to_downstream_m3s'], 0.0)
        self.assertEqual(res['upstream_inflow_m3s'], 0.3)


class SecurityAndAuthTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admin = User.objects.create(
            username='test_admin', password='secret123', email='admin@test.local',
            full_name='Test Admin', role='Admin', is_active=True,
        )
        self.citizen = User.objects.create(
            username='test_citizen', password='secret123', email='cit@test.local',
            full_name='Test Citizen', role='Citizen', is_active=True,
        )
        self.staff = User.objects.create(
            username='test_staff', password='secret123', email='staff@test.local',
            full_name='Test Staff', role='Staff', is_active=True,
        )
        ch = DrainageChannel.objects.create(
            channel_name='Kenh Test', latitude=12.24, longitude=109.19,
        )
        st = PumpStation.objects.create(
            station_name='Tram Test', channel=ch, latitude=12.24, longitude=109.19,
        )
        self.pump = Pump.objects.create(
            pump_name='Bom Test', station=st, channel=ch,
            capacity_m3h=1000.0, latitude=12.24, longitude=109.19,
        )

    def test_unauthenticated_cannot_access_pumps(self):
        res = self.client.get('/api/pumps/')
        self.assertEqual(res.status_code, 401)

    def test_admin_accounts_are_hidden_and_cannot_be_changed_in_user_management(self):
        admin_client = APIClient()
        admin_client.force_authenticate(self.admin)
        users = admin_client.get('/api/users/')
        self.assertEqual(users.status_code, 200)
        self.assertIn(self.citizen.pk, [user['id'] for user in users.data])
        self.assertNotIn(self.admin.pk, [user['id'] for user in users.data])

        url = f'/api/users/{self.admin.pk}/'
        self.assertEqual(admin_client.patch(url, {'role': 'Staff'}, format='json').status_code, 403)
        self.assertEqual(admin_client.post(f'{url}toggle_active/').status_code, 403)
        self.assertEqual(admin_client.delete(url).status_code, 403)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, 'Admin')
        self.assertTrue(self.admin.is_active)

    def test_public_register_blocks_admin_role_escalation(self):
        res = self.client.post('/api/auth/register/', {
            'username': 'hacker',
            'password': 'password123',
            'password_confirm': 'password123',
            'email': 'hacker@test.local',
            'full_name': 'Hacker',
            'role': 'Admin',
        }, format='json')
        self.assertEqual(res.status_code, 400)

    def test_public_register_officer_starts_inactive(self):
        res = self.client.post('/api/auth/register/', {
            'username': 'new_officer',
            'password': 'password123',
            'password_confirm': 'password123',
            'email': 'officer@test.local',
            'full_name': 'New Officer',
            'role': 'Officer',
        }, format='json')
        self.assertEqual(res.status_code, 201)
        user = User.objects.get(username='new_officer')
        self.assertFalse(user.is_active)
        self.assertIs(user.approval_pending, True)

        payload = {'username': user.username, 'password': 'password123'}
        login_url = '/api/auth/login/'
        waiting = self.client.post(login_url, payload, format='json')
        self.assertEqual(waiting.status_code, 403)
        self.assertIn('chờ Admin phê duyệt', waiting.data['message'])
        self.assertNotIn('access_token', waiting.data)
        self.assertEqual(self.client.post(login_url, dict(payload, password='bad-password'), format='json').status_code, 401)

        admin_client = APIClient()
        admin_client.force_authenticate(self.admin)
        toggle_url = f'/api/users/{user.pk}/toggle_active/'
        approved = admin_client.post(toggle_url)
        self.assertEqual(approved.status_code, 200)
        self.assertIs(approved.data['approval_pending'], False)
        self.assertEqual(self.client.post(login_url, payload, format='json').status_code, 200)

        self.assertEqual(admin_client.post(toggle_url).status_code, 200)
        locked = self.client.post(login_url, payload, format='json')
        self.assertEqual(locked.status_code, 403)
        self.assertIn('đã bị khóa', locked.data['message'])
        self.assertNotIn('access_token', locked.data)
        self.assertEqual(admin_client.post(toggle_url).status_code, 200)
        self.assertEqual(self.client.post(login_url, payload, format='json').status_code, 200)

    def test_legacy_inactive_officer_and_approval_by_admin_patch(self):
        user = User.objects.create(
            username='legacy_officer', email='legacy-officer@example.invalid', role='Officer',
            password='password123', is_active=False, approval_pending=None,
        )
        payload = {'username': user.username, 'password': 'password123'}
        response = self.client.post('/api/auth/login/', payload, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertIn('chưa được kích hoạt', response.data['message'])

        admin_client = APIClient()
        admin_client.force_authenticate(self.admin)
        url = f'/api/users/{user.pk}/'
        response = admin_client.patch(url, {'is_active': True}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.data['approval_pending'], False)
        admin_client.patch(url, {'is_active': False, 'approval_pending': True}, format='json')
        locked = self.client.post('/api/auth/login/', payload, format='json')
        self.assertEqual(locked.status_code, 403)
        self.assertIn('đã bị khóa', locked.data['message'])

    def test_officer_approval_queue_is_admin_only_and_approve_cannot_lock(self):
        def make_officer(username, **state):
            return User.objects.create(
                username=username, email=f'{username}@example.invalid',
                role='Officer', password='fixture-password', **state,
            )

        waiting = make_officer('waiting_officer', is_active=False, approval_pending=True)
        locked = make_officer('locked_officer', is_active=False)
        legacy = make_officer('legacy_pending_unknown', is_active=False, approval_pending=None)
        officer = make_officer('active_officer')
        queue_url = '/api/users/pending-officers/'
        approve_url = f'/api/users/{waiting.pk}/approve/'

        self.assertEqual(self.client.get(queue_url).status_code, 401)
        self.assertEqual(self.client.post(approve_url).status_code, 401)
        for user in (officer, self.staff, self.citizen):
            with self.subTest(role=user.role):
                self.client.force_authenticate(user)
                self.assertEqual(self.client.get(queue_url).status_code, 403)
                self.assertEqual(self.client.post(approve_url).status_code, 403)

        self.client.force_authenticate(self.admin)
        response = self.client.get(queue_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in response.data], [waiting.pk])
        for user in (locked, legacy, officer):
            self.assertEqual(self.client.post(f'/api/users/{user.pk}/approve/').status_code, 409)
        approved = self.client.post(approve_url)
        self.assertEqual(approved.status_code, 200)
        self.assertTrue(approved.data['is_active'])
        self.assertFalse(approved.data['approval_pending'])
        self.assertEqual(self.client.get(queue_url).data, [])
        self.assertEqual(self.client.post(approve_url).status_code, 409)
        waiting.refresh_from_db()
        self.assertTrue(waiting.is_active)
        self.assertEqual(self.client.post('/api/auth/login/', {
            'username': waiting.username, 'password': 'fixture-password',
        }, format='json').status_code, 200)

    def test_citizen_forbidden_on_officer_endpoint_and_admin_allowed(self):
        cit_login = self.client.post('/api/auth/login/', {'username': 'test_citizen', 'password': 'secret123'}, format='json')
        cit_token = cit_login.data['access_token']
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {cit_token}')
        self.assertEqual(self.client.get('/api/pumps/').status_code, 403)

        adm_login = self.client.post('/api/auth/login/', {'username': 'test_admin', 'password': 'secret123'}, format='json')
        adm_token = adm_login.data['access_token']
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {adm_token}')
        self.assertEqual(self.client.get('/api/pumps/').status_code, 200)

    def test_staff_can_read_and_update_but_blocked_from_create_alert_delete_and_simulation(self):
        staff_login = self.client.post('/api/auth/login/', {'username': 'test_staff', 'password': 'secret123'}, format='json')
        staff_token = staff_login.data['access_token']
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {staff_token}')

        # Được xem và cập nhật thông tin kỹ thuật máy bơm (không đổi status) & xem /zones/map/
        self.assertEqual(self.client.get('/api/pumps/').status_code, 200)
        self.assertEqual(self.client.get('/api/zones/map/').status_code, 200)
        self.assertEqual(self.client.patch(f'/api/pumps/{self.pump.id}/', {'location': 'Vị trí mới'}, format='json').status_code, 200)

        # Bị chặn đổi trạng thái bơm hoặc sửa cấu hình topology/đích/công suất/lưu vực qua PUT/PATCH
        self.assertEqual(self.client.patch(f'/api/pumps/{self.pump.id}/', {'status': 'Running'}, format='json').status_code, 403)
        self.assertEqual(self.client.patch(f'/api/pumps/{self.pump.id}/', {'destination_type': 'External'}, format='json').status_code, 403)
        self.assertEqual(self.client.patch(f'/api/pumps/{self.pump.id}/', {'capacity_m3h': 9999}, format='json').status_code, 403)
        self.assertEqual(self.client.put(f'/api/pumps/{self.pump.id}/', {'location': 'PUT'}, format='json').status_code, 403)
        self.assertEqual(self.client.patch(f'/api/channels/{self.pump.channel_id}/', {'catchment_area_m2': 50000}, format='json').status_code, 403)
        self.assertEqual(self.client.post(f'/api/pumps/{self.pump.id}/control/', {'action': 'Start'}, format='json').status_code, 403)

        # Bị chặn tạo cảnh báo mới, xóa máy bơm, chạy mô phỏng & MPC
        self.assertEqual(self.client.post('/api/alerts/', {'alert_type': 'Warning', 'title': 'Test', 'message': 'Msg'}, format='json').status_code, 403)
        self.assertEqual(self.client.delete(f'/api/pumps/{self.pump.id}/').status_code, 403)
        self.assertEqual(self.client.get('/api/scenarios/').status_code, 403)
        self.assertEqual(self.client.post('/api/simulation/compare-mpc/', {'peak_rainfall_mm': 80}, format='json').status_code, 403)

    def test_staff_alerts_are_read_only_and_citizen_cannot_read_internal_views(self):
        alert = Alert.objects.create(
            alert_type='Warning', title='Original', message='Fixture', is_active=True,
        )

        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.get('/api/alerts/').status_code, 200)
        self.assertEqual(self.client.get('/api/dashboard/summary/').status_code, 200)
        self.assertEqual(self.client.get('/api/weather/').status_code, 200)
        self.assertEqual(
            self.client.patch(f'/api/alerts/{alert.pk}/', {'title': 'Changed'}, format='json').status_code,
            403,
        )
        self.assertEqual(
            self.client.put(f'/api/alerts/{alert.pk}/', {'title': 'Changed'}, format='json').status_code,
            403,
        )
        alert.refresh_from_db()
        self.assertEqual(alert.title, 'Original')

        self.client.force_authenticate(self.citizen)
        for url in ('/api/dashboard/', '/api/dashboard/summary/', '/api/weather/', '/api/weather/latest/'):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.get('/api/public/overview/').status_code, 200)

        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.patch(f'/api/alerts/{alert.pk}/', {'title': 'Changed'}, format='json').status_code, 200)
        self.assertEqual(self.client.get('/api/dashboard/summary/').status_code, 200)
        self.assertEqual(self.client.get('/api/weather/').status_code, 200)

    def test_cannot_start_fault_or_maintenance_pump(self):
        adm_login = self.client.post('/api/auth/login/', {'username': 'test_admin', 'password': 'secret123'}, format='json')
        adm_token = adm_login.data['access_token']
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {adm_token}')

        for bad_status in ('Fault', 'Maintenance'):
            self.pump.status = bad_status
            self.pump.save(update_fields=['status'])
            res = self.client.post(f'/api/pumps/{self.pump.id}/control/', {'action': 'Start'}, format='json')
            self.assertEqual(res.status_code, 400)

    def test_expired_alerts_excluded_from_active(self):
        Alert.objects.create(
            alert_type='Warning', title='Expired', message='Old',
            is_active=True, expires_at=timezone.now() - timedelta(hours=1),
        )
        Alert.objects.create(
            alert_type='Danger', title='Current', message='Now',
            is_active=True, expires_at=timezone.now() + timedelta(hours=2),
        )
        pub_res = self.client.get('/api/public/overview/')
        self.assertEqual(pub_res.status_code, 200)
        self.assertEqual(pub_res.data['status'], 'no_published_simulation')
        self.assertEqual(pub_res.data['alerts'], [])

        adm_login = self.client.post('/api/auth/login/', {'username': 'test_admin', 'password': 'secret123'}, format='json')
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {adm_login.data['access_token']}")
        act_res = self.client.get('/api/alerts/active/')
        self.assertEqual(act_res.status_code, 200)
        act_titles = [a['title'] for a in act_res.data]
        self.assertIn('Current', act_titles)
        self.assertNotIn('Expired', act_titles)


class OptimizationAndMLTests(TestCase):
    def setUp(self):
        self.ch = DrainageChannel.objects.create(
            channel_name='Kenh Benchmark', latitude=12.24, longitude=109.19,
            invert_level_m=0.0, road_level_m=1.5, catchment_area_m2=80000.0,
            storage_area_m2=12000.0,
        )
        st = PumpStation.objects.create(
            station_name='Tram Benchmark', channel=self.ch, latitude=12.24, longitude=109.19,
        )
        Pump.objects.create(
            pump_name='Bom 1', station=st, channel=self.ch,
            capacity_m3h=2400.0, latitude=12.24, longitude=109.19,
        )

    def test_mpc_compare_strategies_runs_cleanly(self):
        rain = [{'hours': h, 'rainfall_mm': 80.0 if h < 4 else 10.0, 'duration_minutes': 60} for h in range(6)]
        res = optimizer.compare_strategies(rainfall_scenario=rain)
        self.assertIn('no_pump', res['strategies'])
        self.assertIn('rule_based', res['strategies'])
        self.assertIn('mpc_optimizer', res['strategies'])
        self.assertLessEqual(
            res['strategies']['mpc_optimizer']['total_overflow_steps'],
            res['strategies']['no_pump']['total_overflow_steps'],
        )

    def test_ml_predictor_returns_valid_metrics(self):
        res = ml_predictor.forecast_channel_water_level(channel_id=self.ch.id, horizon_hours=4)
        self.assertIn('metrics', res)
        self.assertGreater(res['metrics']['nse'], 0.5)
        self.assertEqual(len(res['forecasts']), 4)
