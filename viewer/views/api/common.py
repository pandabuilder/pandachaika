"""Shared helpers for the JSON API package."""
import logging
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Q, QuerySet
from django.http.request import QueryDict
from django.urls import reverse
from django.utils import timezone as django_tz
from django.utils.dateparse import parse_date, parse_datetime, parse_duration

from core.base.utilities import str_to_int, timestamp_or_zero
from viewer.models import Archive, ArchiveGroup, Category, DownloadEvent, Gallery, Provider, Tag, WantedGallery
from viewer.views.head import gallery_filter_keys
from viewer.views.api.filters import filter_galleries_no_request

logger = logging.getLogger(__name__)

def _get_int(data, key):
    val = data.get(key)
    if isinstance(val, list):
        return int(val[0])
    elif val is not None:
        return int(val)
    raise ValueError(f"Key {key} not found")


def _get_str(data, key):
    val = data.get(key)
    if isinstance(val, list):
        return str(val[0])
    elif val is not None:
        return str(val)
    return ""


def _get_int_from_data_or_body(data: QueryDict, key: str, body: dict) -> int:
    val = data.get(key)
    if val not in (None, ""):
        return _get_int(data, key)
    if isinstance(body, dict):
        if key in body and body[key] not in (None, ""):
            return int(body[key])
        if "id" in body and body["id"] not in (None, ""):
            return int(body["id"])
    raise ValueError(f"Key {key} not found")


def get_str_from_data_or_body(data: QueryDict, body: dict, *keys: str, default: str = "") -> str:
    if isinstance(body, dict):
        for key in keys:
            if key in body and body[key] not in (None, ""):
                return str(body[key]).strip()
    for key in keys:
        val = _get_str(data, key).strip()
        if val:
            return val
    return default


def parse_bool_from_data_or_body(
    data: QueryDict, body: dict, *keys: str, default: bool = False
) -> tuple[bool, bool]:
    """Return (bool_value, was_explicitly_provided) checking JSON body first, then query params."""
    if isinstance(body, dict):
        for key in keys:
            if key in body and body[key] is not None:
                raw = body[key]
                if isinstance(raw, bool):
                    return raw, True
                if isinstance(raw, (int, float)):
                    return bool(raw), True
                if isinstance(raw, str):
                    lowered = raw.strip().lower()
                    if lowered in ("1", "true", "yes", "on"):
                        return True, True
                    if lowered in ("0", "false", "no", "off", ""):
                        return False, True
                return bool(raw), True
    for key in keys:
        if key in data:
            raw_str = _get_str(data, key).strip().lower()
            if raw_str in ("0", "false", "no", "off"):
                return False, True
            return True, True
    return default, False


def get_gallery_by_gid(data: QueryDict, body: dict | None = None, gid_key: str = "gid") -> Gallery | None:
    gid = _get_str(data, gid_key).strip()
    if not gid and isinstance(body, dict) and body.get(gid_key) not in (None, ""):
        gid = str(body[gid_key]).strip()
    if not gid:
        return None
    provider = _get_str(data, "provider").strip()
    if not provider and isinstance(body, dict) and body.get("provider") not in (None, ""):
        provider = str(body["provider"]).strip()
    if provider:
        return Gallery.objects.filter_first(gid=gid, provider=provider)
    return Gallery.objects.filter_first(gid=gid)


ACTIVE_DOWNLOAD_STATUSES = (DownloadEvent.Status.QUEUED, DownloadEvent.Status.IN_PROGRESS)
FAILED_DOWNLOAD_STATUSES = (DownloadEvent.Status.FAILED, DownloadEvent.Status.CANCELLED)


def _download_event_sort_key(event: DownloadEvent) -> tuple[int, float, int]:
    status = event.effective_status
    if status == DownloadEvent.Status.IN_PROGRESS:
        rank = 2
    elif status == DownloadEvent.Status.QUEUED:
        rank = 1
    else:
        rank = 0
    created_ts = float(timestamp_or_zero(event.create_date)) if event.create_date else 0.0
    return (rank, created_ts, event.pk or 0)


def get_latest_download_events_for_archives(archive_ids: list[int]) -> dict[int, DownloadEvent]:
    """Return the most relevant DownloadEvent per archive (active in_progress > queued > newest)."""
    if not archive_ids:
        return {}
    selected: dict[int, DownloadEvent] = {}
    for event in DownloadEvent.objects.filter(archive_id__in=archive_ids):
        aid = event.archive_id
        if aid is None:
            continue
        existing = selected.get(aid)
        if existing is None or _download_event_sort_key(event) > _download_event_sort_key(existing):
            selected[aid] = event
    return selected


