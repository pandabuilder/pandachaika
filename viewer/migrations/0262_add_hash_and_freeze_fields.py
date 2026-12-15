import viewer.models.common
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("viewer", "0261_archive_recreation_in_place_mode"),
    ]

    operations = [
        migrations.AddField(
            model_name="archive",
            name="freeze_tags",
            field=models.BooleanField(blank=True, default=False),
        ),
        migrations.AddField(
            model_name="archive",
            name="freeze_titles",
            field=models.BooleanField(blank=True, default=False),
        ),
        migrations.AddField(
            model_name="archive",
            name="thumbnail_phash",
            field=viewer.models.common.PHashField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="gallery",
            name="thumbnail_phash",
            field=viewer.models.common.PHashField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="image",
            name="phash",
            field=viewer.models.common.PHashField(blank=True, null=True),
        ),
    ]
