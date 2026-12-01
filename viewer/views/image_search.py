import hashlib
import logging
import re
import time
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render

from viewer.models import Image, ItemProperties, UserLongLivedToken
from viewer.services import CompareObjectsService
from viewer.utils.requests import double_check_auth

logger = logging.getLogger(__name__)

HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _compute_file_sha1(uploaded_file: Any) -> str:
    hasher = hashlib.sha1()
    if hasattr(uploaded_file, "chunks"):
        for chunk in uploaded_file.chunks():
            hasher.update(chunk)
    else:
        hasher.update(uploaded_file.read())
    return hasher.hexdigest()


def _lookup_matches(
    *,
    target_phash: str | None,
    target_sha1: str | None,
    authenticated: bool,
) -> list[dict[str, Any]]:
    matches_by_img_pk: dict[int, dict[str, Any]] = {}

    if target_phash:
        image_ct = ContentType.objects.get_for_model(Image)
        img_ids = list(
            ItemProperties.objects.filter(
                tag="hash-compare",
                name="phash",
                value=target_phash,
                content_type=image_ct,
            ).values_list("object_id", flat=True)
        )
        if img_ids:
            qs = Image.objects.select_related("archive").filter(pk__in=img_ids)
            if not authenticated:
                qs = qs.filter(archive__public=True)
            for img in qs:
                matches_by_img_pk[img.pk] = {
                    "archive": img.archive,
                    "image": img,
                    "match_types": ["phash"],
                }

    if target_sha1:
        qs = Image.objects.select_related("archive").filter(sha1__iexact=target_sha1)
        if not authenticated:
            qs = qs.filter(archive__public=True)
        for img in qs:
            if img.pk in matches_by_img_pk:
                if "sha1" not in matches_by_img_pk[img.pk]["match_types"]:
                    matches_by_img_pk[img.pk]["match_types"].append("sha1")
            else:
                matches_by_img_pk[img.pk] = {
                    "archive": img.archive,
                    "image": img,
                    "match_types": ["sha1"],
                }

    results = list(matches_by_img_pk.values())
    results.sort(key=lambda r: (-len(r["match_types"]), -r["archive"].pk, r["image"].position))
    return results


def image_search(request: HttpRequest) -> HttpResponse:
    authenticated, _actual_user = double_check_auth(request, UserLongLivedToken.SCOPE_READ)

    context: dict[str, Any] = {
        "searched": False,
        "hash_query": "",
        "target_phash": "",
        "target_sha1": "",
        "uploaded_name": "",
    }
    started = time.monotonic()

    raw_hash = (
        request.POST.get("hash_query")
        or request.GET.get("hash")
        or request.GET.get("phash")
        or request.GET.get("sha1")
        or ""
    ).strip()

    if request.method == "POST":
        uploaded_file = request.FILES.get("image")

        if uploaded_file:
            context["searched"] = True
            context["uploaded_name"] = getattr(uploaded_file, "name", "")
            if uploaded_file.content_type and uploaded_file.content_type.startswith("image/"):
                try:
                    target_sha1 = _compute_file_sha1(uploaded_file)
                    if hasattr(uploaded_file, "seek"):
                        uploaded_file.seek(0)
                    target_phash_obj = CompareObjectsService.hash_thumbnail(uploaded_file, "phash")
                    target_phash_str = str(target_phash_obj) if target_phash_obj and target_phash_obj != "null" else ""

                    context["target_phash"] = target_phash_str
                    context["target_sha1"] = target_sha1
                    context["results"] = _lookup_matches(
                        target_phash=target_phash_str or None,
                        target_sha1=target_sha1 or None,
                        authenticated=authenticated,
                    )
                except Exception as e:
                    logger.error("Error in image search: %s", e)
                    context["error"] = str(e)
            else:
                error = f"Uploaded file is not an image: {uploaded_file.content_type}"
                logger.error(error)
                context["error"] = error
        elif raw_hash:
            context["searched"] = True
            context["hash_query"] = raw_hash
            cleaned = raw_hash.lower()
            if not HEX_RE.match(cleaned) or len(cleaned) not in (16, 40):
                context["error"] = "Enter a valid 16-character hex pHash or 40-character hex SHA1."
            elif len(cleaned) == 40:
                context["target_sha1"] = cleaned
                context["results"] = _lookup_matches(
                    target_phash=None,
                    target_sha1=cleaned,
                    authenticated=authenticated,
                )
            else:
                context["target_phash"] = cleaned
                context["results"] = _lookup_matches(
                    target_phash=cleaned,
                    target_sha1=None,
                    authenticated=authenticated,
                )
        else:
            context["searched"] = True
            context["error"] = "Upload an image or enter a pHash / SHA1 to search."

        context["elapsed_ms"] = round((time.monotonic() - started) * 1000.0, 1)
        if request.headers.get("HX-Request") == "true":
            return render(request, "viewer/include/image_search_results.html", context)

    elif raw_hash:
        context["searched"] = True
        context["hash_query"] = raw_hash
        cleaned = raw_hash.lower()
        if not HEX_RE.match(cleaned) or len(cleaned) not in (16, 40):
            context["error"] = "Enter a valid 16-character hex pHash or 40-character hex SHA1."
        elif len(cleaned) == 40:
            context["target_sha1"] = cleaned
            context["results"] = _lookup_matches(
                target_phash=None,
                target_sha1=cleaned,
                authenticated=authenticated,
            )
        else:
            context["target_phash"] = cleaned
            context["results"] = _lookup_matches(
                target_phash=cleaned,
                target_sha1=None,
                authenticated=authenticated,
            )
        context["elapsed_ms"] = round((time.monotonic() - started) * 1000.0, 1)

    return render(request, "viewer/image_search.html", context)
