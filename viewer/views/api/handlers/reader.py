"""Reader commands, used by the online image viewer (formerly ``/r-api/`` in ``viewer/views/exp.py``).

``GET ?archive-reader=<id>``, ``GET ?archive-images=<id>&i=<position>...``, ``GET ?archives-browse``,
``GET ?archives-quick``, ``GET ?archives-simple``, ``GET ?me``, ``POST ?extract-archive=<id>`` and
``POST ?reduce-archive=<id>``. The legacy ``/r-api/`` routes in ``viewer/views/api/legacy.py`` call these handlers.
"""

from typing import Any

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User
from django.core.paginator import EmptyPage, Paginator
from django.db.models import Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.http.request import QueryDict
from django.urls import reverse

from core.base.types import DataDict
from core.base.utilities import str_to_int, timestamp_or_zero
from viewer.models import Archive, ArchiveTag, Image, UserArchivePrefs
from viewer.services import cold_storage
from viewer.services.archive_reader import (
    annotate_streamable,
    fill_page_dimensions,
    is_readable,
    page_info,
    read_from_zip_enabled,
)
from viewer.services.bookmarks import filter_favorite_archives
from viewer.services.reading_history import instance_enabled, last_read, tracking_info
from viewer.views.api.auth import get_api_context, require_user
from viewer.views.api.common import (
    MAX_ANON_UNPAGINATED_ARCHIVES,
    _get_int,
    get_str_from_data_or_body,
    parse_bool_from_data_or_body,
)
from viewer.views.api.errors import ApiError, json_response
from viewer.views.api.filters import MAX_API_TAG_FILTERS, simple_archive_filter
from viewer.views.api.handlers.tasks import task_reference
from viewer.views.head import archive_filter_keys, archive_order_fields, filter_archives
from viewer.views.head.common import apply_tag_filters
from workers import client


def _archive_id(data: QueryDict, key: str) -> int:
    try:
        return _get_int(data, key)
    except (ValueError, TypeError):
        raise ApiError.not_found("Archive does not exist.") from None


def get_archive_data(data: QueryDict) -> "QuerySet[Archive]":
    """Quick search of archives."""

    # sort and filter results by parameters
    order = "create_date"
    order_data = data.get("order")
    if order_data in archive_order_fields:
        order = order_data
    if order == "rating":
        order = "gallery__" + order
    elif order == "posted":
        order = "gallery__" + order
    if "asc" not in data:
        order = "-" + order

    # pk breaks ties, so paging over many equal values (category, reason...) neither repeats nor skips archives.
    results = Archive.objects.order_by(order, "-pk" if order.startswith("-") else "pk")

    title = data.get("title")

    if title is not None:
        q_formatted = "%" + title.replace(" ", "%") + "%"
        results = results.filter(Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted))

    if "filename" in data and isinstance(data["filename"], str):
        results = results.filter(zipped__icontains=data["filename"])
    try:
        rating_from = data.get("rating_from")
        if rating_from is not None:
            results = results.filter(gallery__rating__gte=float(rating_from))
        rating_to = data.get("rating_to")
        if rating_to is not None:
            results = results.filter(gallery__rating__lte=float(rating_to))
        filecount_from = data.get("filecount_from")
        if filecount_from is not None:
            results = results.filter(filecount__gte=int(float(filecount_from)))
        filecount_to = data.get("filecount_to")
        if filecount_to is not None:
            results = results.filter(filecount__lte=int(float(filecount_to)))
        filesize_from = data.get("filesize_from")
        if filesize_from is not None:
            results = results.filter(filesize__gte=int(float(filesize_from)))
        filesize_to = data.get("filesize_to")
        if filesize_to is not None:
            results = results.filter(filesize__lte=int(float(filesize_to)))
    except ValueError:
        raise ApiError.bad_request("Rating, filecount and filesize filters must be numbers.") from None
    if "posted_from" in data:
        results = results.filter(gallery__posted__gte=data["posted_from"])
    if "posted_to" in data:
        results = results.filter(gallery__posted__lte=data["posted_to"])
    if "match_type" in data:
        results = results.filter(match_type__icontains=str(data["match_type"]))
    if "source_type" in data:
        results = results.filter(source_type__icontains=str(data["source_type"]))
    if "extracted" in data:
        results = results.filter(extracted=True)

    q_string = data.get("q")
    if q_string is not None:
        terms = q_string.split()
        if terms:
            results = apply_tag_filters(
                results,
                terms,
                through_model=ArchiveTag,
                fk_field="archive_id",
                max_tags=MAX_API_TAG_FILTERS,
            )

    results = results.prefetch_related("tags")

    return results


