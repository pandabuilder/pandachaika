import re
from collections.abc import Iterable
from typing import Any

import typing
from dal import autocomplete
from django import http
from django.db.models import Q, QuerySet, Max
from django.http import HttpResponse
from django.utils.html import format_html
from django.conf import settings
from django.views.generic import ListView

from viewer.models import Archive, Tag, Gallery, WantedGallery, ArchiveGroup, Provider, ArchiveManageEntry, Category, \
    GalleryMatchGroup

if typing.TYPE_CHECKING:
    from django_stubs_ext import ValuesQuerySet


crawler_settings = settings.CRAWLER_SETTINGS


class ArchiveAutocomplete(ListView):
    model = Archive

    choice_html_format = """
        <a class="block choice" data-value="%s" href="%s">%s</a>
    """
    empty_html_format = '<span class="block"><em>%s</em></span>'
    autocomplete_html_format = "%s"
    limit_choices = 10

    def choice_html(self, choice: Archive) -> str:
        return self.choice_html_format % (choice.title, choice.get_absolute_url(), choice.title)

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:

        html = "".join([self.choice_html(c) for c in self.choices_for_request()])

        if not html:
            html = self.empty_html_format % "No matches found"

        return HttpResponse(self.autocomplete_html_format % html)

    def choices_for_request(self) -> Iterable[Archive]:
        qs = Archive.objects.all().order_by("pk")

        q = self.request.GET.get("q", "")
        q_formatted = "%" + q.replace(" ", "%") + "%"
        if self.request.user.is_authenticated:
            qs = qs.filter(Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted))
        else:
            qs = (
                qs.filter(public=True)
                .order_by("-public_date")
                .filter(Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted))
            )

        return qs[0 : self.limit_choices]


class GalleryAutocomplete(ListView):

    model = Gallery

    choice_html_format = """
        <a class="block choice" data-value="%s" href="%s">%s</a>
    """
    empty_html_format = '<span class="block"><em>%s</em></span>'
    autocomplete_html_format = "%s"
    limit_choices = 10

    def choice_html(self, choice: Gallery) -> str:
        return self.choice_html_format % (choice.title, choice.get_absolute_url(), choice.title)

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:

        html = "".join([self.choice_html(c) for c in self.choices_for_request()])

        if not html:
            html = self.empty_html_format % "No matches found"

        return HttpResponse(self.autocomplete_html_format % html)

    def choices_for_request(self) -> Iterable[Gallery]:
        qs = Gallery.objects.eligible_for_use().order_by("pk")

        q = self.request.GET.get("q", "")
        q_formatted = "%" + q.replace(" ", "%") + "%"
        m = re.search(r"(\d+)", q)
        if m:
            q_object = Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted) | Q(gid__exact=m.group(1))
        else:
            q_object = Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted)
        if self.request.user.is_authenticated:
            qs = qs.filter(q_object)
        else:
            qs = qs.filter(public=True).filter(q_object)

        return qs[0 : self.limit_choices]


class GalleryAllAutocomplete(GalleryAutocomplete):

    def choices_for_request(self) -> Iterable[Gallery]:
        qs = Gallery.objects.all().order_by("pk")

        q = self.request.GET.get("q", "")
        q_formatted = "%" + q.replace(" ", "%") + "%"
        m = re.search(r"(\d+)", q)
        if m:
            q_object = Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted) | Q(gid__exact=m.group(1))
        else:
            q_object = Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted)
        if self.request.user.is_authenticated:
            qs = qs.filter(q_object)
        else:
            qs = qs.filter(public=True).filter(q_object)

        return qs[0 : self.limit_choices]


