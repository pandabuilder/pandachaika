import logging

import django.utils.timezone
from django.db import migrations, models
from django.db.models import Q


LEGACY_TABLE = "django_db_logger_statuslog"
NEW_TABLE = "viewer_serverlog"


def _existing_index_names(schema_editor, table_name: str) -> set[str]:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT indexname FROM pg_indexes WHERE tablename = %s", [table_name])
        return {row[0] for row in cursor.fetchall()}


def create_or_migrate_server_log(apps, schema_editor) -> None:
    ServerLog = apps.get_model("viewer", "ServerLog")
    tables = set(schema_editor.connection.introspection.table_names())

    if LEGACY_TABLE in tables and NEW_TABLE not in tables:
        # Preserve existing logs by renaming the legacy django_db_logger table in place.
        schema_editor.execute(f"ALTER TABLE {LEGACY_TABLE} RENAME TO {NEW_TABLE};")
        schema_editor.execute(
            "DO $$ BEGIN "
            f"IF to_regclass('{LEGACY_TABLE}_id_seq') IS NOT NULL "
            f"AND to_regclass('{NEW_TABLE}_id_seq') IS NULL THEN "
            f"ALTER SEQUENCE {LEGACY_TABLE}_id_seq RENAME TO {NEW_TABLE}_id_seq; "
            "END IF; END $$;"
        )
        schema_editor.execute(f"ALTER TABLE {NEW_TABLE} ALTER COLUMN id TYPE bigint;")
        schema_editor.execute(f"ALTER SEQUENCE IF EXISTS {NEW_TABLE}_id_seq AS bigint;")
        schema_editor.execute(f"ALTER TABLE {NEW_TABLE} ALTER COLUMN logger_name TYPE varchar(128);")

        # Instant metadata-only ADD COLUMN in PostgreSQL 11+.
        schema_editor.execute(f"ALTER TABLE {NEW_TABLE} ADD COLUMN IF NOT EXISTS source varchar(16) NOT NULL DEFAULT '';")
        schema_editor.execute(f"ALTER TABLE {NEW_TABLE} ADD COLUMN IF NOT EXISTS task_id bigint NULL;")
        schema_editor.execute(f"ALTER TABLE {NEW_TABLE} ADD COLUMN IF NOT EXISTS batch_id varchar(64) NOT NULL DEFAULT '';")
        schema_editor.execute(f"ALTER TABLE {NEW_TABLE} ADD COLUMN IF NOT EXISTS scheduler_name varchar(64) NOT NULL DEFAULT '';")
        schema_editor.execute(f"ALTER TABLE {NEW_TABLE} ADD COLUMN IF NOT EXISTS request_id varchar(32) NOT NULL DEFAULT '';")
        schema_editor.execute(f"ALTER TABLE {NEW_TABLE} ADD COLUMN IF NOT EXISTS pid integer NULL;")

        # Drop redundant single-column index from 0205 and reuse the (create_datetime, id) index from 0269.
        schema_editor.execute("DROP INDEX IF EXISTS statuslog_create_dt_idx;")
        existing_indexes = _existing_index_names(schema_editor, NEW_TABLE)
        if "statuslog_create_datetime_id_idx" in existing_indexes and "serverlog_create_dt_id_idx" not in existing_indexes:
            schema_editor.execute("ALTER INDEX statuslog_create_datetime_id_idx RENAME TO serverlog_create_dt_id_idx;")
            existing_indexes.add("serverlog_create_dt_id_idx")

        for index in ServerLog._meta.indexes:
            if index.name not in existing_indexes:
                schema_editor.add_index(ServerLog, index)

        # Remove stale django_db_logger migration records (django_content_type rows are left
        # intact for ``manage.py remove_stale_contenttypes`` because tables such as
        # django_admin_log / viewer_eventlog may hold FKs to them).
        if "django_migrations" in tables:
            schema_editor.execute("DELETE FROM django_migrations WHERE app = 'django_db_logger';")
    elif NEW_TABLE not in tables:
        # schema_editor.create_model creates the table and queues all Meta.indexes via deferred_sql.
        schema_editor.create_model(ServerLog)


