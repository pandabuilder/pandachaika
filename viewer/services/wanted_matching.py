"""Matching galleries against WantedGallery rules.

A rule is checked from two directions:

- gallery -> rules: a new or updated gallery (a crawled ``GalleryData`` or a ``Gallery`` row) against many rules.
  ``filter_wanted_for_gallery`` filters the rules in the database, then ``accepts`` checks the tag rules and the match
  expression of each candidate.
- rule -> galleries: one rule against the galleries already in the database (``galleries_matching_wanted``).
  ``filter_galleries_for_wanted`` filters the galleries in the database, then the same ``accepts`` decides.

``accepts`` is shared, so the tag rules can't drift. The two database filters can't be shared since they filter
different tables: they must keep the same meaning, criterion by criterion. A gallery value that is missing (no
category, no file count, no posted date, no provider) doesn't reject a rule on that criterion; the title is missing
only when both titles are empty:

==================  ==========================================================================================
Criterion           A gallery passes when
==================  ==========================================================================================
search_title        any non-empty title matches it (LIKE with spaces as wildcards, or regex / iregex)
unwanted_title      no non-empty title matches it
category            the rule has none, the gallery has none, or they're equal (case-insensitive)
categories          the rule has none, the gallery has none, or the gallery's category is one of them
page counts         a bound is 0, the gallery has no file count, or the file count is within the bound
wanted_providers    the rule has none, the gallery has no provider, or the gallery's provider is one of them
unwanted_providers  the gallery's provider isn't one of them
wait_for_time       the rule has none, the gallery has no posted date, or it was posted at least that long ago
wanted tags         (``accepts``) the gallery has every wanted tag, except that the tags of the
                    ``wanted_tags_accept_if_none_scope`` scope may be missing when the gallery has no tag in that
                    scope; with ``wanted_tags_exclusive_scope``, the gallery can't have more than one tag in a scope
                    of the wanted tags it has (only ``exclusive_scope_name``, when set)
unwanted tags       (``accepts``) the gallery has none of them
match_expression    (``accepts``) the Elasticsearch expression matches the gallery
==================  ==========================================================================================
"""

import typing
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property

import django.utils.timezone as django_tz
from django.db.models import CharField, Exists, F, OuterRef, Q, QuerySet, Value
from django.db.models.functions import Concat, Replace

if typing.TYPE_CHECKING:
    from core.base.types import GalleryData
    from viewer.models import Gallery, WantedGallery

# Gallery titles are annotated on the WantedGallery queryset under these names, to compare them with its columns.
_TITLE_ALIASES = ("g_title", "g_title_jpn")


@dataclass(frozen=True)
class GalleryMatchFields:
    """The gallery values that the rules are filtered on in the database."""

    title: str | None = None
    title_jpn: str | None = None
    category: str | None = None
    filecount: int | None = None
    provider: str | None = None
    posted: datetime | None = None

    @classmethod
    def from_gallery(cls, gallery: "Gallery") -> "GalleryMatchFields":
        return cls(
            title=gallery.title,
            title_jpn=gallery.title_jpn,
            category=gallery.category,
            filecount=gallery.filecount,
            provider=gallery.provider,
            posted=gallery.posted,
        )

    @classmethod
    def from_gallery_data(cls, gallery_data: "GalleryData", provider: str | None = None) -> "GalleryMatchFields":
        return cls(
            title=gallery_data.title,
            title_jpn=gallery_data.title_jpn,
            category=gallery_data.category,
            filecount=gallery_data.filecount,
            provider=provider if provider is not None else gallery_data.provider,
            posted=gallery_data.posted,
        )


class GalleryTags:
    """A gallery's tags as "scope:name" strings, with the lookups the tag rules need."""

    def __init__(self, tags: Iterable[str] | None) -> None:
        self.tags: list[str] = list(tags or [])
        self.tag_set: set[str] = set(self.tags)

    @cached_property
    def scopes(self) -> list[str]:
        # One entry per tag, so a scope used by several tags appears several times.
        return [x.split(":", maxsplit=1)[0] for x in self.tags if len(x) > 1]


