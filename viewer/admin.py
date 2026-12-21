
from django.db.models import F, QuerySet, Count
from django.forms import ModelForm, BaseFormSet
from django.http import HttpRequest
from django.urls import reverse
from django.utils.dateparse import parse_duration
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from django.conf import settings
from viewer.models.change_log import batched_changes


from viewer.models import (
    Archive,
    ArchiveGroup,
    ArchiveGroupEntry,
    Tag,
    Gallery,
    Image,
    WantedGallery,
    Mention,
    Artist,
    GalleryMatch,
    FoundGallery,
    ArchiveMatches,
    EventLog,
    Provider,
    Attribute,
    ArchiveQuerySet,
    GalleryQuerySet,
    GallerySubmitEntry,
    ArchiveManageEntry,
    ArchiveMarkReference,
    ArchiveRecycleEntry,
    MonitoredLink,
    MonitoredLinkRun,
    TagQuerySet,
    ItemProperties,
    UserLongLivedToken,
    ProcessedLinks,
    DownloadEvent,
    Category,
    SavedFilterPreset,
    GalleryMatchGroupEntry,
    GalleryMatchGroup,
    GalleryGroupPossibleMatches,
    NotificationChannel,
    NotificationDelivery,
    ServerLog,
    BacklogSource,
    BanRule,
    CrawlerDefaults,
)
from django.contrib import admin, messages
from django.contrib.admin.helpers import ActionForm
from django import forms

from viewer.utils.types import AuthenticatedHttpRequest
from workers import client


crawler_settings = settings.CRAWLER_SETTINGS


class UpdateActionForm(ActionForm):
    extra_field = forms.CharField(required=False)


class ArchiveImageInline(admin.TabularInline):
    model = Image
    extra = 0
    # raw_id_fields = ("archive_group", "archive",)


class ArchiveAdmin(admin.ModelAdmin):
    raw_id_fields = ("gallery", "tags", "alternative_sources")
    search_fields = ["title", "title_jpn", "zipped"]
    list_display = ["title", "zipped", "gallery_id", "filesize", "filecount", "create_date"]
    list_filter = [
        "user",
        "match_type",
        "source_type",
        "public",
        "gallery__provider",
        "gallery__hidden",
        "reason",
        "origin",
        "extracted",
        "binned",
    ]
    actions = ["make_public", "mark_source_custom", "set_reason", "mark_origin"]
    action_form = UpdateActionForm
    list_select_related = ("gallery",)
    inlines = (ArchiveImageInline,)

    @admin.action(description="Mark selected archives as public")
    def make_public(self, request: HttpRequest, queryset: ArchiveQuerySet) -> None:
        rows_updated = queryset.count()
        for archive in queryset:
            archive.set_public()
        if rows_updated == 1:
            message_bit = "1 archive was"
        else:
            message_bit = "%s archives were" % rows_updated
        self.message_user(request, "%s successfully marked as public." % message_bit)

    @admin.action(description="Update source of selected archives")
    def mark_source_custom(self, request: HttpRequest, queryset: ArchiveQuerySet) -> None:
        source_type = request.POST["extra_field"]
        rows_updated = queryset.update(source_type=source_type)
        if rows_updated == 1:
            message_bit = "1 archive was"
        else:
            message_bit = "%s archives were" % rows_updated
        self.message_user(request, "%s successfully set as %s source." % (message_bit, source_type))


    @admin.action(description="Update origin of selected archives")
    def mark_origin(self, request: HttpRequest, queryset: ArchiveQuerySet) -> None:
        origin = request.POST["extra_field"]
        rows_updated = queryset.update(origin=origin)
        if rows_updated == 1:
            message_bit = "1 archive was"
        else:
            message_bit = "%s archives were" % rows_updated
        self.message_user(request, "%s successfully set as %s origin." % (message_bit, origin))


    @admin.action(description="Set reason of selected archives")
    def set_reason(self, request: HttpRequest, queryset: ArchiveQuerySet) -> None:
        source_type = request.POST["extra_field"]
        rows_updated = queryset.update(reason=source_type)
        if rows_updated == 1:
            message_bit = "1 archive was"
        else:
            message_bit = "%s archives were" % rows_updated
        self.message_user(request, "%s successfully set as reason: %s." % (message_bit, source_type))


    def gallery_id(self, obj: Archive) -> int | None:
        if obj.gallery:
            return obj.gallery.id
        else:
            return None

    def save_model(self, request: HttpRequest, obj: Archive, form: ModelForm, change: bool) -> None:
        if not obj.user and isinstance(request, AuthenticatedHttpRequest):
            obj.user = request.user
        obj.save()
        obj.ingest()

    def save_related(self, request: HttpRequest, form: ModelForm, formsets: BaseFormSet, change):
        super(ArchiveAdmin, self).save_related(request, form, formsets, change)
        if form.instance.gallery and form.instance.gallery.tags.all():
            form.instance.set_tags_from_gallery(form.instance.gallery)


class ArchiveGroupEntryInline(admin.TabularInline):
    model = ArchiveGroupEntry
    extra = 2
    raw_id_fields = (
        "archive_group",
        "archive",
    )


class ArchiveGroupAdmin(admin.ModelAdmin):
    search_fields = ["title", "archives__title"]
    list_display = ["id", "title", "group_type", "filter_preset", "position", "public", "create_date"]
    list_filter = ["group_type", "public"]
    raw_id_fields = ("filter_preset",)

    inlines = (ArchiveGroupEntryInline,)