class WantedGalleryAutocomplete(ListView):

    model = WantedGallery

    choice_html_format = """
        <a class="block choice" data-value="%s" href="%s">%s</a>
    """
    empty_html_format = '<span class="block"><em>%s</em></span>'
    autocomplete_html_format = "%s"
    limit_choices = 10

    def choice_html(self, choice: WantedGallery) -> str:
        return self.choice_html_format % (choice.title, choice.get_absolute_url(), choice.title)

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:

        html = "".join([self.choice_html(c) for c in self.choices_for_request()])

        if not html:
            html = self.empty_html_format % "No matches found"

        return HttpResponse(self.autocomplete_html_format % html)

    def choices_for_request(self) -> Iterable[WantedGallery]:
        qs = WantedGallery.objects.all().order_by("pk")

        q = self.request.GET.get("q", "")
        q_formatted = "%" + q.replace(" ", "%") + "%"
        q_object = (
            Q(title__ss=q_formatted)
            | Q(title_jpn__ss=q_formatted)
            | Q(search_title__ss=q_formatted)
            | Q(unwanted_title__ss=q_formatted)
        )
        if self.request.user.is_authenticated:
            qs = qs.filter(q_object)
        else:
            return []

        return qs[0 : self.limit_choices]


class WantedGalleryColAutocomplete(WantedGalleryAutocomplete):
    def choice_html(self, choice: WantedGallery) -> str:
        return self.choice_html_format % (choice.title, choice.get_col_absolute_url(), choice.title)


class ArchiveGroupAutocomplete(ListView):
    model = ArchiveGroup

    choice_html_format = """
        <a class="block choice" data-value="%s" href="%s">%s</a>
    """
    empty_html_format = '<span class="block"><em>%s</em></span>'
    autocomplete_html_format = "%s"
    limit_choices = 10

    def choice_html(self, choice: ArchiveGroup) -> str:
        return self.choice_html_format % (choice.title, choice.get_absolute_url(), choice.title)

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:

        html = "".join([self.choice_html(c) for c in self.choices_for_request()])

        if not html:
            html = self.empty_html_format % "No matches found"

        return HttpResponse(self.autocomplete_html_format % html)

    def choices_for_request(self) -> Iterable[ArchiveGroup]:
        qs = ArchiveGroup.objects.all().order_by("position")

        q = self.request.GET.get("q", "")
        q_formatted = "%" + q.replace(" ", "%") + "%"
        if self.request.user.is_authenticated:
            qs = qs.filter(Q(title__ss=q_formatted))
        else:
            qs = qs.filter(public=True).filter(Q(title__ss=q_formatted))

        return qs[0 : self.limit_choices]


class GalleryMatchGroupAutocomplete(ListView):
    model = GalleryMatchGroup

    choice_html_format = """
        <a class="block choice" data-value="%s" href="%s">%s</a>
    """
    empty_html_format = '<span class="block"><em>%s</em></span>'
    autocomplete_html_format = "%s"
    limit_choices = 10

    def choice_html(self, choice: GalleryMatchGroup) -> str:
        return self.choice_html_format % (choice.title, choice.get_absolute_url(), choice.title)

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:

        html = "".join([self.choice_html(c) for c in self.choices_for_request()])

        if not html:
            html = self.empty_html_format % "No matches found"

        return HttpResponse(self.autocomplete_html_format % html)

    def choices_for_request(self) -> Iterable[GalleryMatchGroup]:
        if not self.request.user.is_authenticated:
            return []
        qs = GalleryMatchGroup.objects.all()

        q = self.request.GET.get("q", "")
        q_formatted = "%" + q.replace(" ", "%") + "%"
        qs = qs.filter(Q(title__ss=q_formatted))

        return qs[0 : self.limit_choices]


class ArchiveManageEntryFieldAutocomplete(ListView):
    model = ArchiveManageEntry

    choice_html_format = """
        <a class="block choice" data-value="%s">%s</a>
    """
    empty_html_format = '<span class="block"><em>%s</em></span>'
    autocomplete_html_format = "%s"
    limit_choices = 10

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:

        html = "".join([self.choice_html(c) for c in self.choices_for_request()])

        if not html:
            html = self.empty_html_format % "No matches found"

        return HttpResponse(self.autocomplete_html_format % html)

    def choice_html(self, choice: str | None) -> str:
        return self.choice_html_format % (self.get_result_value(choice), self.get_result_label(choice))

    @staticmethod
    def get_result_value(result: str | None) -> str:
        if result:
            return result
        else:
            return ""

    @staticmethod
    def get_result_label(result: str | None) -> str:
        if result:
            return result
        else:
            return ""

    def choices_for_request(self) -> "Iterable[str | None]":
        raise NotImplementedError


