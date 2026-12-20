"""
Management command để cập nhật dữ liệu thời gian thực vào database
Run: python manage.py update_realtime_data
"""
from django.core.management.base import BaseCommand
from core.services.realtime_data import update_database_from_realtime


class Command(BaseCommand):
    help = 'Cập nhật dữ liệu thời gian thực từ Open-Meteo vào database'

    def add_arguments(self, parser):
        parser.add_argument(
            '--loop',
            action='store_true',
            help='Chạy liên tục (cập nhật mỗi 5 phút)',
        )

    def handle(self, *args, **options):
        if options['loop']:
            self.stdout.write(self.style.WARNING('Bắt đầu cập nhật dữ liệu liên tục...'))
            self.stdout.write('Nhấn Ctrl+C để dừng')
            import time
            try:
                while True:
                    result = update_database_from_realtime()
                    if result.get('success'):
                        self.stdout.write(
                            self.style.SUCCESS(
                                f"[{self.get_timestamp()}] Cập nhật thành công: {result.get('message', '')}"
                            )
                        )
                    else:
                        self.stdout.write(
                            self.style.ERROR(f"[{self.get_timestamp()}] Lỗi: {result.get('message', '')}")
                        )
                    time.sleep(300)  # 5 phút
            except KeyboardInterrupt:
                self.stdout.write(self.style.WARNING('\nĐã dừng cập nhật.'))
        else:
            result = update_database_from_realtime()
            if result.get('success'):
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Cập nhật thành công: {result.get('message', '')}"
                    )
                )
                if result.get('weather'):
                    w = result['weather']
                    self.stdout.write(f"  - Thời tiết: {w.get('temperature')}°C, {w.get('humidity')}% humidity")
                if result.get('zone_risk'):
                    self.stdout.write(f"  - Risk score: {result['zone_risk']:.1f}%")
            else:
                self.stdout.write(
                    self.style.ERROR(f"Cập nhật thất bại: {result.get('message', '')}")
                )

    def get_timestamp(self):
        from django.utils import timezone
        return timezone.now().strftime('%Y-%m-%d %H:%M:%S')