def download_event_to_json(event: DownloadEvent) -> dict[str, Any]:
    effective_status = event.effective_status
    active = effective_status in ACTIVE_DOWNLOAD_STATUSES
    failed = effective_status in FAILED_DOWNLOAD_STATUSES
    eta_dt = event.eta() if active else None
    return {
        "id": event.pk,
        "status": effective_status,
        "active": active,
        "failed": failed,
        "progress": round(float(event.progress), 1),
        "method": event.method,
        "total_size": event.total_size,
        "error_message": event.error_message,
        "create_date": int(timestamp_or_zero(event.create_date)) if event.create_date else None,
        "started_date": int(timestamp_or_zero(event.started_date)) if event.started_date else None,
        "completed_date": int(timestamp_or_zero(event.completed_date)) if event.completed_date else None,
        "eta": int(timestamp_or_zero(eta_dt)) if eta_dt else None,
    }


def serialize_gallery_archives(
    archives: list[Archive],
    *,
    include_downloads: bool = False,
    downloading_only: bool = False,
    download_events_by_archive: dict[int, DownloadEvent] | None = None,
) -> list[dict[str, Any]]:
    if include_downloads and download_events_by_archive is None:
        download_events_by_archive = get_latest_download_events_for_archives([archive.pk for archive in archives])

    serialized: list[dict[str, Any]] = []
    for archive in archives:
        event = download_events_by_archive.get(archive.pk) if (include_downloads and download_events_by_archive) else None
        is_completed = bool(archive.crc32)

        if downloading_only:
            if include_downloads:
                if event is not None:
                    if event.effective_status not in ACTIVE_DOWNLOAD_STATUSES:
                        continue
                elif is_completed or archive.is_recycled():
                    continue
            elif is_completed or archive.is_recycled():
                continue

        entry: dict[str, Any] = {
            "id": archive.id,
            "download": reverse("viewer:archive-download", args=(archive.pk,)),
            "recycled": archive.is_recycled(),
            "completed": is_completed,
        }
        if include_downloads:
            entry["download_status"] = download_event_to_json(event) if event is not None else None
        serialized.append(entry)
    return serialized


def gallery_by_gid_to_json(
    gallery: Gallery,
    user_is_authenticated: bool,
    *,
    include_downloads: bool = False,
    downloading_only: bool = False,
    archives: list[Archive] | None = None,
    download_events_by_archive: dict[int, DownloadEvent] | None = None,
    replaced: bool | None = None,
) -> dict[str, Any]:
    """``replaced`` can be given when it was computed for many galleries at once (``replaced_gallery_ids``)."""
    if archives is None:
        archives = list(gallery.archive_set.filter_by_authenticated_status(authenticated=user_is_authenticated))
    data: dict[str, Any] = {
        "id": gallery.id,
        "gid": gallery.gid,
        "title": gallery.title,
        "title_jpn": gallery.title_jpn,
        "category": gallery.category,
        "uploader": gallery.uploader,
        "posted": int(timestamp_or_zero(gallery.posted)),
        "filecount": gallery.filecount,
        "filesize": gallery.filesize,
        "expunged": gallery.expunged,
        "disowned": gallery.disowned,
        "hidden": gallery.hidden,
        "replaced": gallery.is_replaced() if replaced is None else replaced,
        "rating": float(str_to_int(gallery.rating)),
        "fjord": gallery.fjord,
        "link": gallery.get_link(),
        "url": reverse("viewer:gallery", args=(gallery.pk,)),
        "tags": gallery.tag_list(),
        "archives": serialize_gallery_archives(
            archives,
            include_downloads=include_downloads,
            downloading_only=downloading_only,
            download_events_by_archive=download_events_by_archive,
        ),
    }
    if user_is_authenticated:
        data.update(
            {
                "status": gallery.get_status_display().lower(),
                "public": gallery.public,
                "origin": gallery.get_origin_display().lower(),
                "create_date": int(timestamp_or_zero(gallery.create_date)),
            }
        )
    return data


def replaced_gallery_ids(galleries: list[Gallery]) -> set[int]:
    """The galleries of ``galleries`` for which ``Gallery.is_replaced()`` is true, in two queries for the whole list
    (plus the chain check of the galleries that are part of a version chain), instead of one or more per gallery."""
    by_pk = {g.pk: g for g in galleries if g.pk}
    if not by_pk:
        return set()
    replaced: set[int] = set()
    for pk, parent_id, first_id in Gallery.objects.filter(
        Q(parent_gallery_id__in=by_pk.keys()) | Q(first_gallery_id__in=by_pk.keys())
    ).values_list("pk", "parent_gallery_id", "first_gallery_id"):
        for target in (parent_id, first_id):
            if target in by_pk and target != pk:
                replaced.add(target)

    by_gid_provider: dict[tuple[str, str], list[int]] = {}
    for gallery in by_pk.values():
        if gallery.gid:
            by_gid_provider.setdefault((gallery.gid, gallery.provider), []).append(gallery.pk)
    if by_gid_provider:
        for pk, first_gid, provider in Gallery.objects.filter(
            first_gallery_gid__in={gid for gid, _ in by_gid_provider}
        ).values_list("pk", "first_gallery_gid", "provider"):
            for target in by_gid_provider.get((first_gid or "", provider), []):
                if target != pk:
                    replaced.add(target)

    for gallery in by_pk.values():
        if (
            gallery.pk not in replaced
            and (gallery.first_gallery_id or gallery.first_gallery_gid)
            and not gallery.get_es_last_in_chain()
        ):
            replaced.add(gallery.pk)
    return replaced