class ArchiveGroupEntryAdmin(admin.ModelAdmin):
    search_fields = ["title", "archive_group__title"]
    raw_id_fields = ("archive",)
    list_display = ["id", "archive_group", "archive", "title", "position"]


class GalleryTagsInline(admin.TabularInline):
    model = Gallery.tags.through
    raw_id_fields = ("gallery",)


class UsedByGalleryListFilter(admin.SimpleListFilter):
    title = _("used by galleries")
    parameter_name = "used-galleries"

    def lookups(self, request, model_admin):
        return (
            ("yes", _("Yes")),
            ("no", _("No")),
        )

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.annotate(num_gallery=Count("gallery")).filter(num_gallery__gt=0)
        if self.value() == "no":
            return queryset.annotate(num_gallery=Count("gallery")).filter(num_gallery=0)


class TagAdmin(admin.ModelAdmin):
    search_fields = ["name", "scope"]
    list_display = ["id", "name", "scope", "source"]
    list_filter = ["source", UsedByGalleryListFilter, "gallery__provider"]
    inlines = [
        GalleryTagsInline,
    ]
    actions = ["recall_api_gallery"]

    @admin.action(description="Recall Gallery API to all related galleries")
    def recall_api_gallery(self, request: HttpRequest, queryset: TagQuerySet) -> None:
        galleries = Gallery.objects.filter(tags__in=queryset)
        for gallery in galleries:
            if gallery.provider:
                client.enqueue_gallery_update(
                    [gallery.get_link()],
                    user=request.user,
                )

        self.message_user(request, "%s galleries pulled new metadata." % galleries.count())



class GalleryAdmin(admin.ModelAdmin):
    search_fields = ["title", "title_jpn", "gid"]
    raw_id_fields = ("tags", "gallery_container", "magazine", "first_gallery", "parent_gallery")
    list_display = [
        "__str__",
        "id",
        "gid",
        "token",
        "category",
        "filesize",
        "posted",
        "create_date",
        "last_modified",
        "filecount",
        "hidden",
        "dl_type",
        "provider",
    ]
    list_filter = [
        "category",
        "expunged",
        "disowned",
        "fjord",
        "public",
        "hidden",
        "dl_type",
        "provider",
        "status",
        "origin",
        "reason",
    ]
    actions = ["make_hidden", "make_public", "make_private", "set_provider", "set_reason", "make_normal"]
    action_form = UpdateActionForm

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        # Field and tag edits from one form submission become a single change-log row.
        with batched_changes():
            return super().changeform_view(request, object_id, form_url, extra_context)

    def save_model(self, request: HttpRequest, obj: Gallery, form: ModelForm, change: bool) -> None:
        super().save_model(request, obj, form, change)
        obj.schedule_thumbnail_fetch()

    @admin.action(description="Mark selected galleries as hidden")
    def make_hidden(self, request: HttpRequest, queryset: GalleryQuerySet) -> None:
        rows_updated = queryset.update(hidden=True)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully marked as hidden." % message_bit)


    @admin.action(description="Mark selected galleries as public")
    def make_public(self, request: HttpRequest, queryset: GalleryQuerySet) -> None:
        rows_updated = queryset.update(public=True)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully marked as public." % message_bit)


    @admin.action(description="Mark selected galleries as private")
    def make_private(self, request: HttpRequest, queryset: GalleryQuerySet) -> None:
        rows_updated = queryset.update(public=False)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully marked as private." % message_bit)


    @admin.action(description="Mark selected galleries status as normal")
    def make_normal(self, request: HttpRequest, queryset: GalleryQuerySet) -> None:
        rows_updated = queryset.update(status=Gallery.StatusChoices.NORMAL)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully marked status as normal." % message_bit)


    @admin.action(description="Set provider of selected galleries")
    def set_provider(self, request: HttpRequest, queryset: GalleryQuerySet) -> None:
        provider = request.POST["extra_field"]
        rows_updated = queryset.update(provider=provider)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully set with provider: %s." % (message_bit, provider))


    @admin.action(description="Set reason of selected galleries")
    def set_reason(self, request: HttpRequest, queryset: GalleryQuerySet) -> None:
        reason = request.POST["extra_field"]
        rows_updated = queryset.update(reason=reason)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully set with reason: %s." % (message_bit, reason))



class ImageAdmin(admin.ModelAdmin):
    raw_id_fields = ("archive",)
    exclude = ("image",)
    search_fields = ["archive__title", "sha1"]
    list_display = ["id", "archive", "archive_position", "position", "sha1", "extracted"]
    list_filter = ["extracted"]


class ArtistAdmin(admin.ModelAdmin):
    search_fields = ["name", "name_jpn"]
    list_display = ["id", "name", "name_jpn"]


class MentionAdmin(admin.ModelAdmin):
    # search_fields = ["name", "scope"]
    list_display = ["id", "mention_date", "release_date", "type", "source", "comment", "thumbnail"]
    list_filter = ["type", "source"]


class FoundGalleryInline(admin.TabularInline):
    model = FoundGallery
    extra = 2
    raw_id_fields = (
        "wanted_gallery",
        "gallery",
    )


