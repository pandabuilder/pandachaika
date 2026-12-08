from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY can't run inside a transaction. It doesn't block writes while the index builds,
    # which matters for viewer_itemproperties (millions of rows).
    atomic = False

    dependencies = [
        ('viewer', '0250_remove_profile_notify_new_submissions'),
    ]

    operations = [
        AddIndexConcurrently(
            model_name='itemproperties',
            index=models.Index(condition=models.Q(('tag', 'hash-compare')), fields=['value', 'content_type'], name='itemprop_hash_value_idx'),
        ),
        AddIndexConcurrently(
            model_name='archive',
            index=models.Index(fields=['crc32'], name='archive_crc32_idx'),
        ),
        AddIndexConcurrently(
            model_name='archive',
            index=models.Index(fields=['filesize', 'filecount'], name='archive_filesize_filecount_idx'),
        ),
        AddIndexConcurrently(
            model_name='gallery',
            index=models.Index(fields=['filesize'], name='gallery_filesize_idx'),
        ),
    ]
