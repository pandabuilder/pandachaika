import django.db.models.deletion
import viewer.models.common
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("viewer", "0263_backfill_hashes_freeze_and_deduplicate"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # 1. Drop ArchiveOption (folded into Archive) and dead TweetPost model.
        migrations.RemoveField(
            model_name="archiveoption",
            name="archive",
        ),
        migrations.DeleteModel(
            name="ArchiveOption",
        ),
        migrations.DeleteModel(
            name="TweetPost",
        ),
        migrations.AlterModelOptions(
            name="archivetag",
            options={"verbose_name_plural": "Archive Tags"},
        ),
        # 2. Drop old constraints and indexes that are being replaced or removed.
        migrations.RemoveConstraint(
            model_name="gallery",
            name="unique_gallery",
        ),
        migrations.RemoveIndex(
            model_name="archive",
            name="archive_binned",
        ),
        migrations.RemoveIndex(
            model_name="gallery",
            name="gallery_first_gid_idx",
        ),
        migrations.RemoveIndex(
            model_name="gallery",
            name="gallery_parent_gid_idx",
        ),
        migrations.RemoveIndex(
            model_name="image",
            name="image_sha1",
        ),
        migrations.RemoveIndex(
            model_name="itemproperties",
            name="itemprop_hash_value_idx",
        ),
        migrations.RemoveIndex(
            model_name="userlonglivedtoken",
            name="viewer_user_key_7094e0_idx",
        ),
        migrations.AlterUniqueTogether(
            name="attribute",
            unique_together=set(),
        ),
        migrations.AlterUniqueTogether(
            name="galleryproviderdata",
            unique_together=set(),
        ),
        migrations.AlterUniqueTogether(
            name="itemproperties",
            unique_together=set(),
        ),
        # 3. Switch ArchiveStatistics PK from surrogate id to archive OneToOneField.
        migrations.RemoveField(
            model_name="archivestatistics",
            name="id",
        ),
        migrations.AlterField(
            model_name="archivestatistics",
            name="archive",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.CASCADE,
                primary_key=True,
                related_name="statistics",
                serialize=False,
                to="viewer.archive",
            ),
        ),
        # 4. Convert Image.sha1 and ArchiveFileEntry.sha1 from VARCHAR(50) to 20-byte BYTEA (SHA1Field).
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql="""
                    ALTER TABLE viewer_image
                    ALTER COLUMN sha1 DROP DEFAULT,
                    ALTER COLUMN sha1 TYPE bytea
                    USING CASE WHEN sha1 ~ '^[0-9a-fA-F]{40}$' THEN decode(sha1, 'hex') ELSE NULL END;
                    """,
                    reverse_sql="""
                    ALTER TABLE viewer_image
                    ALTER COLUMN sha1 TYPE varchar(50)
                    USING encode(sha1, 'hex');
                    """,
                ),
            ],
            state_operations=[
                migrations.AlterField(
                    model_name="image",
                    name="sha1",
                    field=viewer.models.common.SHA1Field(blank=True, null=True),
                ),
            ],
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql="""
                    ALTER TABLE viewer_archivefileentry
                    ALTER COLUMN sha1 DROP DEFAULT,
                    ALTER COLUMN sha1 TYPE bytea
                    USING CASE WHEN sha1 ~ '^[0-9a-fA-F]{40}$' THEN decode(sha1, 'hex') ELSE NULL END;
                    """,
                    reverse_sql="""
                    ALTER TABLE viewer_archivefileentry
                    ALTER COLUMN sha1 TYPE varchar(50)
                    USING encode(sha1, 'hex');
                    """,
                ),
            ],
            state_operations=[
                migrations.AlterField(
                    model_name="archivefileentry",
                    name="sha1",
                    field=viewer.models.common.SHA1Field(blank=True, null=True),
                ),
            ],
        ),
        # 5. Convert Gallery.rating from VARCHAR(10) to DOUBLE PRECISION (FloatField).
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql="""
                    ALTER TABLE viewer_gallery
                    ALTER COLUMN rating DROP DEFAULT,
                    ALTER COLUMN rating TYPE double precision
                    USING CASE
                        WHEN btrim(rating) ~ '^-?[0-9]+(\\.[0-9]+)?$' THEN btrim(rating)::double precision
                        ELSE NULL
                    END;
                    """,
                    reverse_sql="""
                    ALTER TABLE viewer_gallery
                    ALTER COLUMN rating TYPE varchar(10)
                    USING COALESCE(rating::text, '');
                    """,
                ),
            ],
            state_operations=[
                migrations.AlterField(
                    model_name="gallery",
                    name="rating",
                    field=models.FloatField(blank=True, null=True),
                ),
            ],
        ),
        # 6. Drop redundant single-column db_index flags and dead M2M defaults.
        migrations.AlterField(
            model_name="archive",
            name="alternative_sources",
            field=models.ManyToManyField(blank=True, related_name="alternative_sources", to="viewer.gallery"),
        ),
        migrations.AlterField(
            model_name="archive",
            name="possible_matches",
            field=models.ManyToManyField(
                blank=True,
                related_name="possible_matches",
                through="viewer.ArchiveMatches",
                through_fields=("archive", "gallery"),
                to="viewer.gallery",
            ),
        ),
        migrations.AlterField(
            model_name="archiveanalysisresult",
            name="run",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="results",
                to="viewer.archiveanalysisrun",
            ),
        ),
        migrations.AlterField(
            model_name="archivebookmark",
            name="user",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="archive_bookmarks",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="archivefilecheckissue",
            name="check_run",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="issues",
                to="viewer.archivefilecheck",
            ),
        ),
        migrations.AlterField(
            model_name="archivegroup",
            name="archives",
            field=models.ManyToManyField(
                blank=True,
                related_name="archive_groups",
                through="viewer.ArchiveGroupEntry",
                through_fields=("archive_group", "archive"),
                to="viewer.archive",
            ),
        ),
        migrations.AlterField(
            model_name="archivegroupentry",
            name="archive_group",
            field=models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.CASCADE, to="viewer.archivegroup"),
        ),
        migrations.AlterField(
            model_name="archivemanageentry",
            name="archive",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="manage_entries",
                to="viewer.archive",
            ),
        ),
        migrations.AlterField(
            model_name="archivemanageentry",
            name="origin",
            field=models.SmallIntegerField(blank=True, choices=[(1, "System"), (2, "User")], default=1),
        ),
        migrations.AlterField(
            model_name="archivemanageentry",
            name="status",
            field=models.SmallIntegerField(choices=[(1, "Normal"), (5, "Not Indexed")], default=1),
        ),
        migrations.AlterField(
            model_name="archivematches",
            name="archive",
            field=models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.CASCADE, to="viewer.archive"),
        ),
        migrations.AlterField(
            model_name="archivepagestat",
            name="archive",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="page_stats",
                to="viewer.archive",
            ),
        ),
        migrations.AlterField(
            model_name="archivepagestat",
            name="user",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="page_stats",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="archivereadsession",
            name="user",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="reading_sessions",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="archivetag",
            name="origin",
            field=models.SmallIntegerField(blank=True, choices=[(1, "System"), (2, "User")], default=1),
        ),
        migrations.AlterField(
            model_name="archivetag",
            name="tag",
            field=models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.CASCADE, to="viewer.tag"),
        ),
        migrations.AlterField(
            model_name="downloadevent",
            name="priority",
            field=models.IntegerField(default=10),
        ),
        migrations.AlterField(
            model_name="downloadevent",
            name="provider",
            field=models.CharField(blank=True, default="", max_length=50),
        ),
        migrations.AlterField(
            model_name="downloadevent",
            name="status",
            field=models.CharField(
                choices=[
                    ("queued", "Queued"),
                    ("in_progress", "In Progress"),
                    ("completed", "Completed"),
                    ("failed", "Failed"),
                    ("cancelled", "Cancelled"),
                ],
                default="in_progress",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="eventlog",
            name="action",
            field=models.CharField(max_length=50),
        ),
        migrations.AlterField(
            model_name="eventlog",
            name="content_type",
            field=models.ForeignKey(
                db_index=False, null=True, on_delete=django.db.models.deletion.SET_NULL, to="contenttypes.contenttype"
            ),
        ),
        migrations.AlterField(
            model_name="eventlog",
            name="user",
            field=models.ForeignKey(
                blank=True, db_index=False, null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL
            ),
        ),
        migrations.AlterField(
            model_name="foundgallery",
            name="wanted_gallery",
            field=models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.CASCADE, to="viewer.wantedgallery"),
        ),
        migrations.AlterField(
            model_name="gallery",
            name="origin",
            field=models.SmallIntegerField(choices=[(1, "Normal"), (2, "Submitted")], default=1),
        ),
        migrations.AlterField(
            model_name="gallery",
            name="status",
            field=models.SmallIntegerField(
                choices=[(1, "Normal"), (4, "Denied"), (5, "Deleted"), (6, "No metadata")], default=1
            ),
        ),
        migrations.AlterField(
            model_name="gallery",
            name="tags",
            field=models.ManyToManyField(blank=True, to="viewer.tag"),
        ),
        migrations.AlterField(
            model_name="gallerygrouppossiblematches",
            name="gallery_match_group",
            field=models.ForeignKey(
                db_index=False, on_delete=django.db.models.deletion.CASCADE, to="viewer.gallerymatchgroup"
            ),
        ),
        migrations.AlterField(
            model_name="gallerymatch",
            name="wanted_gallery",
            field=models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.CASCADE, to="viewer.wantedgallery"),
        ),
        migrations.AlterField(
            model_name="gallerymatchgroup",
            name="galleries",
            field=models.ManyToManyField(
                blank=True,
                related_name="gallery_group",
                through="viewer.GalleryMatchGroupEntry",
                through_fields=("gallery_match_group", "gallery"),
                to="viewer.gallery",
            ),
        ),
        migrations.AlterField(
            model_name="gallerymatchgroup",
            name="possible_matches",
            field=models.ManyToManyField(
                blank=True,
                related_name="possible_match_group_matches",
                through="viewer.GalleryGroupPossibleMatches",
                through_fields=("gallery_match_group", "gallery"),
                to="viewer.gallery",
            ),
        ),
        migrations.AlterField(
            model_name="gallerymatchgroupentry",
            name="gallery_match_group",
            field=models.ForeignKey(
                db_index=False, on_delete=django.db.models.deletion.CASCADE, to="viewer.gallerymatchgroup"
            ),
        ),
        migrations.AlterField(
            model_name="galleryproviderdata",
            name="gallery",
            field=models.ForeignKey(
                blank=True, db_index=False, null=True, on_delete=django.db.models.deletion.CASCADE, to="viewer.gallery"
            ),
        ),
        migrations.AlterField(
            model_name="galleryproviderdata",
            name="origin",
            field=models.SmallIntegerField(blank=True, choices=[(1, "Native"), (2, "Processed"), (3, "Other")], default=3),
        ),
        migrations.AlterField(
            model_name="gallerysubmitentry",
            name="similar_galleries",
            field=models.ManyToManyField(blank=True, related_name="+", to="viewer.gallery"),
        ),
        migrations.AlterField(
            model_name="image",
            name="archive",
            field=models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.CASCADE, to="viewer.archive"),
        ),
        migrations.AlterField(
            model_name="itemproperties",
            name="content_type",
            field=models.ForeignKey(
                db_index=False, on_delete=django.db.models.deletion.CASCADE, to="contenttypes.contenttype"
            ),
        ),
        migrations.AlterField(
            model_name="itemproperties",
            name="tag",
            field=models.CharField(blank=True, default="", max_length=50),
        ),
        migrations.AlterField(
            model_name="monitoredlinkrun",
            name="monitored_link",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="runs",
                to="viewer.monitoredlink",
            ),
        ),
        migrations.AlterField(
            model_name="notificationdelivery",
            name="channel",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="deliveries",
                to="viewer.notificationchannel",
            ),
        ),
        migrations.AlterField(
            model_name="notificationdelivery",
            name="status",
            field=models.CharField(
                choices=[
                    ("waiting", "Waiting for the download"),
                    ("pending", "Pending"),
                    ("sending", "Sending"),
                    ("sent", "Sent"),
                    ("failed", "Failed"),
                    ("cancelled", "Cancelled"),
                ],
                default="pending",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="processedlinks",
            name="monitored_link",
            field=models.ForeignKey(
                blank=True,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="processed_links",
                to="viewer.monitoredlink",
            ),
        ),
        migrations.AlterField(
            model_name="processedlinks",
            name="provider",
            field=models.ForeignKey(
                blank=True, db_index=False, null=True, on_delete=django.db.models.deletion.SET_NULL, to="viewer.provider"
            ),
        ),
        migrations.AlterField(
            model_name="processedlinks",
            name="source_id",
            field=models.CharField(max_length=200, verbose_name="Source Id"),
        ),
        migrations.AlterField(
            model_name="processedlinks",
            name="status",
            field=models.CharField(
                choices=[("pending", "Pending"), ("processed", "Processed"), ("failed", "Failed")],
                default="processed",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="releaseseriesdismissal",
            name="series",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="dismissals",
                to="viewer.releaseseries",
            ),
        ),
        migrations.AlterField(
            model_name="userarchiveprefs",
            name="user",
            field=models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL),
        ),
        migrations.AlterField(
            model_name="userlonglivedtoken",
            name="user",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="long_lived_tokens",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        # 7. Create optimized indexes (partial and properly ordered composites).
        migrations.AddIndex(
            model_name="archive",
            index=models.Index(
                models.F("binned"),
                models.OrderBy(models.F("create_date"), descending=True, nulls_last=True),
                name="archive_binned",
            ),
        ),
        migrations.AddIndex(
            model_name="archive",
            index=models.Index(
                condition=models.Q(("thumbnail_phash__isnull", False)),
                fields=["thumbnail_phash"],
                name="archive_thumb_phash_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="archivegroupentry",
            index=models.Index(fields=["archive_group", "position"], name="age_group_pos_idx"),
        ),
        migrations.AddIndex(
            model_name="archivemanageentry",
            index=models.Index(fields=["archive", "mark_reason"], name="archivemanage_arch_reason_idx"),
        ),
        migrations.AddIndex(
            model_name="archivetag",
            index=models.Index(
                condition=models.Q(("origin", 2)),
                fields=["archive"],
                name="archivetag_user_archive_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="downloadevent",
            index=models.Index(
                condition=models.Q(("completed", False)),
                fields=["status", "priority", "create_date"],
                name="downloadevent_active_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="downloadevent",
            index=models.Index(fields=["create_date"], name="downloadevent_created_idx"),
        ),
        migrations.AddIndex(
            model_name="downloadevent",
            index=models.Index(
                condition=models.Q(("completed_date__isnull", False)),
                fields=["completed_date"],
                name="downloadevent_completed_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="eventlog",
            index=models.Index(fields=["user", "-create_date"], name="eventlog_user_created_idx"),
        ),
        migrations.AddIndex(
            model_name="eventlog",
            index=models.Index(fields=["action", "-create_date"], name="eventlog_action_created_idx"),
        ),
        migrations.AddIndex(
            model_name="gallery",
            index=models.Index(
                condition=models.Q(("origin", 2)),
                fields=["origin"],
                name="gallery_origin_submitted_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="gallery",
            index=models.Index(
                condition=models.Q(("thumbnail_phash__isnull", False)),
                fields=["thumbnail_phash"],
                name="gallery_thumb_phash_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="gallery",
            index=models.Index(
                condition=models.Q(("first_gallery_gid__isnull", False), models.Q(("first_gallery_gid", ""), _negated=True)),
                fields=["first_gallery_gid"],
                name="gallery_first_gid_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="gallery",
            index=models.Index(
                condition=models.Q(("parent_gallery_gid__isnull", False), models.Q(("parent_gallery_gid", ""), _negated=True)),
                fields=["parent_gallery_gid"],
                name="gallery_parent_gid_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="image",
            index=models.Index(fields=["archive", "position"], name="image_archive_pos_idx"),
        ),
        migrations.AddIndex(
            model_name="image",
            index=models.Index(
                condition=models.Q(("sha1__isnull", False)),
                fields=["sha1"],
                name="image_sha1",
            ),
        ),
        migrations.AddIndex(
            model_name="image",
            index=models.Index(
                condition=models.Q(("phash__isnull", False)),
                fields=["phash"],
                name="image_phash_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="processedlinks",
            index=models.Index(
                condition=models.Q(("status__in", ["pending", "failed"])),
                fields=["status"],
                name="processedlinks_nonproc_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="processedlinks",
            index=models.Index(fields=["source_id"], name="processedlinks_source_id_idx"),
        ),
        migrations.AddIndex(
            model_name="processedlinks",
            index=models.Index(fields=["create_date"], name="processedlinks_created_idx"),
        ),
        migrations.AddIndex(
            model_name="wantedgallery",
            index=models.Index(fields=["-release_date"], name="wanted_release_date_idx"),
        ),
        migrations.AddIndex(
            model_name="wantedgallery",
            index=models.Index(
                condition=models.Q(
                    ("restricted_to_links", False),
                    ("should_search", True),
                    models.Q(("found", False), ("keep_searching", True), _connector="OR"),
                ),
                fields=["release_date"],
                name="wanted_eligible_search_idx",
            ),
        ),
        # 8. Add UniqueConstraints.
        migrations.AddConstraint(
            model_name="archivegroupentry",
            constraint=models.UniqueConstraint(
                fields=("archive_group", "archive"), name="archivegroupentry_group_archive_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="archivematches",
            constraint=models.UniqueConstraint(
                fields=("archive", "gallery", "match_type"), name="archivematches_arch_gal_type_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="attribute",
            constraint=models.UniqueConstraint(fields=("name", "provider"), name="attribute_name_provider_uniq"),
        ),
        migrations.AddConstraint(
            model_name="foundgallery",
            constraint=models.UniqueConstraint(
                fields=("wanted_gallery", "gallery"), name="foundgallery_wanted_gallery_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="gallery",
            constraint=models.UniqueConstraint(fields=("provider", "gid"), name="unique_gallery"),
        ),
        migrations.AddConstraint(
            model_name="gallerygrouppossiblematches",
            constraint=models.UniqueConstraint(
                fields=("gallery_match_group", "gallery", "match_type"), name="ggpm_group_gal_type_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="gallerymatch",
            constraint=models.UniqueConstraint(
                fields=("wanted_gallery", "gallery"), name="gallerymatch_wanted_gallery_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="galleryproviderdata",
            constraint=models.UniqueConstraint(
                fields=("gallery", "name"), name="galleryproviderdata_gallery_name_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="itemproperties",
            constraint=models.UniqueConstraint(
                fields=("content_type", "object_id", "name"), name="itemprop_unique_ct_obj_name"
            ),
        ),
    ]