class WantedGalleryAdmin(admin.ModelAdmin):
    search_fields = ["title", "title_jpn"]
    list_display = [
        "id",
        "title",
        "search_title",
        "release_date",
        "book_type",
        "publisher",
        "wait_for_time",
        "should_search",
        "keep_searching",
        "found",
        "date_found",
    ]
    raw_id_fields = ("mentions", "wanted_tags", "unwanted_tags", "artists", "cover_artist")
    list_filter = [
        "book_type",
        "publisher",
        "should_search",
        "keep_searching",
        "found",
        "reason",
        "public",
        "notify_when_found",
        "wanted_providers",
        "unwanted_providers",
        "wait_for_time",
        "category",
        "categories",
    ]
    actions = [
        "make_public",
        "mark_should_search",
        "mark_not_should_search",
        "mark_keep_search",
        "mark_not_keep_search",
        "mark_found",
        "mark_not_found",
        "search_title_from_title",
        "set_reason",
        "add_wanted_provider",
        "add_unwanted_provider",
        "remove_wanted_provider",
        "remove_unwanted_provider",
        "enable_notify_when_found",
        "disable_notify_when_found",
        "set_wait_for_time",
        "set_category",
        "add_wanted_categories",
        "set_wanted_categories",
        "add_wanted_tags",
        "remove_wanted_tags",
        "add_unwanted_tags",
        "set_unwanted_tags",
        "set_exclusive_scope_name",
        "set_search_title",
        "set_unwanted_title"
    ]

    action_form = UpdateActionForm

    # inlines = (FoundGalleryInline,)

    @admin.action(description="Add wanted categories (comma separated)")
    def add_wanted_categories(self, request: HttpRequest, queryset: QuerySet) -> None:
        categories_str = request.POST.get("extra_field", "")
        if not categories_str:
            self.message_user(request, "No categories provided.")
            return

        category_names = [c.strip() for c in categories_str.split(",") if c.strip()]
        count = 0
        for wanted_gallery in queryset:
            for name in category_names:
                category, _ = Category.objects.get_or_create(name=name)
                wanted_gallery.categories.add(category)
            count += 1
        
        self.message_user(request, f"Added categories to {count} wanted galleries.")


    @admin.action(description="Set wanted categories (comma separated)")
    def set_wanted_categories(self, request: HttpRequest, queryset: QuerySet) -> None:
        categories_str = request.POST.get("extra_field", "")
        category_names = [c.strip() for c in categories_str.split(",") if c.strip()]
        
        count = 0
        for wanted_gallery in queryset:
            wanted_gallery.categories.clear()
            for name in category_names:
                category, _ = Category.objects.get_or_create(name=name)
                wanted_gallery.categories.add(category)
            count += 1

        self.message_user(request, f"Set categories for {count} wanted galleries.")


    @admin.action(description="Add wanted tags (comma separated)")
    def add_wanted_tags(self, request: HttpRequest, queryset: QuerySet) -> None:
        tags_str = request.POST.get("extra_field", "")
        tag_strings = [t.strip() for t in tags_str.split(",") if t.strip()]
        if not tag_strings:
            self.message_user(request, "No tags provided.", level=messages.WARNING)
            return

        tag_objs = []
        for tag_str in tag_strings:
            scope_name = tag_str.split(":", maxsplit=1)
            if len(scope_name) > 1:
                tag_obj, _ = Tag.objects.get_or_create(scope=scope_name[0], name=scope_name[1])
            else:
                tag_obj, _ = Tag.objects.get_or_create(name=tag_str, scope="")
            tag_objs.append(tag_obj)

        count = 0
        for wanted_gallery in queryset:
            wanted_gallery.wanted_tags.add(*tag_objs)
            count += 1

        self.message_user(
            request,
            "Added wanted tags {} to {} wanted galleries.".format(", ".join(str(t) for t in tag_objs), count),
        )

    @admin.action(description="Remove wanted tags (comma separated)")
    def remove_wanted_tags(self, request: HttpRequest, queryset: QuerySet) -> None:
        tags_str = request.POST.get("extra_field", "")
        tag_strings = [t.strip() for t in tags_str.split(",") if t.strip()]
        if not tag_strings:
            self.message_user(request, "No tags provided.", level=messages.WARNING)
            return

        tag_objs = []
        not_found = []
        for tag_str in tag_strings:
            scope_name = tag_str.split(":", maxsplit=1)
            if len(scope_name) > 1:
                tag_obj = Tag.objects.filter(scope=scope_name[0], name=scope_name[1]).first()
            else:
                tag_obj = Tag.objects.filter(name=tag_str, scope="").first()
            if tag_obj:
                tag_objs.append(tag_obj)
            else:
                not_found.append(tag_str)

        if not_found:
            self.message_user(
                request, "Tags not found, skipped: {}".format(", ".join(not_found)), level=messages.WARNING
            )
        if not tag_objs:
            return

        count = 0
        for wanted_gallery in queryset.filter(wanted_tags__in=tag_objs).distinct():
            wanted_gallery.wanted_tags.remove(*tag_objs)
            count += 1

        self.message_user(
            request,
            "Removed wanted tags {} from {} wanted galleries.".format(", ".join(str(t) for t in tag_objs), count),
        )

    @admin.action(description="Add unwanted tags (comma separated)")
    def add_unwanted_tags(self, request: HttpRequest, queryset: QuerySet) -> None:
        tags_str = request.POST.get("extra_field", "")
        if not tags_str:
            self.message_user(request, "No tags provided.")
            return

        tag_strings = [t.strip() for t in tags_str.split(",") if t.strip()]
        
        count = 0
        for wanted_gallery in queryset:
            for tag_str in tag_strings:
                scope_name = tag_str.split(":", maxsplit=1)
                if len(scope_name) > 1:
                    tag_obj, _ = Tag.objects.get_or_create(scope=scope_name[0], name=scope_name[1])
                else:
                    tag_obj, _ = Tag.objects.get_or_create(name=tag_str, scope="")
                wanted_gallery.unwanted_tags.add(tag_obj)
            count += 1

        self.message_user(request, f"Added unwanted tags to {count} wanted galleries.")


    @admin.action(description="Set unwanted tags (comma separated)")
    def set_unwanted_tags(self, request: HttpRequest, queryset: QuerySet) -> None:
        tags_str = request.POST.get("extra_field", "")
        tag_strings = [t.strip() for t in tags_str.split(",") if t.strip()]

        count = 0
        for wanted_gallery in queryset:
            wanted_gallery.unwanted_tags.clear()
            for tag_str in tag_strings:
                scope_name = tag_str.split(":", maxsplit=1)
                if len(scope_name) > 1:
                    tag_obj, _ = Tag.objects.get_or_create(scope=scope_name[0], name=scope_name[1])
                else:
                    tag_obj, _ = Tag.objects.get_or_create(name=tag_str, scope="")
                wanted_gallery.unwanted_tags.add(tag_obj)
            count += 1
            
        self.message_user(request, f"Set unwanted tags for {count} wanted galleries.")


    @admin.action(description="Set exclusive scope name of selected wanted galleries")
    def set_exclusive_scope_name(self, request: HttpRequest, queryset: QuerySet) -> None:
        exclusive_scope_name = request.POST.get("extra_field", "").strip()
        rows_updated = queryset.update(exclusive_scope_name=exclusive_scope_name)
        if rows_updated == 1:
            message_bit = "1 wanted gallery was"
        else:
            message_bit = "%s wanted galleries were" % rows_updated
        self.message_user(request, "%s successfully set exclusive_scope_name to: %s." % (message_bit, exclusive_scope_name))


    @admin.action(description="Set search title of selected wanted galleries")
    def set_search_title(self, request: HttpRequest, queryset: QuerySet) -> None:
        search_title = request.POST.get("extra_field", "").strip()
        rows_updated = queryset.update(search_title=search_title)
        if rows_updated == 1:
            message_bit = "1 wanted gallery was"
        else:
            message_bit = "%s wanted galleries were" % rows_updated
        self.message_user(request, "%s successfully set search_title to: %s." % (message_bit, search_title))


    @admin.action(description="Set unwanted title of selected wanted galleries")
    def set_unwanted_title(self, request: HttpRequest, queryset: QuerySet) -> None:
        unwanted_title = request.POST.get("extra_field", "").strip()
        rows_updated = queryset.update(unwanted_title=unwanted_title)
        if rows_updated == 1:
            message_bit = "1 wanted gallery was"
        else:
            message_bit = "%s wanted galleries were" % rows_updated
        self.message_user(request, "%s successfully set unwanted_title to: %s." % (message_bit, unwanted_title))


    # inlines = (FoundGalleryInline,)

    @admin.action(description="Mark selected galleries as public")
    def make_public(self, request: HttpRequest, queryset: QuerySet) -> None:
        rows_updated = queryset.update(public=True)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully marked as public." % message_bit)

    @admin.action(description="Enable selected galleries for notify when found")
    def enable_notify_when_found(self, request: HttpRequest, queryset: QuerySet) -> None:
        rows_updated = queryset.update(notify_when_found=True)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully enabled for notify when found." % message_bit)


    @admin.action(description="Disable selected galleries for notify when found")
    def disable_notify_when_found(self, request: HttpRequest, queryset: QuerySet) -> None:
        rows_updated = queryset.update(notify_when_found=False)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully disabled for notify when found." % message_bit)


    @admin.action(description="Mark selected galleries as should search")
    def mark_should_search(self, request: HttpRequest, queryset: QuerySet) -> None:
        rows_updated = queryset.update(should_search=True)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully marked as should search." % message_bit)


    @admin.action(description="Mark selected galleries as not should search")
    def mark_not_should_search(self, request: HttpRequest, queryset: QuerySet) -> None:
        rows_updated = queryset.update(should_search=False)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully marked as not should search." % message_bit)


    @admin.action(description="Mark selected galleries as found")
    def mark_found(self, request: HttpRequest, queryset: QuerySet) -> None:
        rows_updated = queryset.update(found=True)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully marked as found." % message_bit)


    @admin.action(description="Mark selected galleries as not found")
    def mark_not_found(self, request: HttpRequest, queryset: QuerySet) -> None:
        rows_updated = queryset.update(found=False)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully marked as not found." % message_bit)


    @admin.action(description="Mark selected galleries as keep searching")
    def mark_keep_search(self, request: HttpRequest, queryset: QuerySet) -> None:
        rows_updated = queryset.update(keep_searching=True)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully marked as keep searching." % message_bit)


    @admin.action(description="Mark selected galleries as not keep searching")
    def mark_not_keep_search(self, request: HttpRequest, queryset: QuerySet) -> None:
        rows_updated = queryset.update(keep_searching=False)
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully marked as not keep searching." % message_bit)


    @admin.action(description="Set selected galleries' search title from title")
    def search_title_from_title(self, request: HttpRequest, queryset: QuerySet) -> None:
        rows_updated = queryset.update(search_title=F("title"))
        if rows_updated == 1:
            message_bit = "1 gallery was"
        else:
            message_bit = "%s galleries were" % rows_updated
        self.message_user(request, "%s successfully set search title from title." % message_bit)


    @admin.action(description="Set reason of selected wanted galleries")
    def set_reason(self, request: HttpRequest, queryset: QuerySet) -> None:
        source_type = request.POST["extra_field"]
        rows_updated = queryset.update(reason=source_type)
        if rows_updated == 1:
            message_bit = "1 wanted gallery was"
        else:
            message_bit = "%s wanted galleries were" % rows_updated
        self.message_user(request, "%s successfully set as reason: %s." % (message_bit, source_type))


    @admin.action(description="Add wanted provider by slug name")
    def add_wanted_provider(self, request: HttpRequest, queryset: QuerySet) -> None:
        wanted_provider_slug = request.POST["extra_field"]
        provider = Provider.objects.filter(slug=wanted_provider_slug).first()
        rows_updated = 0
        if provider:
            missing_provider = queryset.exclude(wanted_providers=provider)
            for wanted_gallery in missing_provider:
                wanted_gallery.wanted_providers.add(provider)
            rows_updated = missing_provider.count()

        if rows_updated == 1:
            message_bit = "1 wanted gallery was"
        else:
            message_bit = "%s wanted galleries were" % rows_updated
        self.message_user(request, "%s successfully added wanted provider: %s." % (message_bit, wanted_provider_slug))


    @admin.action(description="Remove wanted provider by slug name")
    def remove_wanted_provider(self, request: HttpRequest, queryset: QuerySet) -> None:
        wanted_provider_slug = request.POST["extra_field"]
        provider = Provider.objects.filter(slug=wanted_provider_slug).first()
        rows_updated = 0
        if provider:
            present_provider = queryset.filter(wanted_providers=provider)
            for wanted_gallery in present_provider:
                wanted_gallery.wanted_providers.remove(provider)
            rows_updated = present_provider.count()

        if rows_updated == 1:
            message_bit = "1 wanted gallery was"
        else:
            message_bit = "%s wanted galleries were" % rows_updated
        self.message_user(request, "%s successfully removed wanted provider: %s." % (message_bit, wanted_provider_slug))


    @admin.action(description="Add unwanted provider by slug name")
    def add_unwanted_provider(self, request: HttpRequest, queryset: QuerySet) -> None:
        unwanted_provider_slug = request.POST["extra_field"]
        provider = Provider.objects.filter(slug=unwanted_provider_slug).first()
        rows_updated = 0
        if provider:
            missing_provider = queryset.exclude(unwanted_providers=provider)
            for wanted_gallery in missing_provider:
                wanted_gallery.unwanted_providers.add(provider)
            rows_updated = missing_provider.count()

        if rows_updated == 1:
            message_bit = "1 wanted gallery was"
        else:
            message_bit = "%s wanted galleries were" % rows_updated
        self.message_user(
            request, "%s successfully added unwanted provider: %s." % (message_bit, unwanted_provider_slug)
        )


    @admin.action(description="Remove unwanted provider by slug name")
    def remove_unwanted_provider(self, request: HttpRequest, queryset: QuerySet) -> None:
        unwanted_provider_slug = request.POST["extra_field"]
        provider = Provider.objects.filter(slug=unwanted_provider_slug).first()
        rows_updated = 0
        if provider:
            present_provider = queryset.filter(unwanted_providers=provider)
            for wanted_gallery in present_provider:
                wanted_gallery.unwanted_providers.remove(provider)
            rows_updated = present_provider.count()

        if rows_updated == 1:
            message_bit = "1 wanted gallery was"
        else:
            message_bit = "%s wanted galleries were" % rows_updated
        self.message_user(
            request, "%s successfully removed unwanted provider: %s." % (message_bit, unwanted_provider_slug)
        )


    @admin.action(description="Set wait for time of selected wanted galleries")
    def set_wait_for_time(self, request: HttpRequest, queryset: QuerySet) -> None:
        wait_for_time = request.POST["extra_field"]
        rows_updated = queryset.update(wait_for_time=parse_duration(wait_for_time))
        if rows_updated == 1:
            message_bit = "1 wanted gallery was"
        else:
            message_bit = "%s wanted galleries were" % rows_updated
        self.message_user(request, "%s successfully set wait for time to: %s." % (message_bit, wait_for_time))


    @admin.action(description="Set category of selected wanted galleries")
    def set_category(self, request: HttpRequest, queryset: QuerySet) -> None:
        category = request.POST["extra_field"]
        rows_updated = queryset.update(category=category)
        if rows_updated == 1:
            message_bit = "1 wanted gallery was"
        else:
            message_bit = "%s wanted galleries were" % rows_updated
        self.message_user(request, "%s successfully set category to: %s." % (message_bit, category))



