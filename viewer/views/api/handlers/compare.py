"""``GET ?compare-archives&pk=<id>...&algos=<name>...``: everything the compare-archives app shows, in one request.

It replaces the app's former three calls (``/compare-archives/``, ``/api/?archives=`` and ``/api/?aid=``), whose
image keys didn't agree (sha1 results were keyed by ``position``, the other algorithms and the image data by
``archive_position``). Here every image is keyed by ``position``, the key of the image endpoints.
"""

from typing import Any

from django.http import HttpRequest, HttpResponse
from django.http.request import QueryDict
from django.urls import reverse

from viewer.models import Archive, Image
from viewer.services import CompareObjectsService
from viewer.utils.functions import archive_search_result_to_json
from viewer.views.api.errors import ApiError, json_response

# Comparing is quadratic in the number of images.
MAX_COMPARED_ARCHIVES = 20


def _image_to_json(request: HttpRequest, archive: Archive, image: Image, live_images: bool) -> dict[str, Any]:
    thumbnail: str | None = None
    full: str | None = None
    if image.extracted and image.image:
        full = request.build_absolute_uri(image.image.url)
        thumbnail = request.build_absolute_uri(image.thumbnail.url) if image.thumbnail else full
    elif live_images:
        # Read from the archive file on request: authenticated callers only (the endpoint checks it too).
        live_url = request.build_absolute_uri(reverse("viewer:archive-live-image", args=(archive.pk, image.position)))
        thumbnail = live_url
        full = f"{live_url}?full=1"
    return {
        "position": image.position,
        "archive_position": image.archive_position,
        "filename": image.image_name,
        "size": image.image_size,
        "width": image.original_width,
        "height": image.original_height,
        "format": image.image_format,
        "mode": image.image_mode,
        "thumbnail": thumbnail,
        "full": full,
    }


def handle_get_compare_archives(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    pks = list(dict.fromkeys(data.getlist("pk")))
    try:
        archive_ids = [int(x) for x in pks]
    except ValueError:
        raise ApiError.bad_request("Invalid Archive ID.") from None
    if len(archive_ids) > MAX_COMPARED_ARCHIVES:
        raise ApiError.bad_request(
            f"Too many archives: {len(archive_ids)} (at most {MAX_COMPARED_ARCHIVES} per request)."
        )

    # Without ``algos``, both stored hashes (``getlist`` gives [] when the parameter is missing, not None).
    algorithms = CompareObjectsService.usable_algorithms(data.getlist("algos") or None)

    archives_qs = Archive.objects.filter(pk__in=archive_ids).select_related("gallery").prefetch_related("tags")
    if not user_is_authenticated:
        archives_qs = archives_qs.filter(public=True)
    by_id = {archive.pk: archive for archive in archives_qs}
    archives = [by_id[pk] for pk in archive_ids if pk in by_id]

    images_by_archive: dict[Archive, list[Image]] = {archive: [] for archive in archives}
    for image in Image.objects.filter(archive__in=archives).order_by("archive_id", "position"):
        images_by_archive[by_id[image.archive_id]].append(image)

    archives_json = archive_search_result_to_json(request, archives, user_is_authenticated)
    for archive, archive_json in zip(archives, archives_json):
        archive_json["images"] = [
            _image_to_json(request, archive, image, user_is_authenticated) for image in images_by_archive[archive]
        ]

    hashes = CompareObjectsService.hash_archive_images(images_by_archive, algorithms)
    return json_response(
        {
            "archives": archives_json,
            "algorithms": algorithms,
            "hashes": hashes,
        }
    )
