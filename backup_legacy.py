"""Backup du lieu legacy (Shelters, Pumps cu...) truoc khi pivot sang mo hinh may bom.

Chay: cd FDSS_Project && .\\venv\\Scripts\\python.exe backup_legacy.py
"""
import os
import sys
import json

sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fdss_backend.settings')
import django

django.setup()

from core.models import Shelter  # noqa: E402

OUT = os.path.join(os.getcwd(), 'legacy_backup_shelters.json')

data = [
    {
        'name': s.name,
        'shelter_type': s.shelter_type,
        'address': s.address,
        'latitude': s.latitude,
        'longitude': s.longitude,
        'capacity': s.capacity,
        'priority': s.priority,
    }
    for s in Shelter.objects.all()
]

with open(OUT, 'w', encoding='utf-8') as f:
    json.dump(data, f, ensure_ascii=False, indent=2)

print(f'Backed up {len(data)} shelters -> {OUT}')
