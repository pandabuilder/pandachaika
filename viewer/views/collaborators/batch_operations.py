import json
import logging
import re
from itertools import groupby
from typing import Any

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import permission_required, login_required
from django.core.paginator import Paginator, InvalidPage, EmptyPage
from django.db.models import Prefetch, Count, Case, When, Q, Exists, OuterRef, QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, Http404, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_POST

from core.base.setup import Settings
from core.base.utilities import thread_exists_in_db, clamp
from viewer.utils.functions import (
    galleries_update_metadata,
    gallery_search_results_to_json,
)
from viewer.utils.general import PAGE_SIZE_OPTIONS, page_size, safe_redirect_back
from viewer.utils.actions import event_log
from workers import client
from viewer.forms import (
    GallerySearchForm,
    AllGalleriesSearchForm,
    GallerySearchSimpleForm,
    GallerySearchFields,
)
from viewer.models import (
    Archive,
    Gallery,
    Tag,
    GalleryMatchGroup,
    GalleryGroupPossibleMatches,
    SavedFilterPreset,
)
from viewer.services.elasticsearch_index import ElasticsearchIndexService
from viewer.services.filter_presets import (
    can_create_preset,
    can_edit_preset,
    can_share_preset,
    get_usable_preset,
    merge_preset_into_querydict,
    preset_to_json,
    visible_presets,
)
from viewer.views.head import (
    gallery_filter_keys,
    filter_galleries_simple,
    render_error,
    gallery_list_filters_keys,
)

crawler_settings = settings.CRAWLER_SETTINGS
logger = logging.getLogger(__name__)



