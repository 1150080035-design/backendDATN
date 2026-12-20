"""Huấn luyện ML Surrogate (RandomForestRegressor) offline trên mạng đã cấu hình."""
from django.core.management.base import BaseCommand

from core.services import ml_surrogate, snapshot


class Command(BaseCommand):
    help = 'Sinh dataset và huấn luyện RandomForestRegressor offline cho ML-assisted MPC'

    def add_arguments(self, parser):
        parser.add_argument('--seed', type=int, default=42)
        parser.add_argument('--scenarios', type=int, default=12, help='Số kịch bản gốc (12 cho smoke, 300 cho research)')
        parser.add_argument('--states', type=int, default=3)
        parser.add_argument('--cands', type=int, default=8)

    def handle(self, *args, **options):
        built = snapshot.build_and_validate_snapshot(
            {'duration_seconds': 3600, 'rain_events': []},
            strategy='network_mpc',
            seed=options['seed'],
            dt_seconds=60,
        )
        art, path = ml_surrogate.train_and_save_artifact(
            built['snapshot'],
            built['topology_hash'],
            seed=options['seed'],
            n_scenarios=options['scenarios'],
            max_states=options['states'],
            max_cands=options['cands'],
        )
        self.stdout.write(
            f"Đã lưu artifact: {path} | Status={art['status']} | "
            f"Test state_mae={art['test_metrics']['state_mae']:.6f} | "
            f"Spearman={art['test_metrics']['state_spearman']}"
        )
