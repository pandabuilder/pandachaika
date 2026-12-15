from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("viewer", "0262_add_hash_and_freeze_fields"),
    ]

    operations = [
        # 1. Copy ArchiveOption flags onto Archive before dropping ArchiveOption in 0264.
        migrations.RunSQL(
            sql="""
            UPDATE viewer_archive AS a
            SET freeze_titles = ao.freeze_titles,
                freeze_tags = ao.freeze_tags
            FROM viewer_archiveoption AS ao
            WHERE ao.archive_id = a.id;
            """,
            reverse_sql="""
            INSERT INTO viewer_archiveoption (archive_id, freeze_titles, freeze_tags)
            SELECT id, freeze_titles, freeze_tags
            FROM viewer_archive
            WHERE freeze_titles = TRUE OR freeze_tags = TRUE
            ON CONFLICT (archive_id) DO NOTHING;
            """,
        ),
        # 2. Backfill pHash values from ItemProperties ("hash-compare") into first-class BIGINT columns,
        #    then delete all legacy "hash-compare" rows.
        migrations.RunSQL(
            sql="""
            UPDATE viewer_image AS i
            SET phash = ('x' || ip.value)::bit(64)::bigint
            FROM viewer_itemproperties AS ip
            JOIN django_content_type AS ct ON ct.id = ip.content_type_id
            WHERE ct.app_label = 'viewer'
              AND ct.model = 'image'
              AND ip.object_id = i.id
              AND ip.tag = 'hash-compare'
              AND ip.name = 'phash'
              AND ip.value ~ '^[0-9a-fA-F]{16}$'
              AND i.phash IS NULL;

            UPDATE viewer_archive AS a
            SET thumbnail_phash = ('x' || ip.value)::bit(64)::bigint
            FROM viewer_itemproperties AS ip
            JOIN django_content_type AS ct ON ct.id = ip.content_type_id
            WHERE ct.app_label = 'viewer'
              AND ct.model = 'archive'
              AND ip.object_id = a.id
              AND ip.tag = 'hash-compare'
              AND ip.name = 'phash'
              AND ip.value ~ '^[0-9a-fA-F]{16}$'
              AND a.thumbnail_phash IS NULL;

            UPDATE viewer_gallery AS g
            SET thumbnail_phash = ('x' || ip.value)::bit(64)::bigint
            FROM viewer_itemproperties AS ip
            JOIN django_content_type AS ct ON ct.id = ip.content_type_id
            WHERE ct.app_label = 'viewer'
              AND ct.model = 'gallery'
              AND ip.object_id = g.id
              AND ip.tag = 'hash-compare'
              AND ip.name = 'phash'
              AND ip.value ~ '^[0-9a-fA-F]{16}$'
              AND g.thumbnail_phash IS NULL;

            DELETE FROM viewer_itemproperties WHERE tag = 'hash-compare';
            """,
            reverse_sql=migrations.RunSQL.noop,
        ),
        # 3. Deduplicate ArchiveStatistics and join/match tables before adding PK / UniqueConstraints in 0264.
        migrations.RunSQL(
            sql="""
            DELETE FROM viewer_archivestatistics AS a
            USING viewer_archivestatistics AS b
            WHERE a.archive_id = b.archive_id AND a.id < b.id;

            DELETE FROM viewer_archivegroupentry AS a
            USING viewer_archivegroupentry AS b
            WHERE a.archive_group_id = b.archive_group_id
              AND a.archive_id = b.archive_id
              AND a.id > b.id;

            DELETE FROM viewer_archivematches AS a
            USING viewer_archivematches AS b
            WHERE a.archive_id = b.archive_id
              AND a.gallery_id = b.gallery_id
              AND a.match_type IS NOT DISTINCT FROM b.match_type
              AND a.id < b.id;

            DELETE FROM viewer_foundgallery AS a
            USING viewer_foundgallery AS b
            WHERE a.wanted_gallery_id = b.wanted_gallery_id
              AND a.gallery_id = b.gallery_id
              AND a.id < b.id;

            DELETE FROM viewer_gallerygrouppossiblematches AS a
            USING viewer_gallerygrouppossiblematches AS b
            WHERE a.gallery_match_group_id = b.gallery_match_group_id
              AND a.gallery_id = b.gallery_id
              AND a.match_type IS NOT DISTINCT FROM b.match_type
              AND a.id < b.id;

            DELETE FROM viewer_gallerymatch AS a
            USING viewer_gallerymatch AS b
            WHERE a.wanted_gallery_id = b.wanted_gallery_id
              AND a.gallery_id = b.gallery_id
              AND a.id < b.id;
            """,
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
