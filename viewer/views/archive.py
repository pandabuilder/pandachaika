import base64
import io
import logging
import mimetypes
import os
import re
from os.path import basename
from urllib.parse import quote, urlparse, unquote
import typing

from PIL import Image as PImage, ImageOps
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.views import redirect_to_login
from django.contrib.contenttypes.models import ContentType
from django.core.paginator import Paginator, InvalidPage, EmptyPage, Page
from django.urls import reverse
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import Http404, HttpRequest, HttpResponseBadRequest, JsonResponse
from django.http import HttpResponseRedirect, HttpResponse, FileResponse, StreamingHttpResponse, HttpResponseBase
from django.http import HttpResponseNotModified
from django.utils.http import content_disposition_header, parse_etags, quote_etag
from django.templatetags.static import static
from django.views.decorators.http import require_POST
from django.shortcuts import redirect, render
from django.conf import settings

from workers import client
from viewer.utils.actions import event_log
from viewer.forms import ArchiveEditForm, ArchiveManageEditFormSet, SplitArchiveFormSet
from viewer.models import (
    Archive,
    Gallery,
    Image,
    ItemProperties,
    UserArchivePrefs,
    ArchiveManageEntry,
    ArchiveTag,
    ArchiveStatistics,
    UserLongLivedToken,
)
from viewer.models.change_log import ARCHIVE_TRACKED_FIELDS, batched_changes
from viewer.utils.general import get_safe_referer, page_size, safe_redirect_back
from viewer.utils.task_actions import task_action_response
from viewer.utils.requests import double_check_auth, authenticate_by_token
from viewer.views.head import render_error
from viewer.services.archive_extraction import ArchiveExtractionService
from viewer.services import cold_storage
from viewer.services.archive_marks import ArchiveMarkService
from viewer.services.archive_reader import is_readable, read_from_zip_enabled
from viewer.services.content_index import ContentIndexService

logger = logging.getLogger(__name__)
crawler_settings = settings.CRAWLER_SETTINGS


archive_download_regex = re.compile(r"/archive/(\d+)/download/$", re.IGNORECASE)


VALID_ARCHIVE_VIEW_MODES = ("cover", "thumbnails", "full", "single")

# Background tasks that the archive page's tool buttons start, keyed by the name the template uses.
ARCHIVE_PAGE_TASK_TYPES = {
    "extract": "extract_worker",
    "reduce": "reduce_worker",
    "publish": "publish_worker",
    "extract_context": "contextual_extractor_worker",
    "recalc_info": "fileinfo_worker",
    "calc_sha1": "calculate_sha1_worker",
    "fill_image_data": "fill_image_data_worker",
    "mark_similar": "mark_similar_worker",
    "convert": "convert_archive_worker",
}


def can_edit_archive(user: typing.Any) -> bool:
    """Who sees the inline edit form on the archive page. Staff also get the staff-only fields."""
    return user.is_authenticated and (user.is_staff or user.has_perm("viewer.change_archive"))


def _save_archive_edit_form(request: HttpRequest, archive: Archive, edit_form: ArchiveEditForm) -> bool:
    """Validate and save the inline edit form. Returns False when the form isn't valid."""
    old_gallery = archive.gallery
    if not edit_form.is_valid():
        return False

    with transaction.atomic(), batched_changes():
        new_archive: Archive = edit_form.save(commit=False)
        new_archive.simple_save()
        edit_form.save_m2m()

        if edit_form.cleaned_data["freeze_titles"]:
            new_archive.do_freeze_titles()
        else:
            new_archive.undo_freeze_titles()

        if edit_form.cleaned_data["freeze_tags"]:
            new_archive.do_freeze_tags()
        else:
            new_archive.undo_freeze_tags()

        errors = edit_form.apply_staff_changes(new_archive)

        if new_archive.gallery:
            if new_archive.gallery.tags.all():
                new_archive.set_tags_from_gallery(new_archive.gallery)
            if new_archive.gallery != old_gallery:
                new_archive.set_titles_from_gallery(new_archive.gallery, dont_save=True)
                if edit_form.cleaned_data["old_gallery_to_alt"] and old_gallery is not None:
                    new_archive.alternative_sources.add(old_gallery)
                new_archive.simple_save()

    for error in errors:
        messages.error(request, error, extra_tags="danger")
    message = "Archive successfully modified"
    messages.success(request, message)
    logger.info("User {}: {}".format(request.user.username, message))
    event_log(request.user, "CHANGE_ARCHIVE", content_object=new_archive, result="changed")
    return True


