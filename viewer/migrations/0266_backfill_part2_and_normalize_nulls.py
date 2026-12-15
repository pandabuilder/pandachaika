from django.db import migrations


def backfill_and_normalize(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    with schema_editor.connection.cursor() as cursor:
        # 1. Backfill Gallery.extra_provider_data from legacy GalleryProviderData rows.
        cursor.execute(
            """
            UPDATE viewer_gallery AS g
            SET extra_provider_data = sub.data
            FROM (
                SELECT
                    gallery_id,
                    jsonb_object_agg(
                        name,
                        CASE data_type
                            WHEN 'text' THEN to_jsonb(value_text)
                            WHEN 'float' THEN to_jsonb(value_float)
                            WHEN 'int' THEN to_jsonb(value_int)
                            WHEN 'date' THEN to_jsonb(to_char(value_date AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS+00:00'))
                            WHEN 'duration' THEN to_jsonb(value_duration::text)
                            WHEN 'bool' THEN to_jsonb(value_bool)
                            ELSE 'null'::jsonb
                        END
                    ) AS data
                FROM viewer_galleryproviderdata
                WHERE gallery_id IS NOT NULL
                GROUP BY gallery_id
            ) AS sub
            WHERE g.id = sub.gallery_id
            """
        )

        # 2. Consolidate DownloadEvent.status from legacy completed/failed booleans.
        cursor.execute(
            """
            UPDATE viewer_downloadevent
            SET status = 'failed'
            WHERE failed = TRUE
              AND status NOT IN ('failed', 'cancelled')
            """
        )
        cursor.execute(
            """
            UPDATE viewer_downloadevent
            SET status = 'completed'
            WHERE completed = TRUE
              AND failed = FALSE
              AND status <> 'completed'
            """
        )

        # 3. Deduplicate ArchiveTag on (archive_id, tag_id, origin) before adding UniqueConstraint.
        cursor.execute(
            """
            DELETE FROM viewer_archivetag a
            USING viewer_archivetag b
            WHERE a.id > b.id
              AND a.archive_id = b.archive_id
              AND a.tag_id = b.tag_id
              AND a.origin = b.origin
            """
        )

        # 4. Deduplicate match_type NULL vs '' collisions before normalizing match_type to NOT NULL ''.
        cursor.execute(
            """
            DELETE FROM viewer_archivematches a
            USING viewer_archivematches b
            WHERE a.id > b.id
              AND a.archive_id = b.archive_id
              AND a.gallery_id = b.gallery_id
              AND COALESCE(a.match_type, '') = COALESCE(b.match_type, '')
            """
        )
        cursor.execute(
            """
            DELETE FROM viewer_gallerygrouppossiblematches a
            USING viewer_gallerygrouppossiblematches b
            WHERE a.id > b.id
              AND a.gallery_match_group_id = b.gallery_match_group_id
              AND a.gallery_id = b.gallery_id
              AND COALESCE(a.match_type, '') = COALESCE(b.match_type, '')
            """
        )

        # 5. Normalize NULL -> '' on dual-empty-state CharField/TextField/URLField columns.
        null_normalizations = [
            ("viewer_archive", ["title_jpn", "match_type", "source_type", "details"]),
            ("viewer_archivemanageentry", ["resolve_comment"]),
            ("viewer_eventlog", ["reason", "data", "result"]),
            ("viewer_gallery", ["title", "title_jpn", "category", "uploader", "thumbnail_url"]),
            (
                "viewer_gallerysubmitentry",
                ["submit_url", "submit_reason", "submit_extra", "submit_result", "resolved_comment"],
            ),
            ("viewer_mention", ["type", "source", "comment"]),
            ("viewer_artist", ["name", "name_jpn", "twitter_handle"]),
            ("viewer_processedlinks", ["title"]),
            ("viewer_archivegroup", ["details"]),
            ("viewer_archivematches", ["match_type"]),
            ("viewer_gallerygrouppossiblematches", ["match_type"]),
            ("viewer_wantedgallery", ["title", "title_jpn", "book_type", "publisher", "category"]),
        ]
        for table, columns in null_normalizations:
            for col in columns:
                cursor.execute(f'UPDATE "{table}" SET "{col}" = \'\' WHERE "{col}" IS NULL')


class Migration(migrations.Migration):

    dependencies = [
        ("viewer", "0265_add_gallery_extra_provider_data"),
    ]

    operations = [
        migrations.RunPython(backfill_and_normalize, migrations.RunPython.noop),
    ]