class GalleryMatchAdmin(admin.ModelAdmin):
    # search_fields = ["name", "scope"]
    list_display = ["id", "wanted_gallery", "gallery", "match_accuracy"]
    # list_filter = ["source"]


class FoundGalleryAdmin(admin.ModelAdmin):
    # search_fields = ["name", "scope"]
    raw_id_fields = (
        "wanted_gallery",
        "gallery",
    )
    list_display = ["id", "wanted_gallery", "gallery", "match_accuracy", "source", "create_date"]
    # list_filter = ["source"]


class ArchiveMatchesAdmin(admin.ModelAdmin):
    search_fields = ["archive__title", "archive__title_jpn", "gallery__title", "gallery__title_jpn"]
    raw_id_fields = (
        "archive",
        "gallery",
    )
    list_display = ["id", "archive", "gallery", "match_accuracy"]
    list_filter = ["gallery__provider"]


class AttributeInline(admin.TabularInline):
    model = Attribute
    extra = 2


class ProviderAdmin(admin.ModelAdmin):
    search_fields = ["name", "description"]
    list_display = ["id", "name", "description", "home_page"]

    inlines = (AttributeInline,)


class CategoryAdmin(admin.ModelAdmin):
    search_fields = ["name", "slug"]
    list_display = ["id", "name", "slug"]


