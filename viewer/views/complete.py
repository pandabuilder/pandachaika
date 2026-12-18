import re
from collections.abc import Iterable
from typing import Any

from dal import autocomplete
from django import http
from django.conf import settings
from django.contrib.auth.models import User
from django.db import models
from django.db.models import Max, Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.utils.html import format_html
from django.views import View

from viewer.models import (
    Archive,
    ArchiveGroup,
    ArchiveManageEntry,
    Category,
    Gallery,
    GalleryMatchGroup,
    Provider,
    Tag,
    UserLongLivedToken,
    WantedGallery,
)
from viewer.utils.requests import double_check_auth

crawler_settings = settings.CRAWLER_SETTINGS


def _request_auth(request: HttpRequest) -> tuple[bool, User | None]:
    """Authenticate an autocomplete request via Django session or read-scoped bearer token."""
    return double_check_auth(request, UserLongLivedToken.SCOPE_READ)


def _ss_pattern(query: str) -> str:
    """Build a SQL LIKE substring pattern matching whitespace-separated terms in order."""
    return "%" + query.replace(" ", "%") + "%"


def _parse_tag_query(raw: str, *, allow_modifier: bool = True) -> tuple[str, str, str | None]:
    """Parse a tag autocomplete query into ``(modifier, scope_or_term, name_or_none)``."""
    tag_clean = raw.replace(" ", "_")
    modifier = ""
    if allow_modifier:
        match = re.match(r"^([-^])", tag_clean)
        if match:
            modifier = match.group(1)
            tag_clean = tag_clean.replace(modifier, "")
    scope_name = tag_clean.split(":", maxsplit=1)
    if len(scope_name) > 1:
        return modifier, scope_name[0], scope_name[1]
    return modifier, tag_clean, None


def _filter_tags(qs: QuerySet[Tag], scope_or_term: str, name: str | None) -> QuerySet[Tag]:
    if name is not None:
        return qs.filter(Q(name__contains=name), Q(scope__contains=scope_or_term))
    return qs.filter(Q(name__contains=scope_or_term) | Q(scope__contains=scope_or_term))


class _BaseJSONAutocomplete(View):
    """Base JSON autocomplete returning Select2-compatible ``results`` payloads."""

    limit_choices: int = 10

    def get_results(self, request: HttpRequest) -> list[dict[str, Any]]:
        raise NotImplementedError

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        return http.JsonResponse(
            {
                "results": self.get_results(request),
                "pagination": {"more": False},
            }
        )


class _ModelLinkAutocomplete(_BaseJSONAutocomplete):
    """JSON autocomplete for model records whose suggestions navigate to a detail URL."""

    def get_item_label(self, item: Any) -> str:
        return item.title or ""

    def get_item_url(self, item: Any) -> str:
        return item.get_absolute_url()

    def choices_for_request(self, request: HttpRequest) -> Iterable[Any]:
        raise NotImplementedError

    def get_results(self, request: HttpRequest) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for item in self.choices_for_request(request):
            label = self.get_item_label(item)
            results.append(
                {
                    "id": label,
                    "text": label,
                    "selected_text": label,
                    "url": self.get_item_url(item),
                }
            )
        return results


class ArchiveAutocomplete(_ModelLinkAutocomplete):
    def choices_for_request(self, request: HttpRequest) -> Iterable[Archive]:
        q_formatted = _ss_pattern(request.GET.get("q", ""))
        title_filter = Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted)
        if _request_auth(request)[0]:
            qs = Archive.objects.order_by("pk").filter(title_filter)
        else:
            qs = Archive.objects.filter(public=True).order_by("-public_date").filter(title_filter)
        return qs[: self.limit_choices]


class GalleryAutocomplete(_ModelLinkAutocomplete):
    def get_base_queryset(self) -> QuerySet[Gallery]:
        return Gallery.objects.eligible_for_use().order_by("pk")

    def choices_for_request(self, request: HttpRequest) -> Iterable[Gallery]:
        qs = self.get_base_queryset()
        q = request.GET.get("q", "")
        q_formatted = _ss_pattern(q)
        q_object = Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted)
        match = re.search(r"(\d+)", q)
        if match:
            q_object |= Q(gid__exact=match.group(1))
        if not _request_auth(request)[0]:
            qs = qs.filter(public=True)
        return qs.filter(q_object)[: self.limit_choices]