def archive_details(request: HttpRequest, pk: int, mode: str = "view") -> HttpResponse:
    """Archive details page."""

    if mode == "edit":
        # The staff edit page was merged into the inline edit form; keep old links working.
        return redirect(reverse("viewer:archive", args=[pk]) + "#change-archive-form")

    try:
        archive = Archive.objects.select_related("gallery").get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")
    if not archive.public and not request.user.is_authenticated:
        raise Http404("Archive does not exist")

    edit_form: ArchiveEditForm | None = None
    if can_edit_archive(request.user):
        is_staff = request.user.is_staff
        if request.method == "POST" and request.POST.get("change-archive"):
            edit_form = ArchiveEditForm(request.POST, instance=archive, staff=is_staff)
            if _save_archive_edit_form(request, archive, edit_form):
                return redirect(request.get_full_path())
            messages.error(request, "The provided data is not valid", extra_tags="danger")
            # The invalid form modified the instance in memory; show the stored values on the rest of the page.
            archive = Archive.objects.select_related("gallery").get(pk=pk)
        else:
            edit_form = ArchiveEditForm(
                initial={
                    "freeze_titles": archive.freeze_titles,
                    "freeze_tags": archive.freeze_tags,
                },
                instance=archive,
                staff=is_staff,
            )

    if request.user.is_authenticated:
        view = request.GET.get("view", None)
        if view is not None and view in VALID_ARCHIVE_VIEW_MODES:
            request.session["archive_view"] = view
        else:
            if "archive_view" in request.session:
                view = request.session["archive_view"]
            else:
                view = "cover"
    else:
        view = "cover"

    d: dict[str, typing.Any] = {"archive": archive, "view": view, "view_modes": VALID_ARCHIVE_VIEW_MODES}

    num_images = 30
    if view == "full":
        num_images = 10
    if view in ("single", "cover"):
        num_images = 1

    if request.user.is_authenticated:

        images = archive.image_set.filter(extracted=True).order_by("position", "pk")

        # Let the Paginator COUNT the rows: a truthiness check would load every extracted image of the archive.
        paginator = Paginator(images, num_images)
        if paginator.count:
            try:
                page = int(request.GET.get("page", "1"))
            except ValueError:
                page = 1

            try:
                images_page: Page | None = paginator.page(page)
            except (InvalidPage, EmptyPage):
                images_page = paginator.page(paginator.num_pages)

        else:
            images_page = None

        d.update({"images": images_page})

    if request.user.is_authenticated:
        # Read-only: the row is created when the user changes the favorite group (see head.auth), not on every view.
        current_user_archive_preferences = UserArchivePrefs.objects.filter(
            user_id=request.user.pk, archive=archive
        ).first() or UserArchivePrefs(user_id=request.user.pk, archive=archive, favorite_group=0)
        manga_extractor = getattr(crawler_settings, "manga_extractor", None)
        me_enabled = bool(manga_extractor and manga_extractor.enable)
        me_profiles = {}
        default_profile_name = "default"
        if me_enabled and manga_extractor:
            me_profiles = manga_extractor.get_profile_choices()
            default_profile_name = manga_extractor.default_profile

        # Tasks queued for this archive by the page's tool buttons, shown as their polling status
        # (see viewer.utils.task_actions) when the page loads while they're still pending or running.
        active_tasks = client.get_active_archive_tasks(archive.pk, ARCHIVE_PAGE_TASK_TYPES)
        if archive.extracted:
            active_tasks.pop("extract", None)
        else:
            active_tasks.pop("reduce", None)
        if archive.public:
            active_tasks.pop("publish", None)

        d.update(
            {
                "archive_readable": is_readable(archive, True),
                "read_from_zip": read_from_zip_enabled(True),
                "user_archive_preferences": current_user_archive_preferences,
                "active_tasks": active_tasks,
                "is_extracting": "extract" in active_tasks,
                "is_reducing": "reduce" in active_tasks,
                "is_publishing": "publish" in active_tasks,
                "is_extracting_context": "extract_context" in active_tasks,
                "manga_extractor_enabled": me_enabled,
                "manga_extractor_profiles": me_profiles,
                "manga_extractor_default_profile": default_profile_name,
            }
        )

    if edit_form is not None:
        d.update({"edit_form": edit_form})
        if request.user.is_staff:
            d.update({"matchers": crawler_settings.provider_context.get_matchers_name_priority(crawler_settings)})

    if request.user.has_perm("viewer.mark_archive") and request.user.is_authenticated:
        if request.POST.get("manage-archive"):
            archive_manage_formset = ArchiveManageEditFormSet(
                request.POST, instance=archive, form_kwargs={"site_hosts": ArchiveMarkService.site_hosts(request)}
            )
            # check whether it's valid:
            if archive_manage_formset.is_valid():

                archive_manages = archive_manage_formset.save(commit=False)
                for manage_instance in archive_manages:
                    if manage_instance.pk is None:
                        manage_instance.archive = archive
                        manage_instance.mark_check = True
                        manage_instance.mark_user = request.user
                        manage_instance.origin = ArchiveManageEntry.ORIGIN_USER
                        event_log(request.user, "MARK_ARCHIVE", content_object=archive, result="created")
                    else:
                        event_log(request.user, "MARK_ARCHIVE", content_object=archive, result="modified")
                    manage_instance.save()
                for manage_instance in archive_manage_formset.deleted_objects:
                    if manage_instance.mark_user != request.user and not request.user.is_staff:
                        messages.error(
                            request, "Cannot delete the specified mark, you are not the owner", extra_tags="danger"
                        )
                    else:
                        event_log(request.user, "MARK_ARCHIVE", content_object=archive, result="deleted")
                        manage_instance.delete()

                messages.success(request, "Successfully modified Archive manage data")
                archive_manage_formset = ArchiveManageEditFormSet(
                    instance=archive, queryset=ArchiveManageEntry.objects.filter(mark_user=request.user),
                )
            else:
                messages.error(request, "The provided data is not valid", extra_tags="danger")
        else:
            archive_manage_formset = ArchiveManageEditFormSet(
                instance=archive, queryset=ArchiveManageEntry.objects.filter(mark_user=request.user),
            )

        d.update({"archive_manage_formset": archive_manage_formset})

    if request.user.has_perm("viewer.view_marks"):
        manage_entries = ArchiveManageEntry.objects.filter(archive=archive)
        d.update({"manage_entries": manage_entries, "manage_entries_count": manage_entries.count()})
    elif crawler_settings.urls.enable_public_marks and crawler_settings.urls.public_mark_reasons:
        manage_entries = ArchiveManageEntry.objects.filter(
            archive=archive, mark_reason__in=crawler_settings.urls.public_mark_reasons,
            status=ArchiveManageEntry.StatusChoices.NORMAL
        )
        d.update({"manage_entries": manage_entries})

    archive_tags = list(archive.archivetag_set.all())
    tag_count = sum(1 for at in archive_tags if at.origin != ArchiveTag.ORIGIN_USER)
    custom_tag_count = len(archive_tags) - tag_count
    file_entry_total = archive.archivefileentry_set.aggregate(total=Sum("file_size"))["total"] or 0

    d.update(
        {
            "tag_count": tag_count,
            "custom_tag_count": custom_tag_count,
            "file_entry_total": file_entry_total,
            # 'public_mark_reasons': crawler_settings.urls.public_mark_reasons
        }
    )

    if archive.gallery:
        extra_data = archive.gallery.extra_provider_data or {}
        if extra_data:
            d.update({"gallery_provider_data": [{"name": k, "value": v} for k, v in extra_data.items()]})

    archive_ct = ContentType.objects.get_for_model(Archive)
    d.update(
        {
            "archive_statistics": ArchiveStatistics.objects.filter(archive=archive).first(),
            "archive_contextual_properties": ItemProperties.objects.filter(
                content_type=archive_ct, object_id=archive.pk, tag="manga-extractor"
            ).order_by("name"),
        }
    )

    return render(request, "viewer/archive.html", d)


@login_required
@require_POST
@batched_changes()  # selecting a match changes the titles, tags and gallery; log them as one change
def archive_update(
    request: HttpRequest, pk: int, tool: str | None = None, tool_use_id: str | None = None
) -> HttpResponse:
    """Archive matching tools: select a possible match, or clear the possible matches.

    Accessible to staff and collaborators with ``viewer.match_archive``.
    Editing the archive's fields is done by the inline edit form of the archive page (``archive_details``).
    Called with fetch (X-Requested-With: XMLHttpRequest), answers JSON instead of redirecting.
    """
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    if not (request.user.is_staff or request.user.has_perm("viewer.match_archive")):
        if is_ajax:
            return JsonResponse({"success": False, "error": "You don't have permission to update an archive."}, status=403)
        messages.error(request, "You don't have permission to update an archive.")
        return safe_redirect_back(request, reverse("viewer:archive", args=[pk]))
    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")

    def done() -> HttpResponse:
        if is_ajax:
            return JsonResponse(
                {
                    "success": True,
                    "archive": archive.pk,
                    "gallery": archive.gallery_id,
                    "gallery_url": archive.gallery.get_absolute_url() if archive.gallery else None,
                    "gallery_title": archive.gallery.title if archive.gallery else None,
                }
            )
        return safe_redirect_back(request, reverse("viewer:archive", args=[pk]))

    if tool == "select-as-match" and tool_use_id:
        try:
            gallery_id = int(tool_use_id)
            archive.select_as_match(gallery_id)
            if archive.gallery:
                logger.info(
                    "User: {}: Archive {} ({}) was matched with gallery {} ({}).".format(
                        request.user.username,
                        archive,
                        reverse("viewer:archive", args=(archive.pk,)),
                        archive.gallery,
                        reverse("viewer:gallery", args=(archive.gallery.pk,)),
                    )
                )
                event_log(
                    request.user,
                    "MATCH_ARCHIVE",
                    data=reverse("viewer:gallery", args=(archive.gallery.pk,)),
                    content_object=archive,
                    result="matched",
                )
        except ValueError:
            if is_ajax:
                return JsonResponse({"success": False, "error": "Invalid gallery."}, status=400)
            return safe_redirect_back(request, reverse("viewer:archive", args=[pk]))
        return done()
    elif tool == "clear-possible-matches":
        archive.possible_matches.clear()
        logger.info(
            "User: {}: Archive {} ({}) was cleared from its possible matches.".format(
                request.user.username,
                archive,
                reverse("viewer:archive", args=(archive.pk,)),
            )
        )
        return done()

    if is_ajax:
        return JsonResponse({"success": False, "error": "Unrecognized command."}, status=400)
    return safe_redirect_back(request, reverse("viewer:archive", args=[pk]))


def _parse_pks(values: list[str]) -> list[int] | None:
    try:
        return [int(value) for value in values if value]
    except ValueError:
        return None