class ArchiveManageEntryMarkReasonAutocomplete(ArchiveManageEntryFieldAutocomplete):
    def choices_for_request(self) -> "Iterable[str | None]":

        q = self.request.GET.get("q", "")

        if self.request.user.is_authenticated:
            mark_reasons = (
                ArchiveManageEntry.objects.filter(status=ArchiveManageEntry.StatusChoices.NORMAL, mark_reason__contains=q)
                .order_by("mark_reason")
                .values_list("mark_reason", flat=True)
                .distinct()
            )
            return mark_reasons[0 : self.limit_choices]
        return []


class ArchiveFieldAutocomplete(ListView):

    model = Archive

    choice_html_format = """
        <a class="block choice" data-value="%s">%s</a>
    """
    empty_html_format = '<span class="block"><em>%s</em></span>'
    autocomplete_html_format = "%s"
    limit_choices = 10

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:

        html = "".join([self.choice_html(c) for c in self.choices_for_request()])

        if not html:
            html = self.empty_html_format % "No matches found"

        return HttpResponse(self.autocomplete_html_format % html)

    def choice_html(self, choice: str | None) -> str:
        return self.choice_html_format % (self.get_result_value(choice), self.get_result_label(choice))

    @staticmethod
    def get_result_value(result: str | None) -> str:
        if result:
            return result
        else:
            return ""

    @staticmethod
    def get_result_label(result: str | None) -> str:
        if result:
            return result
        else:
            return ""

    def choices_for_request(self) -> "ValuesQuerySet[Archive, str | None]":
        raise NotImplementedError


class GalleryFieldAutocomplete(ListView):

    model = Gallery

    choice_html_format = """
        <a class="block choice" data-value="%s">%s</a>
    """
    empty_html_format = '<span class="block"><em>%s</em></span>'
    autocomplete_html_format = "%s"
    limit_choices = 10

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:

        html = "".join([self.choice_html(c) for c in self.choices_for_request()])

        if not html:
            html = self.empty_html_format % "No matches found"

        return HttpResponse(self.autocomplete_html_format % html)

    def choice_html(self, choice: str | None) -> str:
        return self.choice_html_format % (self.get_result_value(choice), self.get_result_label(choice))

    @staticmethod
    def get_result_value(result: str | None) -> str:
        if result:
            return result
        else:
            return ""

    @staticmethod
    def get_result_label(result: str | None) -> str:
        if result:
            return result
        else:
            return ""

    def choices_for_request(self) -> "ValuesQuerySet[Gallery, str | None]":
        raise NotImplementedError


class _FieldAutocompleteProtocol(typing.Protocol):
    @staticmethod
    def get_result_value(result: str | None) -> str: ...

    @staticmethod
    def get_result_label(result: str | None) -> str: ...

    def choices_for_request(self) -> Iterable[str | None]: ...

    def get_results(self, context: dict[str, Any]) -> list[dict[str, str]]: ...


