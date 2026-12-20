"""Kiem tra engine dieu khien thoat nuoc chay dung."""
import os
import sys

sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fdss_backend.settings')
import django

django.setup()

from core.models import DrainageChannel, Pump, Gate
from core.services import control, engine, simulation

print('=== 1. Danh gia mang luoi ===')
for r in control.evaluate_all_channels():
    ch = r['channel']
    print(f"{ch.channel_name[:34]:36} muc={r['level_m']:.2f} "
          f"duong={r['road_level_m']:.2f} free={r['freeboard_m']:+.2f} "
          f"chay={len(r['pumps_running'])}/{len(r['pumps_running'])+len(r['pumps_standby'])} "
          f"alert={r['alert_type']}")

print()
print('=== 2. Quyet dinh dieu khien ===')
dec = control.assess_channel(DrainageChannel.objects.first())
print('action:', dec['decision']['status'])
print('reason:', dec['decision']['reason'] or '(khong co)')

print()
print('=== 3. Mo phong kich ban mua 120mm ===')
res = simulation.run_simulation({
    'rainfall_scenario': simulation.build_default_rainfall_scenario(peak_mm=120),
    'tide_scenario': simulation.build_tide_scenario(),
})
print('summary:', res['summary']['total_overflow_steps'], 'buoc ngap')
print('ngap tai:', res['summary']['overflow_channels'])

print()
print('=== 4. So sanh phuong an ===')
ch = DrainageChannel.objects.get(channel_name='Cống hộ tống sông Cái')
pumps = list(Pump.objects.filter(channel=ch))
scen = {
    'rainfall_scenario': simulation.build_default_rainfall_scenario(peak_mm=120),
    'tide_scenario': simulation.build_tide_scenario(),
}

# Phuong an 1: KHONG bat may bom nao
off = [{'pump_id': p.id, 'action': 'Standby', 'channel_id': p.channel_id}
       for p in Pump.objects.all()]
r_off = simulation.run_simulation(scen, pump_strategy=off)

# Phuong an 2: bat TAT CA may bom
on = [{'pump_id': p.id, 'action': 'Running', 'channel_id': p.channel_id}
      for p in Pump.objects.all()]
r_on = simulation.run_simulation(scen, pump_strategy=on)

# Phuong an 3: dieu khien tu dong theo muc nuoc
r_auto = simulation.run_simulation(scen)

for label, r in [('Khong bat may bom', r_off),
                 ('Dieu khien TU DONG', r_auto),
                 ('Bat tat ca may bom', r_on)]:
    s = r['summary']
    print(f"{label:22} -> ngap {s['total_overflow_steps']:3d} buoc | "
          f"ngap tai: {', '.join(s['overflow_channels']) or '(khong)'}")

print()
print('=== 5. Ky thuat runoff ===')
q = engine.runoff_from_rainfall(50, 60, 45000)
print(f'50mm/1h tren 4.5ha -> {q:.4f} m3/s')
print(f'may bom 1800 m3/h -> {engine.pump_flow_m3s(1800):.4f} m3/s')