class EventLogAdmin(admin.ModelAdmin):

    raw_id_fields = ["user"]
    list_filter = ["action", "create_date", "content_type"]
    list_display = ["create_date", "user", "action", "reason", "data", "result", "content_type", "object_id"]
    search_fields = ["user__username", "user__email", "reason", "result", "object_id"]


class UserLongLivedTokenAdmin(admin.ModelAdmin):

    raw_id_fields = ["user"]
    list_display = ["user", "name", "scopes", "create_date", "expire_date", "last_used_date"]
    list_filter = ["create_date", "expire_date", "last_used_date"]
    search_fields = ["user__username", "user__email", "name"]
    readonly_fields = ["key", "create_date", "last_used_date"]


class ProcessedLinksAdmin(admin.ModelAdmin):

    raw_id_fields = ["monitored_link"]
    list_filter = ["status", "link_date", "create_date", "provider", "monitored_link"]
    list_display = ["source_id", "url", "title", "provider", "monitored_link", "status", "link_date", "create_date"]
    search_fields = ["url", "source_id"]


class ItemPropertiesAdmin(admin.ModelAdmin):

    list_filter = ["name", "tag", "content_type"]
    list_display = ["name", "tag", "value", "content_type", "object_id"]
    search_fields = ["name", "tag", "value", "object_id"]