def archive_images_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Staff image editor of the archive edit form: reorder (drag and drop) or delete the archive's images.

    Loaded on demand into the edit form (htmx), so the archive page doesn't query the image set for it.
    POST takes ``order``, the comma-separated pks of the kept images in their new order, and ``delete``, the pks of
    the images to delete. Together they must be exactly the archive's current images, so an editor loaded before
    someone else changed them can't apply a stale order.
    """
    if not request.user.is_staff:
        raise Http404("Archive does not exist")
    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")

    error = ""
    saved = False
    if request.method == "POST":
        order = _parse_pks(request.POST.get("order", "").split(","))
        to_delete = _parse_pks(request.POST.getlist("delete"))
        images_by_pk = {image.pk: image for image in archive.image_set.all()}
        if (
            order is None
            or to_delete is None
            or len(set(order)) != len(order)
            or set(order) & set(to_delete)
            or set(order) | set(to_delete) != set(images_by_pk)
        ):
            error = "The archive's images changed since the editor was loaded. Nothing was saved, try again."
        else:
            with transaction.atomic():
                for image_pk in set(to_delete):
                    images_by_pk[image_pk].delete_plus_files()
                changed = []
                for position, image_pk in enumerate(order, start=1):
                    image = images_by_pk[image_pk]
                    if image.position != position:
                        image.position = position
                        changed.append(image)
                Image.objects.bulk_update(changed, ["position"])
            saved = True
            event_log(
                request.user,
                "CHANGE_ARCHIVE",
                content_object=archive,
                result="images: {} moved, {} deleted".format(len(changed), len(set(to_delete))),
            )

    images = [
        (image, image.image_name or (basename(image.image.name or "") if image.image else ""))
        for image in archive.image_set.all()
    ]
    return render(
        request,
        "viewer/include/archive_images_edit.html",
        {"archive": archive, "images": images, "saved": saved, "error": error},
    )


def archive_auth(request: HttpRequest) -> HttpResponse:
    archive_url = request.META.get("HTTP_X_ORIGINAL_URI", None)
    if archive_url is None:
        return HttpResponse(status=403)

    archive_parts = urlparse(archive_url)

    archive_path = unquote(archive_parts.path).removeprefix("/download/")
    try:
        archive = Archive.objects.get(zipped=archive_path)
    except Archive.DoesNotExist:
        return HttpResponse(status=403)
    if not archive.public and not request.user.is_authenticated:
        return HttpResponse(status=403)
    return HttpResponse(status=200)


@login_required
def archive_enter_reason(request: HttpRequest, pk: int, tool: str | None = None) -> HttpResponse:
    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")
    if not request.user.is_authenticated:
        raise Http404("Archive does not exist")

    if request.method == "POST":

        p = request.POST
        user_reason = p.get("reason", "")
        if "confirm_tool" in p:

            if request.user.has_perm("viewer.recycle_archive") and tool == "recycle":

                archive.move_to_recycle_bin(reason=user_reason, user=request.user)

                return HttpResponseRedirect(archive.get_absolute_url())

            elif request.user.has_perm("viewer.recycle_archive") and tool == "unrecycle":

                archive.restore_from_recycle_bin(reason=user_reason, user=request.user)

                return HttpResponseRedirect(archive.get_absolute_url())

    d = {"archive": archive, "tool": tool}

    inlined = request.GET.get("inline", None)

    if inlined:
        return render(request, "viewer/include/modals/archive_tool_reason.html", d)
    else:
        return render(request, "viewer/archive_display_tool.html", d)


def cold_storage_redirect(archive: Archive, original: bool) -> HttpResponse:
    """Redirect to a presigned bucket URL for an offloaded archive, so the bucket serves it (Range requests too)."""
    try:
        url = cold_storage.presigned_download_url(archive, original=original)
    except (cold_storage.ColdStorageError, ValueError) as e:
        logger.error("Could not create a cold storage download URL for archive %s: %s", archive.pk, e)
        raise Http404("Archive file is not available")
    response = HttpResponseRedirect(url)
    # The URL is signed and expires: clients and proxies must ask again instead of caching it.
    response["Cache-Control"] = "private, no-store"
    return response


def archive_download(request: HttpRequest, pk: int) -> HttpResponse:
    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")

    token_valid, token_user = authenticate_by_token(request, UserLongLivedToken.SCOPE_READ)

    user_is_authenticated = request.user.is_authenticated or token_valid
    
    if not archive.public and not user_is_authenticated:
        raise Http404("Archive does not exist")
    if not archive.zipped.name:
        raise Http404("Archive does not exist")
    if cold_storage.should_redirect_download(archive):
        return cold_storage_redirect(archive, "original" in request.GET)
    if crawler_settings.urls.behind_proxy:
        response = HttpResponse()
        response["Content-Type"] = "application/vnd.comicbook+zip"
        if "original" in request.GET:
            response["Content-Disposition"] = "attachment; filename*=UTF-8''{0}".format(
                quote(basename(archive.zipped.name), safe="")
            )
        else:
            response["Content-Disposition"] = "attachment; filename*=UTF-8''{0}".format(archive.pretty_name)
        response["X-Accel-Redirect"] = "/download/{0}".format(quote(archive.zipped.name))
        return response
    else:
        return HttpResponseRedirect(archive.zipped.url)


def archive_ext_download(request: HttpRequest, pk: int) -> HttpResponse:
    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")
    user_is_authenticated, _ = double_check_auth(request, UserLongLivedToken.SCOPE_READ)
    if not archive.public and not user_is_authenticated:
        raise Http404("Archive does not exist")
    if not archive.zipped.name:
        raise Http404("Archive does not exist")
    # The external media server only has the local archives.
    if cold_storage.should_redirect_download(archive):
        return cold_storage_redirect(archive, "original" in request.GET)

    if "original" in request.GET:
        filename = quote(basename(archive.zipped.name), safe="")
    else:
        # Archive.pretty_name is already percent-encoded (quote(..., safe="")).
        filename = archive.pretty_name

    redirect_url = "{0}/{1}?filename={2}".format(
        crawler_settings.urls.external_media_server, quote(archive.zipped.name), filename
    )

    return HttpResponseRedirect(redirect_url)


def archive_thumb(request: HttpRequest, pk: int) -> HttpResponse:
    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")
    user_is_authenticated, _ = double_check_auth(request, UserLongLivedToken.SCOPE_READ)
    if not archive.public and not user_is_authenticated:
        raise Http404("Archive does not exist")

    thumb = archive.thumbnail
    try:
        has_thumb = bool(thumb and thumb.name)
    except ValueError:
        has_thumb = False

    if not has_thumb and archive.gallery:
        try:
            if archive.gallery.thumbnail and archive.gallery.thumbnail.name:
                thumb = archive.gallery.thumbnail
                has_thumb = True
        except ValueError:
            has_thumb = False

    if not has_thumb:
        return HttpResponseRedirect(static("imgs/no_cover.png"))

    if crawler_settings.urls.behind_proxy:
        response = HttpResponse()
        response["Content-Type"] = "image/jpeg"
        # response["Content-Disposition"] = 'attachment; filename*=UTF-8\'\'{0}'.format(
        #         archive.pretty_name)
        response["X-Accel-Redirect"] = "/image/{0}".format(quote(thumb.name or ""))
        return response
    else:
        try:
            return HttpResponseRedirect(thumb.url)
        except ValueError:
            return HttpResponseRedirect(static("imgs/no_cover.png"))


IMAGE_DATA_PAGE_SIZE_OPTIONS = (100, 200, 400, 1000)
CHANGE_LOG_PAGE_SIZE_OPTIONS = (50, 100, 200, 500)


def image_data_list(request: HttpRequest, pk: int) -> HttpResponse:
    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")
    if not archive.public and not request.user.is_authenticated:
        raise Http404("Archive does not exist")

    images = archive.image_set.all()

    image_stats = images.aggregate(
        total_size=Sum("image_size"),
        extracted_count=Count("id", filter=Q(extracted=True)),
        sha1_count=Count("id", filter=Q(sha1__isnull=False)),
    )
    format_counts = list(
        images.exclude(image_format__isnull=True)
        .exclude(image_format="")
        .values("image_format")
        .annotate(count=Count("id"))
        .order_by("-count", "image_format")[:6]
    )

    per_page = page_size(request.GET, default=400, maximum=1000)
    paginator = Paginator(images, per_page)
    try:
        page = int(request.GET.get("page", "1"))
    except ValueError:
        page = 1

    try:
        results: Page | None = paginator.page(page)
    except (InvalidPage, EmptyPage):
        results = paginator.page(paginator.num_pages)

    has_contextual_props = False
    contextual_image_count = 0
    if results and results.object_list:
        props_by_img: dict[int, list[ItemProperties]] = {}
        if request.user.is_authenticated:
            image_ct = ContentType.objects.get_for_model(Image)
            image_pks = [img.pk for img in results.object_list if img.pk]
            for prop in ItemProperties.objects.filter(
                tag="manga-extractor", content_type=image_ct, object_id__in=image_pks
            ).order_by("name"):
                if prop.name == "bubble_transcripts":
                    parsed = prop.parsed_json
                    if isinstance(parsed, list):
                        setattr(prop, "bubble_list", parsed)
                props_by_img.setdefault(prop.object_id, []).append(prop)
        for img in results.object_list:
            img_hashes: list[tuple[str, str]] = []
            if img.sha1:
                img_hashes.append(("sha1", img.sha1))
            if img.phash:
                img_hashes.append(("phash", img.phash))
            setattr(img, "hash_list", img_hashes)
            img_props = props_by_img.get(img.pk, [])
            setattr(img, "contextual_properties", img_props)
            if img_props:
                has_contextual_props = True
                contextual_image_count += 1

    unextracted_page_count = (
        sum(1 for img in results.object_list if not img.extracted) if results and results.object_list else 0
    )

    d = {
        "archive": archive,
        "results": results,
        "has_contextual_props": has_contextual_props,
        "contextual_image_count": contextual_image_count,
        "unextracted_page_count": unextracted_page_count,
        "image_stats": {
            "total_size": image_stats["total_size"] or 0,
            "extracted_count": image_stats["extracted_count"] or 0,
            "sha1_count": image_stats["sha1_count"] or 0,
            "formats": format_counts,
        },
        "per_page": per_page,
        "per_page_options": IMAGE_DATA_PAGE_SIZE_OPTIONS,
        "content_search_enabled": ContentIndexService.is_enabled(),
    }

    return render(request, "viewer/archive_image_data_list.html", d)


@permission_required("viewer.read_archive_change_log")
def change_log(request: HttpRequest, pk: int) -> HttpResponse:
    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")
    if not archive.public and not request.user.is_authenticated:
        raise Http404("Archive does not exist")

    entries = archive.change_log.all()
    latest_change = entries.first()
    per_page = page_size(request.GET, default=200, maximum=500)
    paginator = Paginator(entries, per_page)
    try:
        page = int(request.GET.get("page", "1"))
    except ValueError:
        page = 1

    try:
        results: Page = paginator.page(page)
    except (InvalidPage, EmptyPage):
        results = paginator.page(paginator.num_pages)

    rows = [(entry, entry.field_changes()) for entry in results.object_list]

    d = {
        "archive": archive,
        "results": results,
        "rows": rows,
        "tracked_fields": ARCHIVE_TRACKED_FIELDS,
        "latest_change": latest_change,
        "per_page": per_page,
        "per_page_options": CHANGE_LOG_PAGE_SIZE_OPTIONS,
    }

    return render(request, "viewer/archive_change_log.html", d)


def image_live_thumb(request: HttpRequest, archive_pk: int, position: int) -> HttpResponse:
    try:
        image = Image.objects.select_related("archive").get(archive=archive_pk, position=position)
    except Image.DoesNotExist:
        raise Http404("Archive does not exist")
    if not double_check_auth(request, UserLongLivedToken.SCOPE_READ)[0]:
        raise Http404("Archive does not exist")

    full_image = bool(request.GET.get("full", ""))
    as_base64 = bool(request.GET.get("base64", ""))
    etag_suffix = ("-full" if full_image else "-thumb") + ("-b64" if as_base64 else "")
    etag = _zip_page_etag(image, suffix=etag_suffix)
    if etag is not None and request.method in ("GET", "HEAD"):
        if_none_match = parse_etags(request.headers.get("If-None-Match", ""))
        if etag in if_none_match or "*" in if_none_match:
            not_modified = HttpResponseNotModified()
            not_modified["ETag"] = etag
            not_modified["Cache-Control"] = ZIP_PAGE_CACHE_CONTROL
            return not_modified

    image_data = image.fetch_image_data(use_original_image=full_image)
    if not image_data:
        return HttpResponse("")

    if as_base64:
        image_data_enconded = "data:image/jpeg;base64," + base64.b64encode(image_data).decode("utf-8")
        response = HttpResponse(image_data_enconded)
        response["Cache-Control"] = ZIP_PAGE_CACHE_CONTROL
    else:
        response = HttpResponse(image_data)
        response["Content-Type"] = "image/jpeg"
        response["Cache-Control"] = ZIP_PAGE_CACHE_CONTROL
    if etag is not None:
        response["ETag"] = etag
    return response


# Pages need a login, so only the browser keeps them. After a day it asks again with the ETag.
ZIP_PAGE_CACHE_CONTROL = "private, max-age=86400"
MIN_SERVE_IMAGE_MAX_WIDTH = 100
MAX_SERVE_IMAGE_MAX_WIDTH = 4096


def _zip_page_etag(image: Image, suffix: str = "") -> str | None:
    """ETag of a page served from the zip: its SHA1, otherwise the zip's CRC32 and the page's entry."""
    if image.sha1:
        return f'"{image.sha1}{suffix}"'
    if image.archive.crc32:
        return quote_etag(f"{image.archive.crc32}-{image.zip_member or image.archive_position}{suffix}")
    return None


def _parse_max_width(request: HttpRequest) -> int | None:
    raw = request.GET.get("max_width")
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ValueError("max_width must be a positive integer.") from None
    if value <= 0:
        raise ValueError("max_width must be a positive integer.")
    return max(MIN_SERVE_IMAGE_MAX_WIDTH, min(MAX_SERVE_IMAGE_MAX_WIDTH, value))


def _read_image_source_bytes(image: Image) -> tuple[bytes, str, str] | None:
    """Read raw bytes, filename, and content type for ``image`` (extracted file or zip entry)."""
    if image.is_extracted_and_not_resized():
        img_name = image.image.name if image.image and image.image.name else ""
        filename = image.image_name or (os.path.basename(img_name) if img_name else f"image_{image.position}.jpg")
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        with open(image.image.path, "rb") as fp:
            return fp.read(), filename, content_type

    stream_info = ArchiveExtractionService.get_image_zip_stream(image)
    if stream_info:
        stream_generator, filename, zip_content_type, _ = stream_info
        return b"".join(stream_generator()), filename, zip_content_type or "application/octet-stream"

    if image.extracted and image.image and os.path.isfile(image.image.path):
        img_name = image.image.name if image.image and image.image.name else ""
        filename = image.image_name or (os.path.basename(img_name) if img_name else f"image_{image.position}.jpg")
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        with open(image.image.path, "rb") as fp:
            return fp.read(), filename, content_type

    return None


def _serve_resized_image(
    request: HttpRequest, image: Image, max_width: int, as_attachment: bool
) -> HttpResponseBase:
    """Serve ``image`` downscaled on-the-fly to at most ``max_width`` pixels wide."""
    etag = _zip_page_etag(image, suffix=f"-w{max_width}")
    if etag is not None and request.method in ("GET", "HEAD"):
        if_none_match = parse_etags(request.headers.get("If-None-Match", ""))
        if etag in if_none_match or "*" in if_none_match:
            not_modified = HttpResponseNotModified()
            not_modified["ETag"] = etag
            not_modified["Cache-Control"] = ZIP_PAGE_CACHE_CONTROL
            return not_modified

    source = _read_image_source_bytes(image)
    if source is None:
        raise Http404("Image file does not exist")
    raw_bytes, filename, content_type = source

    try:
        with PImage.open(io.BytesIO(raw_bytes)) as opened:
            im = ImageOps.exif_transpose(opened)
            if im.width <= max_width:
                payload = raw_bytes
                out_content_type = content_type
                out_filename = filename
            else:
                new_height = max(1, round(im.height * max_width / im.width))
                resized = im.resize((max_width, new_height), PImage.Resampling.LANCZOS)
                if resized.mode not in ("RGB", "L"):
                    resized = resized.convert("RGB")
                buf = io.BytesIO()
                resized.save(buf, format="JPEG", quality=85, optimize=True)
                payload = buf.getvalue()
                out_content_type = "image/jpeg"
                stem, _ = os.path.splitext(filename)
                out_filename = f"{stem}.jpg"
    except Exception:
        # Unrecognized or non-Pillow image format: fall back to serving original bytes.
        payload = raw_bytes
        out_content_type = content_type
        out_filename = filename

    response = HttpResponse(payload, content_type=out_content_type)
    response["Content-Length"] = str(len(payload))
    disposition = content_disposition_header(as_attachment, out_filename)
    if disposition:
        response["Content-Disposition"] = disposition
    if etag is not None:
        response["ETag"] = etag
        response["Cache-Control"] = ZIP_PAGE_CACHE_CONTROL
    return response


def _serve_image(request: HttpRequest, pk: int, as_attachment: bool = True) -> HttpResponseBase:
    """Serve an individual image in its original resolution (or downscaled via ``?max_width=<px>``)."""
    is_auth, auth_user = double_check_auth(request, UserLongLivedToken.SCOPE_READ)
    if not is_auth:
        return redirect_to_login(request.get_full_path())

    try:
        max_width = _parse_max_width(request)
    except ValueError as e:
        return HttpResponseBadRequest(str(e))

    try:
        image = Image.objects.select_related("archive").get(pk=pk)
    except Image.DoesNotExist:
        raise Http404("Image does not exist")

    # Every authenticated user can get the images of private archives too.
    archive = image.archive
    if archive.is_recycled() or archive.is_file_deleted():
        raise Http404("Archive does not exist")

    if max_width is not None:
        return _serve_resized_image(request, image, max_width, as_attachment)

    # If the file is extracted and it's not "resized", serve directly from filesystem
    if image.is_extracted_and_not_resized():
        img_name = image.image.name if image.image and image.image.name else ""
        filename: str = (
            image.image_name or (os.path.basename(img_name) if img_name else f"image_{image.position}.jpg")
        )
        guessed_type = mimetypes.guess_type(filename)[0]
        content_type: str = guessed_type if guessed_type is not None else "application/octet-stream"

        if crawler_settings.urls.behind_proxy:
            forwarded_response = HttpResponse()
            forwarded_response["Content-Type"] = content_type
            disposition = content_disposition_header(as_attachment, filename)
            if disposition:
                forwarded_response["Content-Disposition"] = disposition
            forwarded_response["X-Accel-Redirect"] = f"/image/{quote(img_name)}"
            return forwarded_response
        else:
            file_response = FileResponse(open(image.image.path, "rb"), as_attachment=as_attachment, filename=filename)
            file_response["Content-Type"] = content_type
            return file_response

    # Otherwise, dynamically access it from the original .zip file and stream it back. The page only changes with
    # the file, so the browser can keep it and ask again with its ETag (the page's SHA1, or the file's CRC32).
    etag = _zip_page_etag(image)
    if etag is not None and request.method in ("GET", "HEAD"):
        if_none_match = parse_etags(request.headers.get("If-None-Match", ""))
        if etag in if_none_match or "*" in if_none_match:
            not_modified = HttpResponseNotModified()
            not_modified["ETag"] = etag
            not_modified["Cache-Control"] = ZIP_PAGE_CACHE_CONTROL
            return not_modified
    stream_info = ArchiveExtractionService.get_image_zip_stream(image)
    if not stream_info:
        if image.extracted and image.image and os.path.isfile(image.image.path):
            img_name = image.image.name if image.image and image.image.name else ""
            filename = (
                image.image_name or (os.path.basename(img_name) if img_name else f"image_{image.position}.jpg")
            )
            guessed_type = mimetypes.guess_type(filename)[0]
            fallback_content_type: str = guessed_type if guessed_type is not None else "application/octet-stream"
            fallback_response = FileResponse(open(image.image.path, "rb"), as_attachment=as_attachment, filename=filename)
            fallback_response["Content-Type"] = fallback_content_type
            return fallback_response
        raise Http404("Image file does not exist")

    stream_generator, filename, zip_content_type, file_size = stream_info
    stream_content_type: str = zip_content_type if zip_content_type is not None else "application/octet-stream"
    streaming_response = StreamingHttpResponse(stream_generator(), content_type=stream_content_type)
    stream_disposition = content_disposition_header(as_attachment, filename)
    if stream_disposition:
        streaming_response["Content-Disposition"] = stream_disposition
    if file_size is not None:
        streaming_response["Content-Length"] = str(file_size)
    if etag is not None:
        streaming_response["ETag"] = etag
        streaming_response["Cache-Control"] = ZIP_PAGE_CACHE_CONTROL
    return streaming_response


def image_download(request: HttpRequest, pk: int) -> HttpResponseBase:
    """Download an individual image in its original resolution (only for authenticated users)."""
    return _serve_image(request, pk, as_attachment=True)


def image_view(request: HttpRequest, pk: int) -> HttpResponseBase:
    """View an individual image inline in its original resolution (only for authenticated users)."""
    return _serve_image(request, pk, as_attachment=False)


def archive_image_download(request: HttpRequest, archive_pk: int, position: int) -> HttpResponseBase:
    """Download an individual image by archive pk and position in original resolution."""
    try:
        image = Image.objects.get(archive_id=archive_pk, position=position)
    except Image.DoesNotExist:
        raise Http404("Image does not exist")
    return image_download(request, image.pk)


def archive_image_view(request: HttpRequest, archive_pk: int, position: int) -> HttpResponseBase:
    """View an individual image inline by archive pk and position in original resolution."""
    try:
        image = Image.objects.get(archive_id=archive_pk, position=position)
    except Image.DoesNotExist:
        raise Http404("Image does not exist")
    return image_view(request, image.pk)


@login_required
@require_POST
def extract(request: HttpRequest, pk: int) -> HttpResponse:
    """Extract archive (idempotent, queued to background worker)."""

    if not request.user.has_perm("viewer.expand_archive"):
        return render_error(request, "You don't have the permission to expand an Archive.")
    try:
        with transaction.atomic():
            archive = Archive.objects.select_for_update().get(pk=pk)
            target_url = get_safe_referer(request, archive.get_absolute_url())
            if archive.extracted:
                logger.info("Archive %s is already extracted.", archive.pk)
                return task_action_response(request, None, target_url, "Archive is already extracted.", messages.INFO)

            active_task = client.get_active_archive_task(archive.pk, "extract_worker")
            if active_task:
                logger.info("Archive %s extraction is already queued or in progress.", archive.pk)
                return task_action_response(
                    request, active_task, target_url, "Archive extraction is already queued or in progress.", messages.INFO
                )

            resized = bool(request.POST.get("resized") or request.GET.get("resized", ""))

            if resized:
                logger.info("Queueing image expansion (resized) for archive: {}".format(archive.get_absolute_url()))
            else:
                logger.info("Queueing image expansion for archive: {}".format(archive.get_absolute_url()))

            task = client.enqueue(
                args=[archive.pk],
                task_type="extract_worker",
                override_options={"resized": resized},
                user=request.user,
                event_action="EXPAND_ARCHIVE",
            )
            return task_action_response(
                request,
                task,
                target_url,
                "Queued archive extraction (resized)." if resized else "Queued archive extraction.",
            )
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")


@login_required
@require_POST
def reduce(request: HttpRequest, pk: int) -> HttpResponse:
    """Reduce archive (idempotent, queued to background worker)."""

    if not request.user.has_perm("viewer.expand_archive"):
        return render_error(request, "You don't have the permission to expand an Archive.")
    try:
        with transaction.atomic():
            archive = Archive.objects.select_for_update().get(pk=pk)
            target_url = get_safe_referer(request, archive.get_absolute_url())
            if not archive.extracted:
                logger.info("Archive %s is already reduced.", archive.pk)
                return task_action_response(request, None, target_url, "Archive is already reduced.", messages.INFO)

            active_task = client.get_active_archive_task(archive.pk, "reduce_worker")
            if active_task:
                logger.info("Archive %s reduction is already queued or in progress.", archive.pk)
                return task_action_response(
                    request, active_task, target_url, "Archive reduction is already queued or in progress.", messages.INFO
                )

            logger.info("Queueing image reduction for archive: {}".format(archive.get_absolute_url()))

            task = client.enqueue(
                args=[archive.pk],
                task_type="reduce_worker",
                user=request.user,
                event_action="REDUCE_ARCHIVE",
            )
            return task_action_response(request, task, target_url, "Queued archive reduction.")
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")


@login_required
@require_POST
def check_and_convert_filetype(request: HttpRequest, pk: int) -> HttpResponse:
    """Check and convert archive filetype (queued to background worker)."""

    if not request.user.is_staff:
        return render_error(request, "You need to be an admin to run this tool.")
    try:
        with transaction.atomic():
            archive = Archive.objects.select_for_update().get(pk=pk)
            target_url = get_safe_referer(request, archive.get_absolute_url())

            active_task = client.get_active_archive_task(archive.pk, "convert_archive_worker")
            if active_task:
                return task_action_response(
                    request, active_task, target_url, "Archive filetype conversion is already queued or in progress.", messages.INFO
                )

            logger.info("Queueing filetype check and conversion to ZIP for archive: {}".format(archive.get_absolute_url()))
            task = client.enqueue(
                args=[archive.pk],
                task_type="convert_archive_worker",
                user=request.user,
                event_action="CONVERT_TO_ZIP",
            )
            return task_action_response(request, task, target_url, "Queued archive filetype check and conversion.")
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")


@login_required
def clone_plus(request: HttpRequest, pk: int) -> HttpResponse:
    """Clone and apply other tools (reorder by sha1 list, etc, queued to background worker)."""

    if not request.user.has_perm("viewer.modify_archive_tools"):
        return render_error(request, "You don't have the permission to modify the underlying file.")
    if not request.user.is_authenticated:
        raise Http404("Archive does not exist")

    p = request.POST

    if p and "submit" in p:

        reorder_by_sha1 = p.get("reorder-by-sha1", "")
        run_image_tool = p.get("run-image-tool", "")
        bin_original = p.get("bin-original", "")

        if run_image_tool and not crawler_settings.cloning_image_tool.enable:
            messages.error(request, "Clone image tool is not setup.")
            return safe_redirect_back(request, reverse("viewer:archive", args=[pk]))

        if reorder_by_sha1:
            sha1_text = p.get("sha1s", "")
            sha1_list = sha1_text.splitlines()
        else:
            sha1_list = None

        user_reason = p.get("reason", "")

        try:
            with transaction.atomic():
                archive = Archive.objects.select_for_update().get(pk=pk)
                target_url = get_safe_referer(request, archive.get_absolute_url())

                if client.is_archive_task_active(archive.pk, "clone_archive_worker"):
                    messages.info(request, "Archive cloning is already queued or in progress.")
                    return HttpResponseRedirect(target_url)

                logger.info("Queueing clone for Archive: {}".format(archive.get_absolute_url()))

                options = {
                    "sha1_list": sha1_list,
                    "run_image_tool": bool(run_image_tool),
                    "bin_original": bool(bin_original),
                    "user_reason": user_reason,
                }
                client.enqueue(
                    args=[archive.pk],
                    task_type="clone_archive_worker",
                    override_options=options,
                    user=request.user,
                    reason=user_reason,
                    event_action="CLONE_ARCHIVE",
                )
                messages.success(request, "Queued archive clone operation.")
        except Archive.DoesNotExist:
            raise Http404("Archive does not exist")

        return HttpResponseRedirect(target_url)
    else:

        try:
            archive = Archive.objects.get(pk=pk)
        except Archive.DoesNotExist:
            raise Http404("Archive does not exist")

        d = {
            "archive": archive,
            "image_tool": crawler_settings.cloning_image_tool,
        }

        inlined = request.GET.get("inline", None)

        if inlined:
            return render(request, "viewer/include/archive_clone_plus.html", d)
        else:
            return render(request, "viewer/archive_display_clone_plus.html", d)


@login_required
def split(request: HttpRequest, pk: int) -> HttpResponse:
    """Split an Archive into several others (queued to background worker)."""

    if not request.user.has_perm("viewer.modify_archive_tools"):
        return render_error(request, "You don't have the permission to modify the underlying file.")
    if not request.user.is_authenticated:
        raise Http404("Archive does not exist")

    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")

    p = request.POST

    if p and "submit" in p:

        bin_original = p.get("bin-original", "")
        user_reason = p.get("reason", "")
        split_nested = p.get("split-nested", "")

        target_url = get_safe_referer(request, archive.get_absolute_url())

        if client.is_archive_task_active(archive.pk, "split_archive_worker"):
            messages.info(request, "Archive split is already queued or in progress.")
            return HttpResponseRedirect(target_url)

        if split_nested:
            logger.info("Queueing split (nested) for Archive: {}".format(archive.get_absolute_url()))
            options = {
                "cleaned_data": [],
                "split_nested": True,
                "bin_original": bool(bin_original),
                "user_reason": user_reason,
            }
            client.enqueue(
                args=[archive.pk],
                task_type="split_archive_worker",
                override_options=options,
                user=request.user,
                reason=user_reason,
                event_action="SPLIT_ARCHIVE",
            )
            messages.success(request, "Queued archive split operation (nested).")
            return HttpResponseRedirect(target_url)
        else:
            split_form = SplitArchiveFormSet(
                p, queryset=Archive.objects.none(), prefix="archives", filecount=archive.filecount
            )
            if split_form.is_valid():
                cleaned_data = [
                    (x["starting_position"], x["ending_position"], x["new_file_name"], False)
                    for x in split_form.cleaned_data
                    if x
                ]
                logger.info("Queueing split for Archive: {}".format(archive.get_absolute_url()))
                options = {
                    "cleaned_data": cleaned_data,
                    "split_nested": False,
                    "bin_original": bool(bin_original),
                    "user_reason": user_reason,
                }
                client.enqueue(
                    args=[archive.pk],
                    task_type="split_archive_worker",
                    override_options=options,
                    user=request.user,
                    reason=user_reason,
                    event_action="SPLIT_ARCHIVE",
                )
                messages.success(request, "Queued archive split operation.")
                return HttpResponseRedirect(target_url)
            else:
                messages.error(request, "The provided data is not valid", extra_tags="danger")
    else:
        split_form = SplitArchiveFormSet(
            queryset=Archive.objects.none(), prefix="archives", filecount=archive.filecount
        )

    d = {
        "archive": archive,
        "split_form": split_form,
    }

    inlined = request.GET.get("inline", None)

    if inlined:
        return render(request, "viewer/include/archive_split.html", d)
    else:
        return render(request, "viewer/archive_display_split.html", d)


@login_required
@require_POST
def public(request: HttpRequest, pk: int) -> HttpResponse:
    """Public archive (idempotent, queued to background worker)."""

    if not request.user.has_perm("viewer.publish_archive"):
        return render_error(request, "You don't have the permission to public an Archive.")

    try:
        with transaction.atomic():
            archive = Archive.objects.select_for_update().get(pk=pk)
            target_url = get_safe_referer(request, archive.get_absolute_url())
            if archive.public:
                return render_error(request, "Archive is already public.")
            if archive.binned:
                return render_error(request, "Archive is in the Recycle Bin, restore it before publishing it.")

            active_task = client.get_active_archive_task(archive.pk, "publish_worker")
            if active_task:
                logger.info("Archive %s publishing is already queued or in progress.", archive.pk)
                return task_action_response(
                    request, active_task, target_url, "Archive publishing is already queued or in progress.", messages.INFO
                )

            logger.info("Queueing public status for Archive: {}".format(archive.get_absolute_url()))
            task = client.enqueue(
                args=[archive.pk],
                task_type="publish_worker",
                user=request.user,
                event_action="PUBLISH_ARCHIVE",
            )
            return task_action_response(request, task, target_url, "Queued archive publishing.")
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")


@login_required
@require_POST
def private(request: HttpRequest, pk: int) -> HttpResponse:
    """Private archive."""

    if not request.user.has_perm("viewer.publish_archive"):
        return render_error(request, "You don't have the permission to private an Archive.")

    try:
        with transaction.atomic():
            archive = Archive.objects.select_for_update().get(pk=pk)
            if not archive.public:
                return render_error(request, "Archive is already private.")
            archive.set_private()
            logger.info("Setting public status to private for Archive: {}".format(archive.get_absolute_url()))
            event_log(request.user, "UNPUBLISH_ARCHIVE", content_object=archive, result="unpublished")
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")

    return safe_redirect_back(request, reverse("viewer:archive", args=[pk]))


@login_required
@require_POST
def calculate_images_sha1(request: HttpRequest, pk: int) -> HttpResponse:
    """Calculate archive's images SHA1 (queued to background worker)."""

    if not request.user.has_perm("viewer.publish_archive"):
        return render_error(request, "You don't have the permission to calculate SHA1.")

    try:
        with transaction.atomic():
            archive = Archive.objects.select_for_update().get(pk=pk)
            target_url = get_safe_referer(request, archive.get_absolute_url())

            active_task = client.get_active_archive_task(archive.pk, "calculate_sha1_worker")
            if active_task:
                return task_action_response(
                    request, active_task, target_url, "Archive images SHA1 calculation is already queued or in progress.", messages.INFO
                )

            logger.info("Queueing images SHA1 calculation for Archive: {}".format(archive.get_absolute_url()))
            task = client.enqueue(
                args=[archive.pk],
                task_type="calculate_sha1_worker",
                user=request.user,
                event_action="CALCULATE_IMAGES_SHA1",
            )
            return task_action_response(request, task, target_url, "Queued images SHA1 calculation.")
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")


