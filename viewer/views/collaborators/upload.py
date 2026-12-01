import json
import logging
from typing import Any

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import permission_required
from django.core.paginator import Paginator, InvalidPage, EmptyPage
from django.db.models import Count, Case, Exists, OuterRef, When, QuerySet, Q
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse, QueryDict
from django.shortcuts import render
from django.views.decorators.http import require_POST

from core.base.setup import Settings
from core.base.utilities import split_crawler_options
from viewer.utils.general import PAGE_SIZE_OPTIONS, page_size, safe_redirect_back
from viewer.utils.actions import event_log
from viewer.models.change_log import batched_changes
from workers import client
from viewer.forms import (
    GallerySearchForm,
    ArchiveCreateForm,
    GalleryCreateForm,
)
from viewer.models import (
    Archive,
    Gallery,
    Tag,
    FoundGallery,
    GallerySubmitEntry,
)
from viewer.utils.types import AuthenticatedHttpRequest
from viewer.views.head import (
    gallery_filter_keys,
    filter_galleries_simple,
)

crawler_settings = settings.CRAWLER_SETTINGS
logger = logging.getLogger(__name__)

# Gallery fields of the submit queue filter form, filtering on them implies "filter_galleries".
SUBMIT_QUEUE_GALLERY_FILTERS = ("title", "tags", "provider", "filecount_from", "filecount_to", "category", "reason")

SUBMIT_QUEUE_STATUS_KEYS = {
    GallerySubmitEntry.RESOLVED_SUBMITTED: "submitted",
    GallerySubmitEntry.RESOLVED_APPROVED: "approved",
    GallerySubmitEntry.RESOLVED_DENIED: "denied",
    GallerySubmitEntry.RESOLVED_ALREADY_PRESENT: "already_present",
}


def submit_queue_statuses(get: QueryDict) -> list[int]:
    """Entry statuses to list: the ``status`` params, or the older checkbox params (submitted by default)."""
    by_key = {v: k for k, v in SUBMIT_QUEUE_STATUS_KEYS.items()}
    statuses = [by_key[s] for s in get.getlist("status") if s in by_key]
    if statuses:
        return sorted(set(statuses))
    statuses = [] if "hide_submitted" in get else [GallerySubmitEntry.RESOLVED_SUBMITTED]
    if "approved" in get:
        statuses.append(GallerySubmitEntry.RESOLVED_APPROVED)
    if "denied" in get:
        statuses.append(GallerySubmitEntry.RESOLVED_DENIED)
    if "already_present" in get:
        statuses.append(GallerySubmitEntry.RESOLVED_ALREADY_PRESENT)
    return sorted(statuses)


