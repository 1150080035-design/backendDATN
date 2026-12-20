from django.db import migrations, models


def mark_unknown_legacy_officers(apps, schema_editor):
    User = apps.get_model('core', 'User')
    User.objects.using(schema_editor.connection.alias).filter(
        role='Officer', is_active=False,
    ).update(approval_pending=None)


class Migration(migrations.Migration):
    dependencies = [('core', '0008_controlscenario_config_json_and_more')]

    operations = [
        migrations.AddField(
            model_name='user',
            name='approval_pending',
            field=models.BooleanField(default=False, null=True),
        ),
        migrations.RunPython(mark_unknown_legacy_officers, migrations.RunPython.noop),
    ]