@require_POST
def fill_image_data(request: HttpRequest, pk: int) -> HttpResponse:
    """Calculate only the image data the archive is missing (queued to background worker)."""

    if not request.user.has_perm("viewer.publish_archive"):
        return render_error(request, "You don't have the permission to fill the image data.")

    try:
        with transaction.atomic():
            archive = Archive.objects.select_for_update().get(pk=pk)
            target_url = get_safe_referer(request, archive.get_absolute_url())

            active_task = client.get_active_archive_task(archive.pk, "fill_image_data_worker")
            if active_task:
                return task_action_response(
                    request, active_task, target_url, "Filling the image data is already queued or in progress.", messages.INFO
                )

            logger.info("Queueing image data fill for Archive: {}".format(archive.get_absolute_url()))
            task = client.enqueue(
                args=[archive.pk],
                task_type="fill_image_data_worker",
                user=request.user,
                event_action="FILL_IMAGE_DATA",
            )
            return task_action_response(request, task, target_url, "Queued filling the missing image data.")
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")


@login_required
@require_POST
def recalc_info(request: HttpRequest, pk: int) -> HttpResponse:
    """Recalculate archive info (queued to background worker)."""

    if not request.user.is_staff:
        return render_error(request, "You need to be an admin to recalculate file info.")

    try:
        with transaction.atomic():
            archive = Archive.objects.select_for_update().get(pk=pk)
            target_url = get_safe_referer(request, archive.get_absolute_url())

            active_task = client.get_active_archive_task(archive.pk, "fileinfo_worker")
            if active_task:
                return task_action_response(
                    request, active_task, target_url, "Archive file info recalculation is already queued or in progress.", messages.INFO
                )

            logger.info("Queueing file info recalculation for Archive: {}".format(archive.get_absolute_url()))
            task = client.enqueue(
                args=[archive.pk],
                task_type="fileinfo_worker",
                override_options={"full": True},
                user=request.user,
                event_action="RECALCULATE_FILEINFO",
            )
            return task_action_response(request, task, target_url, "Queued archive file info recalculation.")
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")


