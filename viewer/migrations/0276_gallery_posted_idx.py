import django.db.models.expressions
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    """Index the galleries by posted date, newest first: the default order of the gallery lists.

    Built concurrently, so it doesn't block the crawlers.
    """

    atomic = False

    dependencies = [
        ("viewer", "0275_gallery_provider_posted_idx"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="gallery",
            index=models.Index(
                django.db.models.expressions.OrderBy(models.F("posted"), descending=True, nulls_last=True),
                name="gallery_posted_idx",
            ),
        ),
    ]