@permission_required("viewer.manage_gallery")
@ElasticsearchIndexService.batch_indexing()
def manage_galleries(request: HttpRequest) -> HttpResponse:
    p = request.POST
    active_preset = get_usable_preset(request.GET.get("preset"), request.user, SavedFilterPreset.Target.GALLERY)
    get = merge_preset_into_querydict(request.GET, active_preset)

    title = get.get("title", "")
    tags = get.get("tags", "")

    json_request = get.get("json", "")

    try:
        page = int(get.get("page", "1"))
    except ValueError:
        page = 1

    size = page_size(get, default=100, key="size")

    if p:
        pks = []
        for k, v in p.items():
            if k.startswith("sel-") and isinstance(v, str):
                # k, pk = k.split('-')
                # results[pk][k] = v
                pks.append(v)

        if "reason" in p and p["reason"] != "":
            reason = p["reason"]
        else:
            reason = ""

        if "run_for_all" in p and request.user.is_staff:
            params = {
                "sort": "create_date",
                "asc_desc": "desc",
            }

            for k, v in get.items():
                if isinstance(v, str):
                    params[k] = v

            for k in gallery_filter_keys:
                if k not in params:
                    params[k] = ""

            if "sort_by" in get:
                params["sort_by"] = get.get("sort_by", "")

            results_gallery: QuerySet[Gallery] = filter_galleries_simple(params)
            if "is-not-in-groups" in get:
                results_gallery = results_gallery.annotate(gallery_groups=Count("gallery_group")).filter(gallery_groups=0)
            if "is-in-single-group" in get:
                results_gallery = results_gallery.annotate(galleries_in_group=Count("gallery_group__galleries")).filter(galleries_in_group=1)
        else:
            if pks:
                preserved = Case(*[When(pk=pk, then=pos) for pos, pk in enumerate(pks)])
                results_gallery = Gallery.objects.filter(id__in=pks).order_by(preserved)
            else:
                results_gallery = Gallery.objects.none()

        if "delete_galleries" in p and request.user.has_perm("viewer.mark_delete_gallery"):
            gallery_pks = list(results_gallery.values_list("pk", flat=True))
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_batch_worker",
                    override_options={"operation": "mark_deleted"},
                    user=request.user,
                    reason=reason,
                    event_action="MARK_DELETE_GALLERY",
                )
                message = "Queued marking {} gallery(ies) as deleted".format(len(gallery_pks))
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)
            elif not json_request:
                messages.warning(request, "No galleries were selected.")
        elif "real_delete_galleries" in p and request.user.has_perm("viewer.delete_gallery"):
            gallery_pks = list(results_gallery.values_list("pk", flat=True))
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_batch_worker",
                    override_options={"operation": "delete"},
                    user=request.user,
                    reason=reason,
                    event_action="DELETE_GALLERY",
                )
                message = "Queued deleting {} gallery(ies)".format(len(gallery_pks))
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)
            elif not json_request:
                messages.warning(request, "No galleries were selected.")
        elif "publish_galleries" in p and request.user.has_perm("viewer.publish_gallery"):
            gallery_pks = list(results_gallery.values_list("pk", flat=True))
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_batch_worker",
                    override_options={"operation": "publish"},
                    user=request.user,
                    reason=reason,
                    event_action="PUBLISH_GALLERY",
                )
                message = "Queued publishing {} gallery(ies)".format(len(gallery_pks))
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)
            elif not json_request:
                messages.warning(request, "No galleries were selected.")
        elif "private_galleries" in p and request.user.has_perm("viewer.private_gallery"):
            gallery_pks = list(results_gallery.values_list("pk", flat=True))
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_batch_worker",
                    override_options={"operation": "private"},
                    user=request.user,
                    reason=reason,
                    event_action="UNPUBLISH_GALLERY",
                )
                message = "Queued making {} gallery(ies) private".format(len(gallery_pks))
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)
            elif not json_request:
                messages.warning(request, "No galleries were selected.")
        elif "download_galleries" in p and request.user.has_perm("viewer.download_gallery"):
            queued_any = False
            for gallery in results_gallery:
                queued_any = True
                message = "Queueing gallery: {}, link: {}".format(gallery.title, gallery.get_link())
                logger.info(message)
                messages.success(request, message)

                # Force replace_metadata when queueing from this list, since it's mostly used to download non used.
                current_settings = Settings(load_from_config=crawler_settings.config)

                current_settings.replace_metadata = True
                current_settings.retry_failed = True

                if reason:
                    # Force limit string length (reason field max_length)
                    current_settings.archive_reason = reason[:200]
                    current_settings.archive_details = gallery.reason or ""
                    current_settings.gallery_reason = reason[:200]
                elif gallery.reason:
                    current_settings.archive_reason = gallery.reason

                current_settings.archive_user = request.user
                current_settings.event_action = "DOWNLOAD"

                client.enqueue(
                    args=[gallery.get_link()],
                    task_type="web_crawler",
                    override_options=current_settings,
                    user=request.user,
                    reason=reason,
                    event_action="DOWNLOAD",
                )
            if not queued_any and not json_request:
                messages.warning(request, "No galleries were selected.")
        elif "refetch_thumbnail" in p and request.user.has_perm("viewer.update_metadata"):
            gallery_pks = list(
                results_gallery.exclude(Q(thumbnail_url__isnull=True) | Q(thumbnail_url="")).values_list("pk", flat=True)
            )
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_thumbnail_worker",
                    user=request.user,
                    reason=reason,
                    event_action="REFETCH_THUMBNAIL",
                )
                message = "Queued refetching the thumbnail of {} gallery(ies)".format(len(gallery_pks))
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)
            elif not json_request:
                messages.warning(request, "No selected galleries have a thumbnail URL.")
        elif "recall_api" in p and request.user.has_perm("viewer.update_metadata"):
            gallery_links = [x.get_link() for x in results_gallery]
            if gallery_links:
                message = "Recalling API for {} galleries".format(len(gallery_links))
                logger.info(message)
                messages.success(request, message)

                gallery_providers = list(results_gallery.values_list("provider", flat=True).distinct())

                galleries_update_metadata(gallery_links, gallery_providers, request.user, reason, crawler_settings)
            elif not json_request:
                messages.warning(request, "No galleries were selected.")
        elif "create_gallery_match_groups" in p and request.user.has_perm("viewer.add_gallerymatchgroup"):
            if thread_exists_in_db("match_unmatched_gallery_groups_worker"):
                return render_error(request, "Gallery Groups matching worker is already running.")
            provider = p["create_gallery_match_groups"]
            methods = p.getlist("matcher_type", ["title", "comment"])
            try:
                cutoff = clamp(float(p.get("cutoff", "0.4")), 0.0, 1.0)
            except ValueError:
                cutoff = 0.4
            try:
                max_matches = int(p.get("max-matches", "10"))
            except ValueError:
                max_matches = 10

            gallery_pks = list(results_gallery.values_list("pk", flat=True))
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_batch_worker",
                    override_options={
                        "operation": "create_and_match_groups",
                        "matching_kwargs": {
                            "cutoff": cutoff,
                            "max_matches": max_matches,
                            "providers": [provider],
                            "string_attributes_to_match": list(methods),
                        },
                    },
                    user=request.user,
                    reason=reason,
                    event_action="CREATE_GALLERY_MATCH_GROUP",
                )
                messages.success(
                    request,
                    "Queued creating Gallery Match Groups and looking for possible matches "
                    "(cutoff: {}, max matches: {}) "
                    'using provider filter "{}" and methods filter: {}'.format(cutoff, max_matches, provider, methods),
                )
            elif not json_request:
                messages.warning(request, "No galleries were selected.")
        elif "delete_gallery_match_groups" in p and request.user.has_perm("viewer.delete_gallerymatchgroup"):
            delete_result = GalleryMatchGroup.objects.filter(galleries__in=results_gallery).delete()
            logger.info("User {}: Deleting {} Gallery Match Groups for galleries".format(request.user.username, delete_result[0]))
            messages.success(request, "Clearing possible matches.")
        elif "auto_select_first_match" in p:
            gallery_pks = list(results_gallery.values_list("pk", flat=True))
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_batch_worker",
                    override_options={"operation": "auto_select_first_match"},
                    user=request.user,
                    reason=reason,
                    event_action="ADD_GALLERY_TO_MATCH_GROUP",
                )
                messages.success(
                    request,
                    "Queued adding the first possible match to the Match Group for {} gallery(ies).".format(
                        len(gallery_pks)
                    ),
                )
            elif not json_request:
                messages.warning(request, "No galleries were selected.")
        if json_request:
            return HttpResponse("", content_type="application/json; charset=utf-8")
        return HttpResponseRedirect(request.get_full_path())

    params = {
        "sort": "create_date",
        "asc_desc": "desc",
    }

    for k, v in get.items():
        if isinstance(v, str):
            params[k] = v

    for k in gallery_filter_keys:
        if k not in params:
            params[k] = ""

    if "sort_by" in get:
        params["sort_by"] = get.get("sort_by", "")

    results = filter_galleries_simple(params).prefetch_related("foundgallery_set", "magazine_chapters")

    if "is-not-in-groups" in get:
        results = results.annotate(gallery_groups=Count("gallery_group")).filter(gallery_groups=0)
    if "is-in-single-group" in get:
        results = results.annotate(galleries_in_group=Count("gallery_group__galleries")).filter(galleries_in_group=1)

    if json_request:
        results = results.prefetch_related("tags")

    paginator = Paginator(results, size)
    try:
        results_page = paginator.page(page)
    except (InvalidPage, EmptyPage):
        results_page = paginator.page(paginator.num_pages)

    if json_request:
        response = json.dumps(
            {
                "results": gallery_search_results_to_json(request, results_page),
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

    if "clear" in get:
        form = AllGalleriesSearchForm()
    else:
        form = AllGalleriesSearchForm(initial={"title": title, "tags": tags})

    search_form = GallerySearchSimpleForm(get)

    available_providers = Gallery.objects.all().values_list("provider", flat=True).distinct()

    matcher_types = ("title", "comment")

    raw_stats = Gallery.objects.aggregate(
        total_count=Count("id"),
        public_count=Count("id", filter=Q(public=True)),
        private_count=Count("id", filter=Q(public=False)),
        expunged_count=Count("id", filter=Q(expunged=True)),
        hidden_count=Count("id", filter=Q(hidden=True)),
    )
    stats = {
        "total": raw_stats["total_count"],
        "public": raw_stats["public_count"],
        "private": raw_stats["private_count"],
        "expunged": raw_stats["expunged_count"],
        "hidden": raw_stats["hidden_count"],
    }

    gallery_presets = visible_presets(request.user, SavedFilterPreset.Target.GALLERY)
    preset_items = [preset_to_json(preset, request.user) for preset in gallery_presets]

    d = {
        "results": results_page,
        "form": form,
        "search_form": search_form,
        "providers": available_providers,
        "matcher_types": matcher_types,
        "stats": stats,
        "size": size,
        "per_page_options": PAGE_SIZE_OPTIONS,
        "fg": get,
        "active_preset": active_preset,
        "preset_items": preset_items,
        "can_create_presets": can_create_preset(request.user, SavedFilterPreset.Target.GALLERY),
        "can_share_presets": can_share_preset(request.user, SavedFilterPreset.Target.GALLERY),
        "can_edit_active_preset": active_preset is not None and can_edit_preset(active_preset, request.user),
    }

    return render(request, "viewer/collaborators/manage_galleries.html", d)


@permission_required("viewer.add_gallerymatchgroup")
def gallery_match_groups_possibles(request: HttpRequest) -> HttpResponse:
    p = request.POST
    get = request.GET

    title = get.get("title", "")
    tags = get.get("tags", "")

    try:
        page = int(get.get("page", "1"))
    except ValueError:
        page = 1

    limit = page_size(get, default=100)
    inline_thumbnails = bool(get.get("inline-thumbnails", ""))

    if "clear" in get:
        form = GallerySearchForm()
    else:
        form = GallerySearchForm(initial={"title": title, "tags": tags})

    if p:
        pks = []
        for k, v in p.items():
            if k.startswith("sel-") and isinstance(v, str):
                # k, pk = k.split('-')
                # results[pk][k] = v
                pks.append(v)

        if not pks:
            messages.warning(request, "No galleries were selected.")
            return HttpResponseRedirect(request.get_full_path())

        preserved = Case(*[When(pk=pk, then=pos) for pos, pk in enumerate(pks)])

        galleries = Gallery.objects.filter(id__in=pks).order_by(preserved)
        if "create_gallery_match_groups" in p and request.user.has_perm("viewer.add_gallerymatchgroup"):
            gallery_match_group_pks = []
            for gallery in galleries:
                gallery_match_group, created = GalleryMatchGroup.objects.get_or_create(galleries__in=(gallery,))
                if created:
                    gallery_match_group.galleries.add(gallery)
                    gallery_match_group.save()
                    message = "Created gallery match group: {}, galleries: {}".format(gallery_match_group.pk, [x.get_absolute_url() for x in gallery_match_group.galleries.all()])
                    logger.info(message)
                    messages.success(request, message)
                    event_log(
                        request.user, "CREATE_GALLERY_MATCH_GROUP",
                        # reason=reason,
                        content_object=gallery_match_group, result="created"
                    )
                gallery_match_group_pks.append(gallery_match_group.pk)

            gallery_match_groups = GalleryMatchGroup.objects.filter(pk__in=gallery_match_group_pks)

            if thread_exists_in_db("match_unmatched_gallery_groups_worker"):
                messages.error(
                    request,
                    "The gallery groups matching worker is already running, wait for it to finish.",
                    extra_tags="danger",
                )
                return HttpResponseRedirect(request.get_full_path())
            provider = p["create_gallery_match_groups"]
            methods = p.getlist("matcher_type", ["title", "comment"])
            try:
                cutoff = clamp(float(p.get("cutoff", "0.4")), 0.0, 1.0)
            except ValueError:
                cutoff = 0.4
            try:
                max_matches = int(p.get("max-matches", "10"))
            except ValueError:
                max_matches = 10

            client.enqueue_matching_task(
                task_type="match_unmatched_gallery_groups_worker",
                args=gallery_match_groups,
                matching_kwargs={
                    "cutoff": cutoff,
                    "max_matches": max_matches,
                    "providers": (provider,),
                    "string_attributes_to_match": methods,
                },
                user=request.user,
            )
            messages.success(
                request,
                "Looking for possible matches in gallery database "
                "for Gallery Groups (cutoff: {}, max matches: {}) "
                'using provider filter "{}" and methods filter: {}'.format(cutoff, max_matches, provider, methods),
            )
        elif "delete_gallery_match_groups" in p and request.user.has_perm("viewer.delete_gallerymatchgroup"):
            delete_result = GalleryMatchGroup.objects.filter(galleries__in=galleries).delete()
            logger.info("User {}: Deleting {} Gallery Match Groups for galleries".format(request.user.username, delete_result[0]))
            messages.success(request, "Deleted the match groups of the selected galleries.")
        elif "auto_select_first_match" in p:
            gallery_pks = list(galleries.values_list("pk", flat=True))
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_batch_worker",
                    override_options={"operation": "auto_select_first_match"},
                    user=request.user,
                    event_action="ADD_GALLERY_TO_MATCH_GROUP",
                )
                messages.success(
                    request,
                    "Queued adding the first possible match to the Match Group for {} gallery(ies).".format(
                        len(gallery_pks)
                    ),
                )

        # Post/redirect/get: reloading the page must not repeat the action.
        return HttpResponseRedirect(request.get_full_path())

    params: dict[str, str] = {
        "sort": "create_date",
        "asc_desc": "desc",
    }

    for k, v in get.items():
        if isinstance(v, str):
            params[k] = v

    for k in gallery_filter_keys:
        if k not in params:
            params[k] = ""

    results = filter_galleries_simple(params)

    if "is-not-in-groups" in get:
        results = results.annotate(gallery_groups=Count("gallery_group")).filter(gallery_groups=0)
    if "is-in-single-group" in get:
        results = results.annotate(galleries_in_group=Count("gallery_group__galleries")).filter(galleries_in_group=1)

    results = results.prefetch_related( # type:ignore[misc]
        Prefetch(
            "gallery_group__gallerygrouppossiblematches_set",
            queryset=GalleryGroupPossibleMatches.objects.select_related("gallery_match_group", "gallery").prefetch_related(
                Prefetch("gallery__tags", queryset=Tag.objects.filter(scope__exact="artist"), to_attr="artist_tags"),
                Prefetch(
                    "gallery__tags", queryset=Tag.objects.filter(scope__exact="magazine"), to_attr="magazine_tags"
                ),
            ),
            to_attr="possible_galleries",
        ),
        "gallery_group__possible_galleries__gallery",
        "gallery_group__galleries",
    )

    if "with-possible-matches" in get:
        results = results.annotate(n_possible_galleries=Count("gallery_group__possible_matches")).filter(n_possible_galleries__gt=0)

    paginator = Paginator(results, limit)
    try:
        results_page = paginator.page(page)
    except (InvalidPage, EmptyPage):
        results_page = paginator.page(paginator.num_pages)

    # Each gallery's match groups, and their possible matches grouped by gallery, best first.
    results_page.object_list = list(results_page.object_list)
    for gallery in results_page.object_list:
        match_groups = list(gallery.gallery_group.all())
        groups: dict[int, dict[str, Any]] = {}
        for match_group in match_groups:
            for match in getattr(match_group, "possible_galleries", []):
                group = groups.setdefault(match.gallery_id, {"gallery": match.gallery, "matches": [], "best": 0.0})
                group["matches"].append(match)
                group["best"] = max(group["best"], match.match_accuracy or 0.0)
        candidates = sorted(groups.values(), key=lambda g: g["best"], reverse=True)
        setattr(gallery, "match_groups", match_groups)
        setattr(gallery, "candidates", candidates)
        setattr(gallery, "best_accuracy", candidates[0]["best"] if candidates else None)

    available_providers = Gallery.objects.order_by("provider").values_list("provider", flat=True).distinct()

    matcher_types = ("title", "comment")

    stats = {
        "groups": GalleryMatchGroup.objects.count(),
        "with_possible": GalleryMatchGroup.objects.filter(
            Exists(GalleryGroupPossibleMatches.objects.filter(gallery_match_group_id=OuterRef("pk")))
        ).count(),
        "single": GalleryMatchGroup.objects.annotate(n=Count("galleries")).filter(n=1).count(),
        "matcher_running": thread_exists_in_db("match_unmatched_gallery_groups_worker"),
    }

    d = {
        "results": results_page,
        "providers": available_providers,
        "matcher_types": matcher_types,
        "form": form,
        "inline_thumbnails": inline_thumbnails,
        "stats": stats,
        "limit": limit,
        "per_page_options": PAGE_SIZE_OPTIONS,
    }
    return render(request, "viewer/collaborators/gallery_match_group_tool.html", d)



@login_required
@require_POST
def archive_update(
    request: HttpRequest, pk: int, tool: str | None = None, tool_use_id: str | None = None
) -> HttpResponse:
    """Archive matching tools. Called with fetch (X-Requested-With: XMLHttpRequest), answers JSON instead of redirecting."""
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"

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

    try:
        archive = Archive.objects.get(pk=pk)
    except Archive.DoesNotExist:
        raise Http404("Archive does not exist")

    if tool == "select-as-match" and tool_use_id and request.user.has_perm("viewer.match_archive"):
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
                    # reason=user_reason,
                    data=reverse("viewer:gallery", args=(archive.gallery.pk,)),
                    content_object=archive,
                    result="matched",
                )
        except ValueError:
            if is_ajax:
                return JsonResponse({"success": False, "error": "Invalid gallery."}, status=400)
        return done()
    elif tool == "clear-possible-matches" and request.user.has_perm("viewer.match_archive"):
        archive.possible_matches.clear()
        logger.info(
            "User: {}: Archive {} ({}) was cleared from its possible matches.".format(
                request.user.username,
                archive,
                reverse("viewer:archive", args=(archive.pk,)),
            )
        )
        return done()
    else:
        if is_ajax:
            return JsonResponse({"success": False, "error": "Unrecognized command or missing permission."}, status=400)
        return render_error(request, "Unrecognized command")