@login_required
@require_POST
def extract_context(request: HttpRequest, pk: int) -> HttpResponse:
    """Enqueue contextual extraction via manga-extractor for a single archive."""
    if not (request.user.is_staff or request.user.has_perm("viewer.extract_contextual_info")):
        return render_error(request, "You don't have the permission to extract contextual information.")

    manga_extractor = getattr(crawler_settings, "manga_extractor", None)
    if not manga_extractor or not manga_extractor.enable:
        return render_error(request, "Manga extractor is not enabled in settings.")

    profile_name = request.POST.get("profile") or manga_extractor.default_profile

    try:
        with transaction.atomic():
            archive = Archive.objects.select_for_update().get(pk=pk)
            target_url = get_safe_referer(request, archive.get_absolute_url())

            active_task = client.get_active_archive_task(archive.pk, "contextual_extractor_worker")
            if active_task:
                logger.info("Archive %s contextual extraction is already queued or in progress.", archive.pk)
                return task_action_response(
                    request, active_task, target_url, "Contextual extraction is already queued or in progress.", messages.INFO
                )

            logger.info("Queueing contextual extraction for Archive: %s (profile: %s)", archive.get_absolute_url(), profile_name)
            tasks = client.enqueue_contextual_extraction(
                [archive.pk],
                user=request.user,
                event_action="EXTRACT_CONTEXTUAL_INFO",
                profile=profile_name,
            )
            return task_action_response(
                request, tasks[0] if tasks else None, target_url, f"Queued contextual extraction ({profile_name})."
            )
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")