@dataclass(frozen=True)
class WantedTagRules:
    """A rule's tag criteria, loaded once to check many galleries."""

    wanted_tags: frozenset[str]
    unwanted_tags: frozenset[str]
    accept_if_none_scope: str = ""
    exclusive_scope: bool = False
    exclusive_scope_name: str = ""

    @classmethod
    def of(cls, wanted: "WantedGallery") -> "WantedTagRules":
        return cls(
            wanted_tags=frozenset(str(x) for x in wanted.wanted_tags.all()),
            unwanted_tags=frozenset(str(x) for x in wanted.unwanted_tags.all()),
            accept_if_none_scope=wanted.wanted_tags_accept_if_none_scope or "",
            exclusive_scope=bool(wanted.wanted_tags_exclusive_scope),
            exclusive_scope_name=wanted.exclusive_scope_name or "",
        )

    def is_optional(self, tag: str) -> bool:
        """Whether the tag can be missing when the gallery has no tag in its scope."""
        return bool(self.accept_if_none_scope) and tag.startswith(self.accept_if_none_scope + ":")

    def accepts(self, gallery_tags: GalleryTags) -> bool:
        if self.wanted_tags:
            missing_tags = self.wanted_tags - gallery_tags.tag_set
            if missing_tags:
                if not all(self.is_optional(x) for x in missing_tags):
                    return False
                if any(self.is_optional(x) for x in gallery_tags.tags):
                    return False
            if self.exclusive_scope and self._repeats_a_wanted_scope(gallery_tags):
                return False

        return self.unwanted_tags.isdisjoint(gallery_tags.tag_set)

    def _repeats_a_wanted_scope(self, gallery_tags: GalleryTags) -> bool:
        found_scopes = {x.split(":", maxsplit=1)[0] for x in self.wanted_tags & gallery_tags.tag_set if len(x) > 1}
        if self.exclusive_scope_name:
            found_scopes &= {self.exclusive_scope_name}
        scope_count: dict[str, int] = defaultdict(int)
        for scope_name in gallery_tags.scopes:
            if scope_name in found_scopes:
                scope_count[scope_name] += 1
        return any(count > 1 for count in scope_count.values())


