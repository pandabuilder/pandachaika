import logging
import typing
from collections import Counter
from datetime import date, datetime

from django.contrib.postgres.indexes import GinIndex
from django.db import models
from django.db.models import Q, QuerySet
from django.urls import reverse
import django.utils.timezone as django_tz

from core.base.types import GalleryData
from viewer.models.tag import SortedTagList
from viewer.utils.elasticsearch import (
    add_gallery_data_to_match_index,
    match_expression_to_wanted_index,
    remove_gallery_from_match_index,
)
from viewer.utils.tags import sort_tags

if typing.TYPE_CHECKING:
    from viewer.models.gallery import Gallery

logger = logging.getLogger(__name__)


class WantedGalleryManager(models.Manager["WantedGallery"]):
    def not_found(self) -> QuerySet:
        return self.filter(found=False)

    def eligible_to_search(self) -> QuerySet:
        return self.filter(
            Q(Q(Q(release_date__lte=django_tz.now()) | Q(release_date__isnull=True)), should_search=True)
            & (Q(found=False) | Q(found=True, keep_searching=True))
            & Q(restricted_to_links=False)
        )



class WantedGallery(models.Model):
    objects = WantedGalleryManager()

    title = models.CharField(max_length=500, blank=True, default="")
    title_jpn = models.CharField(max_length=500, blank=True, default="")
    book_type = models.CharField("Book type", max_length=20, blank=True, default="")
    publisher = models.CharField("Publisher", max_length=20, blank=True, default="")
    public = models.BooleanField(default=False)
    release_date = models.DateTimeField("Release date", blank=True, null=True, default=django_tz.now)
    mentions = models.ManyToManyField("viewer.Mention", blank=True)
    artists = models.ManyToManyField("viewer.Artist", blank=True)
    cover_artist = models.ForeignKey(
        "viewer.Artist", blank=True, null=True, related_name="cover_artist", on_delete=models.SET_NULL
    )
    should_search = models.BooleanField("Should search", blank=True, default=False)
    keep_searching = models.BooleanField("Keep searching", blank=True, default=False)
    notify_when_found = models.BooleanField("Notify when found", default=True)
    reason = models.CharField("Reason", max_length=200, blank=True, null=True, default="backup")
    search_title = models.CharField(max_length=500, blank=True, default="")
    regexp_search_title = models.BooleanField("Regexp search title", blank=True, default=False)
    regexp_search_title_icase = models.BooleanField("Regexp search title case-insensitive", blank=True, default=False)
    unwanted_title = models.CharField(max_length=500, blank=True, default="")
    regexp_unwanted_title = models.BooleanField("Regexp unwanted title", blank=True, default=False)
    regexp_unwanted_title_icase = models.BooleanField(
        "Regexp unwanted title case-insensitive", blank=True, default=False
    )
    match_expression = models.CharField(max_length=2000, blank=True, null=True)
    wanted_page_count_lower = models.IntegerField(blank=True, default=0)
    wanted_page_count_upper = models.IntegerField(blank=True, default=0)
    wanted_tags: models.ManyToManyField = models.ManyToManyField("viewer.Tag", blank=True)
    wanted_tags_exclusive_scope = models.BooleanField(blank=True, default=False)
    exclusive_scope_name = models.CharField(max_length=200, blank=True, default="")
    wanted_tags_accept_if_none_scope = models.CharField(max_length=200, blank=True, default="")
    unwanted_tags: models.ManyToManyField = models.ManyToManyField("viewer.Tag", blank=True, related_name="unwanted_tags")
    category = models.CharField(max_length=20, blank=True, default="")
    categories: models.ManyToManyField = models.ManyToManyField("viewer.Category", blank=True)
    wanted_providers: models.ManyToManyField = models.ManyToManyField("viewer.Provider", blank=True)
    unwanted_providers: models.ManyToManyField = models.ManyToManyField(
        "viewer.Provider", blank=True, related_name="unwanted_providers"
    )
    wait_for_time = models.DurationField("Wait for time", blank=True, null=True)
    backlog_url_query = models.CharField(max_length=2000, blank=True, null=True)
    found_galleries: models.ManyToManyField = models.ManyToManyField(
        "viewer.Gallery",
        related_name="found_galleries",
        blank=True,
        through="FoundGallery",
        through_fields=("wanted_gallery", "gallery"),
    )

    possible_matches: models.ManyToManyField = models.ManyToManyField(
        "viewer.Gallery",
        related_name="gallery_matches",
        blank=True,
        through="GalleryMatch",
        through_fields=("wanted_gallery", "gallery"),
    )
    found = models.BooleanField("Found", blank=True, default=False)
    date_found = models.DateTimeField("Date found", blank=True, null=True)

    page_count = models.IntegerField("Page count", blank=True, null=True, default=0)
    create_date = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True, blank=True, null=True)

    add_to_archive_group = models.ForeignKey("viewer.ArchiveGroup", blank=True, null=True, on_delete=models.SET_NULL)

    restricted_to_links = models.BooleanField("Restricted to MonitoredLinks", blank=True, default=False)
    auto_wanted_source = models.ForeignKey(
        "viewer.AutoWantedSource",
        blank=True,
        null=True,
        related_name="wanted_galleries",
        on_delete=models.SET_NULL,
        help_text="The auto wanted source that created it.",
    )

    class Meta:
        verbose_name_plural = "Wanted galleries"
        ordering = ["-release_date"]
        permissions = (
            ("edit_search_filter_wanted_gallery", "Can edit wanted galleries search filter parameters"),
            ("edit_search_dates_wanted_gallery", "Can edit wanted galleries search date parameters"),
            ("edit_search_notify_wanted_gallery", "Can edit wanted galleries search notify parameter"),
        )
        indexes = [
            GinIndex(
                fields=["search_title"],
                name="wanted_search_title_trgm_gin",
                opclasses=["gin_trgm_ops"],
            ),
            models.Index(fields=["-release_date"], name="wanted_release_date_idx"),
            models.Index(
                fields=["release_date"],
                condition=Q(should_search=True, restricted_to_links=False) & (Q(found=False) | Q(keep_searching=True)),
                name="wanted_eligible_search_idx",
            ),
        ]

    def __str__(self) -> str:
        return self.title or self.title_jpn or ""

    def mentions_str(self) -> str:
        lst = [str(x) for x in self.mentions.all()]
        return ", ".join(lst)

    def get_backlog_url_query(self) -> str:
        """Query used for Backlog searches: backlog_url_query, or search_title when it's empty and not a regexp."""
        if self.backlog_url_query:
            return self.backlog_url_query
        if self.search_title and not self.regexp_search_title:
            return self.search_title
        return ""

    def mentions_list(self) -> list[str]:
        lst = [str(x) for x in self.mentions.all()]
        return lst

    def wanted_tags_list(self) -> list[str]:
        lst = [str(x) for x in self.wanted_tags.all()]
        return lst

    def sorted_wanted_tags_list(self) -> SortedTagList:
        return sort_tags(self.wanted_tags.all())

    def sorted_unwanted_tags_list(self) -> SortedTagList:
        return sort_tags(self.unwanted_tags.all())

    def categories_list(self) -> list[str]:
        lst = [str(x) for x in self.categories.all()]
        return lst

    def unwanted_tags_list(self) -> list[str]:
        lst = [str(x) for x in self.unwanted_tags.all()]
        return lst

    def calculate_nearest_release_date(self) -> None:
        if not self.mentions:
            return
        mention_dates_objs = self.mentions.exclude(release_date=None).values_list("release_date", flat=True)
        if not mention_dates_objs:
            return
        mention_dates = [x.date() for x in mention_dates_objs if x is not None]
        date_count: typing.Counter[date] = Counter(mention_dates)
        most_occurring_date = date_count.most_common(1)[0][0]
        self.release_date = datetime.combine(most_occurring_date, datetime.min.time())
        self.save()

    def create_gallery_matches_internally(self, provider_filter: str = "") -> None:

        matched_galleries = self.get_matching_galleries(provider_filter)

        for matched_gallery in matched_galleries:
            GalleryMatch.objects.get_or_create(
                wanted_gallery=self, gallery=matched_gallery, defaults={"match_accuracy": 1}
            )

    def create_found_galleries_internally(self) -> None:

        matched_galleries = self.get_matching_galleries()

        if matched_galleries:
            self.found = True
            self.date_found = django_tz.now()
            self.save()
            for matched_gallery in matched_galleries:
                FoundGallery.objects.get_or_create(wanted_gallery=self, gallery=matched_gallery)

    def get_matching_galleries(self, provider_filter: str = "") -> list["Gallery"]:
        from viewer.services.wanted_matching import WantedMatchingService

        return WantedMatchingService.galleries_matching_wanted(self, provider_filter=provider_filter)

    def public_toggle(self) -> None:

        self.public = not self.public
        self.save()

    def set_public(self) -> None:

        self.public = True
        self.save()

    def set_private(self) -> None:

        self.public = False
        self.save()

    def get_absolute_url(self) -> str:
        return reverse("viewer:wanted-gallery", args=[str(self.id)])

    def get_col_absolute_url(self) -> str:
        return reverse("viewer:col-wanted-gallery", args=[str(self.id)])

    def save(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super(WantedGallery, self).save(*args, **kwargs)

    def evaluate_match_expression(self, gallery: "GalleryData | Gallery") -> bool:
        if not self.match_expression:
            return False
        index_uuid = add_gallery_data_to_match_index(gallery)
        if not index_uuid:
            return False
        match_result = match_expression_to_wanted_index(self.match_expression, index_uuid)

        remove_gallery_from_match_index(index_uuid)

        if not match_result:
            return False
        return True



class FoundGallery(models.Model):
    wanted_gallery = models.ForeignKey(WantedGallery, on_delete=models.CASCADE, db_index=False)
    gallery = models.ForeignKey("viewer.Gallery", on_delete=models.CASCADE)
    match_accuracy = models.FloatField("Match accuracy", blank=True, null=True, default=0.0)
    source = models.CharField("Source", max_length=50, blank=True, null=True)
    create_date = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name_plural = "Found galleries"
        ordering = ["-create_date"]
        constraints = [
            models.UniqueConstraint(fields=["wanted_gallery", "gallery"], name="foundgallery_wanted_gallery_uniq"),
        ]



class GalleryMatch(models.Model):
    wanted_gallery = models.ForeignKey(WantedGallery, on_delete=models.CASCADE, db_index=False)
    gallery = models.ForeignKey("viewer.Gallery", on_delete=models.CASCADE)
    match_accuracy = models.FloatField("Match accuracy", blank=True, null=True, default=0.0)

    class Meta:
        verbose_name_plural = "Gallery matches"
        ordering = ["-match_accuracy"]
        constraints = [
            models.UniqueConstraint(fields=["wanted_gallery", "gallery"], name="gallerymatch_wanted_gallery_uniq"),
        ]


# The WantedImage and FoundWantedImageOnArchive models were removed, but their historical migrations
# (0171_wantedimage, 0179_foundwantedimageonarchive) still reference these upload_to callables by path.
def upload_wanted_image_handler(instance: typing.Any, filename: str) -> str:
    return "images/wanted_images/{file}".format(file=filename)


def upload_wanted_image_thumbnail_handler(instance: typing.Any, filename: str) -> str:
    return "images/wanted_images/{id}/tn/{file}".format(id=instance.id, file=filename)


def upload_found_wanted_image_thumbnail_handler(instance: typing.Any, filename: str) -> str:
    return "images/wanted_images_result/{id}/{filename}".format(id=instance.id, filename=filename)