@login_required
@require_POST
def mark_similar_archives(request: HttpRequest, pk: int) -> HttpResponse:
    """Create similar info as marks for archive (queued to background worker)."""

    if not request.user.has_perm("viewer.mark_similar_archive"):
        return render_error(request, "You don't have the permission to mark similar archives.")

    try:
        with transaction.atomic():
            archive = Archive.objects.select_for_update().get(pk=pk)
            target_url = get_safe_referer(request, archive.get_absolute_url())

            active_task = client.get_active_archive_task(archive.pk, "mark_similar_worker")
            if active_task:
                return task_action_response(
                    request, active_task, target_url, "Archive similarity check is already queued or in progress.", messages.INFO
                )

            use_recycled_archives = bool(request.POST.get("use-recycled") or request.GET.get("use-recycled", ""))

            logger.info("Queueing mark similar archives for Archive: {}, use recycled archives: {}".format(archive.get_absolute_url(), use_recycled_archives))
            task = client.enqueue(
                args=[archive.pk],
                task_type="mark_similar_worker",
                override_options={"use_recycled": use_recycled_archives},
                user=request.user,
                event_action="MARK_SIMILAR",
            )
            return task_action_response(request, task, target_url, "Queued archive similarity check.")
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")


@login_required
@require_POST
def recall_api(request: HttpRequest, pk: int) -> HttpResponse:
    """Recall provider API, if possible."""

    if not request.user.has_perm("viewer.update_metadata"):
        return render_error(request, "You don't have the permission to refresh source metadata on an Archive.")

    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")

    if not archive.gallery_id:
        return render_error(request, "No gallery associated with this archive.")

    gallery = Gallery.objects.get(pk=archive.gallery_id)
    target_url = get_safe_referer(request, reverse("viewer:archive", args=[pk]))

    if not gallery.provider:
        return render_error(request, "The gallery associated with this archive has no provider.")

    task = client.enqueue_gallery_update(
        [gallery.get_link()],
        user=request.user,
    )

    logger.info("Updating gallery API data for gallery: {} and related archives".format(gallery.get_absolute_url()))

    return task_action_response(request, task, target_url, "Queued gallery metadata update.")


