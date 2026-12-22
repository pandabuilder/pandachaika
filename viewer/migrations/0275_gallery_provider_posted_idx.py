from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    """Index the normal galleries of each provider by posted date.

    The auto updater counts and lists galleries by provider and posted date. Without this index, each count reads every
    gallery row in the range (or the whole table, for the changes by gallery age) from disk, which takes longer than
    the web statement timeout on instances with millions of galleries. Built concurrently, so it doesn't block the
    crawlers.
    """

    atomic = False

    dependencies = [
        ("viewer", "0274_import_ban_rules_and_backlog_sources"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="gallery",
            index=models.Index(
                condition=models.Q(("status", 1)),
                fields=["provider", "posted"],
                include=("id",),
                name="gallery_provider_posted_idx",
            ),
        ),
    ]
