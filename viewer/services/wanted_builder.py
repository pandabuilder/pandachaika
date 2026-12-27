"""Interactive Wanted Gallery Builder service.

Helps users explore their existing Archive collection and Gallery catalog,
identify unwatched favorites and avoid candidates, check overlap with existing
WantedGallery rules and Global Ban Filters, preview live rule impact, and
compile/create one or more WantedGallery records.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import re
from typing import Any

from django.conf import settings
from django.db import DataError, transaction
from django.db.models import Avg, Count, Exists, F, Max, Min, OuterRef, Q, QuerySet
from django.urls import reverse
from django.utils.dateparse import parse_date, parse_datetime, parse_duration
import django.utils.timezone as django_tz

from viewer.models import (
    Archive,
    ArchiveGroup,
    ArchiveTag,
    Category,
    Gallery,
    Provider,
    Tag,
    WantedGallery,
)
from viewer.services.archive_groups import resolve_group_archives
from viewer.services.ban_rules import active_ban_rules
from viewer.services.bookmarks import filter_favorite_archives
from viewer.services.rule_preview import (
    BROAD_MATCH_COUNT_THRESHOLD,
    BROAD_MATCH_SHARE_THRESHOLD,
    BROAD_SHARE_MIN_COUNT,
    _evaluate_es_query_string,
)
from viewer.services.wanted_tag_remap import format_tag, normalize_tag_string
from viewer.utils.actions import event_log
from workers import client

logger = logging.getLogger(__name__)

VALID_SCOPES = frozenset({"archives", "galleries", "missing"})
VALID_STRATEGIES = frozenset({"single", "split_by_artist", "split_by_group", "or_expression"})
VALID_SAMPLE_FILTERS = frozenset({"all", "owned", "missing"})
VALID_FACETS = frozenset({"artists", "groups", "languages", "tags", "uploaders"})

DEFAULT_FACET_LIMIT = 15
MAX_FACET_LIMIT = 40
DEFAULT_SAMPLE_LIMIT = 18
MAX_SAMPLE_LIMIT = 36
MAX_OVERLAP_RESULTS = 12
MAX_BATCH_RULES = 50


def _dedupe_str_list(values: Any) -> list[str]:
    if values is None or values == "":
        return []
    if isinstance(values, str):
        raw = [line.strip() for line in values.splitlines() if line.strip()]
    elif isinstance(values, (list, tuple, set)):
        raw = [str(v).strip() for v in values if v is not None and str(v).strip()]
    else:
        text = str(values).strip()
        raw = [text] if text else []
    seen: dict[str, None] = {}
    for item in raw:
        seen.setdefault(item, None)
    return list(seen.keys())


def _normalize_tag_list(values: Any) -> list[str]:
    raw = _dedupe_str_list(values)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        scope, name = normalize_tag_string(item)
        if not name:
            continue
        formatted = format_tag(scope, name)
        if formatted not in seen:
            seen.add(formatted)
            out.append(formatted)
    return out


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _as_nonneg_int(value: Any, field_name: str) -> int:
    if value in (None, ""):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer.") from exc
    if parsed < 0:
        raise ValueError(f"{field_name} cannot be negative.")
    return parsed


def _as_optional_float(value: Any, field_name: str) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a number.") from exc


def _as_optional_int(value: Any, field_name: str) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer.") from exc


def _parse_wait_for_time(value: Any) -> timedelta | None:
    if value in (None, ""):
        return None
    if isinstance(value, timedelta):
        return value
    text = str(value).strip()
    if not text:
        return None
    # Allow friendly shortcuts like "6h", "1d", "3d", "7d", "30m"
    short_match = re.fullmatch(r"(\d+)\s*([dhms])", text.lower())
    if short_match:
        amount = int(short_match.group(1))
        unit = short_match.group(2)
        if unit == "d":
            return timedelta(days=amount)
        if unit == "h":
            return timedelta(hours=amount)
        if unit == "m":
            return timedelta(minutes=amount)
        return timedelta(seconds=amount)
    parsed = parse_duration(text)
    if parsed is None:
        raise ValueError(
            f"Invalid wait_for_time '{text}' (use e.g. '1d', '12h', '1 00:00:00', or '02:30:00')."
        )
    if parsed < timedelta(0):
        raise ValueError("wait_for_time cannot be negative.")
    return parsed


def _parse_release_date(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    dt = parse_datetime(text)
    if dt is not None:
        if django_tz.is_naive(dt):
            dt = django_tz.make_aware(dt, django_tz.get_current_timezone())
        return dt
    d = parse_date(text)
    if d is not None:
        return django_tz.make_aware(datetime.combine(d, datetime.min.time()), django_tz.get_current_timezone())
    raise ValueError(f"Invalid release_date '{text}'.")


def _validate_regex(pattern: str, field_name: str) -> None:
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid {field_name} regular expression: {exc}") from exc


def _escape_es_term(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


@dataclass
class TasteSpec:
    scope: str = "archives"
    archive_group_id: int | None = None
    archive_min_rating: float | None = None
    only_favorites: bool = False
    wanted_tags: list[str] = field(default_factory=list)
    unwanted_tags: list[str] = field(default_factory=list)
    wanted_providers: list[str] = field(default_factory=list)
    unwanted_providers: list[str] = field(default_factory=list)
    wanted_categories: list[str] = field(default_factory=list)
    unwanted_categories: list[str] = field(default_factory=list)
    wanted_uploaders: list[str] = field(default_factory=list)
    unwanted_uploaders: list[str] = field(default_factory=list)
    search_title: str = ""
    regexp_search_title: bool = False
    regexp_search_title_icase: bool = False
    unwanted_title: str = ""
    regexp_unwanted_title: bool = False
    regexp_unwanted_title_icase: bool = False
    wanted_page_count_lower: int = 0
    wanted_page_count_upper: int = 0
    wait_for_time: timedelta | None = None
    wait_for_time_raw: str = ""
    wanted_tags_exclusive_scope: bool = False
    exclusive_scope_name: str = ""
    wanted_tags_accept_if_none_scope: str = ""
    custom_match_expression: str = ""
    strategy: str = "single"
    sample_filter: str = "all"
    tag_scope_filter: str = ""
    facet_search: str = ""
    hide_watched_artists: bool = False
    hide_watched_groups: bool = False
    editing_wanted_id: int | None = None
    title: str = ""
    title_jpn: str = ""
    reason: str = "taste-builder"
    book_type: str = ""
    publisher: str = ""
    backlog_url_query: str = ""
    release_date: datetime | None = None
    should_search: bool = True
    keep_searching: bool = True
    notify_when_found: bool = True
    public: bool = False
    restricted_to_links: bool = False
    add_to_archive_group_id: int | None = None

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> TasteSpec:
        scope = str(payload.get("scope") or "archives").strip().lower()
        if scope not in VALID_SCOPES:
            scope = "archives"

        strategy = str(payload.get("strategy") or "single").strip().lower()
        if strategy not in VALID_STRATEGIES:
            strategy = "single"

        sample_filter = str(payload.get("sample_filter") or "all").strip().lower()
        if sample_filter not in VALID_SAMPLE_FILTERS:
            sample_filter = "all"

        search_title = str(payload.get("search_title") or "").strip()
        regexp_search_title = _as_bool(payload.get("regexp_search_title"), False)
        regexp_search_title_icase = _as_bool(payload.get("regexp_search_title_icase"), False)
        unwanted_title = str(payload.get("unwanted_title") or "").strip()
        regexp_unwanted_title = _as_bool(payload.get("regexp_unwanted_title"), False)
        regexp_unwanted_title_icase = _as_bool(payload.get("regexp_unwanted_title_icase"), False)

        if search_title and regexp_search_title:
            _validate_regex(search_title, "search_title")
        if unwanted_title and regexp_unwanted_title:
            _validate_regex(unwanted_title, "unwanted_title")

        lower = _as_nonneg_int(payload.get("wanted_page_count_lower"), "wanted_page_count_lower")
        upper = _as_nonneg_int(payload.get("wanted_page_count_upper"), "wanted_page_count_upper")
        if lower and upper and lower > upper:
            raise ValueError(f"Min page count ({lower}) cannot exceed max page count ({upper}).")

        wait_raw = str(payload.get("wait_for_time") or "").strip()
        wait_td = _parse_wait_for_time(wait_raw)
        release_dt = _parse_release_date(payload.get("release_date"))

        return cls(
            scope=scope,
            archive_group_id=_as_optional_int(payload.get("archive_group_id"), "archive_group_id"),
            archive_min_rating=_as_optional_float(payload.get("archive_min_rating"), "archive_min_rating"),
            only_favorites=_as_bool(payload.get("only_favorites"), False),
            wanted_tags=_normalize_tag_list(payload.get("wanted_tags")),
            unwanted_tags=_normalize_tag_list(payload.get("unwanted_tags")),
            wanted_providers=_dedupe_str_list(payload.get("wanted_providers")),
            unwanted_providers=_dedupe_str_list(payload.get("unwanted_providers")),
            wanted_categories=_dedupe_str_list(payload.get("wanted_categories") or payload.get("categories")),
            unwanted_categories=_dedupe_str_list(payload.get("unwanted_categories")),
            wanted_uploaders=_dedupe_str_list(payload.get("wanted_uploaders")),
            unwanted_uploaders=_dedupe_str_list(payload.get("unwanted_uploaders")),
            search_title=search_title,
            regexp_search_title=regexp_search_title,
            regexp_search_title_icase=regexp_search_title_icase,
            unwanted_title=unwanted_title,
            regexp_unwanted_title=regexp_unwanted_title,
            regexp_unwanted_title_icase=regexp_unwanted_title_icase,
            wanted_page_count_lower=lower,
            wanted_page_count_upper=upper,
            wait_for_time=wait_td,
            wait_for_time_raw=wait_raw,
            wanted_tags_exclusive_scope=_as_bool(payload.get("wanted_tags_exclusive_scope"), False),
            exclusive_scope_name=str(payload.get("exclusive_scope_name") or "").strip(),
            wanted_tags_accept_if_none_scope=str(payload.get("wanted_tags_accept_if_none_scope") or "").strip(),
            custom_match_expression=str(
                payload.get("custom_match_expression")
                if "custom_match_expression" in payload
                else (payload.get("match_expression") or "")
            ).strip(),
            strategy=strategy,
            sample_filter=sample_filter,
            tag_scope_filter=str(payload.get("tag_scope_filter") or "").strip(),
            facet_search=str(payload.get("facet_search") or "").strip(),
            hide_watched_artists=_as_bool(payload.get("hide_watched_artists"), False),
            hide_watched_groups=_as_bool(payload.get("hide_watched_groups"), False),
            editing_wanted_id=_as_optional_int(payload.get("editing_wanted_id"), "editing_wanted_id"),
            title=str(payload.get("title") or "").strip(),
            title_jpn=str(payload.get("title_jpn") or "").strip(),
            reason=str(payload.get("reason") if payload.get("reason") is not None else "taste-builder").strip(),
            book_type=str(payload.get("book_type") or "").strip(),
            publisher=str(payload.get("publisher") or "").strip(),
            backlog_url_query=str(payload.get("backlog_url_query") or "").strip(),
            release_date=release_dt,
            should_search=_as_bool(payload.get("should_search"), True),
            keep_searching=_as_bool(payload.get("keep_searching"), True),
            notify_when_found=_as_bool(payload.get("notify_when_found"), True),
            public=_as_bool(payload.get("public"), False),
            restricted_to_links=_as_bool(payload.get("restricted_to_links"), False),
            add_to_archive_group_id=_as_optional_int(
                payload.get("add_to_archive_group_id") or payload.get("add_to_archive_group"),
                "add_to_archive_group_id",
            ),
        )

    @property
    def artist_tags(self) -> list[str]:
        return [t for t in self.wanted_tags if t.startswith("artist:")]

    @property
    def group_tags(self) -> list[str]:
        return [t for t in self.wanted_tags if t.startswith("group:")]

    @property
    def language_tags(self) -> list[str]:
        return [t for t in self.wanted_tags if t.startswith("language:")]

    @property
    def effective_split_tags(self) -> list[str]:
        if self.strategy == "split_by_artist" and len(self.artist_tags) >= 2:
            return self.artist_tags
        if self.strategy == "split_by_group" and len(self.group_tags) >= 2:
            return self.group_tags
        if self.strategy == "or_expression":
            if len(self.artist_tags) >= 2:
                return self.artist_tags
            if len(self.group_tags) >= 2:
                return self.group_tags
        return []

    def has_narrowing_criteria(self) -> bool:
        return bool(
            self.wanted_tags
            or self.unwanted_tags
            or self.wanted_providers
            or self.unwanted_providers
            or self.wanted_categories
            or self.unwanted_categories
            or self.wanted_uploaders
            or self.unwanted_uploaders
            or self.search_title
            or self.unwanted_title
            or self.wanted_page_count_lower
            or self.wanted_page_count_upper
            or self.wait_for_time
            or self.custom_match_expression
        )


def _resolve_tags_map(tag_strings: list[str]) -> tuple[dict[str, Tag], list[str]]:
    if not tag_strings:
        return {}, []
    pairs = [normalize_tag_string(raw) for raw in tag_strings]
    q = Q()
    for scope, name in pairs:
        q |= Q(scope=scope, name=name)
    by_pair = {(t.scope, t.name): t for t in Tag.objects.filter(q).only("pk", "scope", "name")}
    resolved: dict[str, Tag] = {}
    missing: list[str] = []
    for raw in tag_strings:
        pair = normalize_tag_string(raw)
        formatted = format_tag(*pair)
        tag_obj = by_pair.get(pair)
        if tag_obj is not None:
            resolved[formatted] = tag_obj
        else:
            missing.append(formatted)
    return resolved, missing


def _title_q(field_name: str, pattern: str, regexp: bool, icase: bool) -> Q:
    if regexp:
        lookup, value = ("iregex" if icase else "regex"), pattern
    else:
        lookup, value = "ss", "%" + pattern.replace(" ", "%") + "%"
    return Q(**{f"{field_name}__{lookup}": value, f"{field_name}__isnull": False}) & ~Q(**{field_name: ""})


def _apply_tag_rules_to_gallery_qs(
    qs: QuerySet[Gallery],
    spec: TasteSpec,
    wanted_tag_map: dict[str, Tag],
    unwanted_tag_map: dict[str, Tag],
    missing_wanted: list[str],
    *,
    or_group_tags: list[str] | None = None,
) -> QuerySet[Gallery]:
    through: Any = Gallery.tags.through
    or_set = set(or_group_tags or [])
    accept_scope = spec.wanted_tags_accept_if_none_scope

    # Check if any non-optional required tag doesn't exist in DB at all.
    non_or_missing = [t for t in missing_wanted if t not in or_set]
    if non_or_missing:
        if not accept_scope or any(not t.startswith(accept_scope + ":") for t in non_or_missing):
            return qs.none()

    # OR group (when multiple artists/groups are being split or OR-matched)
    if or_set:
        or_pks = [wanted_tag_map[t].pk for t in or_set if t in wanted_tag_map]
        if not or_pks:
            return qs.none()
        qs = qs.filter(Exists(through.objects.filter(gallery_id=OuterRef("pk"), tag_id__in=or_pks)))

    remaining_wanted = [wanted_tag_map[t] for t in spec.wanted_tags if t not in or_set and t in wanted_tag_map]
    required_tags = [t for t in remaining_wanted if not accept_scope or t.scope != accept_scope]
    optional_scope_tags = [t for t in remaining_wanted if accept_scope and t.scope == accept_scope]
    has_missing_optional = bool(
        accept_scope and any(t.startswith(accept_scope + ":") for t in non_or_missing)
    )

    for req_tag in required_tags:
        qs = qs.filter(Exists(through.objects.filter(gallery_id=OuterRef("pk"), tag_id=req_tag.pk)))

    if accept_scope and (optional_scope_tags or has_missing_optional):
        no_tag_in_scope = ~Exists(through.objects.filter(gallery_id=OuterRef("pk"), tag__scope=accept_scope))
        if has_missing_optional:
            qs = qs.filter(no_tag_in_scope)
        else:
            has_all_optional = Q()
            for opt_tag in optional_scope_tags:
                has_all_optional &= Q(Exists(through.objects.filter(gallery_id=OuterRef("pk"), tag_id=opt_tag.pk)))
            qs = qs.filter(has_all_optional | no_tag_in_scope)

    if spec.wanted_tags_exclusive_scope and (remaining_wanted or or_set):
        all_resolved_wanted = list(wanted_tag_map.values())
        wanted_scopes = {
            (t.scope if t.scope else t.name)
            for t in all_resolved_wanted
            if len(str(t)) > 1
        }
        if spec.exclusive_scope_name:
            scopes_to_check = {spec.exclusive_scope_name} if spec.exclusive_scope_name in wanted_scopes else set()
        else:
            scopes_to_check = wanted_scopes
        for scope_name in sorted(scopes_to_check):
            wanted_in_scope_ids = [
                t.pk for t in all_resolved_wanted if (t.scope if t.scope else t.name) == scope_name
            ]
            has_wanted_in_scope = Exists(
                through.objects.filter(gallery_id=OuterRef("pk"), tag_id__in=wanted_in_scope_ids)
            )
            multiple_in_scope = Exists(
                through.objects.filter(
                    Q(tag__scope=scope_name) | Q(tag__scope="", tag__name=scope_name),
                    gallery_id=OuterRef("pk"),
                )
                .values("gallery_id")
                .annotate(tag_cnt=Count("tag_id"))
                .filter(tag_cnt__gt=1)
            )
            qs = qs.filter(~has_wanted_in_scope | ~multiple_in_scope)

    if unwanted_tag_map:
        unwanted_pks = [t.pk for t in unwanted_tag_map.values()]
        qs = qs.filter(~Exists(through.objects.filter(gallery_id=OuterRef("pk"), tag_id__in=unwanted_pks)))

    return qs


def _apply_taste_to_gallery_qs(
    qs: QuerySet[Gallery],
    spec: TasteSpec,
    wanted_tag_map: dict[str, Tag],
    unwanted_tag_map: dict[str, Tag],
    missing_wanted: list[str],
    *,
    or_group_tags: list[str] | None = None,
) -> QuerySet[Gallery]:
    if spec.search_title:
        qs = qs.filter(
            _title_q("title", spec.search_title, spec.regexp_search_title, spec.regexp_search_title_icase)
            | _title_q("title_jpn", spec.search_title, spec.regexp_search_title, spec.regexp_search_title_icase)
        )
    if spec.unwanted_title:
        qs = qs.exclude(
            _title_q("title", spec.unwanted_title, spec.regexp_unwanted_title, spec.regexp_unwanted_title_icase)
            | _title_q("title_jpn", spec.unwanted_title, spec.regexp_unwanted_title, spec.regexp_unwanted_title_icase)
        )
    if spec.wanted_providers:
        qs = qs.filter(provider__in=spec.wanted_providers)
    if spec.unwanted_providers:
        qs = qs.exclude(provider__in=spec.unwanted_providers)
    if spec.wanted_categories:
        qs = qs.filter(category__in=spec.wanted_categories)
    if spec.unwanted_categories:
        qs = qs.exclude(category__in=spec.unwanted_categories)
    if spec.wanted_uploaders:
        qs = qs.filter(uploader__in=spec.wanted_uploaders)
    if spec.unwanted_uploaders:
        qs = qs.exclude(uploader__in=spec.unwanted_uploaders)
    if spec.wanted_page_count_lower:
        qs = qs.filter(filecount__gte=spec.wanted_page_count_lower)
    if spec.wanted_page_count_upper:
        qs = qs.filter(filecount__lte=spec.wanted_page_count_upper)
    if spec.wait_for_time:
        qs = qs.filter(Q(posted__isnull=True) | Q(posted__lte=django_tz.now() - spec.wait_for_time))

    return _apply_tag_rules_to_gallery_qs(
        qs,
        spec,
        wanted_tag_map,
        unwanted_tag_map,
        missing_wanted,
        or_group_tags=or_group_tags,
    )


def _base_archive_qs(
    *,
    user: Any = None,
    archive_group_id: int | None = None,
    min_rating: float | None = None,
    only_favorites: bool = False,
) -> QuerySet[Archive]:
    if archive_group_id is not None:
        group = ArchiveGroup.objects.filter(pk=archive_group_id).first()
        if group is not None:
            qs = resolve_group_archives(
                group,
                authenticated=bool(user and getattr(user, "is_authenticated", False)),
                user=user,
            )
        else:
            qs = Archive.objects.none()
    else:
        qs = Archive.objects.filter(binned=False, file_deleted=False)

    if only_favorites and user is not None and getattr(user, "is_authenticated", False):
        qs = filter_favorite_archives(qs, user)
    if min_rating is not None:
        qs = qs.filter(gallery__rating__gte=min_rating)
    return qs


def _apply_taste_to_archive_qs(
    qs: QuerySet[Archive],
    spec: TasteSpec,
    wanted_tag_map: dict[str, Tag],
    unwanted_tag_map: dict[str, Tag],
    missing_wanted: list[str],
    *,
    or_group_tags: list[str] | None = None,
) -> QuerySet[Archive]:
    if spec.search_title:
        qs = qs.filter(
            _title_q("title", spec.search_title, spec.regexp_search_title, spec.regexp_search_title_icase)
            | _title_q("title_jpn", spec.search_title, spec.regexp_search_title, spec.regexp_search_title_icase)
        )
    if spec.unwanted_title:
        qs = qs.exclude(
            _title_q("title", spec.unwanted_title, spec.regexp_unwanted_title, spec.regexp_unwanted_title_icase)
            | _title_q("title_jpn", spec.unwanted_title, spec.regexp_unwanted_title, spec.regexp_unwanted_title_icase)
        )
    if spec.wanted_providers:
        qs = qs.filter(Q(gallery__provider__in=spec.wanted_providers) | Q(source_type__in=spec.wanted_providers))
    if spec.unwanted_providers:
        qs = qs.exclude(Q(gallery__provider__in=spec.unwanted_providers) | Q(source_type__in=spec.unwanted_providers))
    if spec.wanted_categories:
        qs = qs.filter(gallery__category__in=spec.wanted_categories)
    if spec.unwanted_categories:
        qs = qs.exclude(gallery__category__in=spec.unwanted_categories)
    if spec.wanted_uploaders:
        qs = qs.filter(gallery__uploader__in=spec.wanted_uploaders)
    if spec.unwanted_uploaders:
        qs = qs.exclude(gallery__uploader__in=spec.unwanted_uploaders)
    if spec.wanted_page_count_lower:
        qs = qs.filter(filecount__gte=spec.wanted_page_count_lower)
    if spec.wanted_page_count_upper:
        qs = qs.filter(filecount__lte=spec.wanted_page_count_upper)

    or_set = set(or_group_tags or [])
    accept_scope = spec.wanted_tags_accept_if_none_scope
    non_or_missing = [t for t in missing_wanted if t not in or_set]
    if non_or_missing:
        if not accept_scope or any(not t.startswith(accept_scope + ":") for t in non_or_missing):
            return qs.none()

    if or_set:
        or_pks = [wanted_tag_map[t].pk for t in or_set if t in wanted_tag_map]
        if not or_pks:
            return qs.none()
        qs = qs.filter(Exists(ArchiveTag.objects.filter(archive_id=OuterRef("pk"), tag_id__in=or_pks)))

    remaining_wanted = [wanted_tag_map[t] for t in spec.wanted_tags if t not in or_set and t in wanted_tag_map]
    required_tags = [t for t in remaining_wanted if not accept_scope or t.scope != accept_scope]
    optional_scope_tags = [t for t in remaining_wanted if accept_scope and t.scope == accept_scope]
    has_missing_optional = bool(
        accept_scope and any(t.startswith(accept_scope + ":") for t in non_or_missing)
    )

    for req_tag in required_tags:
        qs = qs.filter(Exists(ArchiveTag.objects.filter(archive_id=OuterRef("pk"), tag_id=req_tag.pk)))

    if accept_scope and (optional_scope_tags or has_missing_optional):
        no_tag_in_scope = ~Exists(ArchiveTag.objects.filter(archive_id=OuterRef("pk"), tag__scope=accept_scope))
        if has_missing_optional:
            qs = qs.filter(no_tag_in_scope)
        else:
            has_all_optional = Q()
            for opt_tag in optional_scope_tags:
                has_all_optional &= Q(Exists(ArchiveTag.objects.filter(archive_id=OuterRef("pk"), tag_id=opt_tag.pk)))
            qs = qs.filter(has_all_optional | no_tag_in_scope)

    if unwanted_tag_map:
        unwanted_pks = [t.pk for t in unwanted_tag_map.values()]
        qs = qs.filter(~Exists(ArchiveTag.objects.filter(archive_id=OuterRef("pk"), tag_id__in=unwanted_pks)))

    return qs


def _compile_es_expression(
    *,
    wanted_uploaders: list[str],
    unwanted_uploaders: list[str],
    unwanted_categories: list[str],
    or_tags: list[str],
    custom_expression: str,
) -> tuple[str, bool]:
    """Build an Elasticsearch query_string expression from non-SQL taste constraints.

    Returns ``(compiled_expression, has_auto_clauses)``.
    """
    positive_clauses: list[str] = []
    negative_clauses: list[str] = []

    if or_tags:
        if len(or_tags) == 1:
            positive_clauses.append(f"tags.full:{_escape_es_term(or_tags[0])}")
        else:
            joined = " OR ".join(f"tags.full:{_escape_es_term(t)}" for t in or_tags)
            positive_clauses.append(f"({joined})")

    if wanted_uploaders:
        if len(wanted_uploaders) == 1:
            positive_clauses.append(f"uploader:{_escape_es_term(wanted_uploaders[0])}")
        else:
            joined = " OR ".join(f"uploader:{_escape_es_term(u)}" for u in wanted_uploaders)
            positive_clauses.append(f"({joined})")

    if unwanted_uploaders:
        if len(unwanted_uploaders) == 1:
            negative_clauses.append(f"NOT uploader:{_escape_es_term(unwanted_uploaders[0])}")
        else:
            joined = " OR ".join(f"uploader:{_escape_es_term(u)}" for u in unwanted_uploaders)
            negative_clauses.append(f"NOT ({joined})")

    if unwanted_categories:
        if len(unwanted_categories) == 1:
            negative_clauses.append(f"NOT category:{_escape_es_term(unwanted_categories[0])}")
        else:
            joined = " OR ".join(f"category:{_escape_es_term(c)}" for c in unwanted_categories)
            negative_clauses.append(f"NOT ({joined})")

    has_auto = bool(positive_clauses or negative_clauses)

    if custom_expression:
        positive_clauses.append(f"({custom_expression})")

    if not positive_clauses and not negative_clauses:
        return "", False

    if not positive_clauses:
        return "*:* AND " + " AND ".join(negative_clauses), has_auto

    return " AND ".join(positive_clauses + negative_clauses), has_auto


def _generate_rule_title(
    *,
    wanted_tags: list[str],
    search_title: str,
    wanted_providers: list[str],
    wanted_categories: list[str],
    wanted_uploaders: list[str],
    or_tags: list[str] | None = None,
) -> str:
    parts: list[str] = []
    primary = list(or_tags or []) + [
        t for t in wanted_tags if t.startswith(("artist:", "group:", "parody:")) and t not in (or_tags or [])
    ]
    languages = [t.split(":", 1)[1] for t in wanted_tags if t.startswith("language:")]
    other_tags = [
        t for t in wanted_tags if t not in primary and not t.startswith("language:")
    ]

    if primary:
        clean_primary = [t.split(":", 1)[1] if ":" in t else t for t in primary[:3]]
        suffix = f" +{len(primary) - 3}" if len(primary) > 3 else ""
        parts.append(" / ".join(clean_primary) + suffix)
    elif search_title:
        parts.append(search_title[:60])
    elif other_tags:
        parts.append(", ".join(other_tags[:3]))
    elif wanted_uploaders:
        parts.append("Uploader: " + ", ".join(wanted_uploaders[:2]))
    elif wanted_categories:
        parts.append(", ".join(wanted_categories[:2]))
    elif wanted_providers:
        parts.append("Provider: " + ", ".join(wanted_providers[:2]))

    if languages:
        parts.append("[" + ", ".join(languages[:2]) + "]")
    elif wanted_categories and primary:
        parts.append("(" + ", ".join(wanted_categories[:2]) + ")")

    if not parts:
        return "Custom Wanted Gallery"
    return " ".join(parts)[:480]


def _describe_rule_summary(
    *,
    wanted_tags: list[str],
    unwanted_tags: list[str],
    wanted_providers: list[str],
    unwanted_providers: list[str],
    wanted_categories: list[str],
    unwanted_categories: list[str],
    wanted_uploaders: list[str],
    unwanted_uploaders: list[str],
    search_title: str,
    regexp_search_title: bool,
    unwanted_title: str,
    regexp_unwanted_title: bool,
    page_lower: int,
    page_upper: int,
    wait_for_time_raw: str,
    exclusive_scope: bool,
    exclusive_scope_name: str,
    accept_if_none_scope: str,
    match_expression: str,
    or_tags: list[str] | None = None,
) -> str:
    parts: list[str] = []
    if or_tags:
        parts.append("any of (" + " OR ".join(or_tags) + ")")
    if wanted_tags:
        parts.append("all of (" + " + ".join(wanted_tags) + ")")
    if unwanted_tags:
        parts.append("avoid tags (" + ", ".join(unwanted_tags) + ")")
    if search_title:
        parts.append(f'title ~ /{search_title}/' if regexp_search_title else f'title "{search_title}"')
    if unwanted_title:
        parts.append(f'title !~ /{unwanted_title}/' if regexp_unwanted_title else f'exclude title "{unwanted_title}"')
    if wanted_categories:
        parts.append("categories: " + ", ".join(wanted_categories))
    if unwanted_categories:
        parts.append("avoid categories: " + ", ".join(unwanted_categories))
    if wanted_providers:
        parts.append("providers: " + ", ".join(wanted_providers))
    if unwanted_providers:
        parts.append("avoid providers: " + ", ".join(unwanted_providers))
    if wanted_uploaders:
        parts.append("uploaders: " + ", ".join(wanted_uploaders))
    if unwanted_uploaders:
        parts.append("avoid uploaders: " + ", ".join(unwanted_uploaders))
    if page_lower or page_upper:
        parts.append(f"pages: {page_lower or 0}–{page_upper or '∞'}")
    if wait_for_time_raw:
        parts.append(f"wait: {wait_for_time_raw}")
    if exclusive_scope:
        parts.append(f"exclusive scope: {exclusive_scope_name or 'all wanted'}")
    if accept_if_none_scope:
        parts.append(f"accept if none in: {accept_if_none_scope}")
    if match_expression and not (wanted_uploaders or unwanted_uploaders or unwanted_categories or or_tags):
        parts.append(f"ES: {match_expression}")
    return " · ".join(parts) if parts else "No filters selected yet"


def _active_watched_counts_for_tags(tag_ids: list[int], *, exclude_wanted_id: int | None = None) -> dict[int, int]:
    if not tag_ids:
        return {}
    through: Any = WantedGallery.wanted_tags.through
    qs = through.objects.filter(
        tag_id__in=tag_ids,
        wantedgallery__in=WantedGallery.objects.filter(Q(should_search=True) | Q(found=False)),
    )
    if exclude_wanted_id is not None:
        qs = qs.exclude(wantedgallery_id=exclude_wanted_id)
    return dict(qs.values("tag_id").annotate(c=Count("wantedgallery_id", distinct=True)).values_list("tag_id", "c"))


def _catalog_and_missing_counts_for_tags(tag_ids: list[int]) -> tuple[dict[int, int], dict[int, int]]:
    if not tag_ids:
        return {}, {}
    through: Any = Gallery.tags.through
    eligible_g = Gallery.objects.eligible_for_use()
    catalog_counts = dict(
        through.objects.filter(tag_id__in=tag_ids, gallery__in=eligible_g)
        .values("tag_id")
        .annotate(c=Count("gallery_id", distinct=True))
        .values_list("tag_id", "c")
    )
    has_archive = Exists(Archive.objects.filter(gallery_id=OuterRef("gallery_id")))
    missing_counts = dict(
        through.objects.filter(tag_id__in=tag_ids, gallery__in=eligible_g)
        .filter(~has_archive)
        .values("tag_id")
        .annotate(c=Count("gallery_id", distinct=True))
        .values_list("tag_id", "c")
    )
    return catalog_counts, missing_counts


def _find_overlapping_wanted_galleries(
    spec: TasteSpec,
    wanted_tag_map: dict[str, Tag],
) -> list[dict[str, Any]]:
    wanted_pks = [t.pk for t in wanted_tag_map.values()]
    if not wanted_pks and not spec.search_title:
        return []

    through: Any = WantedGallery.wanted_tags.through
    cond = Q()
    if wanted_pks:
        cond |= Q(Exists(through.objects.filter(wantedgallery_id=OuterRef("pk"), tag_id__in=wanted_pks)))
    if spec.search_title and not spec.regexp_search_title:
        cond |= Q(search_title__iexact=spec.search_title) | Q(title__icontains=spec.search_title)

    qs = (
        WantedGallery.objects.filter(cond)
        .prefetch_related("wanted_tags", "unwanted_tags", "wanted_providers", "categories")
    )
    if spec.editing_wanted_id is not None:
        qs = qs.exclude(pk=spec.editing_wanted_id)

    candidates = list(qs[:60])
    draft_wanted_set = set(spec.wanted_tags)
    draft_primary = {t for t in draft_wanted_set if t.startswith(("artist:", "group:", "parody:"))}

    scored: list[tuple[int, int, dict[str, Any]]] = []
    for wg in candidates:
        wg_wanted = [str(t) for t in wg.wanted_tags.all()]
        wg_unwanted = [str(t) for t in wg.unwanted_tags.all()]
        wg_wanted_set = set(wg_wanted)
        shared_tags = sorted(draft_wanted_set & wg_wanted_set)
        shared_primary = sorted(draft_primary & wg_wanted_set)
        title_same = bool(
            spec.search_title
            and wg.search_title
            and spec.search_title.lower() == wg.search_title.lower()
        )

        reasons: list[str] = []
        severity = "partial"
        rank = 1

        if (draft_wanted_set and draft_wanted_set == wg_wanted_set) or title_same:
            severity = "exact"
            rank = 3
            if draft_wanted_set and draft_wanted_set == wg_wanted_set:
                reasons.append("Identical wanted tags")
            if title_same:
                reasons.append("Same search title")
        elif shared_primary:
            severity = "high"
            rank = 2
            reasons.append("Shares " + ", ".join(shared_primary[:3]))
        elif shared_tags:
            union_size = len(draft_wanted_set | wg_wanted_set)
            jaccard = (len(shared_tags) / union_size) if union_size else 0.0
            if jaccard >= 0.6:
                severity = "high"
                rank = 2
            reasons.append(f"Shares {len(shared_tags)} tag(s): " + ", ".join(shared_tags[:3]))
        elif spec.search_title and wg.title and spec.search_title.lower() in wg.title.lower():
            reasons.append("Similar title")
        else:
            continue

        is_active = bool(wg.should_search and (not wg.found or wg.keep_searching))
        scored.append(
            (
                rank,
                1 if is_active else 0,
                {
                    "id": wg.pk,
                    "title": wg.title or f"Wanted #{wg.pk}",
                    "url": reverse("viewer:wanted-gallery", args=[wg.pk]),
                    "found": bool(wg.found),
                    "should_search": bool(wg.should_search),
                    "keep_searching": bool(wg.keep_searching),
                    "active": is_active,
                    "severity": severity,
                    "wanted_tags": wg_wanted,
                    "unwanted_tags": wg_unwanted,
                    "wanted_providers": [p.slug for p in wg.wanted_providers.all()],
                    "categories": [c.name for c in wg.categories.all()],
                    "shared_tags": shared_tags,
                    "reasons": reasons,
                },
            )
        )

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]["title"].lower()))
    return [item[2] for item in scored[:MAX_OVERLAP_RESULTS]]


def _build_compiled_rules(
    spec: TasteSpec,
    *,
    watched_tag_strings: set[str],
    es_match_enabled: bool,
) -> dict[str, Any]:
    """Compile the user's TasteSpec into 1 or N concrete WantedGallery definitions."""
    unwanted_cats_for_es = spec.unwanted_categories if not spec.wanted_categories else []
    split_tags = spec.effective_split_tags

    rules: list[dict[str, Any]] = []

    if spec.strategy in ("split_by_artist", "split_by_group") and len(split_tags) >= 2:
        shared_tags = [t for t in spec.wanted_tags if t not in set(split_tags)]
        compiled_es, has_auto_es = _compile_es_expression(
            wanted_uploaders=spec.wanted_uploaders,
            unwanted_uploaders=spec.unwanted_uploaders,
            unwanted_categories=unwanted_cats_for_es,
            or_tags=[],
            custom_expression=spec.custom_match_expression,
        )
        for primary_tag in split_tags[:MAX_BATCH_RULES]:
            rule_wanted = [primary_tag] + shared_tags
            base_title = _generate_rule_title(
                wanted_tags=rule_wanted,
                search_title=spec.search_title,
                wanted_providers=spec.wanted_providers,
                wanted_categories=spec.wanted_categories,
                wanted_uploaders=spec.wanted_uploaders,
            )
            title = f"{spec.title} — {base_title}"[:480] if spec.title else base_title
            rules.append(
                {
                    "primary_tag": primary_tag,
                    "already_watched": primary_tag in watched_tag_strings,
                    "title": title,
                    "wanted_tags": rule_wanted,
                    "unwanted_tags": list(spec.unwanted_tags),
                    "wanted_providers": list(spec.wanted_providers),
                    "unwanted_providers": list(spec.unwanted_providers),
                    "categories": list(spec.wanted_categories),
                    "match_expression": compiled_es,
                    "has_auto_es": has_auto_es,
                    "summary": _describe_rule_summary(
                        wanted_tags=rule_wanted,
                        unwanted_tags=spec.unwanted_tags,
                        wanted_providers=spec.wanted_providers,
                        unwanted_providers=spec.unwanted_providers,
                        wanted_categories=spec.wanted_categories,
                        unwanted_categories=unwanted_cats_for_es,
                        wanted_uploaders=spec.wanted_uploaders,
                        unwanted_uploaders=spec.unwanted_uploaders,
                        search_title=spec.search_title,
                        regexp_search_title=spec.regexp_search_title,
                        unwanted_title=spec.unwanted_title,
                        regexp_unwanted_title=spec.regexp_unwanted_title,
                        page_lower=spec.wanted_page_count_lower,
                        page_upper=spec.wanted_page_count_upper,
                        wait_for_time_raw=spec.wait_for_time_raw,
                        exclusive_scope=spec.wanted_tags_exclusive_scope,
                        exclusive_scope_name=spec.exclusive_scope_name,
                        accept_if_none_scope=spec.wanted_tags_accept_if_none_scope,
                        match_expression=compiled_es,
                    ),
                }
            )
    elif spec.strategy == "or_expression" and len(split_tags) >= 2:
        shared_tags = [t for t in spec.wanted_tags if t not in set(split_tags)]
        compiled_es, has_auto_es = _compile_es_expression(
            wanted_uploaders=spec.wanted_uploaders,
            unwanted_uploaders=spec.unwanted_uploaders,
            unwanted_categories=unwanted_cats_for_es,
            or_tags=split_tags,
            custom_expression=spec.custom_match_expression,
        )
        auto_title = _generate_rule_title(
            wanted_tags=shared_tags,
            search_title=spec.search_title,
            wanted_providers=spec.wanted_providers,
            wanted_categories=spec.wanted_categories,
            wanted_uploaders=spec.wanted_uploaders,
            or_tags=split_tags,
        )
        rules.append(
            {
                "primary_tag": None,
                "already_watched": any(t in watched_tag_strings for t in split_tags),
                "title": spec.title or auto_title,
                "wanted_tags": shared_tags,
                "unwanted_tags": list(spec.unwanted_tags),
                "wanted_providers": list(spec.wanted_providers),
                "unwanted_providers": list(spec.unwanted_providers),
                "categories": list(spec.wanted_categories),
                "match_expression": compiled_es,
                "has_auto_es": has_auto_es,
                "summary": _describe_rule_summary(
                    wanted_tags=shared_tags,
                    unwanted_tags=spec.unwanted_tags,
                    wanted_providers=spec.wanted_providers,
                    unwanted_providers=spec.unwanted_providers,
                    wanted_categories=spec.wanted_categories,
                    unwanted_categories=unwanted_cats_for_es,
                    wanted_uploaders=spec.wanted_uploaders,
                    unwanted_uploaders=spec.unwanted_uploaders,
                    search_title=spec.search_title,
                    regexp_search_title=spec.regexp_search_title,
                    unwanted_title=spec.unwanted_title,
                    regexp_unwanted_title=spec.regexp_unwanted_title,
                    page_lower=spec.wanted_page_count_lower,
                    page_upper=spec.wanted_page_count_upper,
                    wait_for_time_raw=spec.wait_for_time_raw,
                    exclusive_scope=spec.wanted_tags_exclusive_scope,
                    exclusive_scope_name=spec.exclusive_scope_name,
                    accept_if_none_scope=spec.wanted_tags_accept_if_none_scope,
                    match_expression=compiled_es,
                    or_tags=split_tags,
                ),
            }
        )
    else:
        compiled_es, has_auto_es = _compile_es_expression(
            wanted_uploaders=spec.wanted_uploaders,
            unwanted_uploaders=spec.unwanted_uploaders,
            unwanted_categories=unwanted_cats_for_es,
            or_tags=[],
            custom_expression=spec.custom_match_expression,
        )
        auto_title = _generate_rule_title(
            wanted_tags=spec.wanted_tags,
            search_title=spec.search_title,
            wanted_providers=spec.wanted_providers,
            wanted_categories=spec.wanted_categories,
            wanted_uploaders=spec.wanted_uploaders,
        )
        rules.append(
            {
                "primary_tag": spec.artist_tags[0] if len(spec.artist_tags) == 1 else (
                    spec.group_tags[0] if len(spec.group_tags) == 1 else None
                ),
                "already_watched": bool(
                    (len(spec.artist_tags) == 1 and spec.artist_tags[0] in watched_tag_strings)
                    or (len(spec.group_tags) == 1 and spec.group_tags[0] in watched_tag_strings)
                ),
                "title": spec.title or auto_title,
                "wanted_tags": list(spec.wanted_tags),
                "unwanted_tags": list(spec.unwanted_tags),
                "wanted_providers": list(spec.wanted_providers),
                "unwanted_providers": list(spec.unwanted_providers),
                "categories": list(spec.wanted_categories),
                "match_expression": compiled_es,
                "has_auto_es": has_auto_es,
                "summary": _describe_rule_summary(
                    wanted_tags=spec.wanted_tags,
                    unwanted_tags=spec.unwanted_tags,
                    wanted_providers=spec.wanted_providers,
                    unwanted_providers=spec.unwanted_providers,
                    wanted_categories=spec.wanted_categories,
                    unwanted_categories=unwanted_cats_for_es,
                    wanted_uploaders=spec.wanted_uploaders,
                    unwanted_uploaders=spec.unwanted_uploaders,
                    search_title=spec.search_title,
                    regexp_search_title=spec.regexp_search_title,
                    unwanted_title=spec.unwanted_title,
                    regexp_unwanted_title=spec.regexp_unwanted_title,
                    page_lower=spec.wanted_page_count_lower,
                    page_upper=spec.wanted_page_count_upper,
                    wait_for_time_raw=spec.wait_for_time_raw,
                    exclusive_scope=spec.wanted_tags_exclusive_scope,
                    exclusive_scope_name=spec.exclusive_scope_name,
                    accept_if_none_scope=spec.wanted_tags_accept_if_none_scope,
                    match_expression=compiled_es,
                ),
            }
        )

    effective_strategy = spec.strategy
    if effective_strategy == "split_by_artist" and len(spec.artist_tags) < 2:
        effective_strategy = "single"
    elif effective_strategy == "split_by_group" and len(spec.group_tags) < 2:
        effective_strategy = "single"
    elif effective_strategy == "or_expression" and len(split_tags) < 2:
        effective_strategy = "single"

    return {
        "strategy": effective_strategy,
        "rule_count": len(rules),
        "auto_title": rules[0]["title"] if rules else "Custom Wanted Gallery",
        "match_expression": rules[0]["match_expression"] if rules else "",
        "requires_es_match": any(bool(r["match_expression"]) for r in rules),
        "es_match_enabled": es_match_enabled,
        "rules": rules,
    }