@login_required
@require_POST
def generate_matches(request: HttpRequest, pk: int) -> HttpResponse:
    """Generate matches for non-match (queued to background worker)."""

    if not request.user.is_staff:
        return render_error(request, "You need to be an admin to generate matches.")

    try:
        with transaction.atomic():
            archive = Archive.objects.select_for_update().get(pk=pk)
            target_url = get_safe_referer(request, archive.get_absolute_url())

            if archive.gallery:
                return render_error(request, "Archive is already matched.")

            if client.is_archive_task_active(archive.pk, "match_unmatched_worker"):
                messages.info(request, "Archive match generation is already queued or in progress.")
                return HttpResponseRedirect(target_url)

            clear_title = ("clear" in request.POST) or ("clear" in request.GET)

            provider_filter = request.POST.get("provider", request.GET.get("provider", ""))
            try:
                cutoff = float(request.POST.get("cutoff", request.GET.get("cutoff", "0.4")))
            except ValueError:
                cutoff = 0.4
            try:
                max_matches = int(request.POST.get("max-matches", request.GET.get("max-matches", "10")))
            except ValueError:
                max_matches = 10

            logger.info("Queueing generate matches for Archive: {}".format(archive.get_absolute_url()))
            options = {
                "clear_title": clear_title,
                "provider_filter": provider_filter,
                "cutoff": cutoff,
                "max_matches": max_matches,
                "auto_link": ("auto_link" in request.POST) or ("auto_link" in request.GET),
            }
            client.enqueue(
                args=[archive.pk],
                task_type="match_unmatched_worker",
                override_options=options,
                user=request.user,
                event_action="GENERATE_MATCHES",
            )
            messages.success(request, "Queued match generation for archive.")
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")

    return HttpResponseRedirect(target_url)


