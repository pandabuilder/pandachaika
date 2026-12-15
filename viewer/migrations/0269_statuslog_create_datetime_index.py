from django.db import migrations


def create_statuslog_index(apps, schema_editor):
    # Legacy django_db_logger table was replaced by viewer.ServerLog in 0270_server_log.
    if "django_db_logger_statuslog" not in schema_editor.connection.introspection.table_names():
        return
    schema_editor.execute(
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS statuslog_create_datetime_id_idx "
        "ON django_db_logger_statuslog (create_datetime, id);"
    )


def drop_statuslog_index(apps, schema_editor):
    schema_editor.execute("DROP INDEX CONCURRENTLY IF EXISTS statuslog_create_datetime_id_idx;")


class Migration(migrations.Migration):
    """Index the server log by time.

    ``/logs/`` lists ``django_db_logger_statuslog`` by ``(-create_datetime, -id)``, filters it by time ranges, counts
    the entries ahead of a focused one, and its delete buttons and retention pruning delete by ``create_datetime``.
    Without an index, each of these sorts or scans the whole log table. ``CREATE INDEX CONCURRENTLY`` can't run inside
    a transaction, and doesn't block log writes while the index builds.
    """

    atomic = False

    dependencies = [
        ("viewer", "0268_tag_trgm_and_archive_public_count_indexes"),
    ]

    operations = [
        migrations.RunPython(create_statuslog_index, reverse_code=drop_statuslog_index),
    ]