MAX_ANON_UNPAGINATED_GALLERIES = 300
# The same cap for the unpaginated archive commands (``q``, ``qa``, ``sha1``, ``archives-simple``).
MAX_ANON_UNPAGINATED_ARCHIVES = 300


def get_galleries_from_request(
    data: QueryDict,
    user_is_authenticated: bool,
    *,
    defer_comment: bool = False,
    select_related: tuple[str, ...] | None = None,
    extra_defer: tuple[str, ...] | None = None,
    limit: int | None = None,
) -> QuerySet[Gallery]:
    args = data.copy()
    for k in gallery_filter_keys:
        if k not in args:
            args[k] = ""
    keys = ("sort", "asc_desc")
    for k in keys:
        if k not in args:
            args[k] = ""
    # args = data
    if not user_is_authenticated:
        args["public"] = "1"
    else:
        args["public"] = ""
    galleries_matcher = filter_galleries_no_request(args)
    if select_related:
        galleries_matcher = galleries_matcher.select_related(*select_related)
    defer_cols: list[str] = []
    if defer_comment:
        defer_cols.append("comment")
    if extra_defer:
        defer_cols.extend(extra_defer)
    if defer_cols:
        galleries_matcher = galleries_matcher.defer(*defer_cols)
    galleries_matcher = galleries_matcher.prefetch_related("tags")
    if limit is not None:
        galleries_matcher = galleries_matcher[:limit]
    return galleries_matcher


def get_tag_objects_from_tag_list(tag_list) -> list[Tag]:
    tag_objects = []
    if isinstance(tag_list, str):
        tag_list = tag_list.split(",")
    if isinstance(tag_list, list):
        for tag_entry in tag_list:
            tag_clean = tag_entry.strip().replace(" ", "_")
            scope_name = tag_clean.split(":", maxsplit=1)
            if len(scope_name) > 1:
                tag_scope = scope_name[0]
                tag_name = scope_name[1]
            else:
                tag_scope = ""
                tag_name = scope_name[0]
            tag_obj, tag_created = Tag.objects.get_or_create(scope=tag_scope, name=tag_name)
            tag_objects.append(tag_obj)
    return tag_objects


def parse_wait_for_time(val: Any) -> timedelta | None:
    if val is None or val == "":
        return None
    if isinstance(val, timedelta):
        return val
    if isinstance(val, (int, float)):
        return timedelta(seconds=float(val))
    if isinstance(val, str):
        try:
            return timedelta(seconds=float(val))
        except ValueError:
            parsed = parse_duration(val)
            if parsed is not None:
                return parsed
    return None


def parse_datetime_or_timestamp(val: Any) -> datetime | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        if django_tz.is_naive(val):
            return django_tz.make_aware(val, django_tz.get_current_timezone())
        return val
    if isinstance(val, (int, float)):
        try:
            return datetime.fromtimestamp(float(val), tz=django_tz.get_current_timezone())
        except (ValueError, OSError):
            return None
    if isinstance(val, str):
        try:
            return datetime.fromtimestamp(float(val), tz=django_tz.get_current_timezone())
        except (ValueError, OSError):
            pass
        parsed_dt = parse_datetime(val)
        if parsed_dt is not None:
            if django_tz.is_naive(parsed_dt):
                return django_tz.make_aware(parsed_dt, django_tz.get_current_timezone())
            return parsed_dt
        parsed_d = parse_date(val)
        if parsed_d is not None:
            combined = datetime.combine(parsed_d, datetime.min.time())
            return django_tz.make_aware(combined, django_tz.get_current_timezone())
        try:
            import dateutil.parser

            parsed_dateutil = dateutil.parser.parse(val)
            if django_tz.is_naive(parsed_dateutil):
                return django_tz.make_aware(parsed_dateutil, django_tz.get_current_timezone())
            return parsed_dateutil
        except Exception:
            return None
    return None


