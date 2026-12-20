"""
Script to create admin user for development
Run: python create_admin.py
"""
import os
import sys
import django

# Setup Django
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fdss_backend.settings')
django.setup()

from core.models import User

# Check if admin exists
admin = User.objects.filter(username='admin').first()
if not admin:
    admin = User(
        username='admin',
        password='admin123',
        email='admin@fdss.local',
        full_name='Administrator',
        role='Admin',
        phone='0123456789',
        address='Nha Trang, Khanh Hoa'
    )
    admin.save()
    print('=' * 40)
    print('Admin account created successfully!')
    print('=' * 40)
    print('Username: admin')
    print('Password: admin123')
    print('=' * 40)
else:
    print('Admin account already exists')
