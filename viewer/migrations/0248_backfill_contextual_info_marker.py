# "Has context info" in /manage-archives/ now only looks at an archive's own manga-extractor rows, and extractions
# store an archive-level "extracted_at" row even when they don't store the archive summary. This gives that row to
# the archives extracted before that have page results but no archive-level row (only possible with
# save_archive_summary off); its time isn't known. Running it again is harmless.

from django.db import migrations

TAG = "manga-extractor"
MARKER_FIELD = "extracted_at"


def backfill_marker(apps, schema_editor):
    ContentType = apps.get_model("contenttypes", "ContentType")
    try:
        archive_ct = ContentType.objects.get(app_label="viewer", model="archive")
        image_ct = ContentType.objects.get(app_label="viewer", model="image")
    except ContentType.DoesNotExist:
        # Fresh database: the content types (and any extracted data) don't exist yet.
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO viewer_itemproperties (content_type_id, object_id, name, tag, value)
            SELECT DISTINCT %s, i.archive_id, %s, %s, 'unknown'
            FROM viewer_itemproperties p
            JOIN viewer_image i ON i.id = p.object_id
            WHERE p.content_type_id = %s AND p.tag = %s
              AND NOT EXISTS (
                  SELECT 1 FROM viewer_itemproperties a
                  WHERE a.content_type_id = %s AND a.object_id = i.archive_id AND a.tag = %s
              )
            ON CONFLICT (content_type_id, object_id, name) DO NOTHING
            """,
            [archive_ct.pk, MARKER_FIELD, TAG, image_ct.pk, TAG, archive_ct.pk, TAG],
        )


class Migration(migrations.Migration):

    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("viewer", "0247_backfill_gallery_parent_gallery_gid"),
    ]

    operations = [
        migrations.RunPython(backfill_marker, migrations.RunPython.noop),
    ]