class GalleryFieldJSONAutocompleteMixin:

    limit_choices = 10

    def get_results(self: _FieldAutocompleteProtocol, context: dict[str, Any]) -> list[dict[str, str]]:
        """Return data for the 'results' key of the response."""
        return [
            {
                'id': self.get_result_value(result),
                'text': self.get_result_label(result),
                'selected_text': self.get_result_label(result),
            } for result in self.choices_for_request()
        ]

    def render_to_response(self: _FieldAutocompleteProtocol, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:
        """Return a JSON response in Select2 format."""

        return http.JsonResponse(
            {
                'results': self.get_results(context),
                'pagination': {
                    'more': False
                }
            })


class SourceAutocomplete(ArchiveFieldAutocomplete):

    def choices_for_request(self) -> "ValuesQuerySet[Archive, str | None]":

        q = self.request.GET.get("q", "")

        if self.request.user.is_authenticated:
            sources = (
                Archive.objects.filter(source_type__contains=q)
                .order_by("source_type")
                .values_list("source_type", flat=True)
                .distinct()
            )
        else:
            sources = (
                Archive.objects.filter(source_type__contains=q, public=True)
                .order_by("source_type")
                .values_list("source_type", flat=True)
                .distinct()
            )

        return sources[0 : self.limit_choices]


class ProviderAutocomplete(ArchiveFieldAutocomplete):

    def choices_for_request(self) -> "ValuesQuerySet[Archive, str | None]":

        q = self.request.GET.get("q", "")

        if self.request.user.is_authenticated:
            sources = (
                Archive.objects.filter(gallery__provider__icontains=q)
                .order_by("gallery__provider")
                .values_list("gallery__provider", flat=True)
                .distinct()
            )
        else:
            sources = (
                Archive.objects.filter(gallery__provider__icontains=q, public=True)
                .order_by("gallery__provider")
                .values_list("gallery__provider", flat=True)
                .distinct()
            )

        return sources[0 : self.limit_choices]


class ReasonAutocomplete(ArchiveFieldAutocomplete):

    def choices_for_request(self) -> "ValuesQuerySet[Archive, str | None]":

        q = self.request.GET.get("q", "")

        if self.request.user.is_authenticated:
            sources = (
                Archive.objects.filter(reason__contains=q)
                .order_by("reason")
                .values_list("reason", flat=True)
                .distinct()
            )
        else:
            sources = (
                Archive.objects.filter(reason__contains=q, public=True)
                .order_by("reason")
                .values_list("reason", flat=True)
                .distinct()
            )

        return sources[0 : self.limit_choices]


class UploaderAutocomplete(ArchiveFieldAutocomplete):

    def choices_for_request(self) -> "ValuesQuerySet[Archive, str | None]":

        q = self.request.GET.get("q", "")

        if self.request.user.is_authenticated:
            sources = (
                Archive.objects.filter(gallery__uploader__icontains=q)
                .order_by("gallery__uploader")
                .values_list("gallery__uploader", flat=True)
                .distinct()
            )
        else:
            sources = (
                Archive.objects.filter(gallery__uploader__icontains=q, public=True)
                .order_by("gallery__uploader")
                .values_list("gallery__uploader", flat=True)
                .distinct()
            )

        return sources[0 : self.limit_choices]


class CategoryAutocomplete(ArchiveFieldAutocomplete):

    def choices_for_request(self) -> "ValuesQuerySet[Archive, str | None]":

        q = self.request.GET.get("q", "")

        if self.request.user.is_authenticated:
            sources = (
                Archive.objects.filter(gallery__category__icontains=q)
                .order_by("gallery__category")
                .values_list("gallery__category", flat=True)
                .distinct()
            )
        else:
            sources = (
                Archive.objects.filter(gallery__category__icontains=q, public=True)
                .order_by("gallery__category")
                .values_list("gallery__category", flat=True)
                .distinct()
            )

        return sources[0 : self.limit_choices]


# Gallery-based autocompletes
class GalleryProviderAutocomplete(GalleryFieldAutocomplete):

    def choices_for_request(self) -> "ValuesQuerySet[Gallery, str | None]":

        q = self.request.GET.get("q", "")

        if self.request.user.is_authenticated:
            providers = (
                Gallery.objects.filter(provider__icontains=q)
                .order_by("provider")
                .distinct()
                .values_list("provider", flat=True)
            )
        else:
            providers = (
                Gallery.objects.filter(provider__icontains=q, public=True)
                .order_by("provider")
                .distinct()
                .values_list("provider", flat=True)
            )

        return providers[0 : self.limit_choices]


class GalleryCategoryAutocomplete(GalleryFieldAutocomplete):

    def choices_for_request(self) -> "ValuesQuerySet[Gallery, str | None]":

        q = self.request.GET.get("q", "")

        if self.request.user.is_authenticated:
            categories = (
                Gallery.objects.filter(category__icontains=q)
                .order_by("category")
                .distinct()
                .values_list("category", flat=True)
            )
        else:
            categories = (
                Gallery.objects.filter(category__icontains=q, public=True)
                .order_by("category")
                .distinct()
                .values_list("category", flat=True)
            )

        return categories[0 : self.limit_choices]


class GalleryUploaderAutocomplete(GalleryFieldAutocomplete):

    def choices_for_request(self) -> "ValuesQuerySet[Gallery, str | None]":

        q = self.request.GET.get("q", "")

        if self.request.user.is_authenticated:
            uploaders = (
                Gallery.objects.filter(uploader__icontains=q)
                .order_by("uploader")
                .distinct()
                .values_list("uploader", flat=True)
            )
        else:
            uploaders = (
                Gallery.objects.filter(uploader__icontains=q, public=True)
                .order_by("uploader")
                .distinct()
                .values_list("uploader", flat=True)
            )

        return uploaders[0 : self.limit_choices]


class GalleryReasonAutocomplete(GalleryFieldAutocomplete):

    def choices_for_request(self) -> "ValuesQuerySet[Gallery, str | None]":

        q = self.request.GET.get("q", "")

        if self.request.user.is_authenticated:
            reasons = (
                Gallery.objects.filter(reason__icontains=q)
                .order_by("reason")
                .distinct()
                .values_list("reason", flat=True)
            )
        else:
            reasons = (
                Gallery.objects.filter(reason__icontains=q, public=True)
                .order_by("reason")
                .distinct()
                .values_list("reason", flat=True)
            )

        return reasons[0 : self.limit_choices]


class GalleryDlTypeAutocomplete(GalleryFieldAutocomplete):

    def choices_for_request(self) -> "ValuesQuerySet[Gallery, str | None]":

        if not self.request.user.is_authenticated:
            return Gallery.objects.none().values_list("dl_type", flat=True)

        q = self.request.GET.get("q", "")

        dl_types = (
            Gallery.objects.filter(dl_type__icontains=q)
            .exclude(dl_type="")
            .order_by("dl_type")
            .distinct()
            .values_list("dl_type", flat=True)
        )

        return dl_types[0 : self.limit_choices]


class GalleryCategoryJSONAutocomplete(GalleryFieldJSONAutocompleteMixin, GalleryCategoryAutocomplete):
    pass


class GalleryProviderJSONAutocomplete(GalleryFieldJSONAutocompleteMixin, GalleryProviderAutocomplete):
    pass

class TagAutocomplete(ListView):

    model = Tag

    choice_html_format = """
        <a class="block choice" data-value="%s">%s</a>
    """
    empty_html_format = '<span class="block"><em>%s</em></span>'
    autocomplete_html_format = "%s"
    limit_choices = 10

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.modifier = ""

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:

        html = "".join([self.choice_html(c) for c in self.choices_for_request()])

        if not html:
            html = self.empty_html_format % "No matches found"

        return HttpResponse(self.autocomplete_html_format % html)

    def choice_html(self, choice: Tag) -> str:
        return self.choice_html_format % (self.get_result_value(choice), self.get_result_label(choice))

    def get_result_value(self, result: Tag) -> str:
        return self.modifier + str(result)

    def get_result_label(self, result: Tag) -> str:
        return self.modifier + str(result)

    def choices_for_request(self) -> Iterable[Tag]:

        tag_clean = self.request.GET.get("q", "").replace(" ", "_")
        m = re.match(r"^([-^])", tag_clean)
        if m:
            self.modifier = m.group(1)
            tag_clean = tag_clean.replace(self.modifier, "")
        else:
            self.modifier = ""
        scope_name = tag_clean.split(":", maxsplit=1)

        if len(scope_name) > 1:
            results = Tag.objects.filter(Q(name__contains=scope_name[1]), Q(scope__contains=scope_name[0]))
        else:
            results = Tag.objects.filter(Q(name__contains=tag_clean) | Q(scope__contains=tag_clean))

        return results.order_by("pk")[0 : self.limit_choices]


class TagAutocompleteJson(ListView):

    model = Tag

    limit_choices = 10

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.modifier = ""

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:

        tag_list = [self.choice_json(c) for c in self.choices_for_request()]

        return http.JsonResponse({"results": tag_list})

    def choice_json(self, choice: Tag) -> dict:
        return {
            "id": choice.pk,
            "modifier": self.modifier,
            # 'source': str(choice.source),
            "scope": str(choice.scope),
            "name": str(choice.name),
        }

    def choices_for_request(self) -> Iterable[Tag]:

        tag_clean = self.request.GET.get("q", "").replace(" ", "_")
        m = re.match(r"^([-^])", tag_clean)
        if m:
            self.modifier = m.group(1)
            tag_clean = tag_clean.replace(self.modifier, "")
        else:
            self.modifier = ""
        scope_name = tag_clean.split(":", maxsplit=1)

        if len(scope_name) > 1:
            results = Tag.objects.filter(Q(name__contains=scope_name[1]), Q(scope__contains=scope_name[0]))
        else:
            results = Tag.objects.filter(Q(name__contains=tag_clean) | Q(scope__contains=tag_clean))

        return results.order_by("pk")[0 : self.limit_choices]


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

    def get_queryset(self) -> QuerySet:

        tag_clean = self.request.GET.get("q", "").replace(" ", "_")
        m = re.match(r"^([-^])", tag_clean)
        if m:
            self.modifier = m.group(1)
            tag_clean = tag_clean.replace(self.modifier, "")
        else:
            self.modifier = ""
        scope_name = tag_clean.split(":", maxsplit=1)

        if len(scope_name) > 1:
            results = Tag.objects.exclude(source="user").filter(
                Q(name__contains=scope_name[1]), Q(scope__contains=scope_name[0])
            )
        else:
            results = Tag.objects.exclude(source="user").filter(
                Q(name__contains=tag_clean) | Q(scope__contains=tag_clean)
            )

        return results.order_by("pk")


class CustomTagAutocomplete(autocomplete.AlightQuerySetView):
    model = Tag

    def create_object(self, text):
        t = text.replace(" ", "_")
        scope_name = t.split(":", maxsplit=1)
        if len(scope_name) > 1:
            name = scope_name[1]
            scope = scope_name[0]
        else:
            name = t
            scope = ""
        return Tag.objects.get_or_create(name=name, scope=scope, defaults={"source": "user"})[0]

    def get_queryset(self) -> QuerySet:

        tag_clean = self.request.GET.get("q", "").replace(" ", "_")

        scope_name = tag_clean.split(":", maxsplit=1)

        if len(scope_name) > 1:
            results = Tag.objects.filter(Q(name__contains=scope_name[1]), Q(scope__contains=scope_name[0]))
        else:
            results = Tag.objects.filter(Q(name__contains=tag_clean) | Q(scope__contains=tag_clean))

        return results.order_by("source")


class GallerySelectAutocomplete(autocomplete.AlightQuerySetView):
    model = Gallery
    limit_choices = 10

    def get_result_label(self, result: Gallery) -> str:
        return "({}) ({}) {}".format(result.pk, result.title, result.provider)

    def get_queryset(self) -> QuerySet:
        qs = Gallery.objects.eligible_for_use().order_by("pk")

        q = self.q
        q_formatted = "%" + q.replace(" ", "%") + "%"

        gallery_id_provider = None

        parsers = crawler_settings.provider_context.get_parsers(crawler_settings)

        for parser in parsers:
            if parser.id_from_url_implemented():
                accepted_urls = parser.filter_accepted_urls((q,))
                if accepted_urls:
                    gallery_id_provider = parser.id_from_url(accepted_urls[0]), parser.name
                    break

        if gallery_id_provider:
            q_object = Q(gid=gallery_id_provider[0], provider=gallery_id_provider[1])
        else:
            q_object = Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted)
        if self.request.user.is_authenticated:
            qs = qs.filter(q_object)
        else:
            qs = qs.filter(public=True).filter(q_object)

        return qs[0 : self.limit_choices]


