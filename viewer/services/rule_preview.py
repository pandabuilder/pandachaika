"""Dry-run preview evaluation for WantedGallery rules and global ban filters.

Evaluates unsaved WantedGallery matching rules or candidate global ban filters
(``banned_tags``, ``banned_uploaders``, ``banned_search_queries``) against the
existing gallery database without modifying any records, returning match counts,
per-rule breakdowns, broad-rule warnings, and sample hits.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
import logging
import re
import uuid
from typing import Any

import elasticsearch
from django.conf import settings
from django.db import DataError
from django.db.models import Count, Exists, F, OuterRef, Q, QuerySet
from django.urls import reverse
from django.utils.dateparse import parse_duration
import django.utils.timezone as django_tz
import yaml

from viewer.models import Archive, Category, FoundGallery, Gallery, Provider, Tag, WantedGallery
from viewer.services.es_availability import is_es_unavailable
from viewer.services.wanted_tag_remap import format_tag, normalize_tag_string
from viewer.utils.elasticsearch import gallery_data_to_es_repr

logger = logging.getLogger(__name__)

DEFAULT_WANTED_SAMPLE_LIMIT = 12
DEFAULT_BAN_SAMPLE_LIMIT = 15
MAX_SAMPLE_LIMIT = 50

# Thresholds used to flag rules that look overly broad so collaborators catch them before saving.
BROAD_MATCH_COUNT_THRESHOLD = 100
BROAD_MATCH_SHARE_THRESHOLD = 0.05  # 5% of eligible galleries (when >= BROAD_SHARE_MIN_COUNT)
BROAD_SHARE_MIN_COUNT = 10

# Upper bounds for Elasticsearch query_string evaluation during a synchronous preview.
ES_GALLERY_INDEX_ID_CAP = 10_000
ES_MATCH_INDEX_EVAL_CAP = 200


@dataclass
class _ESQueryEvalResult:
    evaluated: bool = False
    mode: str = "none"  # "gallery_index" | "match_index" | "none"
    matched_ids: set[int] = field(default_factory=set)
    total_hits: int = 0
    capped: bool = False
    cap_limit: int = 0
    error: str = ""
    warnings: list[str] = field(default_factory=list)


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("1", "true", "yes", "on")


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


def _clamp_sample_limit(value: Any, default: int) -> int:
    if value in (None, ""):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(parsed, MAX_SAMPLE_LIMIT))


def _as_str_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [line.strip() for line in value.splitlines() if line.strip()]
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            if item is None:
                continue
            text = str(item).strip()
            if text:
                out.append(text)
        return out
    return [str(value).strip()] if str(value).strip() else []


def _parse_wait_for_time(value: Any) -> timedelta | None:
    if value is None or value == "":
        return None
    if isinstance(value, timedelta):
        return value
    text = str(value).strip()
    if not text:
        return None
    parsed = parse_duration(text)
    if parsed is None:
        raise ValueError(f"Invalid wait_for_time duration: '{text}' (expected e.g. '1 00:00:00' or '02:30:00').")
    if parsed < timedelta(0):
        raise ValueError("wait_for_time cannot be negative.")
    return parsed


def _validate_regex(pattern: str, field_name: str) -> None:
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid {field_name} regular expression: {exc}") from exc


def _resolve_tags(values: Any) -> tuple[list[Tag], list[str]]:
    """Resolve tag PKs or ``scope:name`` strings into Tag instances + list of unresolved strings."""
    raw_items = _as_str_list(values)
    if not raw_items:
        return [], []

    pks: list[int] = []
    text_items: list[str] = []
    for item in raw_items:
        if item.isdigit():
            pks.append(int(item))
        else:
            text_items.append(item)

    found_by_pk: dict[int, Tag] = {}
    if pks:
        for tag in Tag.objects.filter(pk__in=pks).only("pk", "scope", "name"):
            found_by_pk[tag.pk] = tag

    found_by_str: dict[tuple[str, str], Tag] = {}
    if text_items:
        q = Q()
        for raw in text_items:
            scope, name = normalize_tag_string(raw)
            q |= Q(scope=scope, name=name)
        for tag in Tag.objects.filter(q).only("pk", "scope", "name"):
            found_by_str[(tag.scope, tag.name)] = tag

    resolved: list[Tag] = []
    seen_pks: set[int] = set()
    missing: list[str] = []

    for item in raw_items:
        if item.isdigit():
            tag_obj = found_by_pk.get(int(item))
            if tag_obj is not None:
                if tag_obj.pk not in seen_pks:
                    seen_pks.add(tag_obj.pk)
                    resolved.append(tag_obj)
            else:
                missing.append(f"#{item}")
        else:
            key = normalize_tag_string(item)
            tag_obj = found_by_str.get(key)
            if tag_obj is not None:
                if tag_obj.pk not in seen_pks:
                    seen_pks.add(tag_obj.pk)
                    resolved.append(tag_obj)
            else:
                missing.append(format_tag(*key))

    return resolved, missing


def _resolve_providers(values: Any) -> list[str]:
    """Resolve provider PKs or slugs into provider slug strings."""
    raw_items = _as_str_list(values)
    if not raw_items:
        return []
    pks = [int(x) for x in raw_items if x.isdigit()]
    slugs_direct = [x for x in raw_items if not x.isdigit()]
    slugs: list[str] = []
    if pks:
        slugs.extend(Provider.objects.filter(pk__in=pks).values_list("slug", flat=True))
    slugs.extend(slugs_direct)
    return list(dict.fromkeys(slugs))


def _resolve_categories(values: Any) -> list[str]:
    """Resolve Category PKs or category names into category name strings."""
    raw_items = _as_str_list(values)
    if not raw_items:
        return []
    pks = [int(x) for x in raw_items if x.isdigit()]
    names_direct = [x for x in raw_items if not x.isdigit()]
    names: list[str] = []
    if pks:
        names.extend(Category.objects.filter(pk__in=pks).values_list("name", flat=True))
    names.extend(names_direct)
    return list(dict.fromkeys(names))


def _serialize_gallery_sample(
    galleries: list[Gallery],
    *,
    already_found_ids: set[int] | None = None,
    reasons_by_gallery_id: dict[int, list[str]] | None = None,
) -> list[dict[str, Any]]:
    if not galleries:
        return []
    gallery_ids = [g.pk for g in galleries]
    archive_counts = dict(
        Archive.objects.filter(gallery_id__in=gallery_ids)
        .values("gallery_id")
        .annotate(c=Count("id"))
        .values_list("gallery_id", "c")
    )
    items: list[dict[str, Any]] = []
    for g in galleries:
        item: dict[str, Any] = {
            "id": g.pk,
            "gid": g.gid,
            "title": g.best_title,
            "title_jpn": g.title_jpn or "",
            "provider": g.provider or "",
            "category": g.category or "",
            "filecount": g.filecount or 0,
            "filesize": g.filesize or 0,
            "uploader": g.uploader or "",
            "posted": g.posted.isoformat() if g.posted else None,
            "url": reverse("viewer:gallery", args=[g.pk]),
            "thumbnail": g.thumbnail.url if g.thumbnail and g.thumbnail.name else None,
            "archive_count": archive_counts.get(g.pk, 0),
        }
        if already_found_ids is not None:
            item["already_found"] = g.pk in already_found_ids
        if reasons_by_gallery_id is not None:
            item["reasons"] = reasons_by_gallery_id.get(g.pk, [])
        items.append(item)
    return items


def _evaluate_es_query_string(
    q_string: str,
    candidate_qs: QuerySet[Gallery],
    *,
    candidate_count: int | None = None,
    restrict_to_candidates: bool = True,
) -> _ESQueryEvalResult:
    """Evaluate an Elasticsearch ``query_string`` expression against galleries.

    Prefers the full gallery ES index (``ES_GALLERY_INDEX_NAME``) when available so
    evaluation is O(1) ES calls regardless of database size. Falls back to a single
    bulk upsert/search/delete batch against ``ES_MATCH_INDEX_NAME`` (capped at
    ``ES_MATCH_INDEX_EVAL_CAP`` most recent candidate galleries) when only match
    indexing is enabled.
    """
    es_client = getattr(settings, "ES_CLIENT", None)
    es_enabled = bool(getattr(settings, "ES_ENABLED", False))
    es_match_enabled = bool(getattr(settings, "ES_MATCH_ENABLED", False))

    if es_client is None or (not es_enabled and not es_match_enabled):
        return _ESQueryEvalResult(
            evaluated=False,
            mode="none",
            warnings=[
                "Elasticsearch is not enabled; query_string expression was not evaluated."
            ],
        )

    from elasticsearch.dsl import Search

    gallery_index = getattr(settings, "ES_GALLERY_INDEX_NAME", "")
    match_index = getattr(settings, "ES_MATCH_INDEX_NAME", "")

    use_gallery_index = False
    if es_enabled and gallery_index and ".keyword" not in q_string:
        try:
            use_gallery_index = bool(es_client.indices.exists(index=gallery_index))
        except Exception as exc:
            if is_es_unavailable(exc):
                return _ESQueryEvalResult(
                    evaluated=False,
                    mode="none",
                    warnings=["Elasticsearch could not be reached; query_string expression was not evaluated."],
                )
            raise

    if use_gallery_index:
        return _evaluate_via_gallery_index(
            es_client=es_client,
            index_name=gallery_index,
            q_string=q_string,
            candidate_qs=candidate_qs,
            candidate_count=candidate_count,
            restrict_to_candidates=restrict_to_candidates,
            search_cls=Search,
        )

    use_match_index = False
    if es_match_enabled and match_index:
        try:
            use_match_index = bool(es_client.indices.exists(index=match_index))
        except Exception as exc:
            if is_es_unavailable(exc):
                return _ESQueryEvalResult(
                    evaluated=False,
                    mode="none",
                    warnings=["Elasticsearch could not be reached; query_string expression was not evaluated."],
                )
            raise

    if use_match_index:
        return _evaluate_via_match_index(
            es_client=es_client,
            index_name=match_index,
            q_string=q_string,
            candidate_qs=candidate_qs,
            candidate_count=candidate_count,
            search_cls=Search,
        )

    return _ESQueryEvalResult(
        evaluated=False,
        mode="none",
        warnings=["No Elasticsearch gallery or match index exists; query_string expression was not evaluated."],
    )


def _evaluate_via_gallery_index(
    *,
    es_client: Any,
    index_name: str,
    q_string: str,
    candidate_qs: QuerySet[Gallery],
    candidate_count: int | None,
    restrict_to_candidates: bool,
    search_cls: Any,
) -> _ESQueryEvalResult:
    result = _ESQueryEvalResult(evaluated=True, mode="gallery_index")
    s = (
        search_cls(using=es_client, index=index_name)
        .source(False)
        .query("query_string", query=q_string, fields=["title", "title_jpn", "tags.full"])
    )

    if restrict_to_candidates and candidate_count is not None and candidate_count <= 2000:
        cand_ids = [str(pk) for pk in candidate_qs.values_list("pk", flat=True)]
        if not cand_ids:
            return result
        s = s.filter("ids", values=cand_ids)
        fetch_size = len(cand_ids)
    else:
        fetch_size = min(ES_GALLERY_INDEX_ID_CAP, getattr(settings, "MAX_RESULT_WINDOW", ES_GALLERY_INDEX_ID_CAP))

    s = s.extra(size=fetch_size, track_total_hits=True)
    try:
        response = s.execute()
    except elasticsearch.BadRequestError as exc:
        result.evaluated = False
        result.error = f"Invalid Elasticsearch query_string '{q_string}': {exc}"
        return result
    except Exception as exc:
        if is_es_unavailable(exc):
            result.evaluated = False
            result.warnings.append("Elasticsearch could not be reached; query_string expression was not evaluated.")
            return result
        raise

    total_hits = int(getattr(response.hits.total, "value", len(response.hits)))
    matched_ids: set[int] = set()
    for hit in response.hits:
        raw_id = getattr(hit.meta, "id", None)
        if raw_id is not None and str(raw_id).isdigit():
            matched_ids.add(int(raw_id))

    result.matched_ids = matched_ids
    result.total_hits = total_hits
    if total_hits > fetch_size:
        result.capped = True
        result.cap_limit = fetch_size
        result.warnings.append(
            f"Elasticsearch query matched {total_hits} galleries; intersection/sampling was capped at the top {fetch_size} hits."
        )
    if getattr(settings, "ES_ONLY_INDEX_PUBLIC", False):
        result.warnings.append(
            "Elasticsearch gallery index only includes public galleries (ES_ONLY_INDEX_PUBLIC is enabled)."
        )
    return result


def _evaluate_via_match_index(
    *,
    es_client: Any,
    index_name: str,
    q_string: str,
    candidate_qs: QuerySet[Gallery],
    candidate_count: int | None,
    search_cls: Any,
) -> _ESQueryEvalResult:
    from elasticsearch.helpers import bulk

    result = _ESQueryEvalResult(evaluated=True, mode="match_index")
    total_candidates = candidate_count if candidate_count is not None else candidate_qs.count()
    if total_candidates == 0:
        return result

    ordered_candidates = list(
        candidate_qs.order_by(F("posted").desc(nulls_last=True), "-pk")
        .prefetch_related("tags")[:ES_MATCH_INDEX_EVAL_CAP]
    )
    if total_candidates > ES_MATCH_INDEX_EVAL_CAP:
        result.capped = True
        result.cap_limit = ES_MATCH_INDEX_EVAL_CAP
        result.warnings.append(
            f"Evaluated query_string against the {ES_MATCH_INDEX_EVAL_CAP} most recent candidate galleries "
            f"(out of {total_candidates}) because the full gallery Elasticsearch index is not enabled."
        )

    temp_id_to_pk: dict[str, int] = {}
    upsert_actions: list[dict[str, Any]] = []
    for gallery in ordered_candidates:
        temp_id = f"dryrun-{uuid.uuid4()}"
        temp_id_to_pk[temp_id] = gallery.pk
        upsert_actions.append(
            {
                "_op_type": "index",
                "_index": index_name,
                "_id": temp_id,
                "_source": gallery_data_to_es_repr(gallery.as_gallery_data()),
            }
        )

    try:
        bulk(es_client, upsert_actions, refresh=True, raise_on_error=True)
        s = (
            search_cls(using=es_client, index=index_name)
            .source(False)
            .filter("ids", values=list(temp_id_to_pk.keys()))
            .query("query_string", query=q_string, fields=["title", "title_jpn", "tags.full"])
            .extra(size=len(temp_id_to_pk), track_total_hits=True)
        )
        response = s.execute()
        matched_ids: set[int] = set()
        for hit in response.hits:
            raw_id = getattr(hit.meta, "id", None)
            if raw_id in temp_id_to_pk:
                matched_ids.add(temp_id_to_pk[raw_id])
        result.matched_ids = matched_ids
        result.total_hits = len(matched_ids)
    except elasticsearch.BadRequestError as exc:
        result.evaluated = False
        result.error = f"Invalid Elasticsearch query_string '{q_string}': {exc}"
    except Exception as exc:
        if is_es_unavailable(exc):
            result.evaluated = False
            result.warnings.append("Elasticsearch could not be reached; query_string expression was not evaluated.")
        else:
            raise
    finally:
        delete_actions = [
            {"_op_type": "delete", "_index": index_name, "_id": temp_id} for temp_id in temp_id_to_pk
        ]
        try:
            if delete_actions:
                bulk(es_client, delete_actions, raise_on_error=False)
        except Exception:
            logger.warning("Failed to clean up temporary dry-run documents from %s", index_name, exc_info=True)

    return result


def _describe_wanted_rule(
    *,
    search_title: str,
    regexp_search_title: bool,
    regexp_search_title_icase: bool,
    unwanted_title: str,
    regexp_unwanted_title: bool,
    regexp_unwanted_title_icase: bool,
    wanted_tags: list[Tag],
    unwanted_tags: list[Tag],
    wanted_tags_exclusive_scope: bool,
    exclusive_scope_name: str,
    wanted_tags_accept_if_none_scope: str,
    category: str,
    categories: list[str],
    wanted_providers: list[str],
    unwanted_providers: list[str],
    wanted_page_count_lower: int,
    wanted_page_count_upper: int,
    wait_for_time: timedelta | None,
    match_expression: str,
) -> list[str]:
    parts: list[str] = []
    if search_title:
        if regexp_search_title:
            flag = " (icase)" if regexp_search_title_icase else ""
            parts.append(f"title ~ /{search_title}/{flag}")
        else:
            parts.append(f'title contains "{search_title}"')
    if unwanted_title:
        if regexp_unwanted_title:
            flag = " (icase)" if regexp_unwanted_title_icase else ""
            parts.append(f"title !~ /{unwanted_title}/{flag}")
        else:
            parts.append(f'exclude title "{unwanted_title}"')
    if wanted_tags:
        parts.append("wanted tags: " + ", ".join(str(t) for t in wanted_tags))
        if wanted_tags_exclusive_scope:
            if exclusive_scope_name:
                parts.append(f"exclusive scope: {exclusive_scope_name}")
            else:
                parts.append("exclusive scope")
        if wanted_tags_accept_if_none_scope:
            parts.append(f"accept-if-none scope: {wanted_tags_accept_if_none_scope}")
    if unwanted_tags:
        parts.append("unwanted tags: " + ", ".join(str(t) for t in unwanted_tags))
    if category:
        parts.append(f"category: {category}")
    if categories:
        parts.append("categories: " + ", ".join(categories))
    if wanted_providers:
        parts.append("providers: " + ", ".join(wanted_providers))
    if unwanted_providers:
        parts.append("exclude providers: " + ", ".join(unwanted_providers))
    if wanted_page_count_lower or wanted_page_count_upper:
        lo = str(wanted_page_count_lower) if wanted_page_count_lower else "0"
        hi = str(wanted_page_count_upper) if wanted_page_count_upper else "∞"
        parts.append(f"pages: {lo}–{hi}")
    if wait_for_time:
        parts.append(f"wait_for_time: {wait_for_time}")
    if match_expression:
        parts.append(f"match_expression: {match_expression}")
    return parts


def preview_wanted_gallery_rule(
    params: dict[str, Any],
    *,
    wanted_gallery_id: int | None = None,
    sample_limit: int = DEFAULT_WANTED_SAMPLE_LIMIT,
) -> dict[str, Any]:
    """Dry-run a candidate WantedGallery rule against eligible galleries in the DB.

    Mirrors the matching logic of ``viewer.services.wanted_matching.WantedMatchingService``
    without saving or creating any rows.
    """
    sample_limit = _clamp_sample_limit(sample_limit, DEFAULT_WANTED_SAMPLE_LIMIT)

    search_title = str(params.get("search_title") or "").strip()
    regexp_search_title = _as_bool(params.get("regexp_search_title"))
    regexp_search_title_icase = _as_bool(params.get("regexp_search_title_icase"))
    unwanted_title = str(params.get("unwanted_title") or "").strip()
    regexp_unwanted_title = _as_bool(params.get("regexp_unwanted_title"))
    regexp_unwanted_title_icase = _as_bool(params.get("regexp_unwanted_title_icase"))
    wanted_tags_exclusive_scope = _as_bool(params.get("wanted_tags_exclusive_scope"))
    exclusive_scope_name = str(params.get("exclusive_scope_name") or "").strip()
    wanted_tags_accept_if_none_scope = str(params.get("wanted_tags_accept_if_none_scope") or "").strip()
    category = str(params.get("category") or "").strip()
    match_expression = str(params.get("match_expression") or "").strip()

    try:
        if search_title and regexp_search_title:
            _validate_regex(search_title, "search_title")
        if unwanted_title and regexp_unwanted_title:
            _validate_regex(unwanted_title, "unwanted_title")
        wanted_page_count_lower = _as_nonneg_int(params.get("wanted_page_count_lower"), "wanted_page_count_lower")
        wanted_page_count_upper = _as_nonneg_int(params.get("wanted_page_count_upper"), "wanted_page_count_upper")
        if wanted_page_count_lower and wanted_page_count_upper and wanted_page_count_lower > wanted_page_count_upper:
            raise ValueError(
                f"Min page count ({wanted_page_count_lower}) cannot exceed max page count ({wanted_page_count_upper})."
            )
        wait_for_time = _parse_wait_for_time(params.get("wait_for_time"))
    except ValueError as exc:
        return {"valid": False, "error": str(exc)}

    wanted_tags, missing_wanted_tags = _resolve_tags(params.get("wanted_tags"))
    unwanted_tags, missing_unwanted_tags = _resolve_tags(params.get("unwanted_tags"))
    categories = _resolve_categories(params.get("categories"))
    wanted_providers = _resolve_providers(params.get("wanted_providers"))
    unwanted_providers = _resolve_providers(params.get("unwanted_providers"))

    warnings: list[str] = []
    if missing_wanted_tags:
        warnings.append(
            "Wanted tag(s) not found in database (would match 0 galleries unless created): "
            + ", ".join(missing_wanted_tags)
        )
    if missing_unwanted_tags:
        warnings.append(
            "Unwanted tag(s) not found in database: " + ", ".join(missing_unwanted_tags)
        )

    rule_parts = _describe_wanted_rule(
        search_title=search_title,
        regexp_search_title=regexp_search_title,
        regexp_search_title_icase=regexp_search_title_icase,
        unwanted_title=unwanted_title,
        regexp_unwanted_title=regexp_unwanted_title,
        regexp_unwanted_title_icase=regexp_unwanted_title_icase,
        wanted_tags=wanted_tags,
        unwanted_tags=unwanted_tags,
        wanted_tags_exclusive_scope=wanted_tags_exclusive_scope,
        exclusive_scope_name=exclusive_scope_name,
        wanted_tags_accept_if_none_scope=wanted_tags_accept_if_none_scope,
        category=category,
        categories=categories,
        wanted_providers=wanted_providers,
        unwanted_providers=unwanted_providers,
        wanted_page_count_lower=wanted_page_count_lower,
        wanted_page_count_upper=wanted_page_count_upper,
        wait_for_time=wait_for_time,
        match_expression=match_expression,
    )

    has_narrowing_criteria = bool(
        search_title
        or unwanted_title
        or wanted_tags
        or missing_wanted_tags
        or unwanted_tags
        or category
        or categories
        or wanted_providers
        or unwanted_providers
        or wanted_page_count_lower
        or wanted_page_count_upper
        or wait_for_time
        or match_expression
    )
    if not has_narrowing_criteria:
        warnings.append("No matching criteria set — this rule would match every eligible gallery in the database.")

    base_qs = Gallery.objects.eligible_for_use()
    total_eligible = base_qs.count()

    # If a wanted tag string isn't in the DB at all (and isn't waived by accept_if_none_scope),
    # no existing gallery can satisfy it.
    impossible_missing_tag = False
    if missing_wanted_tags:
        if wanted_tags_accept_if_none_scope:
            prefix = wanted_tags_accept_if_none_scope + ":"
            if any(not t.startswith(prefix) for t in missing_wanted_tags):
                impossible_missing_tag = True
        else:
            impossible_missing_tag = True

    galleries = base_qs

    if impossible_missing_tag:
        galleries = galleries.none()
    else:
        if search_title:
            if regexp_search_title:
                if regexp_search_title_icase:
                    q_search = Q(title__iregex=search_title) | Q(title_jpn__iregex=search_title)
                else:
                    q_search = Q(title__regex=search_title) | Q(title_jpn__regex=search_title)
            else:
                q_formatted = "%" + search_title.replace(" ", "%") + "%"
                q_search = (
                    Q(title__ss=q_formatted, title__isnull=False) & ~Q(title__exact="")
                ) | (
                    Q(title_jpn__ss=q_formatted, title_jpn__isnull=False) & ~Q(title_jpn__exact="")
                )
            galleries = galleries.filter(q_search)

        if unwanted_title:
            if regexp_unwanted_title:
                if regexp_unwanted_title_icase:
                    q_unwanted = ~Q(title__iregex=unwanted_title) & ~Q(title_jpn__iregex=unwanted_title)
                else:
                    q_unwanted = ~Q(title__regex=unwanted_title) & ~Q(title_jpn__regex=unwanted_title)
            else:
                q_formatted = "%" + unwanted_title.replace(" ", "%") + "%"
                q_unwanted = ~Q(title__ss=q_formatted) & ~Q(title_jpn__ss=q_formatted)
            galleries = galleries.filter(q_unwanted)

        if wait_for_time:
            galleries = galleries.filter(Q(posted__isnull=True) | Q(posted__lte=django_tz.now() - wait_for_time))

        if category:
            galleries = galleries.filter(category__iexact=category)

        if categories:
            galleries = galleries.filter(category__in=categories)

        if wanted_page_count_lower:
            galleries = galleries.filter(filecount__gte=wanted_page_count_lower)

        if wanted_page_count_upper:
            galleries = galleries.filter(filecount__lte=wanted_page_count_upper)

        if wanted_providers:
            galleries = galleries.filter(provider__in=wanted_providers)

        if unwanted_providers:
            galleries = galleries.exclude(provider__in=unwanted_providers)

        through: Any = Gallery.tags.through

        if wanted_tags or (missing_wanted_tags and wanted_tags_accept_if_none_scope):
            accept_scope = wanted_tags_accept_if_none_scope
            required_tags = [t for t in wanted_tags if not accept_scope or t.scope != accept_scope]
            optional_scope_tags = [t for t in wanted_tags if accept_scope and t.scope == accept_scope]
            has_missing_optional = bool(
                accept_scope and any(t.startswith(accept_scope + ":") for t in missing_wanted_tags)
            )

            for req_tag in required_tags:
                galleries = galleries.filter(
                    Exists(through.objects.filter(gallery_id=OuterRef("pk"), tag_id=req_tag.pk))
                )

            if accept_scope and (optional_scope_tags or has_missing_optional):
                no_tag_in_scope = ~Exists(
                    through.objects.filter(gallery_id=OuterRef("pk"), tag__scope=accept_scope)
                )
                if has_missing_optional:
                    # The missing tag cannot exist on any gallery, so only galleries with NO tags in accept_scope match.
                    galleries = galleries.filter(no_tag_in_scope)
                else:
                    has_all_optional = Q()
                    for opt_tag in optional_scope_tags:
                        has_all_optional &= Q(
                            Exists(through.objects.filter(gallery_id=OuterRef("pk"), tag_id=opt_tag.pk))
                        )
                    galleries = galleries.filter(has_all_optional | no_tag_in_scope)

            if wanted_tags_exclusive_scope and wanted_tags:
                wanted_scopes = {
                    (t.scope if t.scope else t.name)
                    for t in wanted_tags
                    if len(str(t)) > 1
                }
                if exclusive_scope_name:
                    scopes_to_check = {exclusive_scope_name} if exclusive_scope_name in wanted_scopes else set()
                else:
                    scopes_to_check = wanted_scopes

                for scope_name in sorted(scopes_to_check):
                    # Only enforce exclusivity on galleries that actually have a matching wanted tag in this scope.
                    wanted_in_scope_ids = [
                        t.pk for t in wanted_tags if (t.scope if t.scope else t.name) == scope_name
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
                    galleries = galleries.filter(~has_wanted_in_scope | ~multiple_in_scope)

        if unwanted_tags:
            unwanted_tag_ids = [t.pk for t in unwanted_tags]
            galleries = galleries.filter(
                ~Exists(through.objects.filter(gallery_id=OuterRef("pk"), tag_id__in=unwanted_tag_ids))
            )

    try:
        sql_count = galleries.count()
    except DataError as exc:
        return {"valid": False, "error": f"Database rejected pattern/filter: {exc}"}

    es_evaluated: bool | None = None
    if match_expression:
        es_res = _evaluate_es_query_string(
            match_expression,
            galleries,
            candidate_count=sql_count,
            restrict_to_candidates=True,
        )
        if es_res.error:
            return {"valid": False, "error": es_res.error}
        warnings.extend(es_res.warnings)
        es_evaluated = es_res.evaluated
        if es_res.evaluated:
            galleries = galleries.filter(pk__in=es_res.matched_ids)
            final_count = galleries.count()
        else:
            final_count = sql_count
    else:
        final_count = sql_count

    already_found_count: int | None = None
    new_count: int | None = None
    already_found_ids: set[int] | None = None
    if wanted_gallery_id is not None and WantedGallery.objects.filter(pk=wanted_gallery_id).exists():
        found_qs = galleries.filter(
            Exists(
                FoundGallery.objects.filter(
                    wanted_gallery_id=wanted_gallery_id,
                    gallery_id=OuterRef("pk"),
                )
            )
        )
        already_found_count = found_qs.count()
        new_count = max(0, final_count - already_found_count)

    ordered = galleries.order_by(F("posted").desc(nulls_last=True), "-pk")
    sample_galleries = list(ordered[:sample_limit])

    if wanted_gallery_id is not None and already_found_count is not None and sample_galleries:
        already_found_ids = set(
            FoundGallery.objects.filter(
                wanted_gallery_id=wanted_gallery_id,
                gallery_id__in=[g.pk for g in sample_galleries],
            ).values_list("gallery_id", flat=True)
        )
    elif wanted_gallery_id is not None and already_found_count is not None:
        already_found_ids = set()

    match_percentage = round((final_count / total_eligible) * 100.0, 2) if total_eligible > 0 else 0.0
    if has_narrowing_criteria and total_eligible > 0 and (
        final_count >= BROAD_MATCH_COUNT_THRESHOLD
        or (final_count >= BROAD_SHARE_MIN_COUNT and (final_count / total_eligible) >= BROAD_MATCH_SHARE_THRESHOLD)
    ):
        warnings.append(
            f"Broad rule: matches {final_count:,} of {total_eligible:,} eligible galleries ({match_percentage}%)."
        )

    return {
        "valid": True,
        "error": "",
        "count": final_count,
        "total_eligible": total_eligible,
        "match_percentage": match_percentage,
        "already_found_count": already_found_count,
        "new_count": new_count,
        "rule_description": " · ".join(rule_parts) if rule_parts else "all eligible galleries (no criteria)",
        "warnings": warnings,
        "es_evaluated": es_evaluated,
        "sample": _serialize_gallery_sample(sample_galleries, already_found_ids=already_found_ids),
    }


def extract_ban_filters_from_yaml(yaml_text: str) -> dict[str, Any]:
    """Parse ``general.banned_tags`` (or legacy ``discard_tags``), ``banned_uploaders``,
    ``banned_search_queries``, and ``ignore_global_filters`` from raw ``settings.yaml`` text.

    Raises ``ValueError`` if YAML syntax is invalid or any ban field has an invalid type.
    """
    if not yaml_text or not yaml_text.strip():
        return {
            "banned_tags": [],
            "banned_uploaders": [],
            "banned_search_queries": [],
            "ignore_global_filters": False,
        }
    try:
        parsed = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        raise ValueError(f"YAML syntax error: {exc}") from exc

    if parsed is None:
        return {
            "banned_tags": [],
            "banned_uploaders": [],
            "banned_search_queries": [],
            "ignore_global_filters": False,
        }
    if not isinstance(parsed, dict):
        raise ValueError("Configuration root must be a YAML mapping.")

    general = parsed.get("general")
    if general is None:
        general = {}
    if not isinstance(general, dict):
        raise ValueError("'general' section must be a YAML mapping.")

    def _extract_list(key: str, fallback_key: str | None = None) -> list[str]:
        raw = general.get(key)
        used_key = key
        if raw is None and fallback_key and fallback_key in general:
            raw = general.get(fallback_key)
            used_key = fallback_key
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise ValueError(f"'general.{used_key}' must be a YAML list of strings.")
        items: list[str] = []
        for idx, entry in enumerate(raw):
            if entry is None:
                continue
            if not isinstance(entry, (str, int, float)):
                raise ValueError(f"'general.{used_key}[{idx}]' must be a string.")
            text = str(entry).strip()
            if text:
                items.append(text)
        return items

    return {
        "banned_tags": _extract_list("banned_tags", fallback_key="discard_tags"),
        "banned_uploaders": _extract_list("banned_uploaders"),
        "banned_search_queries": _extract_list("banned_search_queries"),
        "ignore_global_filters": _as_bool(general.get("ignore_global_filters", False)),
    }


def _dedupe_preserve(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _resolve_exact_ban_tags(tag_strings: list[str]) -> tuple[dict[str, Tag], list[str]]:
    """Map exact ``str(tag)`` ban entries to Tag instances (matching ``GeneralUtils.discard_by_gallery_data``)."""
    if not tag_strings:
        return {}, []
    q = Q()
    key_by_raw: dict[str, tuple[str, str]] = {}
    for raw in tag_strings:
        parts = raw.split(":", maxsplit=1)
        scope, name = (parts[0], parts[1]) if len(parts) > 1 else ("", parts[0])
        key_by_raw[raw] = (scope, name)
        q |= Q(scope=scope, name=name)
    by_key: dict[tuple[str, str], Tag] = {
        (t.scope, t.name): t for t in Tag.objects.filter(q).only("pk", "scope", "name")
    }
    matched: dict[str, Tag] = {}
    missing: list[str] = []
    for raw in tag_strings:
        tag = by_key.get(key_by_raw[raw])
        if tag is not None:
            matched[raw] = tag
        else:
            missing.append(raw)
    return matched, missing


def _ban_filter_queryset(
    base_qs: QuerySet[Gallery],
    tag_ids: list[int],
    uploaders: list[str],
    es_matched_ids: set[int],
) -> QuerySet[Gallery]:
    through: Any = Gallery.tags.through
    cond = Q()
    has_any = False
    if tag_ids:
        cond |= Q(Exists(through.objects.filter(gallery_id=OuterRef("pk"), tag_id__in=tag_ids)))
        has_any = True
    if uploaders:
        cond |= Q(uploader__in=uploaders)
        has_any = True
    if es_matched_ids:
        cond |= Q(pk__in=es_matched_ids)
        has_any = True
    if not has_any:
        return base_qs.none()
    return base_qs.filter(cond)


def preview_ban_filters(
    *,
    banned_tags: list[str] | None = None,
    banned_uploaders: list[str] | None = None,
    banned_search_queries: list[str] | None = None,
    ignore_global_filters: bool = False,
    yaml_data: str | None = None,
    compare_with_active: bool = True,
    sample_limit: int = DEFAULT_BAN_SAMPLE_LIMIT,
) -> dict[str, Any]:
    """Dry-run global ban filters against eligible galleries in the DB.

    Accepts either raw ``yaml_data`` (from ``settings.yaml``) or explicit lists
    of ``banned_tags``, ``banned_uploaders``, and ``banned_search_queries``.
    Never modifies settings or database records.
    """
    sample_limit = _clamp_sample_limit(sample_limit, DEFAULT_BAN_SAMPLE_LIMIT)

    if yaml_data is not None:
        try:
            extracted = extract_ban_filters_from_yaml(yaml_data)
        except ValueError as exc:
            return {"valid": False, "error": str(exc)}
        tags_list = _dedupe_preserve(extracted["banned_tags"])
        uploaders_list = _dedupe_preserve(extracted["banned_uploaders"])
        queries_list = _dedupe_preserve(extracted["banned_search_queries"])
        ignore_flag = bool(extracted["ignore_global_filters"])
    else:
        tags_list = _dedupe_preserve(_as_str_list(banned_tags))
        uploaders_list = _dedupe_preserve(_as_str_list(banned_uploaders))
        queries_list = _dedupe_preserve(_as_str_list(banned_search_queries))
        ignore_flag = bool(ignore_global_filters)

    crawler_settings = settings.CRAWLER_SETTINGS
    active_tags = set(getattr(crawler_settings, "banned_tags", []) or [])
    active_uploaders = set(getattr(crawler_settings, "banned_uploaders", []) or [])
    active_queries = set(getattr(crawler_settings, "banned_search_queries", []) or [])

    warnings: list[str] = []
    if ignore_flag:
        warnings.append(
            "general.ignore_global_filters is enabled — global ban filters are currently bypassed during crawling."
        )

    base_qs = Gallery.objects.eligible_for_use()
    total_eligible = base_qs.count()
    through: Any = Gallery.tags.through

    # 1. Banned tags breakdown
    tag_map, missing_tags = _resolve_exact_ban_tags(tags_list)
    tag_ids = [t.pk for t in tag_map.values()]
    tag_counts_by_id: dict[int, int] = {}
    if tag_ids:
        tag_counts_by_id = dict(
            through.objects.filter(
                tag_id__in=tag_ids,
                gallery__status=Gallery.StatusChoices.NORMAL,
            )
            .values("tag_id")
            .annotate(c=Count("gallery_id", distinct=True))
            .values_list("tag_id", "c")
        )
    if missing_tags:
        warnings.append(
            f"{len(missing_tags)} banned tag(s) do not currently exist in the database: "
            + ", ".join(missing_tags[:10])
            + ("…" if len(missing_tags) > 10 else "")
        )

    tag_breakdown: list[dict[str, Any]] = []
    for raw_tag in tags_list:
        tag_obj = tag_map.get(raw_tag)
        tag_breakdown.append(
            {
                "value": raw_tag,
                "exists": tag_obj is not None,
                "count": tag_counts_by_id.get(tag_obj.pk, 0) if tag_obj is not None else 0,
                "is_new": raw_tag not in active_tags,
            }
        )
    tag_breakdown.sort(key=lambda r: (-r["count"], r["value"]))

    tags_matched_total = (
        base_qs.filter(Exists(through.objects.filter(gallery_id=OuterRef("pk"), tag_id__in=tag_ids))).count()
        if tag_ids
        else 0
    )

    # 2. Banned uploaders breakdown
    uploader_counts: dict[str, int] = {}
    if uploaders_list:
        uploader_counts = {
            uploader_name: cnt
            for uploader_name, cnt in (
                base_qs.filter(uploader__in=uploaders_list)
                .values("uploader")
                .annotate(c=Count("id"))
                .values_list("uploader", "c")
            )
            if uploader_name is not None
        }
    uploader_breakdown: list[dict[str, Any]] = [
        {
            "value": uploader,
            "count": uploader_counts.get(uploader, 0),
            "is_new": uploader not in active_uploaders,
        }
        for uploader in uploaders_list
    ]
    uploader_breakdown.sort(key=lambda r: (-r["count"], r["value"]))
    uploaders_matched_total = base_qs.filter(uploader__in=uploaders_list).count() if uploaders_list else 0

    # 3. Banned search queries breakdown (Elasticsearch)
    query_breakdown: list[dict[str, Any]] = []
    es_all_matched_ids: set[int] = set()
    es_matched_ids_by_query: dict[str, set[int]] = {}
    es_warnings_seen: set[str] = set()
    any_query_evaluated = False

    for q_str in queries_list:
        es_res = _evaluate_es_query_string(
            q_str,
            base_qs,
            candidate_count=total_eligible,
            restrict_to_candidates=False,
        )
        for w in es_res.warnings:
            if w not in es_warnings_seen:
                es_warnings_seen.add(w)
                warnings.append(w)
        if es_res.error:
            query_breakdown.append(
                {
                    "value": q_str,
                    "count": 0,
                    "evaluated": False,
                    "error": es_res.error,
                    "is_new": q_str not in active_queries,
                }
            )
            warnings.append(es_res.error)
            continue
        if es_res.evaluated:
            any_query_evaluated = True
            # Restrict to eligible galleries in DB
            eligible_es_ids = (
                set(base_qs.filter(pk__in=es_res.matched_ids).values_list("pk", flat=True))
                if es_res.matched_ids
                else set()
            )
            es_matched_ids_by_query[q_str] = eligible_es_ids
            es_all_matched_ids.update(eligible_es_ids)
            q_count = es_res.total_hits if es_res.capped else len(eligible_es_ids)
            query_breakdown.append(
                {
                    "value": q_str,
                    "count": q_count,
                    "evaluated": True,
                    "capped": es_res.capped,
                    "error": "",
                    "is_new": q_str not in active_queries,
                }
            )
        else:
            query_breakdown.append(
                {
                    "value": q_str,
                    "count": None,
                    "evaluated": False,
                    "error": "",
                    "is_new": q_str not in active_queries,
                }
            )

    queries_matched_total = len(es_all_matched_ids) if any_query_evaluated else 0

    # 4. Combined union
    combined_qs = _ban_filter_queryset(base_qs, tag_ids, uploaders_list, es_all_matched_ids)
    total_matched = combined_qs.count()
    with_archives_count = combined_qs.filter(
        Exists(Archive.objects.filter(gallery_id=OuterRef("pk")))
    ).count()
    match_percentage = round((total_matched / total_eligible) * 100.0, 2) if total_eligible > 0 else 0.0

    if total_eligible > 0 and (
        total_matched >= BROAD_MATCH_COUNT_THRESHOLD
        or (total_matched >= BROAD_SHARE_MIN_COUNT and (total_matched / total_eligible) >= BROAD_MATCH_SHARE_THRESHOLD)
    ):
        warnings.append(
            f"Broad ban filter: matches {total_matched:,} of {total_eligible:,} eligible galleries "
            f"({match_percentage}%, {with_archives_count:,} with local archives)."
        )

    # 5. Diff vs currently active settings
    diff_info: dict[str, Any] | None = None
    if compare_with_active:
        added_tags = [t for t in tags_list if t not in active_tags]
        removed_tags = [t for t in sorted(active_tags) if t not in set(tags_list)]
        added_uploaders = [u for u in uploaders_list if u not in active_uploaders]
        removed_uploaders = [u for u in sorted(active_uploaders) if u not in set(uploaders_list)]
        added_queries = [q for q in queries_list if q not in active_queries]
        removed_queries = [q for q in sorted(active_queries) if q not in set(queries_list)]

        has_changes = bool(
            added_tags or removed_tags or added_uploaders or removed_uploaders or added_queries or removed_queries
        )

        newly_matched_count = 0
        if has_changes and (added_tags or added_uploaders or added_queries):
            active_tag_map, _ = _resolve_exact_ban_tags(list(active_tags))
            active_tag_ids = [t.pk for t in active_tag_map.values()]
            active_es_ids: set[int] = set()
            for aq in active_queries:
                if aq in es_matched_ids_by_query:
                    active_es_ids.update(es_matched_ids_by_query[aq])
                else:
                    res = _evaluate_es_query_string(
                        aq, base_qs, candidate_count=total_eligible, restrict_to_candidates=False
                    )
                    if res.evaluated and res.matched_ids:
                        active_es_ids.update(res.matched_ids)
            active_qs = _ban_filter_queryset(base_qs, active_tag_ids, list(active_uploaders), active_es_ids)
            newly_matched_count = combined_qs.exclude(pk__in=active_qs.values("pk")).count()

        diff_info = {
            "has_changes": has_changes,
            "added_tags": added_tags,
            "removed_tags": removed_tags,
            "added_uploaders": added_uploaders,
            "removed_uploaders": removed_uploaders,
            "added_search_queries": added_queries,
            "removed_search_queries": removed_queries,
            "newly_matched_count": newly_matched_count,
        }

    # 6. Sample matched galleries with exact ban reasons
    sample_galleries = list(
        combined_qs.order_by(F("posted").desc(nulls_last=True), "-pk")
        .prefetch_related("tags")[:sample_limit]
    )

    banned_tag_set = set(tags_list)
    banned_uploader_set = set(uploaders_list)
    reasons_by_gallery_id: dict[int, list[str]] = {}
    for gallery in sample_galleries:
        reasons: list[str] = []
        matched_tags = sorted(banned_tag_set.intersection(gallery.tag_list()))
        if matched_tags:
            reasons.append("Banned tags: " + ", ".join(matched_tags))
        if gallery.uploader and gallery.uploader in banned_uploader_set:
            reasons.append(f"Banned uploader: {gallery.uploader}")
        for q_str in queries_list:
            if gallery.pk in es_matched_ids_by_query.get(q_str, set()):
                reasons.append(f"Banned search query: {q_str}")
        reasons_by_gallery_id[gallery.pk] = reasons

    return {
        "valid": True,
        "error": "",
        "count": total_matched,
        "total_eligible": total_eligible,
        "match_percentage": match_percentage,
        "with_archives_count": with_archives_count,
        "ignore_global_filters": ignore_flag,
        "by_type": {
            "tags": tags_matched_total,
            "uploaders": uploaders_matched_total,
            "search_queries": queries_matched_total,
        },
        "breakdown": {
            "banned_tags": tag_breakdown,
            "banned_uploaders": uploader_breakdown,
            "banned_search_queries": query_breakdown,
        },
        "diff": diff_info,
        "warnings": warnings,
        "es_evaluated": any_query_evaluated if queries_list else None,
        "sample": _serialize_gallery_sample(sample_galleries, reasons_by_gallery_id=reasons_by_gallery_id),
    }