@permission_required("viewer.view_submitted_gallery")
def submit_queue(request: HttpRequest) -> HttpResponse:
    p = request.POST
    get = request.GET

    title = get.get("title", "")
    tags = get.get("tags", "")

    user_reason = p.get("reason", "")
    entry_reason = p.get("entry_reason", "")
    entry_comment = p.get("entry_comment", "")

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

        if not pks:
            messages.warning(request, "No entries were selected.")
            return HttpResponseRedirect(request.get_full_path())

        preserved = Case(*[When(pk=pk, then=pos) for pos, pk in enumerate(pks)])

        gallery_entries = GallerySubmitEntry.objects.filter(id__in=pks).order_by(preserved)

        if "deny_galleries" in p and request.user.has_perm("viewer.approve_gallery"):
            for gallery_entry in gallery_entries:
                gallery = gallery_entry.gallery
                if gallery:
                    message = "Denying gallery: {}, link: {}, source link: {}".format(
                        gallery.title, gallery.get_absolute_url(), gallery.get_link()
                    )
                    if entry_reason != "":
                        message += ", reason: {}".format(entry_reason)
                    logger.info("User {}: {}".format(request.user.username, message))
                    messages.success(request, message)
                    gallery.mark_as_denied()
                    gallery_entry.mark_as_denied(reason=entry_reason, comment=entry_comment)
                    event_log(
                        request.user, "DENY_GALLERY", reason=entry_reason, content_object=gallery, result="denied"
                    )
                else:
                    message = "Denying URL: {}, ".format(gallery_entry.submit_url)
                    if "reason" in p and p["reason"] != "":
                        message += ", reason: {}".format(p["reason"])
                    logger.info("User {}: {}".format(request.user.username, message))
                    messages.success(request, message)

                    gallery_entry.mark_as_denied(reason=entry_reason, comment=entry_comment)

                    event_log(
                        request.user, "DENY_URL", reason=entry_reason, content_object=gallery_entry, result="denied"
                    )
        elif "publish_galleries" in p and request.user.has_perm("viewer.publish_gallery"):
            for gallery_entry in gallery_entries:
                gallery = gallery_entry.gallery
                if gallery and not gallery.public:
                    message = "Publishing gallery and related archives: {}, link: {}, source link: {}".format(
                        gallery.title, gallery.get_absolute_url(), gallery.get_link()
                    )
                    if "reason" in p and p["reason"] != "":
                        message += ", reason: {}".format(p["reason"])
                    logger.info("User {}: {}".format(request.user.username, message))
                    messages.success(request, message)
                    gallery.set_public()
                    event_log(
                        request.user, "PUBLISH_GALLERY", reason=entry_reason, content_object=gallery, result="success"
                    )
                    if request.user.has_perm("viewer.publish_archive"):
                        for archive in gallery.archive_set.all():
                            if not archive.public and archive.set_public():
                                event_log(
                                    request.user,
                                    "PUBLISH_ARCHIVE",
                                    reason=entry_reason,
                                    content_object=archive,
                                    result="success",
                                )
        elif "approve_galleries" in p and request.user.has_perm("viewer.approve_gallery"):
            for gallery_entry in gallery_entries:
                gallery = gallery_entry.gallery
                if gallery:
                    message = "Approving gallery: {}, link: {}, source link: {}".format(
                        gallery.title, gallery.get_absolute_url(), gallery.get_link()
                    )
                    if "reason" in p and p["reason"] != "":
                        message += ", reason: {}".format(p["reason"])
                    logger.info("User {}: {}".format(request.user.username, message))
                    messages.success(request, message)

                    if user_reason:
                        gallery.reason = user_reason
                        gallery.save()
                    gallery_entry.mark_as_approved(reason=entry_reason, comment=entry_comment)

                    event_log(
                        request.user, "APPROVE_GALLERY", reason=entry_reason, content_object=gallery, result="accepted"
                    )
                else:
                    message = "Approving URL: {}, ".format(gallery_entry.submit_url)
                    if "reason" in p and p["reason"] != "":
                        message += ", reason: {}".format(p["reason"])
                    logger.info("User {}: {}".format(request.user.username, message))
                    messages.success(request, message)

                    gallery_entry.mark_as_approved(reason=entry_reason, comment=entry_comment)

                    event_log(
                        request.user,
                        "APPROVE_URL",
                        reason=entry_reason,
                        content_object=gallery_entry,
                        result="accepted",
                    )

        elif "download_galleries" in p and request.user.has_perm("viewer.approve_gallery"):
            for gallery_entry in gallery_entries:
                gallery = gallery_entry.gallery
                if gallery:
                    message = "Queueing gallery: {}, link: {}, source link: {}".format(
                        gallery.title, gallery.get_absolute_url(), gallery.get_link()
                    )
                    if "reason" in p and p["reason"] != "":
                        message += ", reason: {}".format(p["reason"])
                    logger.info("User {}: {}".format(request.user.username, message))
                    messages.success(request, message)

                    gallery_entry.mark_as_approved(reason=entry_reason, comment=entry_comment)

                    # Force replace_metadata when queueing from this list, since it's mostly used to download non used.
                    current_settings = Settings(load_from_config=crawler_settings.config)

                    current_settings.replace_metadata = True
                    current_settings.retry_failed = True
                    if request.user.is_authenticated:
                        current_settings.archive_user = request.user
                    current_settings.archive_origin = Archive.ORIGIN_ACCEPT_SUBMITTED

                    if "reason" in p and p["reason"] != "":
                        reason = p["reason"]
                        # Force limit string length (reason field max_length)
                        current_settings.archive_reason = reason[:200]
                        current_settings.archive_details = gallery.reason or ""
                        current_settings.gallery_reason = reason[:200]
                    elif gallery.reason:
                        current_settings.archive_reason = gallery.reason

                    current_settings.archive_user = request.user
                    current_settings.event_action = "ADD"

                    client.enqueue(
                        args=[gallery.get_link()],
                        task_type="web_crawler",
                        override_options=current_settings,
                        user=request.user,
                        reason=user_reason,
                        event_action="ADD",
                    )

                    event_log(
                        request.user, "ACCEPT_GALLERY", reason=entry_reason, content_object=gallery, result="accepted"
                    )

                elif gallery_entry.submit_url:
                    message = "Queueing URL: {}".format(gallery_entry.submit_url)
                    if "reason" in p and p["reason"] != "":
                        message += ", reason: {}".format(p["reason"])
                    logger.info("User {}: {}".format(request.user.username, message))
                    messages.success(request, message)

                    gallery_entry.mark_as_approved(reason=entry_reason, comment=entry_comment)

                    current_settings = Settings(load_from_config=crawler_settings.config)

                    current_settings.replace_metadata = True
                    current_settings.retry_failed = True

                    if "reason" in p and p["reason"] != "":
                        reason = p["reason"]
                        # Force limit string length (reason field max_length)
                        current_settings.archive_reason = reason[:200]
                        current_settings.gallery_reason = reason[:200]

                    current_settings.archive_user = request.user
                    current_settings.event_action = "ADD"

                    client.enqueue(
                        args=[gallery_entry.submit_url],
                        task_type="web_crawler",
                        override_options=current_settings,
                        user=request.user,
                        reason=user_reason,
                        event_action="ADD",
                    )

                    event_log(
                        request.user,
                        "ACCEPT_URL",
                        reason=entry_reason,
                        content_object=gallery_entry,
                        result="accepted",
                    )

        # Post/redirect/get: reloading the page must not repeat the action.
        return HttpResponseRedirect(request.get_full_path())

    providers = Gallery.objects.order_by("provider").values_list("provider", flat=True).distinct()

    submit_entries: QuerySet[GallerySubmitEntry] = (
        GallerySubmitEntry.objects.all()
        .select_related("gallery")
        .prefetch_related("similar_galleries")
        .order_by("-submit_date")
    )

    # Gallery fields only filter when "filter_galleries" is set, or when one of them has a value.
    if "filter_galleries" in get or any(get.get(k) for k in SUBMIT_QUEUE_GALLERY_FILTERS):
        params: dict[str, str] = {}

        for k, v in get.items():
            if isinstance(v, str):
                params[k] = v

        for k in gallery_filter_keys:
            if k not in params:
                params[k] = ""

        try:
            submit_entries = submit_entries.filter(gallery__in=filter_galleries_simple(params))
        except ValueError:
            messages.error(request, "Invalid gallery filter value.", extra_tags="danger")
            submit_entries = submit_entries.none()

    selected_statuses = submit_queue_statuses(get)
    submit_entries = submit_entries.filter(resolved_status__in=selected_statuses)

    if get.get("submit_reason"):
        submit_entries = submit_entries.filter(submit_reason__icontains=get["submit_reason"])

    if get.get("submit_group"):
        submit_entries = submit_entries.filter(submit_group__icontains=get["submit_group"])

    if "has_similar" in get:
        submit_entries = submit_entries.filter(
            Exists(GallerySubmitEntry.similar_galleries.through.objects.filter(gallerysubmitentry_id=OuterRef("pk")))
        )

    submit_entries = submit_entries.annotate(
        archive_count=Count("gallery__archive", distinct=True),
        archives_recycled=Count("gallery__archive", filter=Q(gallery__archive__binned=True), distinct=True),
        is_wanted=Exists(FoundGallery.objects.filter(gallery_id=OuterRef("gallery_id"))),
    )

    if "has_archives" in get:
        submit_entries = submit_entries.filter(archive_count__gt=0)

    if "gallery-public" in get:
        submit_entries = submit_entries.filter(gallery__public=True)

    if "gallery-private" in get:
        submit_entries = submit_entries.filter(gallery__public=False)

    if get.get("submitted_from"):
        submit_entries = submit_entries.filter(submit_date__date__gte=get["submitted_from"])

    if get.get("submitted_to"):
        submit_entries = submit_entries.filter(submit_date__date__lte=get["submitted_to"])

    limit = page_size(get, default=50)
    paginator = Paginator(submit_entries, limit)
    try:
        results_page = paginator.page(page)
    except (InvalidPage, EmptyPage):
        results_page = paginator.page(paginator.num_pages)

    status_counts = dict(
        GallerySubmitEntry.objects.values_list("resolved_status").annotate(c=Count("id")).values_list("resolved_status", "c")
    )
    oldest_pending = (
        GallerySubmitEntry.objects.filter(resolved_status=GallerySubmitEntry.RESOLVED_SUBMITTED)
        .order_by("submit_date")
        .values_list("submit_date", flat=True)
        .first()
    )
    status_tiles = [
        {
            "value": SUBMIT_QUEUE_STATUS_KEYS[status],
            "label": label,
            "count": status_counts.get(status, 0),
            "active": selected_statuses == [status],
        }
        for status, label in GallerySubmitEntry.RESOLVED_STATUS_CHOICES
    ]

    d = {
        "results": results_page,
        "providers": providers,
        "form": form,
        "status_tiles": status_tiles,
        "selected_status_keys": [SUBMIT_QUEUE_STATUS_KEYS[s] for s in selected_statuses],
        "oldest_pending": oldest_pending,
        "limit": limit,
        "per_page_options": PAGE_SIZE_OPTIONS,
    }
    return render(request, "viewer/collaborators/submit_queue.html", d)