def _active_watched_tag_ids(*, exclude_wanted_id: int | None = None) -> set[int]:
    through: Any = WantedGallery.wanted_tags.through
    qs = through.objects.filter(
        wantedgallery__in=WantedGallery.objects.filter(Q(should_search=True) | Q(found=False)),
    )
    if exclude_wanted_id is not None:
        qs = qs.exclude(wantedgallery_id=exclude_wanted_id)
    return set(qs.values_list("tag_id", flat=True))


def _enrich_primary_tags(items: list[dict[str, Any]], *, exclude_wanted_id: int | None) -> None:
    if not items:
        return
    primary_ids = [item["id"] for item in items]
    watched_map = _active_watched_counts_for_tags(primary_ids, exclude_wanted_id=exclude_wanted_id)
    catalog_map, missing_map = _catalog_and_missing_counts_for_tags(primary_ids)
    for item in items:
        tid = item["id"]
        item["watched_count"] = watched_map.get(tid, 0)
        item["catalog_count"] = catalog_map.get(tid, 0)
        item["missing_count"] = missing_map.get(tid, 0)


def _query_single_facet_archives(
    archive_qs: QuerySet[Archive],
    facet: str,
    *,
    offset: int,
    limit: int,
    tag_scope_filter: str,
    facet_search: str,
    hide_watched: bool,
    exclude_wanted_id: int | None,
    banned_uploaders: frozenset[str],
    watched_tag_ids: set[int] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    if facet == "uploaders":
        uploader_qs = archive_qs.exclude(Q(gallery__uploader__isnull=True) | Q(gallery__uploader=""))
        if facet_search:
            uploader_qs = uploader_qs.filter(gallery__uploader__icontains=facet_search)
        rows = list(
            uploader_qs.values("gallery__uploader")
            .annotate(count=Count("pk", distinct=True))
            .order_by("-count", "gallery__uploader")[offset : offset + limit + 1]
        )
        has_more = len(rows) > limit
        items = [
            {
                "value": r["gallery__uploader"],
                "label": r["gallery__uploader"],
                "count": r["count"],
                "globally_banned": r["gallery__uploader"] in banned_uploaders,
            }
            for r in rows[:limit]
        ]
        return items, has_more

    archive_ids_subq = archive_qs.values("pk")
    sub = ArchiveTag.objects.filter(archive_id__in=archive_ids_subq)

    if facet == "artists":
        sub = sub.filter(tag__scope="artist")
    elif facet == "groups":
        sub = sub.filter(tag__scope="group")
    elif facet == "languages":
        sub = sub.filter(tag__scope="language")
    elif facet == "tags":
        if tag_scope_filter:
            sub = sub.filter(tag__scope=tag_scope_filter)
        else:
            sub = sub.exclude(tag__scope__in=["artist", "group", "language"])

    if hide_watched and facet in ("artists", "groups"):
        w_ids = watched_tag_ids if watched_tag_ids is not None else _active_watched_tag_ids(
            exclude_wanted_id=exclude_wanted_id
        )
        if w_ids:
            sub = sub.exclude(tag_id__in=w_ids)

    if facet_search:
        sub = sub.filter(Q(tag__name__icontains=facet_search) | Q(tag__scope__icontains=facet_search))

    order_fields = ("-count", "tag__scope", "tag__name") if facet == "tags" else ("-count", "tag__name")
    tag_rows = list(
        sub.values("tag_id", "tag__scope", "tag__name")
        .annotate(count=Count("archive_id", distinct=True))
        .order_by(*order_fields)[offset : offset + limit + 1]
    )
    has_more = len(tag_rows) > limit
    items = [
        {
            "id": r["tag_id"],
            "scope": r["tag__scope"],
            "name": r["tag__name"],
            "tag": format_tag(r["tag__scope"], r["tag__name"]),
            "count": r["count"],
        }
        for r in tag_rows[:limit]
    ]
    if facet in ("artists", "groups"):
        _enrich_primary_tags(items, exclude_wanted_id=exclude_wanted_id)
    return items, has_more


def _query_single_facet_galleries(
    gallery_qs: QuerySet[Gallery],
    facet: str,
    *,
    offset: int,
    limit: int,
    tag_scope_filter: str,
    facet_search: str,
    hide_watched: bool,
    exclude_wanted_id: int | None,
    banned_uploaders: frozenset[str],
    watched_tag_ids: set[int] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    if facet == "uploaders":
        uploader_qs = gallery_qs.exclude(Q(uploader__isnull=True) | Q(uploader=""))
        if facet_search:
            uploader_qs = uploader_qs.filter(uploader__icontains=facet_search)
        rows = list(
            uploader_qs.values("uploader")
            .annotate(count=Count("pk"))
            .order_by("-count", "uploader")[offset : offset + limit + 1]
        )
        has_more = len(rows) > limit
        items = [
            {
                "value": r["uploader"],
                "label": r["uploader"],
                "count": r["count"],
                "globally_banned": r["uploader"] in banned_uploaders,
            }
            for r in rows[:limit]
        ]
        return items, has_more

    gallery_ids_subq = gallery_qs.values("pk")
    through: Any = Gallery.tags.through
    sub = through.objects.filter(gallery_id__in=gallery_ids_subq)

    if facet == "artists":
        sub = sub.filter(tag__scope="artist")
    elif facet == "groups":
        sub = sub.filter(tag__scope="group")
    elif facet == "languages":
        sub = sub.filter(tag__scope="language")
    elif facet == "tags":
        if tag_scope_filter:
            sub = sub.filter(tag__scope=tag_scope_filter)
        else:
            sub = sub.exclude(tag__scope__in=["artist", "group", "language"])

    if hide_watched and facet in ("artists", "groups"):
        w_ids = watched_tag_ids if watched_tag_ids is not None else _active_watched_tag_ids(
            exclude_wanted_id=exclude_wanted_id
        )
        if w_ids:
            sub = sub.exclude(tag_id__in=w_ids)

    if facet_search:
        sub = sub.filter(Q(tag__name__icontains=facet_search) | Q(tag__scope__icontains=facet_search))

    order_fields = ("-count", "tag__scope", "tag__name") if facet == "tags" else ("-count", "tag__name")
    tag_rows = list(
        sub.values("tag_id", "tag__scope", "tag__name")
        .annotate(count=Count("gallery_id", distinct=True))
        .order_by(*order_fields)[offset : offset + limit + 1]
    )
    has_more = len(tag_rows) > limit
    items = [
        {
            "id": r["tag_id"],
            "scope": r["tag__scope"],
            "name": r["tag__name"],
            "tag": format_tag(r["tag__scope"], r["tag__name"]),
            "count": r["count"],
        }
        for r in tag_rows[:limit]
    ]
    if facet in ("artists", "groups"):
        _enrich_primary_tags(items, exclude_wanted_id=exclude_wanted_id)
    return items, has_more


def _compute_facets_for_archives(
    archive_qs: QuerySet[Archive],
    *,
    tag_scope_filter: str,
    facet_search: str,
    facet_limit: int,
    hide_watched_artists: bool,
    hide_watched_groups: bool,
    exclude_wanted_id: int | None,
    banned_uploaders: frozenset[str],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    watched_tag_ids = (
        _active_watched_tag_ids(exclude_wanted_id=exclude_wanted_id)
        if (hide_watched_artists or hide_watched_groups)
        else None
    )
    artists, artists_more = _query_single_facet_archives(
        archive_qs,
        "artists",
        offset=0,
        limit=facet_limit,
        tag_scope_filter=tag_scope_filter,
        facet_search=facet_search,
        hide_watched=hide_watched_artists,
        exclude_wanted_id=exclude_wanted_id,
        banned_uploaders=banned_uploaders,
        watched_tag_ids=watched_tag_ids,
    )
    groups, groups_more = _query_single_facet_archives(
        archive_qs,
        "groups",
        offset=0,
        limit=facet_limit,
        tag_scope_filter=tag_scope_filter,
        facet_search=facet_search,
        hide_watched=hide_watched_groups,
        exclude_wanted_id=exclude_wanted_id,
        banned_uploaders=banned_uploaders,
        watched_tag_ids=watched_tag_ids,
    )
    languages, languages_more = _query_single_facet_archives(
        archive_qs,
        "languages",
        offset=0,
        limit=facet_limit,
        tag_scope_filter=tag_scope_filter,
        facet_search=facet_search,
        hide_watched=False,
        exclude_wanted_id=exclude_wanted_id,
        banned_uploaders=banned_uploaders,
    )
    general_tags, tags_more = _query_single_facet_archives(
        archive_qs,
        "tags",
        offset=0,
        limit=facet_limit,
        tag_scope_filter=tag_scope_filter,
        facet_search=facet_search,
        hide_watched=False,
        exclude_wanted_id=exclude_wanted_id,
        banned_uploaders=banned_uploaders,
    )
    uploaders, uploaders_more = _query_single_facet_archives(
        archive_qs,
        "uploaders",
        offset=0,
        limit=facet_limit,
        tag_scope_filter=tag_scope_filter,
        facet_search=facet_search,
        hide_watched=False,
        exclude_wanted_id=exclude_wanted_id,
        banned_uploaders=banned_uploaders,
    )

    provider_names = dict(Provider.objects.values_list("slug", "name"))
    provider_rows = (
        archive_qs.exclude(Q(gallery__provider__isnull=True) | Q(gallery__provider=""))
        .values("gallery__provider")
        .annotate(count=Count("pk", distinct=True))
        .order_by("-count", "gallery__provider")[:facet_limit]
    )
    providers = [
        {
            "value": r["gallery__provider"],
            "label": provider_names.get(r["gallery__provider"], r["gallery__provider"]),
            "count": r["count"],
        }
        for r in provider_rows
        if not facet_search or facet_search.lower() in r["gallery__provider"].lower()
    ]

    category_rows = (
        archive_qs.exclude(Q(gallery__category__isnull=True) | Q(gallery__category=""))
        .values("gallery__category")
        .annotate(count=Count("pk", distinct=True))
        .order_by("-count", "gallery__category")[:facet_limit]
    )
    categories = [
        {"value": r["gallery__category"], "label": r["gallery__category"], "count": r["count"]}
        for r in category_rows
        if not facet_search or facet_search.lower() in r["gallery__category"].lower()
    ]

    facets = {
        "artists": artists,
        "groups": groups,
        "languages": languages,
        "tags": general_tags,
        "providers": providers,
        "categories": categories,
        "uploaders": uploaders,
    }
    meta = {
        "artists": {"offset": 0, "limit": facet_limit, "has_more": artists_more},
        "groups": {"offset": 0, "limit": facet_limit, "has_more": groups_more},
        "languages": {"offset": 0, "limit": facet_limit, "has_more": languages_more},
        "tags": {"offset": 0, "limit": facet_limit, "has_more": tags_more},
        "uploaders": {"offset": 0, "limit": facet_limit, "has_more": uploaders_more},
    }
    return facets, meta


def _compute_facets_for_galleries(
    gallery_qs: QuerySet[Gallery],
    *,
    tag_scope_filter: str,
    facet_search: str,
    facet_limit: int,
    hide_watched_artists: bool,
    hide_watched_groups: bool,
    exclude_wanted_id: int | None,
    banned_uploaders: frozenset[str],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    watched_tag_ids = (
        _active_watched_tag_ids(exclude_wanted_id=exclude_wanted_id)
        if (hide_watched_artists or hide_watched_groups)
        else None
    )
    artists, artists_more = _query_single_facet_galleries(
        gallery_qs,
        "artists",
        offset=0,
        limit=facet_limit,
        tag_scope_filter=tag_scope_filter,
        facet_search=facet_search,
        hide_watched=hide_watched_artists,
        exclude_wanted_id=exclude_wanted_id,
        banned_uploaders=banned_uploaders,
        watched_tag_ids=watched_tag_ids,
    )
    groups, groups_more = _query_single_facet_galleries(
        gallery_qs,
        "groups",
        offset=0,
        limit=facet_limit,
        tag_scope_filter=tag_scope_filter,
        facet_search=facet_search,
        hide_watched=hide_watched_groups,
        exclude_wanted_id=exclude_wanted_id,
        banned_uploaders=banned_uploaders,
        watched_tag_ids=watched_tag_ids,
    )
    languages, languages_more = _query_single_facet_galleries(
        gallery_qs,
        "languages",
        offset=0,
        limit=facet_limit,
        tag_scope_filter=tag_scope_filter,
        facet_search=facet_search,
        hide_watched=False,
        exclude_wanted_id=exclude_wanted_id,
        banned_uploaders=banned_uploaders,
    )
    general_tags, tags_more = _query_single_facet_galleries(
        gallery_qs,
        "tags",
        offset=0,
        limit=facet_limit,
        tag_scope_filter=tag_scope_filter,
        facet_search=facet_search,
        hide_watched=False,
        exclude_wanted_id=exclude_wanted_id,
        banned_uploaders=banned_uploaders,
    )
    uploaders, uploaders_more = _query_single_facet_galleries(
        gallery_qs,
        "uploaders",
        offset=0,
        limit=facet_limit,
        tag_scope_filter=tag_scope_filter,
        facet_search=facet_search,
        hide_watched=False,
        exclude_wanted_id=exclude_wanted_id,
        banned_uploaders=banned_uploaders,
    )

    provider_names = dict(Provider.objects.values_list("slug", "name"))
    provider_rows = (
        gallery_qs.exclude(Q(provider__isnull=True) | Q(provider=""))
        .values("provider")
        .annotate(count=Count("pk"))
        .order_by("-count", "provider")[:facet_limit]
    )
    providers = [
        {
            "value": r["provider"],
            "label": provider_names.get(r["provider"], r["provider"]),
            "count": r["count"],
        }
        for r in provider_rows
        if not facet_search or facet_search.lower() in r["provider"].lower()
    ]

    category_rows = (
        gallery_qs.exclude(Q(category__isnull=True) | Q(category=""))
        .values("category")
        .annotate(count=Count("pk"))
        .order_by("-count", "category")[:facet_limit]
    )
    categories = [
        {"value": r["category"], "label": r["category"], "count": r["count"]}
        for r in category_rows
        if not facet_search or facet_search.lower() in r["category"].lower()
    ]

    facets = {
        "artists": artists,
        "groups": groups,
        "languages": languages,
        "tags": general_tags,
        "providers": providers,
        "categories": categories,
        "uploaders": uploaders,
    }
    meta = {
        "artists": {"offset": 0, "limit": facet_limit, "has_more": artists_more},
        "groups": {"offset": 0, "limit": facet_limit, "has_more": groups_more},
        "languages": {"offset": 0, "limit": facet_limit, "has_more": languages_more},
        "tags": {"offset": 0, "limit": facet_limit, "has_more": tags_more},
        "uploaders": {"offset": 0, "limit": facet_limit, "has_more": uploaders_more},
    }
    return facets, meta


def _serialize_sample_galleries(galleries: list[Gallery]) -> list[dict[str, Any]]:
    if not galleries:
        return []
    gids = [g.pk for g in galleries]
    archive_rows = (
        Archive.objects.filter(gallery_id__in=gids, binned=False, file_deleted=False)
        .values("gallery_id", "pk")
        .order_by("gallery_id", "-pk")
    )
    archive_count_map: dict[int, int] = defaultdict(int)
    first_archive_map: dict[int, int] = {}
    for row in archive_rows:
        gid = row["gallery_id"]
        archive_count_map[gid] += 1
        first_archive_map.setdefault(gid, row["pk"])

    items: list[dict[str, Any]] = []
    for g in galleries:
        tag_strs = [str(t) for t in g.tags.all()]
        # Prioritize artist/group/language tags first, then other tags
        priority_tags = [t for t in tag_strs if t.startswith(("artist:", "group:", "language:", "parody:"))]
        rest_tags = [t for t in tag_strs if t not in priority_tags]
        ordered_tags = (priority_tags + rest_tags)[:14]
        arch_pk = first_archive_map.get(g.pk)
        items.append(
            {
                "id": g.pk,
                "gid": g.gid,
                "title": g.best_title,
                "title_jpn": g.title_jpn or "",
                "provider": g.provider or "",
                "category": g.category or "",
                "filecount": g.filecount or 0,
                "rating": g.rating,
                "uploader": g.uploader or "",
                "posted": g.posted.isoformat() if g.posted else None,
                "url": reverse("viewer:gallery", args=[g.pk]),
                "thumbnail": g.thumbnail.url if g.thumbnail and g.thumbnail.name else None,
                "archive_count": archive_count_map.get(g.pk, 0),
                "archive_url": reverse("viewer:archive", args=[arch_pk]) if arch_pk else None,
                "owned": archive_count_map.get(g.pk, 0) > 0,
                "tags": ordered_tags,
            }
        )
    return items


def _generate_suggestions(
    spec: TasteSpec,
    *,
    matching_total: int,
    page_stats: dict[str, int | None],
    es_match_enabled: bool,
    untagged_lang_count: int,
) -> list[dict[str, Any]]:
    suggestions: list[dict[str, Any]] = []

    if spec.strategy == "single" and len(spec.artist_tags) >= 2:
        suggestions.append(
            {
                "id": "split-artists",
                "severity": "warning",
                "message": (
                    f"You selected {len(spec.artist_tags)} artists, and Wanted tags use AND logic "
                    f"(requiring all {len(spec.artist_tags)} on one gallery). Split into {len(spec.artist_tags)} separate rules?"
                ),
                "action_label": f"Split into {len(spec.artist_tags)} rules",
                "action": {"type": "set_strategy", "value": "split_by_artist"},
            }
        )
        if es_match_enabled:
            suggestions.append(
                {
                    "id": "or-artists",
                    "severity": "info",
                    "message": "Or combine those artists into a single Wanted Gallery using an Elasticsearch OR expression.",
                    "action_label": "Use single OR rule",
                    "action": {"type": "set_strategy", "value": "or_expression"},
                }
            )
    elif spec.strategy == "single" and len(spec.group_tags) >= 2:
        suggestions.append(
            {
                "id": "split-groups",
                "severity": "warning",
                "message": (
                    f"You selected {len(spec.group_tags)} groups/circles. Wanted tags use AND logic — "
                    f"split into {len(spec.group_tags)} separate rules?"
                ),
                "action_label": f"Split into {len(spec.group_tags)} rules",
                "action": {"type": "set_strategy", "value": "split_by_group"},
            }
        )

    non_translated_langs = [t for t in spec.language_tags if t != "language:translated"]
    if len(non_translated_langs) >= 2:
        suggestions.append(
            {
                "id": "multi-language",
                "severity": "warning",
                "message": (
                    "Multiple language tags ("
                    + ", ".join(non_translated_langs)
                    + ") in Wanted tags require BOTH languages on the same gallery. Keep one language per rule."
                ),
                "action_label": None,
                "action": None,
            }
        )

    if spec.language_tags and not spec.wanted_tags_accept_if_none_scope and untagged_lang_count > 0:
        suggestions.append(
            {
                "id": "accept-if-none-lang",
                "severity": "info",
                "message": (
                    f"{untagged_lang_count} matching gallery(ies) have no language tag at all. "
                    "Accept galleries with no language tag too?"
                ),
                "action_label": "Set accept-if-none: language",
                "action": {"type": "set_field", "field": "wanted_tags_accept_if_none_scope", "value": "language"},
            }
        )

    if len(spec.artist_tags) >= 1 and not spec.wanted_tags_exclusive_scope:
        suggestions.append(
            {
                "id": "exclusive-artist",
                "severity": "tip",
                "message": "Want to skip multi-artist anthologies and only match solo works by this artist?",
                "action_label": "Enable exclusive artist scope",
                "action": {"type": "set_exclusive_scope", "scope": "artist"},
            }
        )

    if (
        not spec.wanted_page_count_lower
        and not spec.wanted_page_count_upper
        and page_stats.get("min")
        and page_stats.get("max")
        and matching_total >= 3
        and (page_stats["max"] or 0) > (page_stats["min"] or 0)
    ):
        lo = max(1, int(page_stats["min"] or 1))
        hi = int(page_stats["max"] or 0)
        if hi >= lo + 5:
            suggestions.append(
                {
                    "id": "suggest-pages",
                    "severity": "tip",
                    "message": f"Matching galleries range from {lo} to {hi} pages (avg {page_stats['avg']}).",
                    "action_label": f"Use {lo}–{hi} pages",
                    "action": {"type": "set_pages", "lower": lo, "upper": hi},
                }
            )

    if spec.unwanted_tags and not spec.wait_for_time:
        suggestions.append(
            {
                "id": "suggest-wait",
                "severity": "tip",
                "message": "You added avoided tags — adding a short wait time lets community tagging settle before matching.",
                "action_label": "Set 12h wait",
                "action": {"type": "set_field", "field": "wait_for_time", "value": "12h"},
            }
        )

    return suggestions


def explore_tastes(
    payload: dict[str, Any],
    *,
    user: Any = None,
    sample_limit: int = DEFAULT_SAMPLE_LIMIT,
    facet_limit: int = DEFAULT_FACET_LIMIT,
) -> dict[str, Any]:
    """Evaluate a live taste exploration snapshot: facets, rule impact, overlaps, and sample items."""
    try:
        spec = TasteSpec.from_payload(payload)
    except ValueError as exc:
        return {"valid": False, "error": str(exc)}

    sample_limit = max(1, min(int(sample_limit or DEFAULT_SAMPLE_LIMIT), MAX_SAMPLE_LIMIT))
    facet_limit = max(5, min(int(facet_limit or DEFAULT_FACET_LIMIT), MAX_FACET_LIMIT))

    wanted_tag_map, missing_wanted = _resolve_tags_map(spec.wanted_tags)
    unwanted_tag_map, missing_unwanted = _resolve_tags_map(spec.unwanted_tags)
    ban_rules = active_ban_rules()
    es_match_enabled = bool(getattr(settings, "ES_MATCH_ENABLED", False))

    warnings: list[str] = []
    # Check direct contradictions
    contradictory_tags = sorted(set(spec.wanted_tags) & set(spec.unwanted_tags))
    if contradictory_tags:
        warnings.append("Tag(s) appear in both Like and Avoid: " + ", ".join(contradictory_tags))
    contradictory_providers = sorted(set(spec.wanted_providers) & set(spec.unwanted_providers))
    if contradictory_providers:
        warnings.append("Provider(s) appear in both Like and Avoid: " + ", ".join(contradictory_providers))
    contradictory_uploaders = sorted(set(spec.wanted_uploaders) & set(spec.unwanted_uploaders))
    if contradictory_uploaders:
        warnings.append("Uploader(s) appear in both Like and Avoid: " + ", ".join(contradictory_uploaders))
    if missing_wanted:
        warnings.append(
            "Wanted tag(s) not yet in database (will be created on save, currently match 0): "
            + ", ".join(missing_wanted)
        )
    if missing_unwanted:
        warnings.append("Avoided tag(s) not found in database: " + ", ".join(missing_unwanted))

    or_group_tags = spec.effective_split_tags

    # 1. Rule Impact against eligible galleries
    eligible_qs = Gallery.objects.eligible_for_use()
    total_eligible = eligible_qs.count()
    matching_galleries_qs = _apply_taste_to_gallery_qs(
        eligible_qs,
        spec,
        wanted_tag_map,
        unwanted_tag_map,
        missing_wanted,
        or_group_tags=or_group_tags,
    )

    try:
        sql_match_count = matching_galleries_qs.count()
    except DataError as exc:
        return {"valid": False, "error": f"Database rejected pattern/filter: {exc}"}

    # Custom ES expression evaluation (uploaders/categories/or-tags are already filtered in SQL above!)
    if spec.custom_match_expression:
        es_res = _evaluate_es_query_string(
            spec.custom_match_expression,
            matching_galleries_qs,
            candidate_count=sql_match_count,
            restrict_to_candidates=True,
        )
        if es_res.error:
            return {"valid": False, "error": es_res.error}
        warnings.extend(es_res.warnings)
        if es_res.evaluated:
            matching_galleries_qs = matching_galleries_qs.filter(pk__in=es_res.matched_ids)
            matching_total = matching_galleries_qs.count()
        else:
            matching_total = sql_match_count
    else:
        matching_total = sql_match_count

    has_archive_subq = Exists(
        Archive.objects.filter(gallery_id=OuterRef("pk"), binned=False, file_deleted=False)
    )
    owned_count = matching_galleries_qs.filter(has_archive_subq).count()
    missing_count = max(0, matching_total - owned_count)
    match_percentage = round((matching_total / total_eligible) * 100.0, 2) if total_eligible > 0 else 0.0

    if (
        spec.has_narrowing_criteria()
        and total_eligible > 0
        and (
            matching_total >= BROAD_MATCH_COUNT_THRESHOLD
            or (
                matching_total >= BROAD_SHARE_MIN_COUNT
                and (matching_total / total_eligible) >= BROAD_MATCH_SHARE_THRESHOLD
            )
        )
    ):
        warnings.append(
            f"Broad rule: matches {matching_total:,} of {total_eligible:,} eligible galleries ({match_percentage}%). "
            "Consider adding an artist, tag, language, or category to narrow it down."
        )

    page_agg = matching_galleries_qs.filter(filecount__gt=0).aggregate(
        min_p=Min("filecount"),
        max_p=Max("filecount"),
        avg_p=Avg("filecount"),
    )
    page_stats: dict[str, int | None] = {
        "min": page_agg["min_p"],
        "max": page_agg["max_p"],
        "avg": round(page_agg["avg_p"]) if page_agg["avg_p"] is not None else None,
    }

    # Check untagged-language count if language tags are set
    untagged_lang_count = 0
    if spec.language_tags and not spec.wanted_tags_accept_if_none_scope:
        non_lang_spec = TasteSpec(
            wanted_tags=[t for t in spec.wanted_tags if not t.startswith("language:")],
            unwanted_tags=spec.unwanted_tags,
            wanted_providers=spec.wanted_providers,
            unwanted_providers=spec.unwanted_providers,
            wanted_categories=spec.wanted_categories,
            unwanted_categories=spec.unwanted_categories,
            wanted_uploaders=spec.wanted_uploaders,
            unwanted_uploaders=spec.unwanted_uploaders,
            search_title=spec.search_title,
            regexp_search_title=spec.regexp_search_title,
            regexp_search_title_icase=spec.regexp_search_title_icase,
            unwanted_title=spec.unwanted_title,
            regexp_unwanted_title=spec.regexp_unwanted_title,
            regexp_unwanted_title_icase=spec.regexp_unwanted_title_icase,
            wanted_page_count_lower=spec.wanted_page_count_lower,
            wanted_page_count_upper=spec.wanted_page_count_upper,
            strategy=spec.strategy,
        )
        if non_lang_spec.has_narrowing_criteria():
            non_lang_map = {k: v for k, v in wanted_tag_map.items() if not k.startswith("language:")}
            non_lang_missing = [t for t in missing_wanted if not t.startswith("language:")]
            base_no_lang = _apply_taste_to_gallery_qs(
                eligible_qs,
                non_lang_spec,
                non_lang_map,
                unwanted_tag_map,
                non_lang_missing,
                or_group_tags=non_lang_spec.effective_split_tags,
            )
            through_g: Any = Gallery.tags.through
            untagged_lang_count = base_no_lang.filter(
                ~Exists(through_g.objects.filter(gallery_id=OuterRef("pk"), tag__scope="language"))
            ).count()

    # 2. Explorer Facets (computed on the selected corpus: archives / galleries / missing)
    if spec.scope == "archives":
        corpus_archives = _base_archive_qs(
            user=user,
            archive_group_id=spec.archive_group_id,
            min_rating=spec.archive_min_rating,
            only_favorites=spec.only_favorites,
        )
        filtered_archives = _apply_taste_to_archive_qs(
            corpus_archives,
            spec,
            wanted_tag_map,
            unwanted_tag_map,
            missing_wanted,
            or_group_tags=or_group_tags,
        )
        corpus_total = filtered_archives.count()
        facets, facet_meta = _compute_facets_for_archives(
            filtered_archives,
            tag_scope_filter=spec.tag_scope_filter,
            facet_search=spec.facet_search,
            facet_limit=facet_limit,
            hide_watched_artists=spec.hide_watched_artists,
            hide_watched_groups=spec.hide_watched_groups,
            exclude_wanted_id=spec.editing_wanted_id,
            banned_uploaders=ban_rules.uploaders,
        )
    elif spec.scope == "missing":
        missing_qs = matching_galleries_qs.filter(~has_archive_subq)
        corpus_total = missing_count
        facets, facet_meta = _compute_facets_for_galleries(
            missing_qs,
            tag_scope_filter=spec.tag_scope_filter,
            facet_search=spec.facet_search,
            facet_limit=facet_limit,
            hide_watched_artists=spec.hide_watched_artists,
            hide_watched_groups=spec.hide_watched_groups,
            exclude_wanted_id=spec.editing_wanted_id,
            banned_uploaders=ban_rules.uploaders,
        )
    else:
        corpus_total = matching_total
        facets, facet_meta = _compute_facets_for_galleries(
            matching_galleries_qs,
            tag_scope_filter=spec.tag_scope_filter,
            facet_search=spec.facet_search,
            facet_limit=facet_limit,
            hide_watched_artists=spec.hide_watched_artists,
            hide_watched_groups=spec.hide_watched_groups,
            exclude_wanted_id=spec.editing_wanted_id,
            banned_uploaders=ban_rules.uploaders,
        )

    # 3. Sample Galleries
    sample_qs = matching_galleries_qs
    if spec.sample_filter == "owned":
        sample_qs = sample_qs.filter(has_archive_subq)
    elif spec.sample_filter == "missing":
        sample_qs = sample_qs.filter(~has_archive_subq)

    sample_objs = list(
        sample_qs.order_by(F("posted").desc(nulls_last=True), "-pk").prefetch_related("tags")[:sample_limit]
    )
    samples = _serialize_sample_galleries(sample_objs)

    # 4. Existing Wanted Gallery overlaps + watched status of selected tags
    overlaps = _find_overlapping_wanted_galleries(spec, wanted_tag_map)
    selected_watched_counts = _active_watched_counts_for_tags(
        [t.pk for t in wanted_tag_map.values()],
        exclude_wanted_id=spec.editing_wanted_id,
    )
    watched_tag_strings = {
        tag_str for tag_str, tag_obj in wanted_tag_map.items() if selected_watched_counts.get(tag_obj.pk, 0) > 0
    }

    # 5. Global ban overlap notice
    globally_banned_tags = [t for t in spec.unwanted_tags if t in ban_rules.tags]
    globally_banned_uploaders = [u for u in spec.unwanted_uploaders if u in ban_rules.uploaders]

    # 6. Compiled rule(s) preview
    compiled = _build_compiled_rules(
        spec,
        watched_tag_strings=watched_tag_strings,
        es_match_enabled=es_match_enabled,
    )

    if compiled["requires_es_match"] and not es_match_enabled:
        if spec.wanted_uploaders or spec.unwanted_uploaders or spec.unwanted_categories:
            warnings.append(
                "Uploader and excluded-category filters compile to Elasticsearch match_expression, "
                "but elasticsearch.enable_match is currently disabled on this instance. "
                "They work for exploration here; to enforce them on crawls, enable ES match or add avoided uploaders to Global Ban Filters."
            )
        elif spec.strategy == "or_expression":
            warnings.append(
                "OR-expression strategy requires elasticsearch.enable_match. Use 'Split into separate rules' instead."
            )

    suggestions = _generate_suggestions(
        spec,
        matching_total=matching_total,
        page_stats=page_stats,
        es_match_enabled=es_match_enabled,
        untagged_lang_count=untagged_lang_count,
    )

    return {
        "valid": True,
        "error": "",
        "corpus": {
            "scope": spec.scope,
            "count": corpus_total,
        },
        "impact": {
            "matching_total": matching_total,
            "total_eligible": total_eligible,
            "match_percentage": match_percentage,
            "owned_count": owned_count,
            "missing_count": missing_count,
            "overlap_count": len(overlaps),
            "page_stats": page_stats,
        },
        "facets": facets,
        "facet_meta": facet_meta,
        "samples": samples,
        "overlaps": overlaps,
        "ban_overlap": {
            "tags": globally_banned_tags,
            "uploaders": globally_banned_uploaders,
        },
        "compiled": compiled,
        "warnings": warnings,
        "suggestions": suggestions,
    }


def load_facet_page(
    payload: dict[str, Any],
    *,
    user: Any = None,
) -> dict[str, Any]:
    """Fetch a single paginated slice of one Explorer facet (e.g. 'get next' on Top Artists / Top Groups)."""
    facet = str(payload.get("facet") or "").strip().lower()
    if facet not in VALID_FACETS:
        return {"valid": False, "error": f"Unsupported facet '{facet}'."}

    try:
        spec = TasteSpec.from_payload(payload)
        offset = _as_nonneg_int(payload.get("offset"), "offset")
        limit = _as_nonneg_int(payload.get("limit"), "limit") or DEFAULT_FACET_LIMIT
    except ValueError as exc:
        return {"valid": False, "error": str(exc)}

    limit = max(1, min(limit, MAX_FACET_LIMIT))
    wanted_tag_map, missing_wanted = _resolve_tags_map(spec.wanted_tags)
    unwanted_tag_map, _ = _resolve_tags_map(spec.unwanted_tags)
    ban_rules = active_ban_rules()
    or_group_tags = spec.effective_split_tags

    if "hide_watched" in payload:
        hide_watched = _as_bool(payload.get("hide_watched"), False)
    elif facet == "artists":
        hide_watched = spec.hide_watched_artists
    elif facet == "groups":
        hide_watched = spec.hide_watched_groups
    else:
        hide_watched = False

    if spec.scope == "archives":
        corpus_archives = _base_archive_qs(
            user=user,
            archive_group_id=spec.archive_group_id,
            min_rating=spec.archive_min_rating,
            only_favorites=spec.only_favorites,
        )
        filtered_archives = _apply_taste_to_archive_qs(
            corpus_archives,
            spec,
            wanted_tag_map,
            unwanted_tag_map,
            missing_wanted,
            or_group_tags=or_group_tags,
        )
        items, has_more = _query_single_facet_archives(
            filtered_archives,
            facet,
            offset=offset,
            limit=limit,
            tag_scope_filter=spec.tag_scope_filter,
            facet_search=spec.facet_search,
            hide_watched=hide_watched,
            exclude_wanted_id=spec.editing_wanted_id,
            banned_uploaders=ban_rules.uploaders,
        )
    else:
        eligible_qs = Gallery.objects.eligible_for_use()
        matching_qs = _apply_taste_to_gallery_qs(
            eligible_qs,
            spec,
            wanted_tag_map,
            unwanted_tag_map,
            missing_wanted,
            or_group_tags=or_group_tags,
        )
        if spec.custom_match_expression:
            es_res = _evaluate_es_query_string(
                spec.custom_match_expression,
                matching_qs,
                restrict_to_candidates=True,
            )
            if es_res.error:
                return {"valid": False, "error": es_res.error}
            if es_res.evaluated:
                matching_qs = matching_qs.filter(pk__in=es_res.matched_ids)
        if spec.scope == "missing":
            has_archive_subq = Exists(
                Archive.objects.filter(gallery_id=OuterRef("pk"), binned=False, file_deleted=False)
            )
            matching_qs = matching_qs.filter(~has_archive_subq)
        items, has_more = _query_single_facet_galleries(
            matching_qs,
            facet,
            offset=offset,
            limit=limit,
            tag_scope_filter=spec.tag_scope_filter,
            facet_search=spec.facet_search,
            hide_watched=hide_watched,
            exclude_wanted_id=spec.editing_wanted_id,
            banned_uploaders=ban_rules.uploaders,
        )

    return {
        "valid": True,
        "facet": facet,
        "offset": offset,
        "limit": limit,
        "has_more": has_more,
        "items": items,
    }


def discover_taste_gaps(
    *,
    user: Any = None,
    archive_group_id: int | None = None,
    min_rating: float | None = None,
    only_favorites: bool = False,
    limit: int = 18,
    artists_offset: int = 0,
    groups_offset: int = 0,
) -> dict[str, Any]:
    """Discover the user's most-collected unwatched artists/groups/parodies and likely avoid candidates."""
    limit = max(5, min(int(limit or 18), 40))
    artists_offset = max(0, int(artists_offset or 0))
    groups_offset = max(0, int(groups_offset or 0))

    archive_qs = _base_archive_qs(
        user=user,
        archive_group_id=archive_group_id,
        min_rating=min_rating,
        only_favorites=only_favorites,
    )
    total_archives = archive_qs.count()
    active_wanted_qs = WantedGallery.objects.filter(Q(should_search=True) | Q(found=False))
    active_wanted_count = active_wanted_qs.count()

    wanted_through: Any = WantedGallery.wanted_tags.through
    watched_tag_ids = set(
        wanted_through.objects.filter(wantedgallery__in=active_wanted_qs).values_list("tag_id", flat=True)
    )

    archive_ids_subq = archive_qs.values("pk")
    at_qs = ArchiveTag.objects.filter(archive_id__in=archive_ids_subq)

    def _unwatched_for_scope(scope_name: str, offset: int) -> tuple[list[dict[str, Any]], int, int, bool]:
        top_50 = list(
            at_qs.filter(tag__scope=scope_name)
            .values("tag_id")
            .annotate(archive_count=Count("archive_id", distinct=True))
            .order_by("-archive_count", "tag__name")[:50]
        )
        top_total = len(top_50)
        top_watched = sum(1 for r in top_50 if r["tag_id"] in watched_tag_ids)

        unwatched_qs = at_qs.filter(tag__scope=scope_name)
        if watched_tag_ids:
            unwatched_qs = unwatched_qs.exclude(tag_id__in=watched_tag_ids)

        unwatched_rows = list(
            unwatched_qs.values("tag_id", "tag__scope", "tag__name")
            .annotate(archive_count=Count("archive_id", distinct=True))
            .order_by("-archive_count", "tag__name")[offset : offset + limit + 1]
        )
        has_more = len(unwatched_rows) > limit
        unwatched_rows = unwatched_rows[:limit]
        tids = [r["tag_id"] for r in unwatched_rows]
        catalog_map, missing_map = _catalog_and_missing_counts_for_tags(tids)

        # Find top owned language per unwatched tag (in 1 query!)
        top_langs_by_tag: dict[int, list[str]] = defaultdict(list)
        if tids:
            arch_for_tags = (
                ArchiveTag.objects.filter(archive_id__in=archive_ids_subq, tag_id__in=tids)
                .values_list("tag_id", "archive_id")
            )
            arch_to_primary: dict[int, list[int]] = defaultdict(list)
            relevant_arch_ids: set[int] = set()
            for tid, aid in arch_for_tags:
                arch_to_primary[aid].append(tid)
                relevant_arch_ids.add(aid)
            if relevant_arch_ids:
                lang_rows = ArchiveTag.objects.filter(
                    archive_id__in=relevant_arch_ids, tag__scope="language"
                ).values_list("archive_id", "tag__name")
                lang_counters: dict[int, Counter[str]] = defaultdict(Counter)
                for aid, lname in lang_rows:
                    for tid in arch_to_primary.get(aid, ()):
                        lang_counters[tid][lname] += 1
                for tid, counter in lang_counters.items():
                    top_langs_by_tag[tid] = [f"language:{name}" for name, _ in counter.most_common(2)]

        items = [
            {
                "id": r["tag_id"],
                "scope": r["tag__scope"],
                "name": r["tag__name"],
                "tag": format_tag(r["tag__scope"], r["tag__name"]),
                "archive_count": r["archive_count"],
                "catalog_count": catalog_map.get(r["tag_id"], 0),
                "missing_count": missing_map.get(r["tag_id"], 0),
                "top_languages": top_langs_by_tag.get(r["tag_id"], []),
            }
            for r in unwatched_rows
        ]
        return items, top_total, top_watched, has_more

    unwatched_artists, top_artists_total, top_artists_watched, artists_has_more = _unwatched_for_scope(
        "artist", artists_offset
    )
    unwatched_groups, top_groups_total, top_groups_watched, groups_has_more = _unwatched_for_scope(
        "group", groups_offset
    )
    unwatched_parodies, _, _, _ = _unwatched_for_scope("parody", 0)

    # Discover Avoid Candidates: tags & uploaders common in unarchived galleries of your top artists,
    # yet rare/absent in your owned archives!
    top_artist_ids = list(
        at_qs.filter(tag__scope="artist")
        .values("tag_id")
        .annotate(c=Count("archive_id", distinct=True))
        .order_by("-c")
        .values_list("tag_id", flat=True)[:30]
    )

    avoid_tags: list[dict[str, Any]] = []
    avoid_uploaders: list[dict[str, Any]] = []
    ban_rules = active_ban_rules()

    if top_artist_ids:
        through_g: Any = Gallery.tags.through
        has_archive = Exists(Archive.objects.filter(gallery_id=OuterRef("pk"), binned=False, file_deleted=False))
        fav_artist_galleries = Gallery.objects.eligible_for_use().filter(
            Exists(through_g.objects.filter(gallery_id=OuterRef("pk"), tag_id__in=top_artist_ids))
        )
        missing_fav_qs = fav_artist_galleries.filter(~has_archive)
        owned_fav_qs = fav_artist_galleries.filter(has_archive)

        missing_tag_rows = list(
            through_g.objects.filter(
                gallery_id__in=missing_fav_qs.values("pk"),
                tag__scope__in=["language", "other", "female", "male", "mixed"],
            )
            .values("tag_id", "tag__scope", "tag__name")
            .annotate(missing_cnt=Count("gallery_id", distinct=True))
            .filter(missing_cnt__gte=2)
            .order_by("-missing_cnt")[:40]
        )
        if missing_tag_rows:
            cand_tids = [r["tag_id"] for r in missing_tag_rows]
            owned_tag_counts = dict(
                through_g.objects.filter(
                    gallery_id__in=owned_fav_qs.values("pk"),
                    tag_id__in=cand_tids,
                )
                .values("tag_id")
                .annotate(c=Count("gallery_id", distinct=True))
                .values_list("tag_id", "c")
            )
            for r in missing_tag_rows:
                m_cnt = r["missing_cnt"]
                o_cnt = owned_tag_counts.get(r["tag_id"], 0)
                skip_ratio = m_cnt / (m_cnt + o_cnt)
                # Surface tags where >= 75% of occurrences by your artists were NOT archived
                if skip_ratio >= 0.75:
                    tag_str = format_tag(r["tag__scope"], r["tag__name"])
                    avoid_tags.append(
                        {
                            "id": r["tag_id"],
                            "tag": tag_str,
                            "scope": r["tag__scope"],
                            "name": r["tag__name"],
                            "missing_count": m_cnt,
                            "owned_count": o_cnt,
                            "skip_rate": round(skip_ratio * 100),
                            "globally_banned": tag_str in ban_rules.tags,
                        }
                    )
            avoid_tags.sort(key=lambda x: (-x["skip_rate"], -x["missing_count"], x["tag"]))
            avoid_tags = avoid_tags[:12]

        missing_up_rows = list(
            missing_fav_qs.exclude(Q(uploader__isnull=True) | Q(uploader=""))
            .values("uploader")
            .annotate(missing_cnt=Count("pk"))
            .filter(missing_cnt__gte=2)
            .order_by("-missing_cnt")[:30]
        )
        if missing_up_rows:
            cand_ups = [r["uploader"] for r in missing_up_rows]
            owned_up_counts = dict(
                owned_fav_qs.filter(uploader__in=cand_ups)
                .values("uploader")
                .annotate(c=Count("pk"))
                .values_list("uploader", "c")
            )
            for r in missing_up_rows:
                up = r["uploader"]
                m_cnt = r["missing_cnt"]
                o_cnt = owned_up_counts.get(up, 0)
                skip_ratio = m_cnt / (m_cnt + o_cnt)
                if skip_ratio >= 0.75:
                    avoid_uploaders.append(
                        {
                            "uploader": up,
                            "missing_count": m_cnt,
                            "owned_count": o_cnt,
                            "skip_rate": round(skip_ratio * 100),
                            "globally_banned": up in ban_rules.uploaders,
                        }
                    )
            avoid_uploaders.sort(key=lambda x: (-x["skip_rate"], -x["missing_count"], x["uploader"]))
            avoid_uploaders = avoid_uploaders[:12]

    return {
        "summary": {
            "total_archives": total_archives,
            "active_wanted": active_wanted_count,
            "top_artists_total": top_artists_total,
            "top_artists_watched": top_artists_watched,
            "top_groups_total": top_groups_total,
            "top_groups_watched": top_groups_watched,
        },
        "unwatched_artists": unwatched_artists,
        "unwatched_groups": unwatched_groups,
        "unwatched_parodies": unwatched_parodies,
        "pagination": {
            "artists": {"offset": artists_offset, "limit": limit, "has_more": artists_has_more},
            "groups": {"offset": groups_offset, "limit": limit, "has_more": groups_has_more},
        },
        "avoid_tags": avoid_tags,
        "avoid_uploaders": avoid_uploaders,
    }


def suggest_items(query: str, *, kind: str = "all", limit: int = 10) -> dict[str, Any]:
    """Fast categorized autocomplete for tags, uploaders, providers, categories, and seed items."""
    q = (query or "").strip()
    limit = max(3, min(int(limit or 10), 25))
    results: dict[str, list[dict[str, Any]]] = {
        "tags": [],
        "uploaders": [],
        "providers": [],
        "categories": [],
        "archives": [],
        "galleries": [],
        "wanted": [],
    }

    if kind in ("all", "tags"):
        tag_qs = Tag.objects.all()
        if q:
            if ":" in q:
                sc, nm = q.split(":", 1)
                sc = sc.strip().replace(" ", "_")
                nm = nm.strip().replace(" ", "_")
                if sc and nm:
                    tag_qs = tag_qs.filter(scope__icontains=sc, name__icontains=nm)
                elif sc:
                    tag_qs = tag_qs.filter(scope__icontains=sc)
                elif nm:
                    tag_qs = tag_qs.filter(name__icontains=nm)
            else:
                q_under = q.replace(" ", "_")
                tag_qs = tag_qs.filter(Q(name__icontains=q_under) | Q(scope__icontains=q_under))
        tag_rows = list(
            tag_qs.annotate(gallery_count=Count("gallery", distinct=True))
            .order_by("-gallery_count", "scope", "name")[:limit]
        )
        watched_map = _active_watched_counts_for_tags([t.pk for t in tag_rows])
        results["tags"] = [
            {
                "id": t.pk,
                "scope": t.scope,
                "name": t.name,
                "tag": str(t),
                "count": getattr(t, "gallery_count", 0),
                "watched_count": watched_map.get(t.pk, 0),
            }
            for t in tag_rows
        ]

    if kind in ("all", "uploaders"):
        up_qs = Gallery.objects.eligible_for_use().exclude(Q(uploader__isnull=True) | Q(uploader=""))
        if q:
            up_qs = up_qs.filter(uploader__icontains=q)
        up_rows = up_qs.values("uploader").annotate(count=Count("pk")).order_by("-count", "uploader")[:limit]
        results["uploaders"] = [{"value": r["uploader"], "count": r["count"]} for r in up_rows]

    if kind in ("all", "providers"):
        prov_qs = Provider.objects.all()
        if q:
            prov_qs = prov_qs.filter(Q(slug__icontains=q) | Q(name__icontains=q))
        results["providers"] = [
            {"value": p.slug, "label": p.name or p.slug} for p in prov_qs.order_by("name")[:limit]
        ]

    if kind in ("all", "categories"):
        cat_qs = Category.objects.all()
        if q:
            cat_qs = cat_qs.filter(name__icontains=q)
        results["categories"] = [{"value": c.name, "label": c.name} for c in cat_qs.order_by("name")[:limit]]

    if kind in ("seed", "archives") and q:
        arch_q = Q(title__icontains=q) | Q(title_jpn__icontains=q)
        if q.isdigit():
            arch_q |= Q(pk=int(q))
        results["archives"] = [
            {
                "id": a.pk,
                "title": a.best_title,
                "provider": a.gallery.provider if a.gallery else a.source_type,
                "filecount": a.filecount or 0,
            }
            for a in Archive.objects.select_related("gallery").filter(arch_q).order_by("-pk")[:limit]
        ]

    if kind in ("seed", "galleries") and q:
        gal_q = Q(title__icontains=q) | Q(title_jpn__icontains=q) | Q(gid__exact=q)
        if q.isdigit():
            gal_q |= Q(pk=int(q))
        results["galleries"] = [
            {
                "id": g.pk,
                "title": g.best_title,
                "provider": g.provider or "",
                "filecount": g.filecount or 0,
            }
            for g in Gallery.objects.eligible_for_use().filter(gal_q).order_by("-pk")[:limit]
        ]

    if kind in ("seed", "wanted"):
        wg_qs = WantedGallery.objects.all()
        if q:
            wg_q = Q(title__icontains=q) | Q(title_jpn__icontains=q) | Q(search_title__icontains=q)
            if q.isdigit():
                wg_q |= Q(pk=int(q))
            wg_qs = wg_qs.filter(wg_q)
        results["wanted"] = [
            {
                "id": wg.pk,
                "title": wg.title or f"Wanted #{wg.pk}",
                "found": bool(wg.found),
                "should_search": bool(wg.should_search),
            }
            for wg in wg_qs.order_by("-last_modified", "-pk")[:limit]
        ]

    return results


def seed_from_object(source_type: str, object_id: int, *, mode: str = "clone") -> dict[str, Any]:
    """Extract an initial TasteSpec payload from an Archive, Gallery, or WantedGallery."""
    source_type = (source_type or "").strip().lower()

    if source_type == "archive":
        archive = (
            Archive.objects.select_related("gallery")
            .prefetch_related("tags")
            .filter(pk=object_id)
            .first()
        )
        if archive is None:
            return {"valid": False, "error": f"Archive #{object_id} not found."}
        all_tags = [str(t) for t in archive.tags.all()]
        # Seed with artist, group, and language tags by default; return remaining tags as optional hints
        seed_tags = [t for t in all_tags if t.startswith(("artist:", "group:", "language:"))]
        if not seed_tags:
            seed_tags = all_tags[:5]
        extra_tags = [t for t in all_tags if t not in seed_tags]
        provider = archive.gallery.provider if archive.gallery and archive.gallery.provider else (archive.source_type or "")
        category = archive.gallery.category if archive.gallery and archive.gallery.category else ""
        return {
            "valid": True,
            "source_label": f"Archive #{archive.pk}: {archive.best_title}",
            "extra_tags": extra_tags,
            "seed": {
                "wanted_tags": seed_tags,
                "unwanted_tags": [],
                "wanted_providers": [provider] if provider else [],
                "unwanted_providers": [],
                "wanted_categories": [category] if category else [],
                "unwanted_categories": [],
                "wanted_uploaders": [],
                "unwanted_uploaders": [],
                "search_title": "",
                "unwanted_title": "",
                "editing_wanted_id": None,
            },
        }

    if source_type == "gallery":
        gallery = Gallery.objects.prefetch_related("tags").filter(pk=object_id).first()
        if gallery is None:
            return {"valid": False, "error": f"Gallery #{object_id} not found."}
        all_tags = [str(t) for t in gallery.tags.all()]
        seed_tags = [t for t in all_tags if t.startswith(("artist:", "group:", "language:"))]
        if not seed_tags:
            seed_tags = all_tags[:5]
        extra_tags = [t for t in all_tags if t not in seed_tags]
        return {
            "valid": True,
            "source_label": f"Gallery #{gallery.pk}: {gallery.best_title}",
            "extra_tags": extra_tags,
            "seed": {
                "wanted_tags": seed_tags,
                "unwanted_tags": [],
                "wanted_providers": [gallery.provider] if gallery.provider else [],
                "unwanted_providers": [],
                "wanted_categories": [gallery.category] if gallery.category else [],
                "unwanted_categories": [],
                "wanted_uploaders": [],
                "unwanted_uploaders": [],
                "search_title": "",
                "unwanted_title": "",
                "editing_wanted_id": None,
            },
        }

    if source_type == "wanted":
        wg = (
            WantedGallery.objects.prefetch_related(
                "wanted_tags",
                "unwanted_tags",
                "wanted_providers",
                "unwanted_providers",
                "categories",
            )
            .filter(pk=object_id)
            .first()
        )
        if wg is None:
            return {"valid": False, "error": f"WantedGallery #{object_id} not found."}
        cats = [c.name for c in wg.categories.all()]
        if wg.category and wg.category not in cats:
            cats.append(wg.category)
        return {
            "valid": True,
            "source_label": f"WantedGallery #{wg.pk}: {wg.title}",
            "extra_tags": [],
            "seed": {
                "editing_wanted_id": wg.pk if mode == "edit" else None,
                "title": wg.title or "",
                "title_jpn": wg.title_jpn or "",
                "wanted_tags": [str(t) for t in wg.wanted_tags.all()],
                "unwanted_tags": [str(t) for t in wg.unwanted_tags.all()],
                "wanted_providers": [p.slug for p in wg.wanted_providers.all()],
                "unwanted_providers": [p.slug for p in wg.unwanted_providers.all()],
                "wanted_categories": cats,
                "unwanted_categories": [],
                "wanted_uploaders": [],
                "unwanted_uploaders": [],
                "search_title": wg.search_title or "",
                "regexp_search_title": bool(wg.regexp_search_title),
                "regexp_search_title_icase": bool(wg.regexp_search_title_icase),
                "unwanted_title": wg.unwanted_title or "",
                "regexp_unwanted_title": bool(wg.regexp_unwanted_title),
                "regexp_unwanted_title_icase": bool(wg.regexp_unwanted_title_icase),
                "wanted_page_count_lower": wg.wanted_page_count_lower or 0,
                "wanted_page_count_upper": wg.wanted_page_count_upper or 0,
                "wait_for_time": str(wg.wait_for_time) if wg.wait_for_time else "",
                "wanted_tags_exclusive_scope": bool(wg.wanted_tags_exclusive_scope),
                "exclusive_scope_name": wg.exclusive_scope_name or "",
                "wanted_tags_accept_if_none_scope": wg.wanted_tags_accept_if_none_scope or "",
                "custom_match_expression": wg.match_expression or "",
                "reason": wg.reason or "",
                "book_type": wg.book_type or "",
                "publisher": wg.publisher or "",
                "backlog_url_query": wg.backlog_url_query or "",
                "release_date": wg.release_date.strftime("%Y-%m-%d") if wg.release_date else "",
                "should_search": bool(wg.should_search),
                "keep_searching": bool(wg.keep_searching),
                "notify_when_found": bool(wg.notify_when_found),
                "public": bool(wg.public),
                "restricted_to_links": bool(wg.restricted_to_links),
                "add_to_archive_group_id": wg.add_to_archive_group_id,
            },
        }

    return {"valid": False, "error": f"Unknown source type '{source_type}'."}


def _get_or_create_tags(tag_strings: list[str]) -> list[Tag]:
    tags: list[Tag] = []
    for raw in tag_strings:
        scope, name = normalize_tag_string(raw)
        if not name:
            continue
        tag_obj, _ = Tag.objects.get_or_create(scope=scope, name=name)
        tags.append(tag_obj)
    return tags


def _get_or_create_categories(category_names: list[str]) -> list[Category]:
    cats: list[Category] = []
    for name in category_names:
        cleaned = name.strip()
        if not cleaned:
            continue
        cat_obj, _ = Category.objects.get_or_create(name=cleaned)
        cats.append(cat_obj)
    return cats


def create_wanted_galleries_from_builder(
    payload: dict[str, Any],
    *,
    user: Any,
) -> dict[str, Any]:
    """Compile and persist 1 (or N batch) WantedGallery records, or update an existing one."""
    try:
        spec = TasteSpec.from_payload(payload)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

    if not spec.has_narrowing_criteria():
        return {
            "success": False,
            "error": "Add at least one taste criterion (tag, artist, language, provider, category, title, or page range) before saving.",
        }

    save_mode = str(payload.get("mode") or "create").strip().lower()
    skip_already_watched = _as_bool(payload.get("skip_already_watched"), True)
    run_local_match = _as_bool(payload.get("run_local_match"), False)
    allow_es_when_disabled = _as_bool(payload.get("allow_es_when_disabled"), False)
    es_match_enabled = bool(getattr(settings, "ES_MATCH_ENABLED", False))

    if save_mode == "update":
        if not spec.editing_wanted_id:
            return {"success": False, "error": "Missing editing_wanted_id for update mode."}
        if not (user.is_staff or user.has_perm("viewer.change_wantedgallery")):
            return {"success": False, "error": "You do not have permission to edit wanted galleries."}
    else:
        if not (user.is_staff or user.has_perm("viewer.add_wantedgallery")):
            return {"success": False, "error": "You do not have permission to create wanted galleries."}

    wanted_tag_map, _ = _resolve_tags_map(spec.wanted_tags)
    watched_counts = _active_watched_counts_for_tags(
        [t.pk for t in wanted_tag_map.values()],
        exclude_wanted_id=spec.editing_wanted_id if save_mode == "update" else None,
    )
    watched_tag_strings = {
        tag_str for tag_str, tag_obj in wanted_tag_map.items() if watched_counts.get(tag_obj.pk, 0) > 0
    }

    compiled = _build_compiled_rules(
        spec,
        watched_tag_strings=watched_tag_strings,
        es_match_enabled=es_match_enabled,
    )
    rules_to_write = compiled["rules"]
    if not rules_to_write:
        return {"success": False, "error": "No rules could be compiled from the current selection."}

    if save_mode == "update" and len(rules_to_write) > 1:
        return {
            "success": False,
            "error": "Update mode can only update a single Wanted Gallery. Switch strategy to Single or create new rules.",
        }

    if compiled["requires_es_match"] and not es_match_enabled and not allow_es_when_disabled:
        # Strip auto-compiled ES expression only if caller didn't explicitly opt in, OR tell caller clearly.
        return {
            "success": False,
            "error": (
                "This rule includes a match_expression (from uploaders, excluded categories, OR-mode, or custom ES syntax), "
                "but Elasticsearch match indexing is disabled — saving a match_expression while ES is disabled will prevent "
                "the rule from matching. Remove uploader/ES filters or enable Elasticsearch match first."
            ),
            "code": "es_match_disabled",
        }

    add_to_group: ArchiveGroup | None = None
    if spec.add_to_archive_group_id is not None:
        add_to_group = ArchiveGroup.objects.filter(
            pk=spec.add_to_archive_group_id,
            group_type=ArchiveGroup.GroupType.STATIC,
        ).first()

    wanted_provider_objs = list(Provider.objects.filter(slug__in=spec.wanted_providers)) if spec.wanted_providers else []
    unwanted_provider_objs = (
        list(Provider.objects.filter(slug__in=spec.unwanted_providers)) if spec.unwanted_providers else []
    )
    unwanted_tag_objs = _get_or_create_tags(spec.unwanted_tags)
    category_objs = _get_or_create_categories(spec.wanted_categories)

    created_items: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = []

    with transaction.atomic():
        if save_mode == "update":
            editing_id = spec.editing_wanted_id
            if editing_id is None:
                return {"success": False, "error": "Missing editing_wanted_id for update mode."}
            wg = WantedGallery.objects.filter(pk=editing_id).first()
            if wg is None:
                return {"success": False, "error": f"WantedGallery #{editing_id} no longer exists."}
            rule = rules_to_write[0]
            wg.title = rule["title"]
            wg.title_jpn = spec.title_jpn
            wg.search_title = spec.search_title
            wg.regexp_search_title = spec.regexp_search_title
            wg.regexp_search_title_icase = spec.regexp_search_title_icase
            wg.unwanted_title = spec.unwanted_title
            wg.regexp_unwanted_title = spec.regexp_unwanted_title
            wg.regexp_unwanted_title_icase = spec.regexp_unwanted_title_icase
            wg.wanted_page_count_lower = spec.wanted_page_count_lower
            wg.wanted_page_count_upper = spec.wanted_page_count_upper
            wg.wait_for_time = spec.wait_for_time
            wg.wanted_tags_exclusive_scope = spec.wanted_tags_exclusive_scope
            wg.exclusive_scope_name = spec.exclusive_scope_name
            wg.wanted_tags_accept_if_none_scope = spec.wanted_tags_accept_if_none_scope
            wg.match_expression = rule["match_expression"] or None
            wg.category = ""
            wg.reason = spec.reason
            wg.book_type = spec.book_type
            wg.publisher = spec.publisher
            wg.backlog_url_query = spec.backlog_url_query or None
            if spec.release_date is not None:
                wg.release_date = spec.release_date
            wg.should_search = spec.should_search
            wg.keep_searching = spec.keep_searching
            wg.notify_when_found = spec.notify_when_found
            wg.public = spec.public
            wg.restricted_to_links = spec.restricted_to_links
            wg.add_to_archive_group = add_to_group
            wg.save()

            wg.wanted_tags.set(_get_or_create_tags(rule["wanted_tags"]))
            wg.unwanted_tags.set(unwanted_tag_objs)
            wg.wanted_providers.set(wanted_provider_objs)
            wg.unwanted_providers.set(unwanted_provider_objs)
            wg.categories.set(category_objs)

            event_log(user, "CHANGE_WANTED_GALLERY", content_object=wg, result="changed")
            created_items.append(
                {
                    "id": wg.pk,
                    "title": wg.title,
                    "url": reverse("viewer:wanted-gallery", args=[wg.pk]),
                    "action": "updated",
                }
            )
        else:
            is_batch = len(rules_to_write) > 1
            for rule in rules_to_write:
                if is_batch and skip_already_watched and rule.get("already_watched"):
                    skipped_items.append(
                        {
                            "title": rule["title"],
                            "primary_tag": rule.get("primary_tag"),
                            "reason": "Already watched by an active Wanted Gallery",
                        }
                    )
                    continue

                wg = WantedGallery.objects.create(
                    title=rule["title"],
                    title_jpn=spec.title_jpn,
                    search_title=spec.search_title,
                    regexp_search_title=spec.regexp_search_title,
                    regexp_search_title_icase=spec.regexp_search_title_icase,
                    unwanted_title=spec.unwanted_title,
                    regexp_unwanted_title=spec.regexp_unwanted_title,
                    regexp_unwanted_title_icase=spec.regexp_unwanted_title_icase,
                    wanted_page_count_lower=spec.wanted_page_count_lower,
                    wanted_page_count_upper=spec.wanted_page_count_upper,
                    wait_for_time=spec.wait_for_time,
                    wanted_tags_exclusive_scope=spec.wanted_tags_exclusive_scope,
                    exclusive_scope_name=spec.exclusive_scope_name,
                    wanted_tags_accept_if_none_scope=spec.wanted_tags_accept_if_none_scope,
                    match_expression=rule["match_expression"] or None,
                    reason=spec.reason,
                    book_type=spec.book_type,
                    publisher=spec.publisher,
                    backlog_url_query=spec.backlog_url_query or None,
                    release_date=spec.release_date or django_tz.now(),
                    should_search=spec.should_search,
                    keep_searching=spec.keep_searching,
                    notify_when_found=spec.notify_when_found,
                    public=spec.public,
                    restricted_to_links=spec.restricted_to_links,
                    add_to_archive_group=add_to_group,
                )
                wg.wanted_tags.set(_get_or_create_tags(rule["wanted_tags"]))
                wg.unwanted_tags.set(unwanted_tag_objs)
                wg.wanted_providers.set(wanted_provider_objs)
                wg.unwanted_providers.set(unwanted_provider_objs)
                wg.categories.set(category_objs)

                event_log(user, "CREATE_WANTED_GALLERY", content_object=wg, result="added")
                created_items.append(
                    {
                        "id": wg.pk,
                        "title": wg.title,
                        "url": reverse("viewer:wanted-gallery", args=[wg.pk]),
                        "action": "created",
                    }
                )

    queued_match_count = 0
    if run_local_match and user.is_staff and created_items:
        for item in created_items:
            client.enqueue(
                args=[item["id"]],
                task_type="wanted_local_search_worker",
                override_options={"mode": "rule_matches", "provider_filter": ""},
                user=user,
            )
            queued_match_count += 1

    if not created_items and skipped_items:
        return {
            "success": False,
            "error": f"All {len(skipped_items)} rule(s) were skipped because they are already watched. Uncheck 'Skip already watched' to create them anyway.",
            "skipped": skipped_items,
        }

    return {
        "success": True,
        "created": created_items,
        "skipped": skipped_items,
        "queued_local_match": queued_match_count,
    }
