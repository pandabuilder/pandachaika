from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('viewer', '0244_import_notification_settings'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='profile',
            name='notify_wanted_gallery_found',
        ),
    ]