def archives_page_to_json(
    archives_list: "QuerySet[Archive]", request: HttpRequest, data: QueryDict, user_is_authenticated: bool = False
) -> dict[str, Any]:
    archives_list = archives_list.select_related("gallery")
    if read_from_zip_enabled(user_is_authenticated):
        archives_list = annotate_streamable(archives_list)
    try:
        archives_per_page = min(100, max(1, int(data.get("limit", "48"))))
    except ValueError:
        archives_per_page = 48
    paginator = Paginator(archives_list, archives_per_page)
    try:
        page = int(data.get("page", "1"))
    except ValueError:
        page = 1
    try:
        archives = paginator.page(page)
    except EmptyPage:
        # If page is out of range (e.g. 9999), deliver last page of results.
        archives = paginator.page(paginator.num_pages)

    page_archives = list(archives)
    fav_map: dict[int, int] = {}
    user = get_api_context(request).user if user_is_authenticated else None
    if user is not None and page_archives:
        fav_map = dict(
            UserArchivePrefs.objects.filter(
                user=user, archive_id__in=[archive.pk for archive in page_archives]
            ).values_list("archive_id", "favorite_group")
        )

    return {
        "objects": [
            {
                "id": archive.pk,
                "title": archive.title,
                "title_jpn": archive.title_jpn or "",
                "category": archive.gallery.category if archive.gallery else "",
                "rating": (
                    float(str_to_int(archive.gallery.rating))
                    if archive.gallery and archive.gallery.rating
                    else None
                ),
                "posted": (
                    int(timestamp_or_zero(archive.gallery.posted))
                    if archive.gallery and archive.gallery.posted
                    else None
                ),
                "create_date": int(timestamp_or_zero(archive.create_date)) if user_is_authenticated else None,
                "source_type": archive.source_type or "",
                "reason": archive.reason or "",
                "gallery": archive.gallery_id,
                "public": archive.public,
                "filecount": archive.filecount,
                "filesize": archive.filesize,
                "download": request.build_absolute_uri(reverse("viewer:archive-download", args=(archive.pk,))),
                "url": request.build_absolute_uri(reverse("viewer:archive", args=(archive.pk,))),
                "image": (request.build_absolute_uri(archive.thumbnail.url) if archive.thumbnail else None),
                "image_height": (archive.thumbnail_height if archive.thumbnail else None),
                "image_width": (archive.thumbnail_width if archive.thumbnail else None),
                "tags": archive.tag_list_sorted(),
                "extracted": archive.extracted,
                "readable": is_readable(archive, user_is_authenticated),
                "cold_stored": archive.is_cold_stored,
                "binned": archive.binned,
                "file_deleted": archive.file_deleted,
                "favorite_group": fav_map.get(archive.pk, 0),
            }
            for archive in page_archives
        ],
        "has_previous": archives.has_previous(),
        "has_next": archives.has_next(),
        "num_pages": paginator.num_pages,
        "count": paginator.count,
        "number": archives.number,
    }


