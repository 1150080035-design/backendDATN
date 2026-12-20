"""Kiểm thử P1: Schema, Shapely/pyproj EPSG:32649, Voronoi preview và Snapshot bất biến."""
import math

from django.test import TestCase

from core.models import DrainageChannel, DrainageZone, Pump, PumpStation, SimulationRun
from core.services import geometry, snapshot


class P1GeometryTests(TestCase):
    def setUp(self):
        # Vùng thử nghiệm quanh trung tâm Nha Trang (~1km x 1km)
        self.zone_ring = [
            [109.190, 12.235],
            [109.200, 12.235],
            [109.200, 12.245],
            [109.190, 12.245],
            [109.190, 12.235],
        ]

    def test_circle_256_area_accuracy_under_0_1_percent(self):
        r = 1000.0
        poly = geometry.circle_to_polygon_256(12.24, 109.195, r)
        expected = math.pi * r * r
        rel_err = abs(poly.area - expected) / expected
        self.assertLess(rel_err, 0.001)

    def test_voronoi_preview_single_and_multiple_channels_and_duplicate_error(self):
        ch1 = {'id': 1, 'channel_name': 'C1', 'latitude': 12.238, 'longitude': 109.193}
        single = geometry.voronoi_catchments_preview(self.zone_ring, [ch1])
        self.assertEqual(len(single), 1)
        zone_area = geometry.polygon_area_m2(self.zone_ring)
        self.assertAlmostEqual(single[0]['catchment_area_m2'], zone_area, delta=5.0)

        ch2 = {'id': 2, 'channel_name': 'C2', 'latitude': 12.242, 'longitude': 109.197}
        multi = geometry.voronoi_catchments_preview(self.zone_ring, [ch1, ch2])
        self.assertEqual(len(multi), 2)
        geometry.validate_catchments_for_zone(
            self.zone_ring,
            [(r['channel_id'], r['catchment_boundary']) for r in multi],
        )
        total = sum(r['catchment_area_m2'] for r in multi)
        self.assertAlmostEqual(total, zone_area, delta=10.0)

        # Điểm trùng phải báo lỗi
        ch_dup = {'id': 3, 'channel_name': 'C3', 'latitude': 12.238, 'longitude': 109.193}
        with self.assertRaises(ValueError):
            geometry.voronoi_catchments_preview(self.zone_ring, [ch1, ch_dup])


