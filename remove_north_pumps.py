"""Hoan tac: xoa cac cong bo sung o phia bac ('Cong bac ...') cung tram bom/may bom/van xa.

Chay:  cd FDSS_Project && .\\venv\\Scripts\\python.exe remove_north_pumps.py [--apply]
"""
import os
import sys

sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fdss_backend.settings')
import django

django.setup()

from core.models import (
    DrainageZone, DrainageChannel, PumpStation, Pump, Gate,
    WaterLevelReading, RainfallRecord, PumpOperationLog,
)


def main():
    apply = '--apply' in sys.argv
    channels = list(DrainageChannel.objects.filter(channel_name__startswith='Cong bac'))
    print('Tim thay %d cong bo sung phia bac:' % len(channels))
    for ch in channels:
        sts = list(ch.stations.all())
        pumps = list(ch.pumps.all())
        gates = list(ch.gates.all())
        print('  id=%d %s (%s,%s) [%d tram, %d bom, %d van]' % (
            ch.id, ch.channel_name, ch.latitude, ch.longitude,
            len(sts), len(pumps), len(gates)))

    if not apply:
        print('DRY-RUN: chua xoa gi. Them --apply de hoan tac.')
        return

    zone_ids = {ch.zone_id for ch in channels if ch.zone_id}
    n_pump, n_st, n_gate = 0, 0, 0
    for ch in channels:
        n_pump += Pump.objects.filter(channel=ch).delete()[0]
        n_st += PumpStation.objects.filter(channel=ch).delete()[0]
        n_gate += Gate.objects.filter(channel=ch).delete()[0]
        WaterLevelReading.objects.filter(channel=ch).delete()
        RainfallRecord.objects.filter(channel=ch).delete()
        PumpOperationLog.objects.filter(pump__channel=ch).delete()
        ch.delete()

    for zone in DrainageZone.objects.filter(id__in=zone_ids):
        zone.channel_count = DrainageChannel.objects.filter(zone=zone).count()
        zone.pump_count = Pump.objects.filter(channel__zone=zone).count()
        zone.total_capacity_m3h = round(
            sum(p.capacity_m3h for p in Pump.objects.filter(channel__zone=zone)), 1)
        zone.save()

    print('DA HOAN TAC: xoa %d cong, %d tram, %d may bom, %d van xa.'
          % (len(channels), n_st, n_pump, n_gate))
    print('Con lai: %d cong | %d tram | %d may bom | %d van xa'
          % (DrainageChannel.objects.count(), PumpStation.objects.count(),
             Pump.objects.count(), Gate.objects.count()))


if __name__ == '__main__':
    main()
