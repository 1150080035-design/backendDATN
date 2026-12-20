"""Repair damaged Vietnamese text in the five bundled shelter records."""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import Shelter
from core.views import NHA_TRANG_DEFAULT_SHELTERS


def _is_damaged(value):
    return bool(value) and (
        '\ufffd' in value
        or any('\x80' <= char <= '\x9f' for char in value)
        or any(marker in value for marker in ('Ã¡', 'Ã¢', 'Æ°', 'á»', 'áº'))
    )


class Command(BaseCommand):
    help = 'Preview or repair broken UTF-8 text in the bundled shelter records.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Save the proposed corrections.')

    def handle(self, *args, **options):
        changes = []
        with transaction.atomic():
            for seed in NHA_TRANG_DEFAULT_SHELTERS:
                matches = list(Shelter.objects.select_for_update().filter(
                    shelter_type=seed['shelter_type'],
                    latitude=seed['latitude'],
                    longitude=seed['longitude'],
                    capacity=seed['capacity'],
                ))
                if len(matches) > 1:
                    raise CommandError(f"Multiple shelter records match {seed['name']!r}.")
                if not matches:
                    continue

                shelter = matches[0]
                fields = [field for field in ('name', 'address') if _is_damaged(getattr(shelter, field))]
                if not fields:
                    continue
                changes.append((shelter.id, fields))
                if options['apply']:
                    for field in fields:
                        setattr(shelter, field, seed[field])
                    shelter.save(update_fields=fields)

        action = 'Repaired' if options['apply'] else 'Would repair'
        self.stdout.write(f'{action} {len(changes)} bundled shelters:')
        for shelter_id, fields in changes:
            self.stdout.write(f'  ID {shelter_id}: {", ".join(fields)}')