class GalleryAllAutocomplete(GalleryAutocomplete):
    def get_base_queryset(self) -> QuerySet[Gallery]:
        return Gallery.objects.all().order_by("pk")


class WantedGalleryAutocomplete(_ModelLinkAutocomplete):
    def choices_for_request(self, request: HttpRequest) -> Iterable[WantedGallery]:
        if not _request_auth(request)[0]:
            return ()
        q_formatted = _ss_pattern(request.GET.get("q", ""))
        q_object = (
            Q(title__ss=q_formatted)
            | Q(title_jpn__ss=q_formatted)
            | Q(search_title__ss=q_formatted)
            | Q(unwanted_title__ss=q_formatted)
        )
        return WantedGallery.objects.order_by("pk").filter(q_object)[: self.limit_choices]


class WantedGalleryColAutocomplete(WantedGalleryAutocomplete):
    def get_item_url(self, item: WantedGallery) -> str:
        return item.get_col_absolute_url()


class ArchiveGroupAutocomplete(_ModelLinkAutocomplete):
    def choices_for_request(self, request: HttpRequest) -> Iterable[ArchiveGroup]:
        qs = ArchiveGroup.objects.order_by("position")
        if not _request_auth(request)[0]:
            qs = qs.filter(public=True)
        q_formatted = _ss_pattern(request.GET.get("q", ""))
        return qs.filter(title__ss=q_formatted)[: self.limit_choices]


class GalleryMatchGroupAutocomplete(_ModelLinkAutocomplete):
    def choices_for_request(self, request: HttpRequest) -> Iterable[GalleryMatchGroup]:
        if not _request_auth(request)[0]:
            return ()
        q_formatted = _ss_pattern(request.GET.get("q", ""))
        return GalleryMatchGroup.objects.filter(title__ss=q_formatted)[: self.limit_choices]


class _DistinctFieldAutocomplete(_BaseJSONAutocomplete):
    """JSON autocomplete returning distinct non-empty values of a single model field."""

    model: type[models.Model]
    field_name: str
    lookup: str = "icontains"
    public_only_for_anon: bool = True
    require_auth: bool = False
    extra_filters: dict[str, Any] = {}

    def has_permission(self, request: HttpRequest, is_auth: bool, user: User | None) -> bool:
        return not self.require_auth or is_auth

    def choices_for_request(self, request: HttpRequest) -> Iterable[str | None]:
        is_auth, user = _request_auth(request)
        if not self.has_permission(request, is_auth, user):
            return ()
        q = request.GET.get("q", "")
        filters: dict[str, Any] = {f"{self.field_name}__{self.lookup}": q, **self.extra_filters}
        if self.public_only_for_anon and not is_auth:
            filters["public"] = True
        qs = (
            self.model._default_manager.filter(**filters)
            .exclude(**{f"{self.field_name}__isnull": True})
            .exclude(**{self.field_name: ""})
            .order_by(self.field_name)
            .values_list(self.field_name, flat=True)
            .distinct()
        )
        return qs[: self.limit_choices]

    def get_results(self, request: HttpRequest) -> list[dict[str, str]]:
        return [
            {
                "id": value,
                "text": value,
                "selected_text": value,
            }
            for value in self.choices_for_request(request)
            if value
        ]


# Archive field autocompletes
class SourceAutocomplete(_DistinctFieldAutocomplete):
    model = Archive
    field_name = "source_type"
    lookup = "contains"


class ProviderAutocomplete(_DistinctFieldAutocomplete):
    model = Archive
    field_name = "gallery__provider"


class ReasonAutocomplete(_DistinctFieldAutocomplete):
    model = Archive
    field_name = "reason"
    lookup = "contains"


class UploaderAutocomplete(_DistinctFieldAutocomplete):
    model = Archive
    field_name = "gallery__uploader"


class CategoryAutocomplete(_DistinctFieldAutocomplete):
    model = Archive
    field_name = "gallery__category"


class ArchiveManageEntryMarkReasonAutocomplete(_DistinctFieldAutocomplete):
    model = ArchiveManageEntry
    field_name = "mark_reason"
    lookup = "contains"
    public_only_for_anon = False
    require_auth = True
    extra_filters = {"status": ArchiveManageEntry.StatusChoices.NORMAL}

    def has_permission(self, request: HttpRequest, is_auth: bool, user: User | None) -> bool:
        return bool(
            is_auth
            and user is not None
            and (user.is_staff or user.has_perm("viewer.view_marks") or user.has_perm("viewer.mark_archive"))
        )