def apply_wanted_gallery_fields(
    wanted_gallery: WantedGallery,
    body: dict,
    is_create: bool = False,
) -> None:
    # String / scalar fields
    simple_fields = [
        ("title", str, ""),
        ("title_jpn", str, ""),
        ("search_title", str, ""),
        ("unwanted_title", str, ""),
        ("category", str, ""),
        ("reason", str, "backup"),
        ("book_type", str, ""),
        ("publisher", str, ""),
        ("match_expression", str, None),
        ("exclusive_scope_name", str, ""),
        ("wanted_tags_accept_if_none_scope", str, ""),
    ]
    for field_name, cast_fn, default_str in simple_fields:
        if field_name in body:
            raw_val = body[field_name]
            wanted_gallery.__setattr__(
                field_name,
                cast_fn(raw_val) if raw_val is not None else default_str,
            )
        elif is_create and default_str is not None:
            wanted_gallery.__setattr__(field_name, default_str)

    # Boolean fields
    bool_fields = [
        ("regexp_search_title", False),
        ("regexp_search_title_icase", False),
        ("regexp_unwanted_title", False),
        ("regexp_unwanted_title_icase", False),
        ("wanted_tags_exclusive_scope", False),
        ("should_search", False),
        ("keep_searching", False),
        ("notify_when_found", True),
        ("restricted_to_links", False),
        ("public", False),
    ]
    for field_name, default_bool in bool_fields:
        if field_name in body:
            wanted_gallery.__setattr__(field_name, bool(body[field_name]))
        elif is_create:
            wanted_gallery.__setattr__(field_name, default_bool)

    # Integer fields
    int_fields = [
        ("wanted_page_count_lower", 0),
        ("wanted_page_count_upper", 0),
        ("page_count", 0),
    ]
    for field_name, default_int in int_fields:
        if field_name in body:
            raw_val = body[field_name]
            try:
                wanted_gallery.__setattr__(field_name, int(raw_val) if raw_val is not None else 0)
            except (ValueError, TypeError):
                wanted_gallery.__setattr__(field_name, default_int)
        elif is_create:
            wanted_gallery.__setattr__(field_name, default_int)

    # wait_for_time
    if "wait_for_time" in body:
        wanted_gallery.wait_for_time = parse_wait_for_time(body["wait_for_time"])
    elif is_create and "wait_for_time" not in body:
        wanted_gallery.wait_for_time = None

    # release_date
    if "release_date" in body:
        wanted_gallery.release_date = parse_datetime_or_timestamp(body["release_date"])
    elif is_create and "release_date" not in body:
        wanted_gallery.release_date = django_tz.now()

    # found and date_found
    if "found" in body:
        wanted_gallery.found = bool(body["found"])
        if wanted_gallery.found and not wanted_gallery.date_found and "date_found" not in body:
            wanted_gallery.date_found = django_tz.now()
        elif not wanted_gallery.found and "date_found" not in body:
            wanted_gallery.date_found = None
    elif is_create:
        wanted_gallery.found = False

    if "date_found" in body:
        wanted_gallery.date_found = parse_datetime_or_timestamp(body["date_found"])

    # add_to_archive_group
    if "add_to_archive_group" in body:
        group_id = body["add_to_archive_group"]
        if group_id in (None, ""):
            wanted_gallery.add_to_archive_group = None
        else:
            try:
                wanted_gallery.add_to_archive_group = ArchiveGroup.objects.get(pk=int(group_id))
            except (ArchiveGroup.DoesNotExist, ValueError, TypeError):
                wanted_gallery.add_to_archive_group = None


def apply_wanted_gallery_m2m_fields(
    wanted_gallery: WantedGallery,
    body: dict,
) -> None:
    if "wanted_tags" in body:
        tag_objects = get_tag_objects_from_tag_list(body["wanted_tags"])
        wanted_gallery.wanted_tags.set(tag_objects)

    if "unwanted_tags" in body:
        tag_objects = get_tag_objects_from_tag_list(body["unwanted_tags"])
        wanted_gallery.unwanted_tags.set(tag_objects)

    if "wanted_providers" in body:
        slugs = body["wanted_providers"]
        if isinstance(slugs, str):
            slugs = [s.strip() for s in slugs.split(",") if s.strip()]
        providers = Provider.objects.filter(slug__in=slugs)
        wanted_gallery.wanted_providers.set(providers)

    if "unwanted_providers" in body:
        slugs = body["unwanted_providers"]
        if isinstance(slugs, str):
            slugs = [s.strip() for s in slugs.split(",") if s.strip()]
        providers = Provider.objects.filter(slug__in=slugs)
        wanted_gallery.unwanted_providers.set(providers)

    if "categories" in body:
        cat_names = body["categories"]
        if isinstance(cat_names, str):
            cat_names = [c.strip() for c in cat_names.split(",") if c.strip()]
        cat_objs = []
        for cat_name in cat_names:
            clean_name = cat_name.strip()
            if clean_name:
                cat_obj, _ = Category.objects.get_or_create(name=clean_name)
                cat_objs.append(cat_obj)
        wanted_gallery.categories.set(cat_objs)


