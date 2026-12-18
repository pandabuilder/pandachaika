"""GET command handlers for the public JSON API."""

import json
import re
from collections import defaultdict
from typing import Any

from django.core.paginator import Paginator, EmptyPage
from django.db.models import F, Q, QuerySet, Prefetch
from django.http import HttpResponse, HttpRequest
from django.http.request import QueryDict
from django.urls import reverse

from core.base.utilities import str_to_int, timestamp_or_zero
from viewer.models import (
    Archive,
    DownloadEvent,
    Gallery,
    ArchiveGroup,
    ArchiveGroupEntry,
    WantedGallery,
    FoundGallery,
    Image,
)
from viewer.utils.functions import (
    gallery_search_results_to_json,
    gallery_search_dict_to_json,
    archive_search_result_to_json,
    images_data_to_json,
    archive_group_entry_to_json,
    archive_entry_archive_to_json,
    wanted_gallery_to_json,
)
from viewer.views.head import (
    gallery_filter_keys,
    filter_archives_simple,
    archive_filter_keys,
    wanted_gallery_filter_keys,
    filter_wanted_galleries_simple,
)
from viewer.views.api.auth import get_api_context
from viewer.views.api.errors import ApiError
from viewer.views.api.common import (
    _get_int,
    _get_str,
    MAX_ANON_UNPAGINATED_ARCHIVES,
    MAX_ANON_UNPAGINATED_GALLERIES,
    download_event_to_json,
    gallery_by_gid_to_json,
    get_galleries_from_request,
    get_latest_download_events_for_archives,
    parse_bool_from_data_or_body,
    replaced_gallery_ids,
    serialize_gallery_archives,
)
from viewer.views.api.filters import MAX_API_TAG_FILTERS, filter_galleries_no_request, simple_archive_filter

ACCEPTED_PER_PAGE = [24, 48, 100, 200, 300]

# Anonymous callers can ask for at most this many items in one request (gids, wanted gallery ids, wanted tags),
# and get at most this many results from the unpaginated wanted gallery search.
ANONYMOUS_MAX_ITEMS = 100
ANONYMOUS_MAX_RESULTS = 200


def _check_anonymous_list_size(items: list[Any], name: str, user_is_authenticated: bool) -> None:
    if not user_is_authenticated and len(items) > ANONYMOUS_MAX_ITEMS:
        raise ApiError.bad_request(
            f"Too many {name}: {len(items)} (at most {ANONYMOUS_MAX_ITEMS} per request without authentication)."
        )