def reverse_server_log(apps, schema_editor) -> None:
    ServerLog = apps.get_model("viewer", "ServerLog")
    tables = set(schema_editor.connection.introspection.table_names())
    if NEW_TABLE in tables:
        schema_editor.delete_model(ServerLog)


class Migration(migrations.Migration):

    dependencies = [
        ("viewer", "0269_statuslog_create_datetime_index"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.CreateModel(
                    name="ServerLog",
                    fields=[
                        ("id", models.BigAutoField(primary_key=True, serialize=False)),
                        ("logger_name", models.CharField(max_length=128)),
                        (
                            "level",
                            models.PositiveSmallIntegerField(
                                choices=[
                                    (logging.NOTSET, "NotSet"),
                                    (logging.DEBUG, "Debug"),
                                    (logging.INFO, "Info"),
                                    (logging.WARNING, "Warning"),
                                    (logging.ERROR, "Error"),
                                    (logging.CRITICAL, "Critical"),
                                ],
                                default=logging.INFO,
                            ),
                        ),
                        ("msg", models.TextField()),
                        ("trace", models.TextField(blank=True, null=True)),
                        ("create_datetime", models.DateTimeField(default=django.utils.timezone.now)),
                        (
                            "source",
                            models.CharField(
                                blank=True,
                                choices=[
                                    ("", "Unknown"),
                                    ("web", "Web"),
                                    ("worker", "Worker"),
                                    ("scheduler", "Scheduler"),
                                    ("cli", "CLI"),
                                ],
                                default="",
                                max_length=16,
                            ),
                        ),
                        ("task_id", models.BigIntegerField(blank=True, null=True)),
                        ("batch_id", models.CharField(blank=True, default="", max_length=64)),
                        ("scheduler_name", models.CharField(blank=True, default="", max_length=64)),
                        ("request_id", models.CharField(blank=True, default="", max_length=32)),
                        ("pid", models.IntegerField(blank=True, null=True)),
                    ],
                    options={
                        "verbose_name": "Server log",
                        "verbose_name_plural": "Server logs",
                        "ordering": ("-create_datetime", "-id"),
                    },
                ),
                migrations.AddIndex(
                    model_name="serverlog",
                    index=models.Index(fields=["create_datetime", "id"], name="serverlog_create_dt_id_idx"),
                ),
                migrations.AddIndex(
                    model_name="serverlog",
                    index=models.Index(
                        condition=Q(("task_id__isnull", False)),
                        fields=["task_id", "id"],
                        name="serverlog_task_id_idx",
                    ),
                ),
                migrations.AddIndex(
                    model_name="serverlog",
                    index=models.Index(
                        condition=Q(("batch_id", ""), _negated=True),
                        fields=["batch_id", "id"],
                        name="serverlog_batch_id_idx",
                    ),
                ),
                migrations.AddIndex(
                    model_name="serverlog",
                    index=models.Index(
                        condition=Q(("scheduler_name", ""), _negated=True),
                        fields=["scheduler_name", "id"],
                        name="serverlog_scheduler_idx",
                    ),
                ),
                migrations.AddIndex(
                    model_name="serverlog",
                    index=models.Index(
                        condition=Q(("level__gte", logging.WARNING)),
                        fields=["level", "create_datetime"],
                        name="serverlog_warn_err_dt_idx",
                    ),
                ),
                migrations.AddIndex(
                    model_name="serverlog",
                    index=models.Index(
                        condition=Q(("request_id", ""), _negated=True),
                        fields=["request_id", "id"],
                        name="serverlog_request_id_idx",
                    ),
                ),
            ],
            database_operations=[],
        ),
        migrations.RunPython(create_or_migrate_server_log, reverse_code=reverse_server_log),
    ]