class GallerySubmitEntryAdmin(admin.ModelAdmin):

    raw_id_fields = ["gallery", "similar_galleries"]
    list_filter = ["submit_result", "resolved_status"]
    list_display = [
        "gallery",
        "submit_url",
        "submit_reason",
        "submit_date",
        "resolved_status",
        "resolved_reason",
        "resolved_date",
    ]
    search_fields = ["gallery__title", "submit_reason", "resolved_reason"]


class ArchiveMarkReferenceInline(admin.TabularInline):
    model = ArchiveMarkReference
    fields = ("position", "target_archive", "target_gallery", "target_wanted_gallery", "data")
    readonly_fields = fields
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):  # type: ignore[no-untyped-def]
        # The references follow the comment (or, for generated marks, the checks that write them).
        return False


class ArchiveManageEntryAdmin(admin.ModelAdmin):

    raw_id_fields = ["archive"]
    list_filter = [
        "mark_check",
        "mark_user",
        "resolve_check",
        "resolve_user",
        "mark_date",
        "origin",
        "generated",
        "mark_reason",
    ]
    list_display = [
        "archive",
        "mark_check",
        "mark_priority",
        "mark_reason",
        "mark_user",
        "mark_extra",
        "generated",
        "resolve_check",
        "resolve_user",
    ]
    search_fields = ["mark_reason", "mark_extra", "mark_comment", "resolve_comment"]
    readonly_fields = ["mark_comment_html", "render_version", "generated"]
    inlines = [ArchiveMarkReferenceInline]


class ArchiveRecycleEntryAdmin(admin.ModelAdmin):

    raw_id_fields = ["archive"]
    list_filter = ["user", "date_deleted", "origin"]
    list_display = ["archive", "reason", "user"]
    search_fields = ["reason", "comment"]


class MonitoredLinkAdmin(admin.ModelAdmin):

    raw_id_fields = ["limited_wanted_galleries"]
    list_filter = ["enabled", "auto_start", "priority", "provider", "stop_on_seen_link", "already_seen_links_mode", "separate_frequencies"]
    list_display = ["name", "provider", "priority", "stop_on_seen_link", "already_seen_links_mode", "separate_frequencies", "enabled", "auto_start", "create_date"]
    search_fields = ["name", "url"]
    actions = ["start_running", "stop_running", "force_run"]

    @admin.action(description="Start selected MonitoredLinks")
    def start_running(self, request: HttpRequest, queryset: "QuerySet[MonitoredLink]") -> None:
        rows_updated = queryset.count()
        for monitored_link in queryset:
            monitored_link.start_running()
        if rows_updated == 1:
            message_bit = "1 monitored link was"
        else:
            message_bit = "%s monitored links were" % rows_updated
        self.message_user(request, "%s successfully started." % message_bit)


    @admin.action(description="Stop selected MonitoredLinks")
    def stop_running(self, request: HttpRequest, queryset: "QuerySet[MonitoredLink]") -> None:
        rows_updated = queryset.count()
        for monitored_link in queryset:
            monitored_link.stop_running()
        if rows_updated == 1:
            message_bit = "1 monitored link was"
        else:
            message_bit = "%s monitored links were" % rows_updated
        self.message_user(request, "%s successfully stopped." % message_bit)


    @admin.action(description="Force run selected MonitoredLinks")
    def force_run(self, request: HttpRequest, queryset: "QuerySet[MonitoredLink]") -> None:
        rows_updated = queryset.count()
        for monitored_link in queryset:
            monitored_link.force_run()
        if rows_updated == 1:
            message_bit = "1 monitored link was"
        else:
            message_bit = "%s monitored links were" % rows_updated
        self.message_user(request, "%s successfully force run." % message_bit)