class ArchiveSelectSimpleAutocomplete(autocomplete.AlightQuerySetView):
    model = Archive
    limit_choices = 10

    def get_result_label(self, result: Archive) -> str:
        return "({}) ({}) {}".format(result.pk, result.title, result.source_type)

    def get_queryset(self) -> QuerySet:
        qs = Archive.objects.all().order_by("pk")

        q = self.q
        q_formatted = "%" + q.replace(" ", "%") + "%"

        q_object = Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted)

        if self.request.user.is_authenticated:
            qs = qs.filter(q_object)
        else:
            qs = qs.filter(public=True).filter(q_object)

        return qs[0 : self.limit_choices]


class ArchiveSelectAutocomplete(autocomplete.AlightQuerySetView):
    model = Archive
    limit_choices = 10

    def get_result_label(self, result: Archive) -> str:
        return format_html(
            '<div class="archive-complete-container"><div class="archive-complete-title">{}</div><img src="{}"></div>',
            result.title,
            result.thumbnail.url,
        )

    def get_queryset(self) -> QuerySet:
        qs = Archive.objects.all().order_by("pk")

        q = self.q
        q_formatted = "%" + q.replace(" ", "%") + "%"

        q_object = Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted)

        if self.request.user.is_authenticated:
            qs = qs.filter(q_object)
        else:
            qs = qs.filter(public=True).filter(q_object)

        return qs[0 : self.limit_choices]