@permission_required("viewer.crawler_adder")
def user_crawler(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Crawl given URLs."""

    from viewer.services.crawler_tasks import build_crawler_tracker_snapshot

    d: dict[str, Any] = {}
    p = request.POST
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"

    all_downloaders = crawler_settings.provider_context.get_downloaders_name_priority(
        crawler_settings, filter_type="generic"
    )

    generic_downloaders = [x[0] for x in all_downloaders]

    user_reason = p.get("reason", "")

    if p:
        current_settings = Settings(load_from_config=crawler_settings.config)
        url_set = set()
        # create a dictionary of properties for each archive
        current_settings.replace_metadata = False
        current_settings.config["allowed"]["replace_metadata"] = "no"
        # Allow collaborators to readd a gallery if it failed.
        current_settings.retry_failed = True
        current_settings.config["allowed"]["retry_failed"] = "yes"
        for k, v in p.items():
            if isinstance(v, str):
                if k == "downloader":
                    if v == "no-generic":
                        continue
                    elif v in generic_downloaders:
                        current_settings.enable_downloader_only(v)
                elif k == "urls":
                    url_list = v.split("\n")
                    for item in url_list:
                        url_set.add(item.rstrip("\r"))
        urls, rejected = split_crawler_options(url_set)
        if rejected and not is_ajax:
            messages.error(request, "Ignored entries that aren't links: {}".format(", ".join(rejected)))

        if not urls:
            if is_ajax:
                err_msg = "Submission is empty."
                if rejected:
                    err_msg = f"No valid links submitted (ignored: {', '.join(rejected)})."
                return JsonResponse({"success": False, "error": err_msg, "rejected": rejected}, status=400)
            messages.error(request, "Submission is empty.")
            return safe_redirect_back(request, request.get_full_path())

        if "reason" in p and p["reason"] != "":
            reason = p["reason"]
            # Force limit string length (reason field max_length)
            current_settings.archive_reason = reason[:200]
            current_settings.gallery_reason = reason[:200]
        if "source" in p and p["source"] != "":
            source = p["source"]
            # Force limit string length (reason field max_length)
            current_settings.archive_source = source[:50]

        add_as_deleted = p.get("as-deleted") == "1" and request.user.has_perm("viewer.add_deleted_gallery")

        skip_non_current = "skip-non-current" in p and p["skip-non-current"] == "1"
        process_parents_first = "process-parents-first" in p and p["process-parents-first"] == "1"

        event_action = "ADD"
        if add_as_deleted:
            current_settings.set_add_as_deleted()
            event_action = "ADD_DELETED_GALLERY"

        current_settings.archive_user = request.user
        current_settings.archive_origin = Archive.ORIGIN_ADD_URL

        if skip_non_current:
            current_settings.non_current_links_as_deleted = True

        if process_parents_first:
            if "panda" in current_settings.providers:
                current_settings.providers["panda"].auto_process_parent = True
                current_settings.providers["panda"].auto_process_first = True

        parsers = crawler_settings.provider_context.get_parsers(crawler_settings)

        ignore_global_filters = "ignore-global-filters" in p and p["ignore-global-filters"] in ("1", "true", "on")
        extra_args: list[str] = []
        if ignore_global_filters:
            current_settings.ignore_global_filters = True
            extra_args.append("--ignore-global-filters")

        current_settings.event_action = event_action

        queued_task = client.enqueue(
            args=urls + extra_args,
            task_type="web_crawler",
            override_options=current_settings,
            user=request.user,
            reason=user_reason,
            event_action=event_action,
        )
        queued_pk = getattr(queued_task, "pk", None)
        task_id = queued_pk if isinstance(queued_pk, int) else None

        success_msg = (
            f"Queued crawler task #{task_id} for {len(urls)} URL(s)."
            if task_id is not None
            else "Starting Crawler, if the links were correctly added, they should appear on the archive or gallery list."
        )
        if not is_ajax:
            messages.success(
                request,
                "Starting Crawler, if the links were correctly added, they should appear on the archive or gallery list.",
            )
        for url in urls:
            logger.info("User {}: queued link: {}".format(request.user.username, url))

        found_valid_urls: list[str] = []
        url_results: list[dict[str, Any]] = []

        for parser in parsers:
            if parser.id_from_url_implemented():
                urls_filtered = parser.filter_accepted_urls(urls)
                found_valid_urls.extend(urls_filtered)
                for url_filtered in urls_filtered:
                    gid = parser.id_from_url(url_filtered)
                    gallery = Gallery.objects.filter(gid=gid, provider=parser.name).first()
                    found_states: list[str] = []
                    if not gallery:
                        if add_as_deleted:
                            if not is_ajax:
                                messages.warning(
                                    request, "{}: New URL, will be added as deleted".format(url_filtered)
                                )
                            url_results.append(
                                {
                                    "url": url_filtered,
                                    "provider": parser.name,
                                    "status": "new_deleted",
                                    "message": "New URL, will be added as deleted",
                                    "gallery_url": None,
                                    "gallery_title": None,
                                    "states": [],
                                    "reason": "",
                                }
                            )
                        else:
                            if not is_ajax:
                                messages.success(request, "{}: New URL, will be processed".format(url_filtered))
                            url_results.append(
                                {
                                    "url": url_filtered,
                                    "provider": parser.name,
                                    "status": "new",
                                    "message": "New URL, will be processed",
                                    "gallery_url": None,
                                    "gallery_title": None,
                                    "states": [],
                                    "reason": "",
                                }
                            )
                        event_log(request.user, "CRAWL_URL", reason=user_reason, data=url_filtered, result="queued")
                        continue

                    if gallery.is_submitted():
                        found_states.append("submitted")
                    if gallery.is_deleted():
                        found_states.append("deleted")
                    if gallery.is_denied():
                        found_states.append("denied")
                    if gallery.public:
                        found_states.append("public")
                    else:
                        found_states.append("private")
                    if "failed" in gallery.dl_type:
                        found_states.append("failed_download")

                    gallery_rel_url = gallery.get_absolute_url()
                    if not is_ajax:
                        messages.info(
                            request,
                            "{}: Gallery present: {}, found states: [{}], reason: {}".format(
                                url_filtered,
                                request.build_absolute_uri(gallery_rel_url),
                                ",".join(found_states),
                                gallery.reason,
                            ),
                        )
                    url_results.append(
                        {
                            "url": url_filtered,
                            "provider": parser.name,
                            "status": "present",
                            "message": "Gallery already present",
                            "gallery_url": gallery_rel_url,
                            "gallery_title": gallery.best_title,
                            "states": found_states,
                            "reason": gallery.reason or "",
                        }
                    )

                    if gallery.is_submitted():
                        event_log(
                            request.user, "CRAWL_URL", reason=user_reason, data=url_filtered, result="already_submitted"
                        )
                    elif gallery.public:
                        event_log(
                            request.user, "CRAWL_URL", reason=user_reason, data=url_filtered, result="already_public"
                        )
                    elif gallery.is_deleted():
                        event_log(
                            request.user, "CRAWL_URL", reason=user_reason, data=url_filtered, result="already_deleted"
                        )
                    elif gallery.is_denied():
                        event_log(
                            request.user, "CRAWL_URL", reason=user_reason, data=url_filtered, result="already_denied"
                        )
                    else:
                        event_log(
                            request.user, "CRAWL_URL", reason=user_reason, data=url_filtered, result="already_private"
                        )

        extra_urls = [x for x in urls if x not in found_valid_urls]

        for extra_url in extra_urls:
            if not is_ajax:
                messages.info(request, "{}: Extra non-provider URLs".format(extra_url))
            url_results.append(
                {
                    "url": extra_url,
                    "provider": "",
                    "status": "extra",
                    "message": "Extra non-provider URL",
                    "gallery_url": None,
                    "gallery_title": None,
                    "states": [],
                    "reason": "",
                }
            )
            event_log(request.user, "CRAWL_URL", reason=user_reason, data=extra_url, result="queued")

        if is_ajax:
            return JsonResponse(
                {
                    "success": True,
                    "message": success_msg,
                    "task_id": task_id,
                    "links_count": len(urls),
                    "rejected": rejected,
                    "url_results": url_results,
                }
            )
        return safe_redirect_back(request, request.get_full_path())

    raw_task = request.GET.get("task", "").strip()
    selected_task_id = int(raw_task) if raw_task.isdigit() else None
    initial_snapshot = build_crawler_tracker_snapshot(
        task_type="web_crawler",
        user=request.user,
        scope_user_only=True,
        selected_task_id=selected_task_id,
        include_staff_fields=False,
        allow_batches=False,
    )

    d.update(
        {
            "downloaders": generic_downloaders,
            "worker_running": initial_snapshot["worker_running"],
            "initial_snapshot": initial_snapshot,
            "initial_snapshot_json": json.dumps(initial_snapshot),
            "selected_task_id": selected_task_id,
        }
    )

    return render(request, "viewer/collaborators/gallery_crawler.html", d)


@permission_required("viewer.crawler_adder")
def user_crawler_status_api(request: AuthenticatedHttpRequest) -> JsonResponse:
    """JSON live status snapshot for /user-crawler/, strictly scoped to the requesting user's tasks."""
    from viewer.services.crawler_tasks import build_crawler_tracker_snapshot

    raw_task = request.GET.get("task", "").strip()
    selected_task_id = int(raw_task) if raw_task.isdigit() else None
    try:
        limit = max(1, min(50, int(request.GET.get("limit", "20") or "20")))
    except ValueError:
        limit = 20

    snapshot = build_crawler_tracker_snapshot(
        task_type="web_crawler",
        user=request.user,
        scope_user_only=True,
        selected_task_id=selected_task_id,
        limit=limit,
        include_staff_fields=False,
        allow_batches=False,
    )
    return JsonResponse(snapshot)


@permission_required("viewer.crawler_adder")
@require_POST
def user_crawler_action_api(request: AuthenticatedHttpRequest) -> JsonResponse:
    """Allow a collaborator to cancel one of their own active web_crawler tasks."""
    from workers.models import TaskQueue

    try:
        payload = json.loads(request.body.decode("utf-8")) if request.body else {}
    except (ValueError, UnicodeDecodeError):
        payload = request.POST.dict()

    action = str(payload.get("action", "")).strip()
    if action != "cancel_task":
        return JsonResponse({"error": f"Unknown action '{action}'."}, status=400)

    raw_id = payload.get("task_id")
    if raw_id is None:
        return JsonResponse({"error": "Valid task_id is required."}, status=400)
    try:
        task_id = int(raw_id)
    except (TypeError, ValueError):
        return JsonResponse({"error": "Valid task_id is required."}, status=400)

    aliases = client.get_task_type_aliases("web_crawler")
    task = TaskQueue.objects.filter(pk=task_id, task_type__in=aliases, user=request.user).first()
    if task is None:
        return JsonResponse({"error": "Task not found."}, status=404)

    if not client.cancel_by_id(task.pk):
        return JsonResponse({"success": False, "error": f"Task #{task.pk} could not be cancelled."}, status=400)
    logger.info("User %s cancelled their web_crawler task #%d", request.user, task.pk)
    return JsonResponse({"success": True, "message": f"Task #{task.pk} cancelled."})


@permission_required("viewer.upload_with_metadata_archive")
def upload_archive(request: HttpRequest) -> HttpResponse:

    if request.POST.get("submit-archive"):
        # create a form instance and populate it with data from the request:
        edit_form = ArchiveCreateForm(request.POST, request.FILES)
        # check whether it's valid:
        if edit_form.is_valid():
            new_archive = edit_form.save(commit=False)
            if request.user.is_authenticated:
                new_archive.user = request.user
            new_archive.origin = Archive.ORIGIN_UPLOAD_ARCHIVE
            new_archive = edit_form.save()
            if crawler_settings.mark_similar_new_archives:
                client.enqueue(
                    args=[new_archive.pk],
                    task_type="mark_similar_worker",
                    override_options={"use_recycled": False},
                    user=request.user if request.user.is_authenticated else None,
                    event_action="MARK_SIMILAR",
                )
            message = "Archive successfully uploaded: {}"
            messages.success(request, message.format(request.build_absolute_uri(new_archive.get_absolute_url())))
            logger.info("User {}: {}".format(request.user.username, message.format(new_archive.get_absolute_url())))
            event_log(request.user, "ADD_ARCHIVE", content_object=new_archive, result="added")
        else:
            error_parts: list[str] = []
            for field_name, field_errors in edit_form.errors.items():
                prefix = "" if field_name == "__all__" else f"{field_name}: "
                for err in field_errors:
                    error_parts.append(f"{prefix}{err}")
            if error_parts:
                messages.error(
                    request,
                    "The provided data is not valid — " + "; ".join(error_parts),
                    extra_tags="danger",
                )
            else:
                messages.error(request, "The provided data is not valid", extra_tags="danger")

        return render(request, "viewer/include/dm_messages.html")

    else:
        if "gallery" in request.GET:
            try:
                gallery_id = int(request.GET["gallery"])
                try:
                    gallery: Gallery | None = Gallery.objects.get(pk=gallery_id)
                except Gallery.DoesNotExist:
                    gallery = None
            except ValueError:
                gallery = None
        else:
            gallery = None

        if gallery:
            edit_form = ArchiveCreateForm(
                initial={"gallery": gallery, "reason": gallery.reason, "source_type": gallery.provider}
            )
        else:
            edit_form = ArchiveCreateForm()

    d = {"edit_form": edit_form}
    return render(request, "viewer/collaborators/add_archive.html", d)


# This is an alternative way to add Galleries; the preferred way is to crawl a link.
# Mostly used in scenarios when the metadata is already fetched on another instance or backup.
# The problem is that it only accepts already created tags, magazine, gallery_container
@permission_required("viewer.add_gallery")
def upload_gallery(request: HttpRequest) -> HttpResponse:
    if request.POST.get("submit-gallery"):
        # create a form instance and populate it with data from the request:
        p_local = request.POST.copy()
        del p_local["tags"]
        tags = request.POST.get("tags")
        tag_objects = []
        if tags:
            tag_list = tags.split(",")
            for tag in tag_list:
                tag = tag.strip().replace(" ", "_")

                scope_name = tag.split(":", maxsplit=1)
                if len(scope_name) > 1:
                    tag_name = scope_name[1]
                    tag_scope = scope_name[0]
                else:
                    tag_name = tag
                    tag_scope = ""

                actual_tag = Tag.objects.get_or_create(name=tag_name, scope=tag_scope, defaults={"source": "user"})[0]
                tag_objects.append(actual_tag)
        edit_form = GalleryCreateForm(p_local, request.FILES)
        # check whether it's valid:
        if edit_form.is_valid():
            new_gallery = edit_form.save(commit=False)
            parsers = crawler_settings.provider_context.get_parsers(crawler_settings)
            # for parser in parsers:
            # urls = parser.filter_accepted_urls(list(to_use_urls))

            continue_processing = True

            if 'url' in p_local:
                for parser in parsers:
                    if parser.id_from_url_implemented():
                        urls_filtered = parser.filter_accepted_urls([str(p_local["url"])])
                        for url_filtered in urls_filtered:
                            gallery_gid = parser.id_from_url(url_filtered)
                            if gallery_gid:
                                gallery_exists = Gallery.objects.filter(
                                    gid=gallery_gid, provider=parser.name
                                ).first()
                                if gallery_exists:
                                    continue_processing = False
                                    messages.error(request, "The provided data maps to an already existing Gallery: {}".format(gallery_exists.get_absolute_url()), extra_tags="danger")
                                else:
                                    new_gallery.gid = gallery_gid
                                    new_gallery.provider = parser.name
            if continue_processing:
                if not new_gallery.gid or not new_gallery.provider:
                    messages.error(request, "The provided data is missing the GID and Provider fields that are mandatory", extra_tags="danger")
                else:
                    new_gallery.dl_type = "info"
                    if not new_gallery.uploader:
                        new_gallery.uploader = ""
                    with batched_changes():
                        new_gallery.save()
                        new_gallery.tags.set(tag_objects)
                    new_gallery.schedule_thumbnail_fetch()
                    # edit_form.save_m2m()
                    message = "Gallery successfully created: {}".format(new_gallery.get_absolute_url())
                    messages.success(request, message)
                    logger.info("User {}: {}".format(request.user.username, message))
                    event_log(request.user, "CREATE_GALLERY", content_object=new_gallery, result="added")
        else:
            messages.error(request, "The provided data is not valid", extra_tags="danger")
    else:
        if "gallery" in request.GET:
            try:
                gallery_id = int(request.GET["gallery"])
                try:
                    gallery: Gallery | None = Gallery.objects.get(pk=gallery_id)
                except Gallery.DoesNotExist:
                    gallery = None
            except ValueError:
                gallery = None
        else:
            gallery = None

        if gallery:
            edit_form = GalleryCreateForm(instance=gallery)
        else:
            edit_form = GalleryCreateForm()

    d = {"edit_form": edit_form}
    return render(request, "viewer/collaborators/add_gallery.html", d)


