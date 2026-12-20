"""Management command chạy worker mô phỏng bất đồng bộ (Spec.md §6.2 & §9.4)."""
import socket
import time

from django.core.management.base import BaseCommand

from core.services import worker


class Command(BaseCommand):
    help = 'Chạy worker xử lý SimulationRun từ hàng đợi SQL Server'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help='Xử lý hết hàng đợi hiện tại rồi thoát')
        parser.add_argument('--poll-seconds', type=float, default=1.0, help='Chu kỳ polling (giây)')

    def handle(self, *args, **options):
        worker_id = f'{socket.gethostname()}-{int(time.time())}'
        poll_s = options['poll_seconds']
        once = options['once']

        swept = worker.sweep_stale_runs()
        self.stdout.write(f'Worker {worker_id} started (swept {swept} stale runs).')
        last_sweep = time.monotonic()

        while True:
            now_mono = time.monotonic()
            if now_mono - last_sweep >= 30.0:
                worker.sweep_stale_runs()
                last_sweep = now_mono

            run_id = worker.process_one_run(worker_id=worker_id)
            if run_id is not None:
                self.stdout.write(f'Processed run #{run_id}')
                continue

            if once:
                break
            time.sleep(poll_s)