class ArchiveGroupSelectAutocomplete(autocomplete.AlightQuerySetView):
    model = ArchiveGroup
    limit_choices = 100

    def create_object(self, text):
        archive_group_position = ArchiveGroup.objects.all().aggregate(Max("position", default=1))["position__max"]
        return ArchiveGroup.objects.get_or_create(
            title=text, defaults={"position": archive_group_position + 1}
        )[0]

    def get_result_label(self, result: ArchiveGroup) -> str:
        return "({}) ({})".format(result.pk, result.title)

    def get_queryset(self) -> QuerySet:
        qs = ArchiveGroup.objects.all().order_by("position")
        if self.request.GET.get("include_dynamic") != "1":
            qs = qs.filter(group_type=ArchiveGroup.GroupType.STATIC)

        q = self.q
        q_formatted = "%" + q.replace(" ", "%") + "%"
        if self.request.user.is_authenticated:
            qs = qs.filter(Q(title__ss=q_formatted))
        else:
            qs = qs.filter(public=True).filter(Q(title__ss=q_formatted))

        return qs[0 : self.limit_choices]


class WantedGallerySelectAutocomplete(autocomplete.AlightQuerySetView):
    model = WantedGallery
    limit_choices = 10

    def get_result_label(self, result: WantedGallery) -> str:
        label = result.title or result.title_jpn or ""
        return "({}) ({})".format(result.pk, label)

    def get_queryset(self) -> QuerySet:
        qs = WantedGallery.objects.all().order_by("pk")

        q = (self.q or "").strip()
        if q:
            q_formatted = "%" + q.replace(" ", "%") + "%"
            q_object = (
                Q(title__ss=q_formatted)
                | Q(title_jpn__ss=q_formatted)
                | Q(search_title__ss=q_formatted)
                | Q(unwanted_title__ss=q_formatted)
            )
            m = re.search(r"(\d+)", q)
            if m:
                q_object |= Q(pk=int(m.group(1)))

            if self.request.user.is_authenticated:
                qs = qs.filter(q_object)
            else:
                qs = qs.filter(public=True).filter(q_object)
        else:
            if not self.request.user.is_authenticated:
                qs = qs.filter(public=True)

        return qs[0 : self.limit_choices]