class ArchiveManageEntryMarkReasonJSONAutocomplete(ArchiveManageEntryMarkReasonAutocomplete):
    def has_permission(self, request: HttpRequest, is_auth: bool, user: User | None) -> bool:
        # Picker / Archive Manager mark filters require staff or viewer.view_marks.
        return bool(is_auth and user is not None and (user.is_staff or user.has_perm("viewer.view_marks")))


# Gallery field autocompletes
class GalleryProviderAutocomplete(_DistinctFieldAutocomplete):
    model = Gallery
    field_name = "provider"


class GalleryCategoryAutocomplete(_DistinctFieldAutocomplete):
    model = Gallery
    field_name = "category"


class GalleryUploaderAutocomplete(_DistinctFieldAutocomplete):
    model = Gallery
    field_name = "uploader"


class GalleryReasonAutocomplete(_DistinctFieldAutocomplete):
    model = Gallery
    field_name = "reason"


class GalleryDlTypeAutocomplete(_DistinctFieldAutocomplete):
    model = Gallery
    field_name = "dl_type"
    public_only_for_anon = False
    require_auth = True


# Backwards-compatible aliases (all distinct field autocompletes now return Select2 JSON)
SourceJSONAutocomplete = SourceAutocomplete
ReasonJSONAutocomplete = ReasonAutocomplete
ProviderJSONAutocomplete = ProviderAutocomplete
CategoryJSONAutocomplete = CategoryAutocomplete
GalleryCategoryJSONAutocomplete = GalleryCategoryAutocomplete
GalleryProviderJSONAutocomplete = GalleryProviderAutocomplete


# Tag autocompletes
class TagAutocomplete(_BaseJSONAutocomplete):
    def get_results(self, request: HttpRequest) -> list[dict[str, str]]:
        modifier, scope_or_term, name = _parse_tag_query(request.GET.get("q", ""))
        tags = _filter_tags(Tag.objects.all(), scope_or_term, name).order_by("pk")[: self.limit_choices]
        return [
            {
                "id": f"{modifier}{tag}",
                "text": f"{modifier}{tag}",
                "selected_text": f"{modifier}{tag}",
            }
            for tag in tags
        ]


class TagAutocompleteJson(View):
    """Structured tag autocomplete used by the image viewer and React pickers."""

    limit_choices: int = 10

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        modifier, scope_or_term, name = _parse_tag_query(request.GET.get("q", ""))
        tags = _filter_tags(Tag.objects.all(), scope_or_term, name).order_by("pk")[: self.limit_choices]
        return http.JsonResponse(
            {
                "results": [
                    {
                        "id": tag.pk,
                        "modifier": modifier,
                        "scope": str(tag.scope),
                        "name": str(tag.name),
                    }
                    for tag in tags
                ]
            }
        )


# django-autocomplete-light (dal_alight) select widget views
class TagPkAutocomplete(autocomplete.AlightQuerySetView):
    model = Tag


class ProviderPkAutocomplete(autocomplete.AlightQuerySetView):
    model = Provider


class CategoryPkAutocomplete(autocomplete.AlightQuerySetView):
    model = Category


class NonCustomTagAutocomplete(autocomplete.AlightQuerySetView):
    model = Tag

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.modifier = ""

    def get_result_value(self, result: Tag) -> str:
        return self.modifier + str(result)

    def get_result_label(self, result: Tag) -> str:
        return self.modifier + str(result)

    def get_queryset(self) -> QuerySet[Tag]:
        self.modifier, scope_or_term, name = _parse_tag_query(self.request.GET.get("q", ""))
        return _filter_tags(Tag.objects.exclude(source="user"), scope_or_term, name).order_by("pk")


class CustomTagAutocomplete(autocomplete.AlightQuerySetView):
    model = Tag

    def create_object(self, text: str) -> Tag:
        _, scope_or_term, name = _parse_tag_query(text, allow_modifier=False)
        if name is not None:
            scope = scope_or_term
            tag_name = name
        else:
            scope = ""
            tag_name = scope_or_term
        return Tag.objects.get_or_create(name=tag_name, scope=scope, defaults={"source": "user"})[0]

    def get_queryset(self) -> QuerySet[Tag]:
        _, scope_or_term, name = _parse_tag_query(self.request.GET.get("q", ""), allow_modifier=False)
        return _filter_tags(Tag.objects.all(), scope_or_term, name).order_by("source")