@login_required
@require_POST
def gallery_update(
    request: HttpRequest, pk: int, tool: str | None = None, tool_use_id: str | None = None
) -> HttpResponse:
    """Gallery match group tools. Called with fetch (X-Requested-With: XMLHttpRequest), answers JSON instead of redirecting."""
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    try:
        gallery = Gallery.objects.get(pk=pk)
    except Gallery.DoesNotExist:
        raise Http404("Gallery does not exist")

    def done(match_group: GalleryMatchGroup | None = None) -> HttpResponse:
        if is_ajax:
            return JsonResponse(
                {
                    "success": True,
                    "gallery": gallery.pk,
                    "match_group": match_group.pk if match_group else None,
                    "match_group_url": match_group.get_absolute_url() if match_group else None,
                    "match_group_title": match_group.title if match_group else None,
                }
            )
        return safe_redirect_back(request, reverse("viewer:gallery", args=[pk]))

    if tool == "add-to-match-group" and tool_use_id and request.user.has_perm("viewer.add_gallerymatchgroup"):
        try:
            gallery_id = int(tool_use_id)
            try:
                gallery_match = Gallery.objects.get(pk=gallery_id)
            except Gallery.DoesNotExist:
                raise Http404("Gallery does not exist")
            gallery_match_group, created = GalleryMatchGroup.objects.get_or_create(galleries__in=(gallery,))
            if created:
                gallery_match_group.galleries.add(gallery)
            gallery_match_group.add_gallery(gallery_match)
            gallery_match_group.save()
            GalleryGroupPossibleMatches.objects.filter(
                gallery_match_group=gallery_match_group
            ).delete()
            logger.info(
                "User: {}: Gallery {} ({}) was matched in a group with gallery {} ({}).".format(
                    request.user.username,
                    gallery,
                    reverse("viewer:gallery", args=(gallery.pk,)),
                    gallery_match,
                    reverse("viewer:gallery", args=(gallery_match.pk,)),
                )
            )
            event_log(
                request.user,
                "ADD_GALLERY_TO_MATCH_GROUP",
                # reason=user_reason,
                data=reverse("viewer:gallery", args=(gallery_match.pk,)),
                content_object=gallery_match,
                result="matched",
            )
        except ValueError:
            if is_ajax:
                return JsonResponse({"success": False, "error": "Invalid gallery."}, status=400)
            return safe_redirect_back(request, reverse("viewer:gallery", args=[pk]))
        return done(gallery_match_group)
    elif tool == "clear-possible-matches" and request.user.has_perm("viewer.add_gallerymatchgroup"):
        gallery_group = GalleryMatchGroup.objects.filter(galleries__in=(gallery,)).first()
        if gallery_group:
            gallery_group.possible_matches.clear()
            logger.info(
                "User: {}: Gallery Group {} was cleared from its possible matches.".format(
                    request.user.username,
                    gallery_group.pk
                )
            )
        return done(gallery_group)
    else:
        if is_ajax:
            return JsonResponse({"success": False, "error": "Unrecognized command or missing permission."}, status=400)
        return render_error(request, "Unrecognized command")