class ArchiveFieldJSONAutocompleteMixin(GalleryFieldJSONAutocompleteMixin):
    """JSON (Select2 format) version of the archive field autocompletes, for the admin widgets. Drops empty values."""

    def get_results(self: _FieldAutocompleteProtocol, context: dict[str, Any]) -> list[dict[str, str]]:
        return [result for result in GalleryFieldJSONAutocompleteMixin.get_results(self, context) if result["id"]]


class SourceJSONAutocomplete(ArchiveFieldJSONAutocompleteMixin, SourceAutocomplete):
    pass


class ReasonJSONAutocomplete(ArchiveFieldJSONAutocompleteMixin, ReasonAutocomplete):
    pass


class ProviderJSONAutocomplete(ArchiveFieldJSONAutocompleteMixin, ProviderAutocomplete):
    pass


class CategoryJSONAutocomplete(ArchiveFieldJSONAutocompleteMixin, CategoryAutocomplete):
    pass


class ArchiveManageEntryMarkReasonJSONAutocomplete(
    ArchiveFieldJSONAutocompleteMixin, ArchiveManageEntryMarkReasonAutocomplete
):
    def choices_for_request(self) -> "Iterable[str | None]":
        # Marks are only shown to staff and users that can view them.
        user = self.request.user
        if not (user.is_staff or user.has_perm("viewer.view_marks")):
            return []
        return super().choices_for_request()