def handle_get_archive(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    try:
        archive_id = _get_int(data, "archive")
    except ValueError:
        raise ApiError.not_found("Archive does not exist.")
    try:
        archive = Archive.objects.get(pk=archive_id)
    except Archive.DoesNotExist:
        raise ApiError.not_found("Archive does not exist.")

    if not archive.public and not user_is_authenticated:
        raise ApiError.not_found("Archive does not exist.")
    response = json.dumps(
        {
            "title": archive.title,
            "title_jpn": archive.title_jpn,
            "category": archive.gallery.category if archive.gallery else "",
            "uploader": archive.gallery.uploader if archive.gallery else "",
            "posted": int(timestamp_or_zero(archive.gallery.posted)) if archive.gallery else "",
            "filecount": archive.filecount,
            "filesize": archive.filesize,
            "crc32": archive.crc32,
            "expunged": archive.gallery.expunged if archive.gallery else "",
            "disowned": archive.gallery.disowned if archive.gallery else "",
            "rating": float(str_to_int(archive.gallery.rating)) if archive.gallery else "",
            "fjord": archive.gallery.fjord if archive.gallery else "",
            "tags": archive.tag_list(),
            "download": reverse("viewer:archive-download", args=(archive.pk,)),
            "gallery": archive.gallery.pk if archive.gallery else "",
        },
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


def handle_get_archives(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    try:
        archive_ids: list[str] = data.getlist("archives", [])
    except ValueError:
        raise ApiError.not_found("Archive does not exist.")
    if not archive_ids:
        return HttpResponse(json.dumps([]), content_type="application/json; charset=utf-8")

    try:
        [int(x) for x in archive_ids]
    except ValueError:
        raise ApiError.bad_request("Invalid Archive ID.")
    _check_anonymous_list_size(archive_ids, "archive ids", user_is_authenticated)
    archives = Archive.objects.filter(pk__in=archive_ids).select_related("gallery").prefetch_related("tags")
    if not user_is_authenticated:
        archives = archives.filter(public=True)
    response = json.dumps(
        archive_search_result_to_json(request, archives, user_is_authenticated),
        # indent=2,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get tags from a specific archive.


def handle_get_at(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    try:
        archive_id = _get_int(data, "at")
    except ValueError:
        raise ApiError.not_found("Archive does not exist.")
    try:
        archive = Archive.objects.get(pk=archive_id)
    except Archive.DoesNotExist:
        raise ApiError.not_found("Archive does not exist.")
    if not archive.public and not user_is_authenticated:
        raise ApiError.not_found("Archive does not exist.")
    response = json.dumps(
        {
            "tags": archive.tag_list_sorted(),
        },
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get hashes from a specific archive.


def handle_get_ah(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    try:
        archive_id = _get_int(data, "ah")
    except ValueError:
        raise ApiError.not_found("Archive does not exist.")
    try:
        archive = Archive.objects.get(pk=archive_id)
    except Archive.DoesNotExist:
        raise ApiError.not_found("Archive does not exist.")
    if not archive.public and not user_is_authenticated:
        raise ApiError.not_found("Archive does not exist.")
    response = json.dumps(
        {
            "image_hashes": [x.sha1 for x in archive.image_set.all()],
        },
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get other files data from a specific archive.


def handle_get_aof(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    try:
        archive_id = _get_int(data, "aof")
    except ValueError:
        raise ApiError.not_found("Archive does not exist.")
    try:
        archive = Archive.objects.get(pk=archive_id)
    except Archive.DoesNotExist:
        raise ApiError.not_found("Archive does not exist.")
    if not archive.public and not user_is_authenticated:
        raise ApiError.not_found("Archive does not exist.")
    response = json.dumps(
        {
            "other_files": [
                {
                    "name": x.file_name,
                    "size": x.file_size,
                    "sha1": x.sha1,
                }
                for x in archive.archivefileentry_set.all()
            ],
        },
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get images data from a list of archives.


def handle_get_aid(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    try:
        archive_ids = data.getlist("aid", [])
    except ValueError:
        raise ApiError.not_found("Archive does not exist.")
    if not archive_ids:
        return HttpResponse(json.dumps([]), content_type="application/json; charset=utf-8")
    try:
        [int(x) for x in archive_ids]
    except ValueError:
        raise ApiError.bad_request("Invalid Archive ID.")
    _check_anonymous_list_size(archive_ids, "archive ids", user_is_authenticated)
    if user_is_authenticated:
        archives = Archive.objects.filter(pk__in=archive_ids)
    else:
        archives = Archive.objects.filter(pk__in=archive_ids, public=True)
    response = json.dumps(
        {a.pk: images_data_to_json(a.image_set.all()) for a in archives},
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get fields from a specific gallery.


def _parse_archive_download_options(request: HttpRequest, data: QueryDict) -> tuple[bool, bool]:
    include_downloads, _ = parse_bool_from_data_or_body(data, {}, "include_downloads")
    downloading_only, _ = parse_bool_from_data_or_body(data, {}, "downloading_only")
    if include_downloads:
        context = get_api_context(request)
        if not context.authenticated or context.user is None:
            raise ApiError.not_authenticated()
        if not context.user.has_perm("viewer.download_history"):
            raise ApiError.forbidden("You don't have permission to view download status.")
    return include_downloads, downloading_only


def handle_get_gallery(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    include_downloads, downloading_only = _parse_archive_download_options(request, data)
    try:
        gallery_id = _get_int(data, "gallery")
    except ValueError:
        raise ApiError.not_found("Gallery does not exist.")
    try:
        gallery = Gallery.objects.get(pk=gallery_id)
    except Gallery.DoesNotExist:
        raise ApiError.not_found("Gallery does not exist.")
    if not gallery.public and not user_is_authenticated:
        raise ApiError.not_found("Gallery does not exist.")
    archives = list(gallery.archive_set.filter_by_authenticated_status(authenticated=user_is_authenticated))
    response = json.dumps(
        {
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
            "rating": float(str_to_int(gallery.rating)),
            "fjord": gallery.fjord,
            "link": gallery.get_link(),
            "url": reverse("viewer:gallery", args=(gallery.pk,)),
            "tags": gallery.tag_list(),
            "archives": serialize_gallery_archives(
                archives,
                include_downloads=include_downloads,
                downloading_only=downloading_only,
            ),
        },
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get fields from a specific gallery (Using gid).


def _gallery_by_gid_to_json(
    gallery: Gallery,
    user_is_authenticated: bool,
    *,
    include_downloads: bool = False,
    downloading_only: bool = False,
    archives: list[Archive] | None = None,
    download_events_by_archive: dict[int, Any] | None = None,
    replaced: bool | None = None,
) -> dict[str, Any]:
    return gallery_by_gid_to_json(
        gallery,
        user_is_authenticated,
        replaced=replaced,
        include_downloads=include_downloads,
        downloading_only=downloading_only,
        archives=archives,
        download_events_by_archive=download_events_by_archive,
    )


def _gallery_for_gid(data: QueryDict, gallery_gid: str | list[object]) -> Gallery | None:
    if "provider" in data:
        return Gallery.objects.filter_first(gid=gallery_gid, provider=data["provider"])
    return Gallery.objects.filter_first(gid=gallery_gid)


def handle_get_gid(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    include_downloads, downloading_only = _parse_archive_download_options(request, data)
    gallery = _gallery_for_gid(data, data["gid"])
    if not gallery:
        raise ApiError.not_found("Gallery does not exist.")
    if not gallery.public and not user_is_authenticated:
        raise ApiError.not_found("Gallery does not exist.")
    response = json.dumps(
        _gallery_by_gid_to_json(
            gallery,
            user_is_authenticated,
            include_downloads=include_downloads,
            downloading_only=downloading_only,
        ),
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


def handle_get_gids(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    include_downloads, downloading_only = _parse_archive_download_options(request, data)
    gallery_gids = data.getlist("gids", [])
    if not gallery_gids:
        return HttpResponse(json.dumps([]), content_type="application/json; charset=utf-8")
    _check_anonymous_list_size(gallery_gids, "gids", user_is_authenticated)

    # One query for all gids (the first gallery by pk for each, like ``_gallery_for_gid``), with their tags.
    candidates = Gallery.objects.filter(gid__in=set(gallery_gids)).prefetch_related("tags").order_by("pk")
    if "provider" in data:
        candidates = candidates.filter(provider=data["provider"])
    first_by_gid: dict[str, Gallery] = {}
    for candidate in candidates:
        first_by_gid.setdefault(candidate.gid, candidate)
    matched_galleries: list[Gallery] = []
    for gallery_gid in gallery_gids:
        gallery = first_by_gid.get(gallery_gid)
        if gallery and (gallery.public or user_is_authenticated):
            matched_galleries.append(gallery)
    replaced_ids = replaced_gallery_ids(matched_galleries)

    archives_by_gallery: dict[int, list[Archive]] = defaultdict(list)
    download_events_by_archive = None
    if matched_galleries:
        gallery_ids = [g.pk for g in matched_galleries]
        all_archives = list(
            Archive.objects.filter_by_authenticated_status(
                authenticated=user_is_authenticated,
                gallery_id__in=gallery_ids,
            )
        )
        for archive in all_archives:
            if archive.gallery_id is not None:
                archives_by_gallery[archive.gallery_id].append(archive)
        if include_downloads:
            download_events_by_archive = get_latest_download_events_for_archives([a.pk for a in all_archives])

    galleries = [
        _gallery_by_gid_to_json(
            gallery,
            user_is_authenticated,
            include_downloads=include_downloads,
            downloading_only=downloading_only,
            archives=archives_by_gallery[gallery.pk],
            download_events_by_archive=download_events_by_archive,
            replaced=gallery.pk in replaced_ids,
        )
        for gallery in matched_galleries
    ]

    response = json.dumps(
        galleries,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get tags from a specific Gallery.


def handle_get_gt(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    try:
        gallery_id = _get_int(data, "gt")
    except ValueError:
        raise ApiError.not_found("Gallery does not exist.")
    try:
        gallery = Gallery.objects.get(pk=gallery_id)
    except Gallery.DoesNotExist:
        raise ApiError.not_found("Gallery does not exist.")
    if not gallery.public and not user_is_authenticated:
        raise ApiError.not_found("Gallery does not exist.")
    response = json.dumps(
        {
            "tags": gallery.tag_list_sorted(),
        },
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get fields from several archives by one of its images sha1 value.


def handle_get_sha1(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    from viewer.utils.general import valid_sha1_string

    raw_sha1 = data.get("sha1")
    sha1_value = raw_sha1.strip().lower() if isinstance(raw_sha1, str) else ""
    if not valid_sha1_string(sha1_value):
        return HttpResponse(json.dumps([]), content_type="application/json; charset=utf-8")

    # A subquery, not a join, so an archive with several pages of this SHA1 is listed once.
    archives = (
        Archive.objects.filter(pk__in=Image.objects.filter(sha1=sha1_value).values("archive_id"))
        .select_related("gallery")
        .prefetch_related("tags")
        .order_by("pk")
    )

    if not user_is_authenticated:
        # A common page (blank, credits) can be in thousands of archives.
        archives = archives.filter(public=True)[:MAX_ANON_UNPAGINATED_ARCHIVES]

    response = json.dumps(
        [
            {
                "id": archive.id,
                "title": archive.title,
                "title_jpn": archive.title_jpn,
                "category": archive.gallery.category if archive.gallery else "",
                "uploader": archive.gallery.uploader if archive.gallery else "",
                "posted": int(timestamp_or_zero(archive.gallery.posted)) if archive.gallery else "",
                "filecount": archive.filecount,
                "filesize": archive.filesize,
                "expunged": archive.gallery.expunged if archive.gallery else "",
                "disowned": archive.gallery.disowned if archive.gallery else "",
                "rating": float(str_to_int(archive.gallery.rating)) if archive.gallery else "",
                "fjord": archive.gallery.fjord if archive.gallery else "",
                "tags": archive.tag_list(),
                "download": reverse("viewer:archive-download", args=(archive.pk,)),
                "gallery": archive.gallery.pk if archive.gallery else "",
            }
            for archive in archives
        ],
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get reduced number of fields from several archives by doing filtering.


def handle_get_qa(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):

    archive_args = data.copy()

    params: dict[str, str] = {
        "sort": "create_date",
        "asc_desc": "desc",
    }

    for k, v in archive_args.items():
        if isinstance(v, str):
            params[k] = v

    for k in archive_filter_keys:
        if k not in params:
            params[k] = ""

    results = filter_archives_simple(
        params, authenticated=user_is_authenticated, max_tags=MAX_API_TAG_FILTERS
    ).prefetch_related("tags")

    if not user_is_authenticated:
        results = results.filter(public=True).order_by("-public_date", "-pk")[:MAX_ANON_UNPAGINATED_ARCHIVES]

    response = json.dumps(
        [
            {
                "id": o.pk,
                "title": o.title,
                "tags": o.tag_list(),
                "url": reverse("viewer:archive-download", args=(o.pk,)),
            }
            for o in results
        ]
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get reduced number of fields from several archives by doing a simple filtering.


def handle_get_q(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    q_args = _get_str(data, "q")
    if not user_is_authenticated:
        if not q_args.strip():
            # An empty query matches every public archive.
            return HttpResponse(json.dumps([]), content_type="application/json; charset=utf-8")
        results = simple_archive_filter(q_args, public=True).prefetch_related("tags")[:MAX_ANON_UNPAGINATED_ARCHIVES]
    else:
        results = simple_archive_filter(q_args, public=False).prefetch_related("tags")
    response = json.dumps(
        [
            {
                "id": o.pk,
                "title": o.title,
                "tags": o.tag_list(),
                "url": reverse("viewer:archive-download", args=(o.pk,)),
            }
            for o in results
        ]
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get galleries associated with archive by crc32, used with matcher.


_MATCH_SELECT_RELATED = ("gallery_container", "parent_gallery", "first_gallery", "magazine")
_MATCH_EXTRA_DEFER = tuple(
    f"{rel}__{col}"
    for rel in _MATCH_SELECT_RELATED
    for col in ("comment", "provider_metadata", "extra_provider_data")
)


def handle_get_match(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    galleries_matcher = get_galleries_from_request(
        data,
        user_is_authenticated,
        select_related=_MATCH_SELECT_RELATED,
        extra_defer=_MATCH_EXTRA_DEFER,
        limit=None if user_is_authenticated else MAX_ANON_UNPAGINATED_GALLERIES,
    )
    if not galleries_matcher:
        return HttpResponse(json.dumps([]), content_type="application/json; charset=utf-8")
    response = json.dumps(
        [
            {
                "id": gallery.pk,
                "gid": gallery.gid,
                "token": gallery.token,
                "title": gallery.title,
                "title_jpn": gallery.title_jpn,
                "category": gallery.category,
                "uploader": gallery.uploader,
                "comment": gallery.comment,
                "posted": int(timestamp_or_zero(gallery.posted)),
                "filecount": gallery.filecount,
                "filesize": gallery.filesize,
                "expunged": gallery.expunged,
                "disowned": gallery.disowned,
                "provider": gallery.provider,
                "rating": gallery.rating,
                "reason": gallery.reason,
                "fjord": gallery.fjord,
                "tags": gallery.tag_list(),
                "link": gallery.get_link(),
                "thumbnail": (
                    request.build_absolute_uri(reverse("viewer:gallery-thumb", args=(gallery.pk,)))
                    if gallery.thumbnail
                    else ""
                ),
                "thumbnail_url": gallery.get_thumbnail_url(),
                "gallery_container": gallery.gallery_container.gid if gallery.gallery_container else "",
                "parent_gid": gallery.parent_gallery_gid or (gallery.parent_gallery.gid if gallery.parent_gallery else ""),
                "first_gid": gallery.first_gallery_gid or (gallery.first_gallery.gid if gallery.first_gallery else ""),
                "magazine": gallery.magazine.gid if gallery.magazine else "",
            }
            for gallery in galleries_matcher
        ],
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get fields from several galleries by doing a simple filtering.


def handle_get_g(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    results_gallery = get_galleries_from_request(
        data,
        user_is_authenticated,
        defer_comment=True,
        limit=None if user_is_authenticated else MAX_ANON_UNPAGINATED_GALLERIES,
    )
    if not results_gallery:
        return HttpResponse(json.dumps([]), content_type="application/json; charset=utf-8")
    response = json.dumps(
        [
            {
                "title": gallery.title,
                "title_jpn": gallery.title_jpn,
                "category": gallery.category,
                "uploader": gallery.uploader,
                "posted": int(timestamp_or_zero(gallery.posted)),
                "filecount": gallery.filecount,
                "filesize": gallery.filesize,
                "expunged": gallery.expunged,
                "disowned": gallery.disowned,
                "source": gallery.provider,
                "rating": float(str_to_int(gallery.rating)),
                "fjord": gallery.fjord,
                "tags": gallery.tag_list(),
            }
            for gallery in results_gallery
        ],
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# this part should be used in conjunction with json crawler provider, to transfer easily already fetched links.
# Get more fields from several galleries by doing a simple filtering.


def handle_get_gc(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    results_gallery = get_galleries_from_request(
        data,
        user_is_authenticated,
        defer_comment=True,
        limit=None if user_is_authenticated else MAX_ANON_UNPAGINATED_GALLERIES,
    )
    if not results_gallery:
        return HttpResponse(json.dumps([]), content_type="application/json; charset=utf-8")
    response = json.dumps(
        [
            {
                "gid": gallery.gid,
                "token": gallery.token,
                "title": gallery.title,
                "title_jpn": gallery.title_jpn,
                "category": gallery.category,
                "uploader": gallery.uploader,
                "posted": int(timestamp_or_zero(gallery.posted)),
                "filecount": gallery.filecount,
                "filesize": gallery.filesize,
                "expunged": gallery.expunged,
                "disowned": gallery.disowned,
                "provider": gallery.provider,
                "rating": gallery.rating,
                "fjord": gallery.fjord,
                "tags": gallery.tag_list(),
                "link": gallery.get_link(),
            }
            for gallery in results_gallery
        ],
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# this part should be used in conjunction with json crawler provider, to transfer easily already fetched links.
# Get more fields from several galleries by doing a simple filtering.
# More complete version of the last one, since you also get the archives (DL link only, use the gallery data
# to create the final archive).
# Gallery search, no pagination


def _parse_include_deleted(data: QueryDict, user_is_authenticated: bool) -> bool:
    """include_deleted (authenticated only) also returns deleted galleries, to export a complete metadata copy."""
    include_deleted, _ = parse_bool_from_data_or_body(data, {}, "include_deleted")
    if include_deleted and not user_is_authenticated:
        raise ApiError.not_authenticated()
    return include_deleted


def handle_get_gs(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):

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
        used_prefetch = Prefetch(
            "archive_set", queryset=Archive.objects.filter(public=True), to_attr="available_archives"
        )
    else:
        args["public"] = ""
        used_prefetch = Prefetch("archive_set", to_attr="available_archives")
    include_deleted = _parse_include_deleted(data, user_is_authenticated)
    results_gallery = filter_galleries_no_request(args, include_deleted=include_deleted).prefetch_related(
        "tags", used_prefetch
    )
    if not user_is_authenticated:
        results_gallery = results_gallery[:MAX_ANON_UNPAGINATED_GALLERIES]
    if not results_gallery:
        return HttpResponse(json.dumps([]), content_type="application/json; charset=utf-8")
    response = json.dumps(
        gallery_search_results_to_json(request, results_gallery, include_status=user_is_authenticated),
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Gallery search with pagination


def handle_get_gsp(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):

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
        used_prefetch = Prefetch(
            "archive_set", queryset=Archive.objects.filter(public=True), to_attr="available_archives"
        )
    else:
        args["public"] = ""
        used_prefetch = Prefetch("archive_set", to_attr="available_archives")
    include_deleted = _parse_include_deleted(data, user_is_authenticated)
    results_gallery = filter_galleries_no_request(args, include_deleted=include_deleted).prefetch_related(
        "tags", used_prefetch
    )

    try:
        per_page = int(args.get("count", "48"))
        if per_page not in ACCEPTED_PER_PAGE:
            per_page = 48
    except ValueError:
        per_page = 48

    paginator = Paginator(results_gallery, per_page)
    try:
        page = int(args.get("page", "1"))
    except ValueError:
        page = 1
    try:
        results_page = paginator.page(page)
    except EmptyPage:
        # If page is out of range (e.g. 9999), deliver last page of results.
        results_page = paginator.page(paginator.num_pages)

    response = json.dumps(
        {
            "galleries": gallery_search_results_to_json(request, results_page, include_status=user_is_authenticated),
            "has_previous": results_page.has_previous(),
            "has_next": results_page.has_next(),
            "num_pages": paginator.num_pages,
            "count": paginator.count,
            "number": results_page.number,
        },
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Gallery data


def handle_get_gd(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    try:
        gallery_id = _get_int(data, "gd")
    except ValueError:
        raise ApiError.not_found("Gallery does not exist.")
    try:
        gallery = Gallery.objects.get(pk=gallery_id)
    except Gallery.DoesNotExist:
        raise ApiError.not_found("Gallery does not exist.")
    if not gallery.public and not user_is_authenticated:
        raise ApiError.not_found("Gallery does not exist.")
    response = json.dumps(
        {
            "id": gallery.pk,
            "gid": gallery.gid,
            "token": gallery.token,
            "title": gallery.title,
            "title_jpn": gallery.title_jpn,
            "category": gallery.category,
            "uploader": gallery.uploader,
            "comment": gallery.comment,
            "posted": int(timestamp_or_zero(gallery.posted)),
            "filecount": gallery.filecount,
            "filesize": gallery.filesize,
            "expunged": gallery.expunged,
            "disowned": gallery.disowned,
            "provider": gallery.provider,
            "rating": gallery.rating,
            "fjord": gallery.fjord,
            "tags": gallery.tag_list(),
            "link": gallery.get_link(),
            "thumbnail": (
                request.build_absolute_uri(reverse("viewer:gallery-thumb", args=(gallery.pk,)))
                if gallery.thumbnail
                else ""
            ),
            "thumbnail_url": gallery.get_thumbnail_url(),
            "archives": [
                {
                    "link": request.build_absolute_uri(reverse("viewer:archive-download", args=(archive.pk,))),
                    "source": archive.source_type,
                    "reason": archive.reason,
                }
                for archive in gallery.archive_set.filter_by_authenticated_status(authenticated=user_is_authenticated)
            ],
        }
        # The status (normal, deleted) only for authenticated clients, that copy the galleries.
        | ({"status": gallery.status} if user_is_authenticated else {}),
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Archive search, no pagination (Used to download from another instance,
# that's why search is done on archives, and it returns Gallery info)


def handle_get_as(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):

    archive_args = data.copy()

    params = {
        "sort": "create_date",
        "asc_desc": "desc",
    }

    for k, v in archive_args.items():
        if isinstance(v, str):
            params[k] = v

    for k in archive_filter_keys:
        if k not in params:
            params[k] = ""

    results_archive = (
        filter_archives_simple(params, authenticated=user_is_authenticated, max_tags=MAX_API_TAG_FILTERS)
        .select_related("gallery")
        .prefetch_related("gallery__tags")
    )

    if not user_is_authenticated:
        results_archive = results_archive.filter(public=True).order_by("-public_date")

    if not results_archive:
        return HttpResponse(json.dumps([]), content_type="application/json; charset=utf-8")

    found_galleries = defaultdict(list)

    for archive in results_archive:
        if archive.gallery:
            found_galleries[archive.gallery].append(archive)

    response = json.dumps(
        gallery_search_dict_to_json(request, found_galleries),
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


# Get fields from a specific gallery.


def handle_get_archive_groups(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    """Paginated archive group listing, optionally filtered by title, archive ID, or group_type."""
    from viewer.services.archive_groups import attach_group_previews

    qs = ArchiveGroup.objects.select_related("filter_preset").order_by(F("position").asc(nulls_last=True), "pk")
    if not user_is_authenticated:
        qs = qs.filter(public=True)

    title = (data.get("title") or "").strip()
    if title:
        q_formatted = "%" + title.replace(" ", "%") + "%"
        qs = qs.filter(title__ss=q_formatted)

    group_type = (data.get("group_type") or "").strip().lower()
    if group_type:
        if group_type not in (ArchiveGroup.GroupType.STATIC, ArchiveGroup.GroupType.DYNAMIC):
            raise ApiError.bad_request("group_type must be 'static' or 'dynamic'.")
        qs = qs.filter(group_type=group_type)

    raw_archive = data.get("archive")
    if raw_archive:
        try:
            archive_id = int(raw_archive)
        except ValueError:
            raise ApiError.bad_request("archive must be an integer.") from None
        entry_filter = Q(archivegroupentry__archive_id=archive_id)
        if not user_is_authenticated:
            entry_filter &= Q(archivegroupentry__archive__public=True)
        qs = qs.filter(entry_filter).distinct()

    try:
        per_page = min(100, max(1, int(data.get("limit", "48"))))
    except ValueError:
        per_page = 48
    try:
        page_number = int(data.get("page", "1"))
    except ValueError:
        page_number = 1

    paginator = Paginator(qs, per_page)
    try:
        page = paginator.page(page_number)
    except EmptyPage:
        page = paginator.page(paginator.num_pages)

    page_groups = list(page)
    api_user = get_api_context(request).user if user_is_authenticated else None
    attach_group_previews(
        page_groups,
        authenticated=user_is_authenticated,
        user=api_user,
        preview_limit=1,
    )

    objects: list[dict[str, Any]] = []
    for group in page_groups:
        preview_entries = getattr(group, "preview_entries", [])
        cover_url = None
        if preview_entries:
            first_archive = preview_entries[0].archive
            if first_archive and first_archive.thumbnail:
                cover_url = request.build_absolute_uri(first_archive.thumbnail.url)
        objects.append(
            {
                "id": group.pk,
                "title": group.title,
                "title_slug": group.title_slug,
                "details": group.details or "",
                "position": group.position,
                "public": group.public,
                "group_type": group.group_type,
                "entry_count": getattr(group, "archive_count", 0),
                "image": cover_url,
                "create_date": int(timestamp_or_zero(group.create_date)),
                "last_modified": int(timestamp_or_zero(group.last_modified)),
                "url": request.build_absolute_uri(reverse("viewer:archive-group", args=[group.title_slug])),
            }
        )

    payload = {
        "objects": objects,
        "has_previous": page.has_previous(),
        "has_next": page.has_next(),
        "num_pages": paginator.num_pages,
        "count": paginator.count,
        "number": page.number,
    }
    return HttpResponse(json.dumps(payload, sort_keys=True, ensure_ascii=False), content_type="application/json; charset=utf-8")


def handle_get_downloads(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    """Paginated DownloadEvent listing (Bearer & session parity with `/downloads/`)."""
    context = get_api_context(request)
    if not user_is_authenticated or context.user is None:
        raise ApiError.not_authenticated()
    if not context.user.has_perm("viewer.download_history"):
        raise ApiError.forbidden("You don't have permission to view download status.")

    qs = DownloadEvent.objects.select_related("archive", "gallery").order_by("-create_date", "-pk")

    status = (data.get("status") or "in_progress").strip().lower()
    if status == "in_progress":
        qs = qs.filter(status__in=DownloadEvent.ACTIVE_STATUSES)
    elif status == "queued":
        qs = qs.filter(status=DownloadEvent.Status.QUEUED)
    elif status == "downloading":
        qs = qs.filter(status=DownloadEvent.Status.IN_PROGRESS)
    elif status in ("completed", "finished"):
        qs = qs.filter(status=DownloadEvent.Status.COMPLETED)
    elif status == "failed":
        qs = qs.filter(status=DownloadEvent.Status.FAILED)
    elif status == "cancelled":
        qs = qs.filter(status=DownloadEvent.Status.CANCELLED)
    elif status != "all":
        raise ApiError.bad_request(
            "status must be one of: in_progress, queued, downloading, completed, finished, failed, cancelled, all."
        )

    try:
        per_page = min(100, max(1, int(data.get("limit", "48"))))
    except ValueError:
        per_page = 48
    try:
        page_number = int(data.get("page", "1"))
    except ValueError:
        page_number = 1

    paginator = Paginator(qs, per_page)
    try:
        page = paginator.page(page_number)
    except EmptyPage:
        page = paginator.page(paginator.num_pages)

    objects: list[dict[str, Any]] = []
    for event in page:
        item = download_event_to_json(event)
        item["name"] = event.name or ""
        item["provider"] = event.provider or (event.gallery.provider if event.gallery else "")
        item["archive"] = (
            {
                "id": event.archive.pk,
                "title": event.archive.title,
                "url": request.build_absolute_uri(reverse("viewer:archive", args=(event.archive.pk,))),
                "thumbnail": (
                    request.build_absolute_uri(event.archive.thumbnail.url)
                    if getattr(event.archive, "thumbnail", None) and event.archive.thumbnail.name
                    else None
                ),
            }
            if event.archive
            else None
        )
        item["gallery"] = (
            {
                "id": event.gallery.pk,
                "gid": event.gallery.gid,
                "title": event.gallery.title,
                "url": request.build_absolute_uri(reverse("viewer:gallery", args=(event.gallery.pk,))),
            }
            if event.gallery
            else None
        )
        objects.append(item)

    payload = {
        "objects": objects,
        "has_previous": page.has_previous(),
        "has_next": page.has_next(),
        "num_pages": paginator.num_pages,
        "count": paginator.count,
        "number": page.number,
    }
    return HttpResponse(json.dumps(payload, sort_keys=True, ensure_ascii=False), content_type="application/json; charset=utf-8")


def handle_get_archive_group(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    from viewer.services.archive_groups import (
        DYNAMIC_API_ENTRIES_DEFAULT_LIMIT,
        serialize_archive_group,
    )
    from viewer.views.api.auth import get_api_context

    try:
        archive_group_id = _get_int(data, "archive-group")
    except ValueError:
        raise ApiError.not_found("ArchiveGroup does not exist.")
    try:
        archive_group = ArchiveGroup.objects.select_related("filter_preset").get(pk=archive_group_id)
    except ArchiveGroup.DoesNotExist:
        raise ApiError.not_found("ArchiveGroup does not exist.")
    if not archive_group.public and not user_is_authenticated:
        raise ApiError.not_found("ArchiveGroup does not exist.")

    try:
        limit = int(data.get("limit", DYNAMIC_API_ENTRIES_DEFAULT_LIMIT))
    except ValueError:
        limit = DYNAMIC_API_ENTRIES_DEFAULT_LIMIT

    api_user = get_api_context(request).user if user_is_authenticated else None
    payload = serialize_archive_group(
        archive_group,
        request,
        user_is_authenticated=user_is_authenticated,
        user=api_user,
        include_entries=True,
        dynamic_entries_limit=limit,
    )
    response = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


def handle_get_archive_group_entry(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    try:
        archive_group_entry_id = _get_int(data, "archive-group-entry")
    except ValueError:
        raise ApiError.not_found("ArchiveGroupEntry does not exist.")
    try:
        archive_group_entry = ArchiveGroupEntry.objects.get(pk=archive_group_entry_id)
    except ArchiveGroupEntry.DoesNotExist:
        raise ApiError.not_found("ArchiveGroupEntry does not exist.")
    if (
        not (archive_group_entry.archive_group.public or archive_group_entry.archive.public)
        and not user_is_authenticated
    ):
        raise ApiError.not_found("ArchiveGroupEntry does not exist.")

    response = json.dumps(
        archive_group_entry_to_json(archive_group_entry, user_is_authenticated, request),
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


def handle_get_archive_group_entry_archive(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    try:
        archive_id = _get_int(data, "archive-group-entry-archive")
    except ValueError:
        raise ApiError.not_found("Archive does not exist.")
    try:
        archive = Archive.objects.get(pk=archive_id)
    except (Archive.DoesNotExist, ArchiveGroupEntry.DoesNotExist):
        raise ApiError.not_found("Archive does not exist.")
    if not archive.public and not user_is_authenticated:
        raise ApiError.not_found("Archive does not exist.")

    response = json.dumps(
        archive_entry_archive_to_json(archive, user_is_authenticated, request),
        # indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


def _include_found_galleries(data: QueryDict) -> bool:
    return "include_found_galleries" in data


def _wanted_galleries_prefetch(include_found_galleries: bool = False) -> QuerySet[WantedGallery]:
    prefetches: list[str | Prefetch] = [
        "wanted_tags",
        "unwanted_tags",
        "wanted_providers",
        "unwanted_providers",
        "categories",
    ]
    if include_found_galleries:
        prefetches.append(
            Prefetch(
                "foundgallery_set",
                queryset=FoundGallery.objects.select_related("gallery").prefetch_related("gallery__tags"),
            )
        )
    return WantedGallery.objects.prefetch_related(*prefetches)


def handle_get_wanted_gallery(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    try:
        wanted_gallery_id = _get_int(data, "wanted-gallery")
    except ValueError:
        raise ApiError.not_found("WantedGallery does not exist.")
    include_found_galleries = _include_found_galleries(data)
    try:
        wanted_gallery = _wanted_galleries_prefetch(include_found_galleries).get(pk=wanted_gallery_id)
    except WantedGallery.DoesNotExist:
        raise ApiError.not_found("WantedGallery does not exist.")
    if not wanted_gallery.public and not user_is_authenticated:
        raise ApiError.not_found("WantedGallery does not exist.")
    response = json.dumps(
        wanted_gallery_to_json(
            wanted_gallery,
            request=request,
            user_is_authenticated=user_is_authenticated,
            include_found_galleries=include_found_galleries,
        ),
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


def handle_get_wanted_galleries(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    try:
        wanted_gallery_ids: list[str] = data.getlist("wanted-galleries", [])
    except ValueError:
        raise ApiError.not_found("WantedGallery does not exist.")
    if not wanted_gallery_ids:
        return HttpResponse(json.dumps([]), content_type="application/json; charset=utf-8")
    _check_anonymous_list_size(wanted_gallery_ids, "wanted gallery ids", user_is_authenticated)

    try:
        [int(x) for x in wanted_gallery_ids]
    except ValueError:
        raise ApiError.bad_request("Invalid WantedGallery ID.")
    include_found_galleries = _include_found_galleries(data)
    if user_is_authenticated:
        wanted_galleries = _wanted_galleries_prefetch(include_found_galleries).filter(pk__in=wanted_gallery_ids)
    else:
        wanted_galleries = _wanted_galleries_prefetch(include_found_galleries).filter(
            pk__in=wanted_gallery_ids, public=True
        )

    response = json.dumps(
        [
            wanted_gallery_to_json(
                wanted_gallery,
                request=request,
                user_is_authenticated=user_is_authenticated,
                include_found_galleries=include_found_galleries,
            )
            for wanted_gallery in wanted_galleries
        ],
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


def handle_get_wanted_galleries_search(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    args = data.copy()

    for k in wanted_gallery_filter_keys:
        if k not in args:
            args[k] = ""

    keys = ("sort", "asc_desc")
    for k in keys:
        if k not in args:
            args[k] = ""

    if not user_is_authenticated:
        results = filter_wanted_galleries_simple(args, max_tags=MAX_API_TAG_FILTERS).filter(public=True)
    else:
        results = filter_wanted_galleries_simple(args, max_tags=MAX_API_TAG_FILTERS)

    include_found_galleries = _include_found_galleries(data)
    prefetches: list[str | Prefetch] = [
        "wanted_tags",
        "unwanted_tags",
        "wanted_providers",
        "unwanted_providers",
        "categories",
    ]
    if include_found_galleries:
        prefetches.append(
            Prefetch(
                "foundgallery_set",
                queryset=FoundGallery.objects.select_related("gallery").prefetch_related("gallery__tags"),
            )
        )
    results = results.prefetch_related(*prefetches)
    if not user_is_authenticated:
        results = results[:ANONYMOUS_MAX_RESULTS]

    if not results:
        return HttpResponse(json.dumps([]), content_type="application/json; charset=utf-8")

    response = json.dumps(
        [
            wanted_gallery_to_json(
                wanted_gallery,
                request=request,
                user_is_authenticated=user_is_authenticated,
                include_found_galleries=include_found_galleries,
            )
            for wanted_gallery in results
        ],
        sort_keys=True,
        ensure_ascii=False,
    )
    return HttpResponse(response, content_type="application/json; charset=utf-8")


def handle_get_wanted_tags(request: HttpRequest, data: QueryDict, user_is_authenticated: bool):
    candidates: list[str] = []
    candidates.extend(data.getlist("tags"))
    for key in ("wanted-tags", "wanted-tags-search"):
        val = data.get(key, "")
        if val:
            candidates.append(val)

    queried_tags: list[str] = []
    for item in candidates:
        if not item:
            continue
        for t in item.split(","):
            t = t.strip()
            if t and t not in queried_tags:
                queried_tags.append(t)

    if not queried_tags:
        return HttpResponse(json.dumps({}), content_type="application/json; charset=utf-8")
    _check_anonymous_list_size(queried_tags, "tags", user_is_authenticated)

    tag_q = Q()
    tag_lookup_map: dict[tuple[str, str], list[str]] = {}

    for tag_str in queried_tags:
        t_cleaned = re.sub(r"^[-|^]+", "", tag_str).strip()
        if not t_cleaned:
            continue

        if ":" in t_cleaned:
            scope, name = t_cleaned.split(":", 1)
        else:
            scope, name = "", t_cleaned

        scope_lower = scope.strip().lower()
        name_lower = name.strip().lower()
        if not name_lower:
            continue

        name_underscored = name_lower.replace(" ", "_")
        name_spaced = name_lower.replace("_", " ")

        if scope_lower:
            curr_q = (
                Q(wanted_tags__scope__iexact=scope_lower)
                & (Q(wanted_tags__name__iexact=name_underscored) | Q(wanted_tags__name__iexact=name_spaced))
            )
        else:
            curr_q = (
                Q(wanted_tags__name__iexact=name_underscored) | Q(wanted_tags__name__iexact=name_spaced)
            )
        tag_q |= curr_q

        for n in {name_underscored, name_spaced}:
            tag_lookup_map.setdefault((scope_lower, n), []).append(tag_str)

    if not tag_lookup_map:
        return HttpResponse(json.dumps({t: [] for t in queried_tags}), content_type="application/json; charset=utf-8")

    qs = WantedGallery.objects.filter(tag_q)
    if not user_is_authenticated:
        qs = qs.filter(public=True)

    if "wanted-not-found" in data or data.get("unfound") == "1":
        qs = qs.filter(found=False)
    elif "wanted-found" in data or data.get("found") == "1":
        qs = qs.filter(found=True)

    rows = qs.order_by("-release_date", "-id").values(
        "id",
        "title",
        "title_jpn",
        "found",
        "public",
        "wanted_tags__scope",
        "wanted_tags__name",
    ).distinct()

    result: dict[str, list[dict[str, Any]]] = {t: [] for t in queried_tags}
    seen_ids: dict[str, set[int]] = {t: set() for t in queried_tags}

    full_records = data.get("full") in ("1", "true", "True")
    if full_records:
        include_found_galleries = _include_found_galleries(data)
        all_ids = {row["id"] for row in rows}
        wanted_galleries = _wanted_galleries_prefetch(include_found_galleries).filter(pk__in=all_ids)
        gallery_objects = {
            wg.pk: wanted_gallery_to_json(
                wg,
                request=request,
                user_is_authenticated=user_is_authenticated,
                include_found_galleries=include_found_galleries,
            )
            for wg in wanted_galleries
        }
    else:
        gallery_objects = {}

    for row in rows:
        gallery_id = row["id"]
        db_scope = (row["wanted_tags__scope"] or "").lower()
        db_name = (row["wanted_tags__name"] or "").lower()

        matched_tags: list[str] = []
        if (db_scope, db_name) in tag_lookup_map:
            matched_tags.extend(tag_lookup_map[(db_scope, db_name)])
        if ("", db_name) in tag_lookup_map:
            matched_tags.extend(tag_lookup_map[("", db_name)])

        if not matched_tags:
            continue

        if full_records:
            entry = gallery_objects.get(gallery_id)
            if not entry:
                continue
        else:
            entry = {
                "id": gallery_id,
                "title": row["title"],
                "title_jpn": row["title_jpn"],
                "found": row["found"],
                "public": row["public"],
            }

        for t in matched_tags:
            if gallery_id not in seen_ids[t]:
                seen_ids[t].add(gallery_id)
                result[t].append(entry)

    return HttpResponse(
        json.dumps(result, sort_keys=True, ensure_ascii=False),
        content_type="application/json; charset=utf-8",
    )