@permission_required("viewer.manage_missing_archives")
def missing_archives_for_galleries(request: HttpRequest) -> HttpResponse:
    p = request.POST
    get = request.GET

    title = get.get("title", "")
    tags = get.get("tags", "")

    try:
        page = int(get.get("page", "1"))
    except ValueError:
        page = 1

    if "clear" in get:
        form = GallerySearchForm()
    else:
        form = GallerySearchForm(initial={"title": title, "tags": tags})

    if p:
        pks = []
        for k, v in p.items():
            if k.startswith("sel-") and isinstance(v, str):
                # k, pk = k.split('-')
                # results[pk][k] = v
                pks.append(v)

        if "reason" in p and p["reason"] != "":
            reason = p["reason"]
        else:
            reason = ""

        preserved = Case(*[When(pk=pk, then=pos) for pos, pk in enumerate(pks)])

        results_gallery = Gallery.objects.filter(id__in=pks).order_by(preserved)

        if "delete_galleries" in p and request.user.has_perm("viewer.mark_delete_gallery"):
            gallery_pks = list(results_gallery.values_list("pk", flat=True))
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_batch_worker",
                    override_options={"operation": "mark_deleted"},
                    user=request.user,
                    reason=reason,
                    event_action="MARK_DELETE_GALLERY",
                )
                message = "Queued marking {} gallery(ies) as deleted".format(len(gallery_pks))
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)
        elif "real_delete_galleries" in p and request.user.has_perm("viewer.delete_gallery"):
            gallery_pks = list(results_gallery.values_list("pk", flat=True))
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_batch_worker",
                    override_options={"operation": "delete"},
                    user=request.user,
                    reason=reason,
                    event_action="DELETE_GALLERY",
                )
                message = "Queued deleting {} gallery(ies)".format(len(gallery_pks))
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)
        elif "publish_galleries" in p and request.user.has_perm("viewer.publish_gallery"):
            gallery_pks = list(results_gallery.values_list("pk", flat=True))
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_batch_worker",
                    override_options={"operation": "publish"},
                    user=request.user,
                    reason=reason,
                    event_action="PUBLISH_GALLERY",
                )
                message = "Queued publishing {} gallery(ies)".format(len(gallery_pks))
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)
        elif "private_galleries" in p and request.user.has_perm("viewer.private_gallery"):
            gallery_pks = list(results_gallery.values_list("pk", flat=True))
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_batch_worker",
                    override_options={"operation": "private"},
                    user=request.user,
                    reason=reason,
                    event_action="UNPUBLISH_GALLERY",
                )
                message = "Queued making {} gallery(ies) private".format(len(gallery_pks))
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)
        elif "download_galleries" in p and request.user.has_perm("viewer.download_gallery"):
            for gallery in results_gallery:
                message = "Queueing gallery: {}, link: {}".format(gallery.title, gallery.get_link())
                logger.info(message)
                messages.success(request, message)

                # Force replace_metadata when queueing from this list, since it's mostly used to download non used.
                current_settings = Settings(load_from_config=crawler_settings.config)

                current_settings.replace_metadata = True
                current_settings.retry_failed = True

                if reason:
                    # Force limit string length (reason field max_length)
                    current_settings.archive_reason = reason[:200]
                    current_settings.archive_details = gallery.reason or ""
                    current_settings.gallery_reason = reason[:200]
                elif gallery.reason:
                    current_settings.archive_reason = gallery.reason

                current_settings.archive_user = request.user
                current_settings.event_action = "DOWNLOAD"

                client.enqueue(
                    args=[gallery.get_link()],
                    task_type="web_crawler",
                    override_options=current_settings,
                    user=request.user,
                    reason=reason,
                    event_action="DOWNLOAD",
                )
        elif "recall_api" in p and request.user.has_perm("viewer.update_metadata"):
            message = "Recalling API for {} galleries".format(results_gallery.count())
            logger.info(message)
            messages.success(request, message)

            gallery_links = [x.get_link() for x in results_gallery]
            gallery_providers = list(results_gallery.values_list("provider", flat=True).distinct())

            galleries_update_metadata(gallery_links, gallery_providers, request.user, reason, crawler_settings)

        return HttpResponseRedirect(request.get_full_path())

    providers = Gallery.objects.all().values_list("provider", flat=True).distinct()

    params = {}

    for k, v in get.items():
        if isinstance(v, str):
            params[k] = v

    for k in gallery_filter_keys:
        if k not in params:
            params[k] = ""

    results = filter_galleries_simple(params)

    results = results.report_as_missing_galleries().prefetch_related("foundgallery_set")

    limit = page_size(get, default=50)
    paginator = Paginator(results, limit)
    try:
        results_page = paginator.page(page)
    except (InvalidPage, EmptyPage):
        results_page = paginator.page(paginator.num_pages)

    raw_stats = Gallery.objects.report_as_missing_galleries().aggregate(
        total_count=Count("id"),
        public_count=Count("id", filter=Q(public=True)),
        private_count=Count("id", filter=Q(public=False)),
    )
    stats = {
        "total": raw_stats["total_count"],
        "public": raw_stats["public_count"],
        "private": raw_stats["private_count"],
    }

    d = {
        "results": results_page,
        "providers": providers,
        "form": form,
        "stats": stats,
        "limit": limit,
        "per_page_options": PAGE_SIZE_OPTIONS,
    }

    return render(request, "viewer/collaborators/archives_missing_for_galleries.html", d)