class MonitoredLinkRunAdmin(admin.ModelAdmin):

    raw_id_fields = ["monitored_link"]
    list_filter = ["kind", "stop_reason", "provider"]
    list_display = [
        "started", "monitored_link", "kind", "pages_crawled", "links_found", "links_new", "links_known",
        "stop_reason", "links_to_process", "wanted_matches", "finished",
    ]
    list_select_related = ["monitored_link"]
    search_fields = ["monitored_link__name"]


class NotificationChannelAdmin(admin.ModelAdmin):
    list_display = ["name", "user", "kind", "enabled", "event_types", "last_sent_at", "last_error_at"]
    list_filter = ["kind", "enabled"]
    list_select_related = ["user"]
    search_fields = ["name", "user__username"]
    raw_id_fields = ["user"]


class NotificationDeliveryAdmin(admin.ModelAdmin):
    list_display = ["id", "event_type", "channel", "status", "attempts", "create_date", "sent_at", "last_error"]
    list_filter = ["status", "event_type", "channel__kind"]
    list_select_related = ["channel"]
    search_fields = ["title", "dedup_key", "channel__name", "channel__user__username"]
    raw_id_fields = ["channel", "archive"]
    readonly_fields = ["create_date", "sent_at", "locked_at"]


class DownloadEventAdmin(admin.ModelAdmin):

    raw_id_fields = ["archive", "gallery"]
    list_filter = ["status", "method", "provider"]
    list_display = [
        "id",
        "name",
        "archive",
        "provider",
        "status",
        "progress",
        "total_size",
        "attempts",
        "method",
        "download_id",
        "create_date",
        "started_date",
        "completed_date",
    ]
    actions = ["mark_as_failed_completed", "mark_as_completed"]

    @admin.action(description="Mark as failed, completed")
    def mark_as_failed_completed(self, request: HttpRequest, queryset: "QuerySet[DownloadEvent]") -> None:
        rows_updated = 0
        for event in queryset.select_related("archive"):
            event.set_as_failed("Marked as failed in admin")
            event.save()
            rows_updated += 1
        if rows_updated == 1:
            message_bit = "1 download event was"
        else:
            message_bit = "%s download events were" % rows_updated
        self.message_user(request, "%s successfully marked as failed, completed." % message_bit)

    @admin.action(description="Mark as completed")
    def mark_as_completed(self, request: HttpRequest, queryset: "QuerySet[DownloadEvent]") -> None:
        rows_updated = queryset.count()
        queryset.update(progress=100.0, status=DownloadEvent.Status.COMPLETED)
        if rows_updated == 1:
            message_bit = "1 download event was"
        else:
            message_bit = "%s download events were" % rows_updated
        self.message_user(request, "%s successfully marked as completed." % message_bit)



class GalleryMatchGroupEntryInline(admin.TabularInline):
    model = GalleryMatchGroupEntry
    extra = 2
    raw_id_fields = (
        "gallery_match_group",
        "gallery",
    )


class GalleryMatchGroupAdmin(admin.ModelAdmin):
    search_fields = ["title", "galleries__title"]
    list_display = ["id", "title", "create_date"]

    inlines = (GalleryMatchGroupEntryInline,)
    actions = ["process_group"]

    @admin.action(description="Process selected gallery match groups")
    def process_group(self, request: HttpRequest, queryset: "QuerySet[GalleryMatchGroup]") -> None:
        rows_updated = queryset.count()
        for group in queryset:
            group.process_group()
        if rows_updated == 1:
            message_bit = "1 gallery match group was"
        else:
            message_bit = "%s gallery match groups were" % rows_updated
        self.message_user(request, "%s successfully processed." % message_bit)



class GalleryMatchGroupEntryAdmin(admin.ModelAdmin):
    search_fields = ["gallery__title"]
    raw_id_fields = ("gallery",)
    list_display = ["id", "gallery_match_group", "gallery_link", "gallery_url", "gallery_position", "create_date"]

    @admin.display(description="Gallery URL")
    def gallery_url(self, obj):
        # link = reverse("admin:viewer", args=[obj.customer.id])
        return format_html(
            '<a href="{}">{}</a>',
            obj.gallery.get_link(),
            obj.gallery.get_link(),
        )


    @admin.display(description="Gallery")
    def gallery_link(self, obj):
        link = reverse("admin:viewer_gallery_change", args=[obj.gallery.id])
        return format_html(
            '<a href="{}">{}</a>',
            link,
            obj.gallery.title,
        )


