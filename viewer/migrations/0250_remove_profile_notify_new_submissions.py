from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('viewer', '0249_import_submission_notification_settings'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='profile',
            name='notify_new_submissions',
        ),
    ]