@permission_required("viewer.manage_gallery")
def repeated_galleries_by_field(request: HttpRequest) -> HttpResponse:
    p = request.POST
    get = request.GET

    title = get.get("title", "")
    tags = get.get("tags", "")

    providers =  get.getlist("providers")
    categories =  get.getlist("categories")

    if "clear" in get:
        form = GallerySearchForm()
        fields_form = GallerySearchFields()
    else:
        form = GallerySearchForm(initial={"title": title, "tags": tags})
        fields_form = GallerySearchFields(initial={"providers": providers, "categories": categories})

    if p:
        user_reason = p.get("reason", "")
        if "delete_galleries" in p and request.user.has_perm("viewer.mark_delete_gallery"):
            pks = []
            for k in p:
                if k.startswith("sel-"):
                    v_keys = [int(x) for x in p.getlist(k)]
                    pks.extend(v_keys)
            gallery_pks = list(Gallery.objects.filter(id__in=pks).order_by("-create_date").values_list("pk", flat=True))
            if gallery_pks:
                client.enqueue(
                    args=gallery_pks,
                    task_type="gallery_batch_worker",
                    override_options={"operation": "mark_deleted", "event_result": "deleted"},
                    user=request.user,
                    reason=user_reason,
                    event_action="MARK_DELETE_GALLERY",
                )
                message = "Queued marking {} gallery(ies) as deleted".format(len(gallery_pks))
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)
        elif "create_gallery_match_groups" in p and request.user.has_perm("viewer.add_gallerymatchgroup"):
            groups = []
            pks = []
            order_by_pk = {}
            for k in p:
                if k.startswith("sel-"):
                    v_keys = [int(x) for x in p.getlist(k)]
                    groups.append(v_keys)
                    pks.extend(v_keys)
                elif k.startswith("ord-"):
                    k_value = p.get(k)
                    if k_value is not None:
                        order_by_pk[int(k.replace("ord-", ""))] = int(k_value)

            ordered_groups = [
                sorted(group, key=lambda gid: order_by_pk.get(gid, 0))
                for group in groups
                if group
            ]
            if ordered_groups:
                client.enqueue(
                    args=list(dict.fromkeys(pks)),
                    task_type="gallery_batch_worker",
                    override_options={"operation": "create_match_groups", "groups": ordered_groups},
                    user=request.user,
                    reason=user_reason,
                    event_action="CREATE_GALLERY_MATCH_GROUP",
                )
                message = "Queued creating {} gallery match group(s)".format(len(ordered_groups))
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)

        return HttpResponseRedirect(request.get_full_path())


    params: dict[str, list[str] | str] = {
        "sort": "create_date",
        "asc_desc": "desc",
    }

    for k in get:
        if k in gallery_list_filters_keys:
            v: list[str] | str = get.getlist(k)
        else:
            v = get[k]
        if isinstance(v, str) or isinstance(v, list):
            params[k] = v

    for k in gallery_filter_keys:
        if k not in params:
            params[k] = ""

    results = filter_galleries_simple(params)

    results = results.eligible_for_use().exclude(title__exact="")

    if "has-archives" in get:
        results = results.annotate(archives=Count("archive")).filter(archives__gt=0)

    if "is-not-in-groups" in get:
        results = results.annotate(gallery_groups=Count("gallery_group")).filter(gallery_groups=0)
    if "is-in-single-group" in get:
        results = results.annotate(galleries_in_group=Count("gallery_group__galleries")).filter(galleries_in_group=1)

    if "has-size" in get:
        results = results.filter(filesize__gt=0)

    by_title = {}
    by_filesize = {}

    if "ignore-case" in get:
        clear_function = lambda x: x.lower()
    if "clear-fields" in get:
        clear_function = lambda x: re.sub(r"[^A-Za-z0-9 ]+", "", re.sub(r"\s+\(.+?\)", r"", re.sub(r"\[.+?]\s*", r"", x))).lower().strip()
    if "clear-fields" not in get and "ignore-case" not in get:
        clear_function = lambda x: x

    max_diff_filecount = None

    if 'limit-diff-filecount' in get:
        if 'max-diff-filecount' in get and get['max-diff-filecount']:
            max_diff_filecount = float(get.get('max-diff-filecount', 0))
            if max_diff_filecount <= 0:
                max_diff_filecount = 0
        else:
            max_diff_filecount = 0

    if "by-title" in get:
        if "same-uploader" in get:
            for k_tu, v_tu in groupby(results.order_by("title", "uploader"), lambda x: (clear_function(x.title or ""), clear_function(x.uploader or ""))):
                objects = list(v_tu)
                if len(objects) > 1:
                    if max_diff_filecount is not None:
                        objects = [x for x in objects if abs((x.filecount or 0) - (objects[0].filecount or 0)) <= max_diff_filecount]
                    if len(objects) > 1:
                        by_title[str(k_tu)] = objects
        if "same-description" in get:
            for k_tu, v_tu in groupby(results.exclude(comment="").order_by("title", "comment"), lambda x: (clear_function(x.title or ""), clear_function(x.comment or ""))):
                objects = list(v_tu)
                if len(objects) > 1:
                    if max_diff_filecount is not None:
                        objects = [x for x in objects if abs((x.filecount or 0) - (objects[0].filecount or 0)) <= max_diff_filecount]
                    if len(objects) > 1:
                        by_title[str(k_tu)] = objects
        else:
            for k_title, v_title in groupby(results.order_by("title"), lambda x: clear_function(x.title or "")):
                objects = list(v_title)
                if len(objects) > 1:
                    if max_diff_filecount is not None:
                        objects = [x for x in objects if abs((x.filecount or 0) - (objects[0].filecount or 0)) <= max_diff_filecount]
                    if len(objects) > 1:
                        by_title[k_title] = objects

    if 'range-per-group-provider' in get:
        if 'min-group' in get and get['min-group']:
            min_group = int(get.get('min-group', 0))
            if min_group < 0:
                min_group = 0
        else:
            min_group = 0
        if 'max-group' in get and get['max-group']:
            max_group = float(get.get('max-group', 0))
            if max_group <= 0:
                max_group = float('inf')
        else:
            max_group = float('inf')
        by_title = {x[0]: x[1] for x in by_title.items() if all([max_group >= len(list(y[1])) >= min_group for y in groupby(x[1], lambda x: x.provider)])}
        # by_title = {x[0]: x[1] for x in by_title.items() if max_group >= len(x[1]) >= min_group}

    if "by-filesize" in get:
        for k_filesize, v_filesize in groupby(results.order_by("filesize"), lambda x: str(x.filesize or "")):
            objects = list(v_filesize)
            if len(objects) > 1:
                if max_diff_filecount is not None:
                    objects = [x for x in objects if abs((x.filecount or 0) - (objects[0].filecount or 0)) <= max_diff_filecount]
                if len(objects) > 1:
                    by_filesize[k_filesize] = objects

    try:
        inline_thumbnails = bool(get.get("inline-thumbnails", ""))
    except ValueError:
        inline_thumbnails = False

    d = {
        "by_title": by_title,
        "by_filesize": by_filesize,
        "form": form,
        "fields_form": fields_form,
        "inline_thumbnails": inline_thumbnails,
        "has_grouping": "by-title" in get or "by-filesize" in get,
        "total_groups": len(by_title) + len(by_filesize),
    }

    return render(request, "viewer/galleries_repeated_by_fields.html", d)