@login_required
@require_POST
def rematch_archive(request: HttpRequest, pk: int) -> HttpResponse:
    """Match an Archive."""

    if not request.user.is_staff:
        return render_error(request, "You need to be an admin to rematch an archive.")

    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")

    if archive.gallery:
        archive.gallery.archive_set.remove(archive)

    from core.base.crawl_requests import FolderCrawlRequest

    task = client.enqueue_folder_crawler(
        FolderCrawlRequest(folders=[archive.zipped.path], force_rematch=True),
        user=request.user,
    )

    logger.info("Rematching archive: {}".format(archive.title))

    return task_action_response(
        request, task, get_safe_referer(request, reverse("viewer:archive", args=[pk])), "Queued archive rematch."
    )


@login_required
def delete_archive(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete archive and gallery data if there is any (queued to background worker)."""

    if not request.user.is_staff:
        return render_error(request, "You need to be an admin to delete an archive.")

    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")

    if request.method == "POST":

        p = request.POST
        if "delete_confirm" in p:

            message_list = list()

            # Delete zipped takes priority, deletes actual file but preserves image data
            if "delete-zipped" in p:
                message_list.append("associated zipped file only")
            else:
                if "delete-archive" in p:
                    message_list.append("archive entry")
                if "delete-file" in p:
                    message_list.append("associated file")
            if "delete-gallery" in p:
                message_list.append("associated gallery")

            message = "For archive: {}, queued deletion of: {}".format(archive.title, ", ".join(message_list))

            logger.info("User {}: {}".format(request.user.username, message))
            messages.success(request, message)

            options = {
                "delete_zipped": "delete-zipped" in p,
                "delete_archive": "delete-archive" in p,
                "delete_file": "delete-file" in p,
                "delete_gallery": "delete-gallery" in p,
                "mark_gallery_deleted": "mark-gallery-deleted" in p,
                "mark_gallery_denied": "mark-gallery-denied" in p,
                "user_reason": p.get("reason", ""),
            }

            client.enqueue(
                args=[archive.pk],
                task_type="delete_archive_worker",
                override_options=options,
                user=request.user,
                reason=p.get("reason", ""),
                event_action="DELETE_ARCHIVE",
            )

            return HttpResponseRedirect(reverse("viewer:main-page"))

    inlined = bool(request.GET.get("inline", None))
    d = {"archive": archive, "inlined": inlined}

    if inlined:
        return render(request, "viewer/include/delete_archive.html", d)
    else:
        return render(request, "viewer/archive_display_delete.html", d)


@login_required
@require_POST
def delete_manage_archive(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete Manage Archive entry."""

    if not request.user.has_perm("viewer.mark_archive"):
        return render_error(request, "You don't have the permission to mark an Archive.")

    try:
        archive_manage_entry = ArchiveManageEntry.objects.get(pk=pk)
    except ArchiveManageEntry.DoesNotExist:
        messages.error(request, "ArchiveManageEntry does not exist")
        return safe_redirect_back(request, reverse("viewer:archive-manager"))

    if archive_manage_entry.mark_user != request.user and not request.user.is_staff:
        return render_error(request, "You don't have the permission to delete this mark.")

    messages.success(request, "Deleting ArchiveManageEntry for Archive: {}".format(archive_manage_entry.archive))

    event_log(request.user, "DELETE_MANAGER_ARCHIVE", content_object=archive_manage_entry.archive, result="deleted")

    archive_manage_entry.delete()

    return safe_redirect_back(request, reverse("viewer:archive", args=[archive_manage_entry.archive_id]))


@login_required
@require_POST
def remove_from_index_manage_archive(request: HttpRequest, pk: int) -> HttpResponse:
    """Mark Archive entry as non-searchable."""

    if not request.user.has_perm("viewer.edit_system_marks"):
        return render_error(request, "You don't have the permission to remove from index a Mark for an Archive.")
    try:
        archive_manage_entry = ArchiveManageEntry.objects.get(pk=pk)
    except ArchiveManageEntry.DoesNotExist:
        messages.error(request, "ArchiveManageEntry does not exist")
        return safe_redirect_back(request, reverse("viewer:archive-manager"))

    if (archive_manage_entry.mark_user is not None and archive_manage_entry.mark_user.id != 1) and not request.user.is_staff:
        return render_error(request, "You don't have the permission to remove from index a Mark for an Archive.")

    messages.success(request, "Removing from index ArchiveManageEntry for Archive: {}".format(archive_manage_entry.archive))

    event_log(request.user, "REMOVE_FROM_INDEX_MANAGER_ARCHIVE", content_object=archive_manage_entry.archive, result="remove_from_index")

    archive_manage_entry.status = ArchiveManageEntry.StatusChoices.NOT_INDEXED
    archive_manage_entry.save()

    return safe_redirect_back(request, reverse("viewer:archive", args=[archive_manage_entry.archive_id]))

@login_required
@require_POST
def add_to_index_manage_archive(request: HttpRequest, pk: int) -> HttpResponse:
    """Mark Archive entry as searchable."""

    if not request.user.has_perm("viewer.edit_system_marks"):
        return render_error(request, "You don't have the permission to add to index a Mark for an Archive.")
    try:
        archive_manage_entry = ArchiveManageEntry.objects.get(pk=pk)
    except ArchiveManageEntry.DoesNotExist:
        messages.error(request, "ArchiveManageEntry does not exist")
        return safe_redirect_back(request, reverse("viewer:archive-manager"))

    if (archive_manage_entry.mark_user is not None and archive_manage_entry.mark_user.id != 1) and not request.user.is_staff:
        return render_error(request, "You don't have the permission to add to index a Mark for an Archive.")

    messages.success(request, "Adding to index ArchiveManageEntry for Archive: {}".format(archive_manage_entry.archive))

    event_log(request.user, "ADD_TO_INDEX_MANAGER_ARCHIVE", content_object=archive_manage_entry.archive, result="add_to_index")

    archive_manage_entry.status = ArchiveManageEntry.StatusChoices.NORMAL
    archive_manage_entry.save()

    return safe_redirect_back(request, reverse("viewer:archive", args=[archive_manage_entry.archive_id]))

@login_required
def new_image_viewer(request: HttpRequest, archive: int | None = None, image: int | None = None) -> HttpResponse:
    """The bundled image viewer app; it loads the archive through the /r-api/ reader routes."""
    return render(request, "viewer/new_image_viewer.html")
