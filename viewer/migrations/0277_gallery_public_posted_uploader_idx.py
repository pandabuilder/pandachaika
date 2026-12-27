import django.contrib.postgres.indexes
import django.db.models.functions.text
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    """Indexes for two frequent searches that read every gallery.

    - Public galleries by posted date without a nulls order (API gallery searches), or oldest first (gallery lists).
    - Archives by the uploader of their gallery, a case insensitive text search.

    Built concurrently, so they don't block the crawlers.
    """

    atomic = False

    dependencies = [
        ("viewer", "0276_gallery_posted_idx"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="gallery",
            index=models.Index(
                condition=models.Q(("public", True), ("status", 1)),
                fields=["posted"],
                name="gallery_pub_norm_posted_idx",
            ),
        ),
        AddIndexConcurrently(
            model_name="gallery",
            index=django.contrib.postgres.indexes.GinIndex(
                django.contrib.postgres.indexes.OpClass(
                    django.db.models.functions.text.Upper("uploader"), name="gin_trgm_ops"
                ),
                name="gallery_uploader_trgm_gin",
            ),
        ),
    ]
