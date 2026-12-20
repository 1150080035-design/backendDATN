"""Chạy thực nghiệm đối chứng thuật toán cho Luận văn Thạc sĩ.

Sử dụng:
    python manage.py benchmark_thesis
"""
from django.core.management.base import BaseCommand

from core.models import DrainageChannel
from core.services import ml_predictor, optimizer, simulation


class Command(BaseCommand):
    help = 'Chạy benchmark đối chứng No-Pump vs Rule-based vs MPC Optimizer và đánh giá mô hình ML'

    def handle(self, *args, **options):
        self.stdout.write(self.style.SUCCESS('=== BENCHMARK THỰC NGHIỆM FDSS NHA TRANG ==='))
        scenarios = [
            ('Mưa vừa (50 mm/h)', 50.0),
            ('Mưa lớn (100 mm/h)', 100.0),
            ('Mưa cực đoan (150 mm/h)', 150.0),
        ]

        for label, peak_mm in scenarios:
            rain = simulation.build_default_rainfall_scenario(hours=12, peak_mm=peak_mm)
            tide = simulation.build_tide_scenario(hours=12, base_m=0.7, amplitude_m=1.2)
            res = optimizer.compare_strategies(rainfall_scenario=rain, tide_scenario=tide)
            s = res['strategies']
            self.stdout.write(f'\n--- {label} ---')
            for name, m in s.items():
                self.stdout.write(
                    f"  {name:14s} | overflow_steps={m['total_overflow_steps']:3d} "
                    f"| max_depth={m['max_overflow_depth_m']:.3f}m "
                    f"| pump_hours={m['pump_hours']:3d} "
                    f"| energy={m['estimated_energy_kwh']:.1f} kWh"
                )

        ch = DrainageChannel.objects.filter(is_active=True).order_by('id').first()
        if ch:
            fc = ml_predictor.forecast_channel_water_level(channel_id=ch.id, horizon_hours=6)
            m = fc['metrics']
            self.stdout.write(
                f"\n--- ML Forecast ({fc['channel_name']}) ---\n"
                f"  Model={m['model_name']} | RMSE={m['rmse_m']}m | MAE={m['mae_m']}m "
                f"| R2={m['r2']} | NSE={m['nse']}"
            )