class GalleryGroupPossibleMatchesAdmin(admin.ModelAdmin):
    search_fields = ["gallery__title"]
    raw_id_fields = ("gallery",)
    list_display = ["id", "gallery_match_group", "gallery_link", "gallery_url", "match_type", "match_accuracy"]
    list_filter = ["match_type"]

    @admin.display(description="Gallery URL")
    def gallery_url(self, obj):
        # link = reverse("admin:viewer", args=[obj.customer.id])
        return format_html(
            '<a href="{}">{}</a>',
            obj.gallery.get_link(),
            obj.gallery.get_link(),
        )

    @admin.display(description="Gallery")
    def gallery_link(self, obj):
        link = reverse("admin:viewer_gallery_change", args=[obj.gallery.id])
        return format_html(
            '<a href="{}">{}</a>',
            link,
            obj.gallery.title,
        )

class SavedFilterPresetAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "target", "owner", "is_shared", "is_public", "pin_to_report", "position", "updated_at")
    list_filter = ("target", "is_shared", "is_public", "pin_to_report")
    search_fields = ("name", "slug", "description")
    readonly_fields = ("created_at", "updated_at")


class ServerLogAdmin(admin.ModelAdmin):
    list_display = ("create_datetime", "level", "source", "logger_name", "task_id", "scheduler_name", "short_msg")
    list_filter = ("level", "source")
    search_fields = ("msg", "logger_name", "batch_id", "scheduler_name", "request_id")
    readonly_fields = (
        "create_datetime",
        "logger_name",
        "level",
        "source",
        "task_id",
        "batch_id",
        "scheduler_name",
        "request_id",
        "pid",
        "msg",
        "trace",
    )

    @admin.display(description="Message")
    def short_msg(self, obj: ServerLog) -> str:
        return obj.msg[:120]


admin.site.register(Archive, ArchiveAdmin)
admin.site.register(ArchiveGroup, ArchiveGroupAdmin)
admin.site.register(ArchiveGroupEntry, ArchiveGroupEntryAdmin)
admin.site.register(GalleryMatchGroup, GalleryMatchGroupAdmin)
admin.site.register(GalleryMatchGroupEntry, GalleryMatchGroupEntryAdmin)
admin.site.register(GalleryGroupPossibleMatches, GalleryGroupPossibleMatchesAdmin)
admin.site.register(Tag, TagAdmin)
admin.site.register(Gallery, GalleryAdmin)
admin.site.register(Image, ImageAdmin)

admin.site.register(Artist, ArtistAdmin)
admin.site.register(Mention, MentionAdmin)
admin.site.register(WantedGallery, WantedGalleryAdmin)
admin.site.register(GalleryMatch, GalleryMatchAdmin)
admin.site.register(FoundGallery, FoundGalleryAdmin)
admin.site.register(ArchiveMatches, ArchiveMatchesAdmin)
admin.site.register(Provider, ProviderAdmin)
admin.site.register(SavedFilterPreset, SavedFilterPresetAdmin)
admin.site.register(EventLog, EventLogAdmin)
admin.site.register(UserLongLivedToken, UserLongLivedTokenAdmin)
admin.site.register(Category, CategoryAdmin)
admin.site.register(ProcessedLinks, ProcessedLinksAdmin)
admin.site.register(MonitoredLinkRun, MonitoredLinkRunAdmin)
admin.site.register(ItemProperties, ItemPropertiesAdmin)
admin.site.register(GallerySubmitEntry, GallerySubmitEntryAdmin)
admin.site.register(ArchiveManageEntry, ArchiveManageEntryAdmin)
admin.site.register(ArchiveRecycleEntry, ArchiveRecycleEntryAdmin)
admin.site.register(MonitoredLink, MonitoredLinkAdmin)
admin.site.register(DownloadEvent, DownloadEventAdmin)
admin.site.register(NotificationChannel, NotificationChannelAdmin)
admin.site.register(NotificationDelivery, NotificationDeliveryAdmin)
admin.site.register(ServerLog, ServerLogAdmin)


def _clear_ban_rules_cache(*args: object) -> None:
    from viewer.services.ban_rules import clear_cache

    clear_cache()


class BanRuleAdmin(admin.ModelAdmin):
    list_display = ["kind", "value", "notes", "user", "created_at"]
    list_filter = ["kind"]
    search_fields = ["value", "notes"]
    raw_id_fields = ["user"]

    def save_model(self, request: HttpRequest, obj: BanRule, form: ModelForm, change: bool) -> None:
        super().save_model(request, obj, form, change)
        _clear_ban_rules_cache()

    def delete_model(self, request: HttpRequest, obj: BanRule) -> None:
        super().delete_model(request, obj)
        _clear_ban_rules_cache()

    def delete_queryset(self, request: HttpRequest, queryset: "QuerySet[BanRule]") -> None:
        super().delete_queryset(request, queryset)
        _clear_ban_rules_cache()


class BacklogSourceAdmin(admin.ModelAdmin):
    list_display = ["name", "url", "active", "position", "user", "updated_at"]
    list_filter = ["active"]
    search_fields = ["name", "url", "notes"]
    raw_id_fields = ["user"]


class CrawlerDefaultsAdmin(admin.ModelAdmin):
    list_display = ["__str__", "replace_metadata", "non_current_links_as_deleted", "user", "updated_at"]
    raw_id_fields = ["user"]


admin.site.register(BanRule, BanRuleAdmin)
admin.site.register(BacklogSource, BacklogSourceAdmin)
admin.site.register(CrawlerDefaults, CrawlerDefaultsAdmin)