class GallerySelectAutocomplete(autocomplete.AlightQuerySetView):
    model = Gallery
    limit_choices = 10

    def get_result_label(self, result: Gallery) -> str:
        return "({}) ({}) {}".format(result.pk, result.title, result.provider)

    def get_queryset(self) -> QuerySet[Gallery]:
        qs = Gallery.objects.eligible_for_use().order_by("pk")
        q = self.q
        gallery_id_provider = crawler_settings.provider_context.match_first_gallery_url(q, crawler_settings)
        if gallery_id_provider:
            q_object = Q(gid=gallery_id_provider[0], provider=gallery_id_provider[1])
        else:
            q_formatted = _ss_pattern(q)
            q_object = Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted)
        if not self.request.user.is_authenticated:
            qs = qs.filter(public=True)
        return qs.filter(q_object)[: self.limit_choices]


class ArchiveSelectSimpleAutocomplete(autocomplete.AlightQuerySetView):
    model = Archive
    limit_choices = 10

    def get_result_label(self, result: Archive) -> str:
        return "({}) ({}) {}".format(result.pk, result.title, result.source_type)

    def get_queryset(self) -> QuerySet[Archive]:
        qs = Archive.objects.all().order_by("pk")
        q_formatted = _ss_pattern(self.q)
        q_object = Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted)
        if not self.request.user.is_authenticated:
            qs = qs.filter(public=True)
        return qs.filter(q_object)[: self.limit_choices]


class ArchiveSelectAutocomplete(ArchiveSelectSimpleAutocomplete):
    def get_result_label(self, result: Archive) -> str:
        if result.thumbnail:
            return format_html(
                '<div class="archive-complete-container"><div class="archive-complete-title">{}</div><img src="{}"></div>',
                result.title,
                result.thumbnail.url,
            )
        return format_html(
            '<div class="archive-complete-container"><div class="archive-complete-title">{}</div></div>',
            result.title,
        )


class ArchiveGroupSelectAutocomplete(autocomplete.AlightQuerySetView):
    model = ArchiveGroup
    limit_choices = 100

    def create_object(self, text: str) -> ArchiveGroup:
        archive_group_position = ArchiveGroup.objects.all().aggregate(Max("position", default=1))["position__max"]
        return ArchiveGroup.objects.get_or_create(title=text, defaults={"position": archive_group_position + 1})[0]

    def get_result_label(self, result: ArchiveGroup) -> str:
        return "({}) ({})".format(result.pk, result.title)

    def get_queryset(self) -> QuerySet[ArchiveGroup]:
        qs = ArchiveGroup.objects.all().order_by("position")
        if self.request.GET.get("include_dynamic") != "1":
            qs = qs.filter(group_type=ArchiveGroup.GroupType.STATIC)
        if not self.request.user.is_authenticated:
            qs = qs.filter(public=True)
        return qs.filter(title__ss=_ss_pattern(self.q))[: self.limit_choices]


class WantedGallerySelectAutocomplete(autocomplete.AlightQuerySetView):
    model = WantedGallery
    limit_choices = 10

    def get_result_label(self, result: WantedGallery) -> str:
        label = result.title or result.title_jpn or ""
        return "({}) ({})".format(result.pk, label)

    def get_queryset(self) -> QuerySet[WantedGallery]:
        qs = WantedGallery.objects.all().order_by("pk")
        q = (self.q or "").strip()
        if q:
            q_formatted = _ss_pattern(q)
            q_object = (
                Q(title__ss=q_formatted)
                | Q(title_jpn__ss=q_formatted)
                | Q(search_title__ss=q_formatted)
                | Q(unwanted_title__ss=q_formatted)
            )
            match = re.search(r"(\d+)", q)
            if match:
                q_object |= Q(pk=int(match.group(1)))
            if not self.request.user.is_authenticated:
                qs = qs.filter(public=True)
            qs = qs.filter(q_object)
        elif not self.request.user.is_authenticated:
            qs = qs.filter(public=True)
        return qs[: self.limit_choices]