def handle_get_archive_reader(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    """Archive details for the image viewer, with the image at ``position`` (default 1) when the viewer can show
    it (``readable``): extracted, or read from the zip (``viewer_read_from_zip``, logged-in users)."""
    archive_id = _archive_id(data, "archive-reader")
    try:
        if user_is_authenticated:
            archive = Archive.objects.select_related("gallery").prefetch_related("tags").get(pk=archive_id)
        else:
            archive = (
                Archive.objects.filter(public=True, extracted=True)
                .select_related("gallery")
                .prefetch_related("tags")
                .get(pk=archive_id)
            )
    except Archive.DoesNotExist:
        raise ApiError.not_found("Archive does not exist.") from None
    try:
        position = int(data.get("position", "1"))
    except ValueError:
        raise ApiError.bad_request("Invalid position.") from None

    # Where the user's latest reading session of the archive stopped, to offer resuming there.
    last_read_info = None
    favorite_group = 0
    user = get_api_context(request).user
    if user is not None:
        if instance_enabled():
            latest = last_read(user, archive.pk)
            if latest is not None:
                last_read_info = {"position": latest.last_position, "date": int(timestamp_or_zero(latest.last_activity))}
        pref = UserArchivePrefs.objects.filter(user=user, archive=archive).only("favorite_group").first()
        if pref is not None:
            favorite_group = pref.favorite_group

    start_image = None
    readable = is_readable(archive, user_is_authenticated)
    if readable:
        image = archive.image_set.filter(position=position).first()
        if image is None:
            raise ApiError.not_found("Image does not exist.")
        from_zip = not archive.extracted and not image.extracted
        if from_zip:
            fill_page_dimensions(archive, [image])
        start_image = page_info(image, request, from_zip)

    # startImage is None when the archive is not readable.
    return json_response(
        {
            "id": archive.pk,
            "title": archive.title,
            "title_jpn": archive.title_jpn,
            "category": archive.gallery.category if archive.gallery else "",
            "uploader": archive.gallery.uploader if archive.gallery else "",
            "posted": int(timestamp_or_zero(archive.gallery.posted)) if archive.gallery else "",
            "create_date": int(timestamp_or_zero(archive.create_date)) if user_is_authenticated else None,
            "source_type": archive.source_type or "",
            "reason": archive.reason or "",
            "gallery": archive.gallery_id,
            "public": archive.public,
            "filecount": archive.filecount,
            "filesize": archive.filesize,
            "download": request.build_absolute_uri(reverse("viewer:archive-download", args=(archive.pk,))),
            "url": request.build_absolute_uri(reverse("viewer:archive", args=(archive.pk,))),
            "expunged": archive.gallery.expunged if archive.gallery else "",
            "disowned": archive.gallery.disowned if archive.gallery else "",
            "rating": float(str_to_int(archive.gallery.rating)) if archive.gallery else "",
            "fjord": archive.gallery.fjord if archive.gallery else None,
            "tags": archive.tag_list_sorted(),
            "extracted": archive.extracted,
            "readable": readable,
            "cold_stored": archive.is_cold_stored,
            "binned": archive.binned,
            "file_deleted": archive.file_deleted,
            "favorite_group": favorite_group,
            "image": (request.build_absolute_uri(archive.thumbnail.url) if archive.thumbnail else None),
            "lastPosition": int(archive.image_set.count()) or archive.filecount,
            "lastRead": last_read_info,
            "startImage": start_image,
        },
        sort_keys=True,
    )


# The image viewer asks for its preload window (about a dozen pages); this bounds the query and the response.
MAX_ARCHIVE_IMAGES_POSITIONS = 100


def handle_get_archive_images(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    """URLs and sizes of the images at the requested positions (``i``, repeated), in that order: the extracted
    ones, and for logged-in users with ``viewer_read_from_zip`` on, the ones read from the zip."""
    archive_id = _archive_id(data, "archive-images")
    raw_positions = data.getlist("i")
    if len(raw_positions) > MAX_ARCHIVE_IMAGES_POSITIONS:
        raise ApiError.bad_request(f"At most {MAX_ARCHIVE_IMAGES_POSITIONS} image positions can be requested.")
    try:
        positions = [int(position) for position in raw_positions]
    except ValueError:
        raise ApiError.bad_request("Image positions must be integers.") from None
    # Each image is returned once, in the order of the first time its position was requested.
    order = {position: index for index, position in reversed(list(enumerate(positions)))}
    images = Image.objects.filter(archive=archive_id, position__in=order)
    if not user_is_authenticated:
        images = images.filter(archive__public=True)
    from_zip = read_from_zip_enabled(user_is_authenticated)
    if from_zip:
        images = images.filter(Q(extracted=True) | Q(zip_member__isnull=False))
    else:
        images = images.filter(extracted=True)
    ordered_images = sorted(images, key=lambda img: order[img.position])
    streamed = [image for image in ordered_images if from_zip and not image.extracted]
    if streamed:
        # Only the archive's file is needed, fetched once instead of joined to every image row.
        archive = Archive.objects.only("pk", "zipped").get(pk=archive_id)
        fill_page_dimensions(archive, streamed)
    return json_response(
        [page_info(image, request, from_zip and not image.extracted) for image in ordered_images]
    )


def handle_get_archives_quick(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    """Paginated quick archive search (``title``, ``q`` tag terms, ranges, ``order``/``asc``, ``favorites``)."""
    archives_list = get_archive_data(data)
    if not user_is_authenticated:
        archives_list = archives_list.filter(public=True, extracted=True)
    user = get_api_context(request).user
    if data.get("favorites") and user is not None:
        try:
            favorite_group = int(data.get("favorites", ""))
        except ValueError:
            raise ApiError.bad_request("Invalid favorites group.") from None
        archives_list = filter_favorite_archives(archives_list, user.pk, favorite_group)
    return json_response(archives_page_to_json(archives_list, request, data, user_is_authenticated))


def handle_get_archives_browse(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    """Paginated archive listing with the same filters and sorting as the archive search page."""
    from viewer.models import SavedFilterPreset
    from viewer.services.filter_presets import get_usable_preset, merge_preset_into_querydict

    api_user = get_api_context(request).user if user_is_authenticated else None
    active_preset = get_usable_preset(
        data.get("preset"),
        api_user,
        SavedFilterPreset.Target.ARCHIVE,
        allow_public_for_anonymous=True,
    )
    if active_preset is not None:
        data = merge_preset_into_querydict(data, active_preset)

    display_prms: DataDict = {}
    parameters = dict(request.session["parameters"]) if "parameters" in request.session else {}

    for k in ("sort", "asc_desc"):
        if k not in parameters:
            parameters[k] = ""

    for k in archive_filter_keys:
        if k not in display_prms:
            display_prms[k] = ""

    for k, v in data.items():
        if k == "archives-browse":
            continue
        if k in parameters:
            parameters[k] = v
        else:
            display_prms[k] = v

    if not parameters.get("view"):
        parameters["view"] = "list"
    if not parameters.get("asc_desc"):
        parameters["asc_desc"] = "desc"
    if not parameters.get("sort"):
        parameters["sort"] = "create_date" if user_is_authenticated else "public_date"

    archives_list_filtered: "QuerySet[Archive]" = filter_archives(
        request,
        parameters,
        display_prms,
        user_is_authenticated,
        force_private=user_is_authenticated,
        max_tags=MAX_API_TAG_FILTERS,
        user=api_user,
    )
    if "extracted" in data:
        archives_list_filtered = archives_list_filtered.filter(extracted=True)

    return json_response(
        archives_page_to_json(archives_list_filtered.prefetch_related("tags"), request, data, user_is_authenticated)
    )


def handle_get_archives_simple(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    """Archive IDs and titles matching a title or tag query (``q``, or the command's own value)."""
    q_args = data.get("q") or data.get("archives-simple") or ""
    results = simple_archive_filter(q_args, public=not user_is_authenticated)
    if not user_is_authenticated:
        if not q_args.strip():
            # An empty query matches every public archive.
            return json_response([])
        results = results[:MAX_ANON_UNPAGINATED_ARCHIVES]
    return json_response([{"id": o.pk, "title": o.best_title} for o in results])


def handle_get_me(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    """The authenticated user, their key API permissions, and enabled instance features."""
    user = require_user(request)
    cold_available = cold_storage.is_available()
    return json_response(
        {
            "id": user.pk,
            "username": user.username,
            "is_staff": user.is_staff,
            "reading_history": tracking_info(user),
            "permissions": {
                "expand_archive": bool(user.is_staff or user.has_perm("viewer.expand_archive")),
                "delete_archive": bool(user.is_staff or user.has_perm("viewer.delete_archive")),
                "update_metadata": bool(user.is_staff or user.has_perm("viewer.update_metadata")),
                "use_remote_api": bool(user.is_staff or user.has_perm("viewer.use_remote_api")),
                "change_archivegroup": bool(user.is_staff or user.has_perm("viewer.change_archivegroup")),
                "download_history": bool(user.is_staff or user.has_perm("viewer.download_history")),
                "view_marks": bool(user.is_staff or user.has_perm("viewer.view_marks")),
                "cold_storage": bool(user.is_staff and cold_available),
            },
            "features": {
                "elasticsearch_enabled": bool(
                    getattr(settings, "ES_ENABLED", False) and getattr(settings, "ES_CLIENT", None)
                ),
                "cold_storage_enabled": cold_available,
                "viewer_read_from_zip": bool(settings.CRAWLER_SETTINGS.viewer_read_from_zip),
                "reading_history_enabled": instance_enabled(),
            },
        }
    )


def handle_set_archive_favorite(
    request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None
) -> HttpResponse:
    """Set or clear the authenticated user's favorite group for an archive (0 unfavorites)."""
    if not isinstance(user, User):
        raise ApiError.not_authenticated()
    archive_id = _archive_id(data, "archive-favorite")
    try:
        archive = Archive.objects.get(pk=archive_id)
    except Archive.DoesNotExist:
        raise ApiError.not_found("Archive does not exist.") from None

    raw_group: Any = body.get("favorite_group") if isinstance(body, dict) and "favorite_group" in body else None
    if raw_group is None and "favorite_group" in data and data.get("favorite_group") != "":
        raw_group = data.get("favorite_group")
    if raw_group is None:
        favorite_group = 1
    else:
        if isinstance(raw_group, bool):
            raise ApiError.bad_request("favorite_group must be a non-negative integer.")
        try:
            favorite_group = int(raw_group)
        except (ValueError, TypeError):
            raise ApiError.bad_request("favorite_group must be a non-negative integer.") from None
        if favorite_group < 0:
            raise ApiError.bad_request("favorite_group must be a non-negative integer.")

    prefs, _ = UserArchivePrefs.objects.update_or_create(
        user=user,
        archive=archive,
        defaults={"favorite_group": favorite_group},
    )
    return json_response(
        {
            "id": archive.pk,
            "favorite_group": prefs.favorite_group,
            "favorite": prefs.favorite_group > 0,
        }
    )


def handle_post_cold_storage_restore(
    request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None
) -> HttpResponse:
    """Queue a cold storage restore for an offloaded archive (staff only)."""
    if not isinstance(user, User):
        raise ApiError.not_authenticated()
    if not user.is_staff:
        raise ApiError.forbidden("Not authorized")
    if not cold_storage.is_available():
        raise ApiError.bad_request("Cold storage is not enabled or configured.")

    archive_id = _archive_id(data, "cold-storage-restore")
    try:
        archive = Archive.objects.get(pk=archive_id)
    except Archive.DoesNotExist:
        raise ApiError.not_found("Archive does not exist.") from None

    if not archive.is_cold_stored:
        return json_response(
            {
                "result": "warning",
                "message": f"Archive: {archive_id} is not in cold storage.",
                "task_id": None,
                "status_url": None,
            }
        )

    active_task = client.get_active_archive_task(archive.pk, cold_storage.RESTORE_TASK)
    if active_task is not None:
        return json_response(
            {
                "result": "queued",
                "message": "Cold storage restore is already queued.",
                **task_reference(request, active_task),
            }
        )

    reason = get_str_from_data_or_body(data, body, "reason")[:200]
    task = client.enqueue(
        args=[archive.pk],
        task_type=cold_storage.RESTORE_TASK,
        user=user,
        reason=reason,
        event_action=cold_storage.RESTORE_EVENT,
    )
    return json_response(
        {
            "result": "queued",
            "message": "Cold storage restore queued.",
            **task_reference(request, task),
        }
    )


def _toggle_extraction(
    request: HttpRequest,
    data: QueryDict,
    body: dict,
    key: str,
    user: User | AnonymousUser | None,
    extract: bool,
) -> HttpResponse:
    archive_id = _archive_id(data, key)
    try:
        archive = Archive.objects.get(pk=archive_id)
    except Archive.DoesNotExist:
        raise ApiError.not_found("Archive does not exist.") from None

    if archive.extracted == extract:
        state = "extracted" if extract else "reduced"
        return json_response(
            {
                "result": "warning",
                "message": f"Archive: {archive_id} is already {state}.",
                "change": {"field": "extracted", "value": archive.extracted},
                "task_id": None,
                "status_url": None,
            }
        )

    task_type = "extract_worker" if extract else "reduce_worker"
    active_task = client.get_active_archive_task(archive.pk, task_type)
    if active_task is not None:
        action_word = "Extraction" if extract else "Reduction"
        return json_response(
            {
                "result": "queued",
                "message": f"{action_word} is already queued.",
                **task_reference(request, active_task),
            }
        )

    if extract:
        resized, _ = parse_bool_from_data_or_body(data, body, "resized")
        task = client.enqueue(
            args=[archive.pk],
            task_type="extract_worker",
            override_options={"resized": resized},
            user=user,
            event_action="EXPAND_ARCHIVE",
        )
        message = "Extraction queued (resized)." if resized else "Extraction queued."
    else:
        task = client.enqueue(
            args=[archive.pk],
            task_type="reduce_worker",
            user=user,
            event_action="REDUCE_ARCHIVE",
        )
        message = "Reduction queued."

    return json_response(
        {
            "result": "queued",
            "message": message,
            **task_reference(request, task),
        }
    )


def handle_post_extract_archive(
    request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None
) -> HttpResponse:
    return _toggle_extraction(request, data, body, "extract-archive", user, extract=True)


def handle_post_reduce_archive(
    request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None
) -> HttpResponse:
    return _toggle_extraction(request, data, body, "reduce-archive", user, extract=False)


def handle_legacy_me(request: HttpRequest) -> HttpResponse:
    """``/r-api/me/``: anonymous callers get empty fields instead of an error."""
    user = get_api_context(request).user
    if user is None:
        return json_response({"id": None, "username": "", "is_staff": False})
    return handle_get_me(request, QueryDict(), True)