class P1SchemaAndSnapshotTests(TestCase):
    def setUp(self):
        self.zone = DrainageZone.objects.create(
            zone_code='Z1', zone_name='Zone 1',
            boundary=[
                [109.190, 12.235], [109.200, 12.235],
                [109.200, 12.245], [109.190, 12.245], [109.190, 12.235],
            ],
        )
        self.c1 = DrainageChannel.objects.create(
            channel_name='C1', latitude=12.238, longitude=109.193,
            zone=self.zone, invert_level_m=0.0, road_level_m=1.5, storage_area_m2=1000.0,
        )
        self.c2 = DrainageChannel.objects.create(
            channel_name='C2', latitude=12.242, longitude=109.197,
            zone=self.zone, invert_level_m=0.0, road_level_m=1.5, storage_area_m2=1000.0,
        )
        self.st = PumpStation.objects.create(
            station_name='S1', channel=self.c1, latitude=12.238, longitude=109.193, is_active=True,
        )
        self.pump = Pump.objects.create(
            pump_name='P1', station=self.st, channel=self.c1,
            latitude=12.238, longitude=109.193, capacity_m3h=360.0, power_kw=30.0,
            start_level_m=1.0, stop_level_m=0.5,
        )
        self.valid_config = {
            'duration_seconds': 3600,
            'rain_events': [{
                'latitude': 12.24, 'longitude': 109.195,
                'radius_m': 1000, 'intensity_mm_h': 60,
                'start_seconds': 0, 'duration_seconds': 1800,
            }],
        }

    def test_unconfigured_pump_defaults_and_is_rejected_by_snapshot(self):
        self.assertEqual(self.pump.destination_type, 'Unconfigured')
        with self.assertRaises(snapshot.SnapshotValidationError) as ctx:
            snapshot.build_and_validate_snapshot(self.valid_config, strategy='no_pump')
        self.assertTrue(any('destination_type' in k for k in ctx.exception.fields))

    def test_snapshot_round_trip_and_deterministic_hash(self):
        self.c1.catchment_boundary = [
            [109.190, 12.235], [109.195, 12.235],
            [109.195, 12.245], [109.190, 12.245], [109.190, 12.235],
        ]
        self.c1.save()
        self.c2.catchment_boundary = [
            [109.195, 12.235], [109.200, 12.235],
            [109.200, 12.245], [109.195, 12.245], [109.195, 12.235],
        ]
        self.c2.save()
        self.pump.destination_type = 'Channel'
        self.pump.destination_channel = self.c2
        self.pump.save()

        res_mpc = snapshot.build_and_validate_snapshot(self.valid_config, strategy='network_mpc', seed=42, dt_seconds=60)
        res_nopump = snapshot.build_and_validate_snapshot(self.valid_config, strategy='no_pump', seed=42, dt_seconds=60)

        # Cùng snapshot dùng được cho mọi chiến lược -> cùng snapshot_hash & topology_hash
        self.assertEqual(res_mpc['snapshot_hash'], res_nopump['snapshot_hash'])
        self.assertEqual(res_mpc['topology_hash'], res_nopump['topology_hash'])

        run = SimulationRun.objects.create(
            strategy='network_mpc',
            snapshot=res_mpc['snapshot'],
            config=res_mpc['snapshot']['config'],
            snapshot_hash=res_mpc['snapshot_hash'],
            topology_hash=res_mpc['topology_hash'],
            engine_version=res_mpc['engine_version'],
        )
        loaded = SimulationRun.objects.get(id=run.id)
        self.assertEqual(snapshot.compute_snapshot_hash(loaded.snapshot), res_mpc['snapshot_hash'])

    def test_invalid_pump_events_and_nan_rejected(self):
        self.pump.destination_type = 'External'
        self.pump.save()
        bad_cfg = {
            'duration_seconds': 3600,
            'rain_events': [],
            'pump_events': [
                {'time_seconds': 600, 'pump_id': self.pump.id, 'availability': 'Available'},
            ],
        }
        with self.assertRaises(snapshot.SnapshotValidationError):
            snapshot.build_and_validate_snapshot(bad_cfg, strategy='threshold')

        # Mixed-type pump_events không được gây TypeError/500 mà phải trả SnapshotValidationError
        mixed_cfg = {
            'duration_seconds': 3600,
            'rain_events': [],
            'pump_events': [
                {'time_seconds': 'abc', 'pump_id': self.pump.id, 'availability': 'Fault'},
                {'time_seconds': 300, 'pump_id': self.pump.id, 'availability': 'Fault'},
            ],
        }
        with self.assertRaises(snapshot.SnapshotValidationError) as ctx_mix:
            snapshot.build_and_validate_snapshot(mixed_cfg, strategy='threshold')
        self.assertIn('config.pump_events.0.time_seconds', ctx_mix.exception.fields)

        # Thiếu catchment_boundary khi có rain_events phải bị từ chối trước enqueue
        rain_no_catchment = {
            'duration_seconds': 3600,
            'rain_events': [{'latitude': 12.24, 'longitude': 109.195, 'radius_m': 1000, 'intensity_mm_h': 50, 'start_seconds': 0, 'duration_seconds': 600}],
        }
        with self.assertRaises(snapshot.SnapshotValidationError) as ctx_rain:
            snapshot.build_and_validate_snapshot(rain_no_catchment, strategy='no_pump')
        self.assertTrue(any('catchment_boundary' in k for k in ctx_rain.exception.fields))
