from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('viewer', '0245_remove_profile_notify_wanted_gallery_found'),
    ]

    operations = [
        migrations.AddField(
            model_name='gallery',
            name='parent_gallery_gid',
            field=models.CharField(blank=True, max_length=200, null=True),
        ),
        migrations.AddIndex(
            model_name='gallery',
            index=models.Index(condition=models.Q(('parent_gallery_gid__isnull', False)), fields=['parent_gallery_gid'], name='gallery_parent_gid_idx'),
        ),
    ]
