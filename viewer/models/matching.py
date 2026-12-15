import itertools
import json
import typing

from django.db import models
from django.db.models import Max
from django.urls import reverse
from django.utils.text import slugify

if typing.TYPE_CHECKING:
    from viewer.models.gallery import Gallery


class ArchiveGroup(models.Model):
    class GroupType(models.TextChoices):
        STATIC = "static", "Static"
        DYNAMIC = "dynamic", "Dynamic"

    title = models.CharField(max_length=500, blank=False, null=False)
    title_slug = models.SlugField(unique=True)
    details = models.TextField(blank=True, default="")
    group_type = models.CharField(
        max_length=16,
        choices=GroupType.choices,
        default=GroupType.STATIC,
        help_text="Static groups hold manually added archives; dynamic groups evaluate a filter rule or Smart View.",
    )
    filter_params = models.JSONField(
        default=dict,
        blank=True,
        help_text="Archive filter rules for dynamic groups (same schema as archive Smart Views).",
    )
    filter_preset = models.ForeignKey(
        "viewer.SavedFilterPreset",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="archive_groups",
        help_text="Optional linked archive Smart View. When set on a dynamic group, its filter rules are evaluated live (filter_params keeps a fallback snapshot).",
    )
    display_options = models.JSONField(
        default=dict,
        blank=True,
        help_text="Default display settings for the group detail page (view: grid/list/extended, per_page, show_thumbnails).",
    )
    archives: models.ManyToManyField = models.ManyToManyField(
        "viewer.Archive",
        related_name="archive_groups",
        blank=True,
        through="ArchiveGroupEntry",
        through_fields=("archive_group", "archive"),
    )
    position = models.PositiveIntegerField(default=1)
    public = models.BooleanField(default=False)
    create_date = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True, blank=True, null=True)

    class Meta:
        verbose_name_plural = "Archive groups"
        ordering = ["position"]
        indexes = [
            models.Index(fields=["group_type"], name="archivegroup_group_type_idx"),
        ]

    def __str__(self) -> str:
        return self.title

    @property
    def is_dynamic(self) -> bool:
        return self.group_type == self.GroupType.DYNAMIC

    @property
    def is_static(self) -> bool:
        return self.group_type == self.GroupType.STATIC

    @property
    def default_view(self) -> str:
        opts = self.display_options if isinstance(self.display_options, dict) else {}
        view = str(opts.get("view") or "grid")
        return view if view in ("grid", "list", "extended") else "grid"

    @property
    def default_per_page(self) -> int:
        opts = self.display_options if isinstance(self.display_options, dict) else {}
        try:
            val = int(opts.get("per_page") or 48)
        except (TypeError, ValueError):
            return 48
        return val if val in (24, 48, 96) else 48

    @property
    def default_show_thumbnails(self) -> bool:
        opts = self.display_options if isinstance(self.display_options, dict) else {}
        val = opts.get("show_thumbnails")
        return True if val is None else bool(val)

    @property
    def effective_filter_params(self) -> dict[str, str]:
        if not self.is_dynamic:
            return {}
        if self.filter_preset_id is not None and self.filter_preset is not None:
            raw = self.filter_preset.filter_params or {}
            return {str(k): str(v) for k, v in raw.items() if v not in ("", None)}
        raw = self.filter_params or {}
        return {str(k): str(v) for k, v in raw.items() if v not in ("", None)}

    def get_absolute_url(self) -> str:
        return reverse("viewer:archive-group", args=[str(self.title_slug)])

    def save(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        if not self.title_slug:

            slug_candidate = slugify(self.title, allow_unicode=True) or "archive-group"
            for i in itertools.count(1):
                if not ArchiveGroup.objects.filter(title_slug=slug_candidate).exists():
                    break
                slug_candidate = slugify("{}-{}".format(self.title, i), allow_unicode=True) or f"archive-group-{i}"

            self.title_slug = slug_candidate
        super().save(*args, **kwargs)

    def delete_text_report(self) -> str:
        data: dict[str, typing.Any] = {}
        if self.title:
            data["title"] = self.title
        if self.details:
            data["details"] = self.details
        if self.is_dynamic:
            data["group_type"] = self.group_type
            if self.filter_params:
                data["filter_params"] = self.filter_params
            if self.filter_preset_id:
                data["filter_preset_id"] = self.filter_preset_id
        if not data:
            return ""
        return json.dumps(data, ensure_ascii=False)



class ArchiveGroupEntryManager(models.Manager["ArchiveGroupEntry"]):
    def get_queryset(self) -> models.QuerySet:
        return models.QuerySet(self.model, using=self._db)

    def filter_by_authenticated_status(self, authenticated: bool, **kwargs: typing.Any) -> models.QuerySet:
        if authenticated:
            return self.get_queryset().filter(**kwargs)
        else:
            return self.get_queryset().filter(archive__public=True, **kwargs)


class ArchiveGroupEntry(models.Model):
    archive_group = models.ForeignKey(ArchiveGroup, on_delete=models.CASCADE, db_index=False)
    archive = models.ForeignKey("viewer.Archive", on_delete=models.CASCADE)
    title = models.CharField(max_length=500, blank=True, default="")
    position = models.PositiveIntegerField(blank=True, null=True)

    objects = ArchiveGroupEntryManager()

    class Meta:
        verbose_name_plural = "Archive group entries"
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["archive_group", "archive"], name="archivegroupentry_group_archive_uniq"),
        ]
        indexes = [
            models.Index(fields=["archive_group", "position"], name="age_group_pos_idx"),
        ]

    def save(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        if not self.position:
            max_position = (
                ArchiveGroupEntry.objects.filter(archive_group=self.archive_group)
                .aggregate(m=Max("position"))["m"]
            )
            self.position = 1 if max_position is None else max_position + 1

        if not self.title:
            self.title = self.archive.title or ""

        super().save(*args, **kwargs)



class ArchiveMatches(models.Model):
    archive = models.ForeignKey("viewer.Archive", on_delete=models.CASCADE, db_index=False)
    gallery = models.ForeignKey("viewer.Gallery", on_delete=models.CASCADE)
    match_type = models.CharField("Match type", max_length=40, blank=True, default="")
    match_accuracy = models.FloatField("Match accuracy", blank=True, null=True, default=0.0)

    class Meta:
        verbose_name_plural = "Archive matches"
        ordering = ["-match_accuracy"]
        constraints = [
            models.UniqueConstraint(
                fields=["archive", "gallery", "match_type"], name="archivematches_arch_gal_type_uniq"
            ),
        ]



class GalleryMatchGroup(models.Model):
    title = models.CharField(max_length=500, blank=True, null=False, default="")
    galleries: models.ManyToManyField = models.ManyToManyField(
        "viewer.Gallery",
        related_name="gallery_group",
        blank=True,
        through="GalleryMatchGroupEntry",
        through_fields=("gallery_match_group", "gallery"),
    )

    possible_matches: models.ManyToManyField = models.ManyToManyField(
        "viewer.Gallery",
        related_name="possible_match_group_matches",
        blank=True,
        through="GalleryGroupPossibleMatches",
        through_fields=("gallery_match_group", "gallery"),
    )

    create_date = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True, blank=True, null=True)

    def save(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        if not self.title and self.pk:
            first_post_gallery = self.galleries.all().first()
            if first_post_gallery:
                self.title = first_post_gallery.best_title
        super(GalleryMatchGroup, self).save(*args, **kwargs)

    def __str__(self) -> str:
        return self.title

    def get_absolute_url(self) -> str:
        return reverse("viewer:gallery-match-group", args=[str(self.pk)])

    def delete_text_report(self) -> str:
        data: dict[str, typing.Any] = {}
        if self.title:
            data["title"] = self.title
        if not data:
            return ""
        return json.dumps(data, ensure_ascii=False)

    def process_group(self):
        first_post_gallery = self.galleries.all().first()
        if first_post_gallery:
            other_galleries = self.galleries.exclude(gallerymatchgroupentry__gallery=first_post_gallery)
            for other_gallery in other_galleries:
                for archive in other_gallery.archive_set.all():
                    if archive.gallery != first_post_gallery:
                        archive.gallery = first_post_gallery
                        archive.sync_gallery_metadata()
                        archive.save()

    def add_gallery(self, gallery: "Gallery") -> None:
        highest_position = (
            GalleryMatchGroupEntry.objects.filter(gallery_match_group=self).aggregate(m=Max("gallery_position"))["m"]
            or 0
        )
        match_entry = GalleryMatchGroupEntry(
            gallery_match_group=self, gallery=gallery, gallery_position=highest_position + 1
        )
        match_entry.save()




class GalleryMatchGroupEntry(models.Model):
    gallery_match_group = models.ForeignKey(GalleryMatchGroup, on_delete=models.CASCADE, db_index=False)
    gallery = models.OneToOneField("viewer.Gallery", on_delete=models.CASCADE)
    gallery_position = models.PositiveIntegerField(default=1)
    create_date = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True, blank=True, null=True)

    class Meta:
        verbose_name_plural = "Gallery match group entries"
        constraints = [models.UniqueConstraint(fields=["gallery_match_group", "gallery_position"], name="unique_position_in_group")]
        ordering = ["gallery_position"]

    def save(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super(GalleryMatchGroupEntry, self).save(*args, **kwargs)
        first_post_gallery = GalleryMatchGroupEntry.objects.filter(gallery_match_group=self.gallery_match_group).first()
        if first_post_gallery:
            for archive in self.gallery.archive_set.all():
                if archive.gallery != first_post_gallery.gallery:
                    archive.gallery = first_post_gallery.gallery
                    archive.sync_gallery_metadata()
                    archive.save()



class GalleryGroupPossibleMatches(models.Model):
    gallery_match_group = models.ForeignKey(GalleryMatchGroup, on_delete=models.CASCADE, db_index=False)
    gallery = models.ForeignKey("viewer.Gallery", on_delete=models.CASCADE)
    match_type = models.CharField("Match type", max_length=40, blank=True, default="")
    match_accuracy = models.FloatField("Match accuracy", blank=True, null=True, default=0.0)

    class Meta:
        verbose_name_plural = "Gallery group possible matches"
        ordering = ["-match_accuracy"]
        constraints = [
            models.UniqueConstraint(
                fields=["gallery_match_group", "gallery", "match_type"], name="ggpm_group_gal_type_uniq"
            ),
        ]