class WantedMatchingService:
    """Decides which WantedGallery rules a gallery satisfies, in both directions."""

    # gallery -> rules

    @classmethod
    def filter_wanted_for_gallery(
        cls, wanted_filters: "QuerySet[WantedGallery]", fields: GalleryMatchFields
    ) -> "QuerySet[WantedGallery]":
        """Database stage: the rules whose title, category, page count, provider and wait criteria the gallery passes.

        The result prefetches the tags that ``accepts`` needs.
        """
        titles = [(alias, value) for alias, value in zip(_TITLE_ALIASES, (fields.title, fields.title_jpn)) if value]

        if titles:
            search_like, search_regex, search_iregex = Q(), Q(), Q()
            unwanted_like, unwanted_regex, unwanted_iregex = Q(), Q(), Q()
            for alias, value in titles:
                wanted_filters = wanted_filters.annotate(**{alias: Value(value, output_field=CharField())})
                search_like |= Q(**{f"{alias}__ss": cls._like_pattern("search_title")})
                search_regex |= Q(**{f"{alias}__regex": F("search_title")})
                search_iregex |= Q(**{f"{alias}__iregex": F("search_title")})
                unwanted_like &= ~Q(**{f"{alias}__ss": cls._like_pattern("unwanted_title")})
                unwanted_regex &= ~Q(**{f"{alias}__regex": F("unwanted_title")})
                unwanted_iregex &= ~Q(**{f"{alias}__iregex": F("unwanted_title")})

            wanted_filters = wanted_filters.filter(
                Q(search_title__isnull=True)
                | Q(search_title="")
                | Q(Q(regexp_search_title=False), search_like)
                | Q(Q(regexp_search_title=True, regexp_search_title_icase=False), search_regex)
                | Q(Q(regexp_search_title=True, regexp_search_title_icase=True), search_iregex)
            ).filter(
                Q(unwanted_title__isnull=True)
                | Q(unwanted_title="")
                | Q(Q(regexp_unwanted_title=False), unwanted_like)
                | Q(Q(regexp_unwanted_title=True, regexp_unwanted_title_icase=False), unwanted_regex)
                | Q(Q(regexp_unwanted_title=True, regexp_unwanted_title_icase=True), unwanted_iregex)
            )
        else:
            # Without a title, nothing can match a search title, and nothing can be an unwanted title.
            wanted_filters = wanted_filters.filter(Q(search_title__isnull=True) | Q(search_title=""))

        if fields.category:
            wanted_filters = wanted_filters.filter(
                Q(category__isnull=True) | Q(category="") | Q(category__iexact=fields.category)
            )
            wanted_filters = wanted_filters.filter(Q(categories=None) | Q(categories__name=fields.category))

        if fields.filecount:
            wanted_filters = wanted_filters.filter(
                Q(wanted_page_count_upper=0) | Q(wanted_page_count_upper__gte=fields.filecount)
            )
            wanted_filters = wanted_filters.filter(
                Q(wanted_page_count_lower=0) | Q(wanted_page_count_lower__lte=fields.filecount)
            )

        if fields.provider:
            wanted_filters = wanted_filters.filter(
                Q(wanted_providers=None) | Q(wanted_providers__slug=fields.provider)
            )
            wanted_filters = wanted_filters.filter(
                Q(unwanted_providers=None) | ~Q(unwanted_providers__slug=fields.provider)
            )

        if fields.posted:
            wanted_filters = wanted_filters.filter(
                Q(wait_for_time__isnull=True) | Q(wait_for_time__lte=django_tz.now() - fields.posted)
            )

        return wanted_filters.distinct().prefetch_related("wanted_tags", "unwanted_tags")

    @classmethod
    def accepts(
        cls,
        wanted: "WantedGallery",
        gallery_tags: GalleryTags,
        gallery: "Gallery | GalleryData",
        tag_rules: WantedTagRules | None = None,
    ) -> bool:
        """Python stage, for a rule that passed the database stage: tag rules, then the match expression."""
        if tag_rules is None:
            tag_rules = WantedTagRules.of(wanted)
        if not tag_rules.accepts(gallery_tags):
            return False
        if wanted.match_expression and not wanted.evaluate_match_expression(gallery):
            return False
        return True

    @classmethod
    def wanted_matching_gallery(
        cls,
        gallery: "Gallery",
        wanted_filters: "QuerySet[WantedGallery] | None" = None,
        skip_already_found: bool = True,
    ) -> "list[WantedGallery]":
        """The rules (from wanted_filters, default all) that the gallery satisfies."""
        from viewer.models import WantedGallery

        if wanted_filters is None:
            wanted_filters = WantedGallery.objects.all()

        if skip_already_found:
            wanted_filters = wanted_filters.filter(~Q(foundgallery__gallery=gallery))

        candidates = list(cls.filter_wanted_for_gallery(wanted_filters, GalleryMatchFields.from_gallery(gallery)))
        if not candidates:
            return []

        gallery_tags = GalleryTags(gallery.tag_list())
        return [wanted for wanted in candidates if cls.accepts(wanted, gallery_tags, gallery)]

    # rule -> galleries

    @classmethod
    def filter_galleries_for_wanted(
        cls, galleries: "QuerySet[Gallery]", wanted: "WantedGallery", tag_rules: WantedTagRules
    ) -> "QuerySet[Gallery]":
        """Database stage: the galleries that pass the rule's title, category, page count, provider and wait criteria.

        Also narrows by tags (required wanted tags present, no unwanted tag), but ``accepts`` still decides on them.
        """
        from viewer.models import Gallery

        if wanted.search_title:
            galleries = galleries.filter(
                cls._title_matches("title", wanted.search_title, wanted.regexp_search_title,
                                   wanted.regexp_search_title_icase)
                | cls._title_matches("title_jpn", wanted.search_title, wanted.regexp_search_title,
                                     wanted.regexp_search_title_icase)
            )

        if wanted.unwanted_title:
            galleries = galleries.exclude(
                cls._title_matches("title", wanted.unwanted_title, wanted.regexp_unwanted_title,
                                   wanted.regexp_unwanted_title_icase)
                | cls._title_matches("title_jpn", wanted.unwanted_title, wanted.regexp_unwanted_title,
                                     wanted.regexp_unwanted_title_icase)
            )

        no_category = Q(category__isnull=True) | Q(category="")

        if wanted.category:
            galleries = galleries.filter(Q(category__iexact=wanted.category) | no_category)

        category_names = list(wanted.categories.values_list("name", flat=True))
        if category_names:
            galleries = galleries.filter(Q(category__in=category_names) | no_category)

        no_filecount = Q(filecount__isnull=True) | Q(filecount=0)

        if wanted.wanted_page_count_upper:
            galleries = galleries.filter(Q(filecount__lte=wanted.wanted_page_count_upper) | no_filecount)

        if wanted.wanted_page_count_lower:
            galleries = galleries.filter(Q(filecount__gte=wanted.wanted_page_count_lower) | no_filecount)

        wanted_providers = list(wanted.wanted_providers.values_list("slug", flat=True))
        if wanted_providers:
            galleries = galleries.filter(
                Q(provider__in=wanted_providers) | Q(provider__isnull=True) | Q(provider="")
            )

        unwanted_providers = list(wanted.unwanted_providers.values_list("slug", flat=True))
        if unwanted_providers:
            galleries = galleries.exclude(provider__in=unwanted_providers)

        if wanted.wait_for_time:
            galleries = galleries.filter(
                Q(posted__isnull=True) | Q(posted__lte=django_tz.now() - wanted.wait_for_time)
            )

        through: typing.Any = Gallery.tags.through
        for wanted_tag in wanted.wanted_tags.all():
            if tag_rules.is_optional(str(wanted_tag)):
                continue
            galleries = galleries.filter(
                Exists(through.objects.filter(gallery_id=OuterRef("pk"), tag_id=wanted_tag.pk))
            )

        if tag_rules.unwanted_tags:
            galleries = galleries.exclude(
                Exists(
                    through.objects.filter(
                        gallery_id=OuterRef("pk"), tag_id__in=wanted.unwanted_tags.values_list("pk", flat=True)
                    )
                )
            )

        return galleries

    @classmethod
    def galleries_matching_wanted(cls, wanted: "WantedGallery", provider_filter: str = "") -> "list[Gallery]":
        """The usable galleries in the database that satisfy the rule and weren't already found for it."""
        from viewer.models import Gallery

        galleries: "QuerySet[Gallery]" = Gallery.objects.eligible_for_use().filter(
            ~Q(foundgallery__wanted_gallery=wanted)
        )

        if provider_filter:
            galleries = galleries.filter(provider=provider_filter)

        tag_rules = WantedTagRules.of(wanted)
        galleries = cls.filter_galleries_for_wanted(galleries, wanted, tag_rules)

        return [
            gallery
            for gallery in galleries.prefetch_related("tags")
            if cls.accepts(wanted, GalleryTags(gallery.tag_list()), gallery, tag_rules=tag_rules)
        ]

    # helpers

    @staticmethod
    def _like_pattern(field_name: str) -> Concat:
        """The LIKE pattern of a rule's title column: spaces match anything, and so do both ends."""
        return Concat(Value("%"), Replace(F(field_name), Value(" "), Value("%")), Value("%"))

    @staticmethod
    def _title_matches(field_name: str, pattern: str, regexp: bool, icase: bool) -> Q:
        """A non-empty gallery title column matching the rule's pattern, as ``_like_pattern`` or a regex."""
        if regexp:
            lookup, value = ("iregex" if icase else "regex"), pattern
        else:
            lookup, value = "ss", "%" + pattern.replace(" ", "%") + "%"
        return (
            Q(**{f"{field_name}__{lookup}": value})
            & Q(**{f"{field_name}__isnull": False})
            & ~Q(**{field_name: ""})
        )
