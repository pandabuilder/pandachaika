import json
import logging
from urllib.parse import quote
import operator
from functools import reduce
from random import randint
from typing import Any

from django.contrib import messages
from django.contrib.auth.models import AnonymousUser, User
from django.core.paginator import EmptyPage, InvalidPage, Paginator
from django.db.models import Avg, Count, Exists, F, Max, Min, OuterRef, Q, QuerySet, Sum
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBadRequest, HttpResponseRedirect
from django.http.request import QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.functional import SimpleLazyObject

from core.base.types import DataDict
from viewer.forms import ArchiveSearchForm, ArchiveSearchSimpleForm, DivErrorList
from viewer.models import (
    Archive,
    ArchiveFileEntry,
    ArchiveGroup,
    ArchiveTag,
    Gallery,
    Image,
    SavedFilterPreset,
    Tag,
    WantedGallery,
)
from viewer.models.archive import ArchiveQuerySet
from viewer.models.user import COVER_VIEW_DEFAULT_PER_PAGE
from viewer.services.archive_reader import annotate_streamable, is_readable, read_from_zip_enabled
from viewer.services.bookmarks import filter_favorite_archives
from viewer.utils.functions import archive_search_result_to_json
from viewer.utils.general import valid_sha1_string
from viewer.views.head.auth import render_error
from viewer.views.head.common import (
    MAX_TAG_FILTERS,
    TooManyTagsError,
    apply_tag_filters,
    archive_filter_keys,
    archive_order_fields,
    archive_public_order_fields,
    archive_public_sort_by_fields,
    archive_sort_by_fields,
    crawler_settings,
    wanted_gallery_order_fields,
)

logger = logging.getLogger(__name__)


def image_url(request: HttpRequest, pk: int) -> HttpResponse:
    try:
        image = Image.objects.get(id=pk, extracted=True)
    except Image.DoesNotExist:
        raise Http404("Image does not exist")
    if not image.archive.public and not request.user.is_authenticated:
        raise Http404("Image is not public")
    if crawler_settings.urls.behind_proxy:
        response = HttpResponse()
        # response["Content-Disposition"] = 'attachment; filename="{0}"'.format(
        #         archive.pretty_name)
        response["Content-Type"] = ""
        response["X-Accel-Redirect"] = "/image/{0}".format(quote(image.image.name or ""))
        return response
    else:
        return HttpResponseRedirect(image.image.url)



def search(request: HttpRequest, mode: str = "none", tag: str | None = None) -> HttpResponse:
    """Search, filter, sort archives."""
    try:
        page = int(request.GET.get("page", "1"))
    except ValueError:
        page = 1

    cleared_queries = request.GET.copy()

    queries_to_clear = ("view", "clear", "apply")
    view_options = ("cover", "extended", "list")

    for entry in queries_to_clear:
        if entry in cleared_queries:
            del cleared_queries[entry]

    get: QueryDict = request.GET

    json_request = "json" in get

    if "rss" in get:
        rss_url = reverse("viewer:archive-rss")
        qs = cleared_queries.urlencode()
        return redirect(f"{rss_url}?{qs}" if qs else rss_url)

    setattr(request, "GET", cleared_queries)

    from viewer.services.filter_presets import get_usable_preset, merge_preset_into_querydict, visible_presets

    active_preset = (
        None
        if "clear" in get
        else get_usable_preset(
            get.get("preset"),
            request.user,
            SavedFilterPreset.Target.ARCHIVE,
            allow_public_for_anonymous=True,
        )
    )
    effective_get = merge_preset_into_querydict(get, active_preset) if active_preset else get
    if active_preset:
        get = effective_get
        setattr(request, "GET", effective_get)

    display_prms: dict[str, Any] = {}

    existing_parameters = request.session.get("parameters")
    parameters: dict[str, Any] = dict(existing_parameters) if isinstance(existing_parameters, dict) else {}

    keys = ("sort", "asc_desc")

    for k in keys:
        if k not in parameters:
            parameters[k] = ""

    for k in archive_filter_keys:
        if k not in display_prms:
            display_prms[k] = ""
    display_prms.setdefault("archive-group", "")
    display_prms.setdefault("group-order", "")

    if "only_favorites" not in get:
        display_prms["only_favorites"] = 0
    if "clear" in get:
        for k in keys:
            display_prms[k] = ""
        request.GET = QueryDict("")
        form = ArchiveSearchForm(initial={"title": "", "tags": ""})
        form_simple = ArchiveSearchSimpleForm(initial={"source_type": ""})
    else:
        form_simple = ArchiveSearchSimpleForm(request.GET, error_class=DivErrorList)
        form_simple.is_valid()
        for field_name, errors in form_simple.errors.items():
            messages.error(request, field_name + ": " + ", ".join([str(x) for x in errors]), extra_tags="danger")
        if mode == "tag" and tag:
            display_prms["tags"] = "^" + tag
        # create dictionary of properties for each archive and a dict of
        # search/filter parameters
        for k, v in get.items():
            if k in parameters:
                parameters[k] = v
            elif k in display_prms:
                if k in form_simple.fields:
                    if k in form_simple.cleaned_data:
                        display_prms[k] = v
                else:
                    display_prms[k] = v
        display_prms["title"] = display_prms["title"].replace("\x00", "")
        form = ArchiveSearchForm(initial={"title": display_prms["title"], "tags": display_prms["tags"]})
    requested_view = get.get("view", "")
    explicit_view_change = requested_view in view_options
    if not request.user.is_authenticated:
        cookie_view = request.COOKIES.get("panda_view", "")
        if cookie_view in view_options:
            parameters["view"] = cookie_view
    if explicit_view_change:
        parameters["view"] = requested_view
    if "view" not in parameters or parameters["view"] == "":
        parameters["view"] = "list"
    if "asc_desc" not in parameters or parameters["asc_desc"] == "":
        parameters["asc_desc"] = "desc"
    allowed_sort = archive_order_fields if request.user.is_authenticated else archive_public_order_fields
    if parameters.get("sort") not in allowed_sort:
        # Unknown values would raise a FieldError in quick_search, and would be saved in the session below.
        parameters["sort"] = "create_date" if request.user.is_authenticated else "public_date"
    if "qsearch" in get:
        parameters["main_filters"] = False
        results = quick_search(request, parameters, display_prms)
    else:
        parameters["main_filters"] = True
        try:
            results = filter_archives(
                request, parameters, display_prms, request.user.is_authenticated, max_tags=MAX_TAG_FILTERS
            )
        except TooManyTagsError as e:
            if json_request:
                return HttpResponse(
                    json.dumps({"error": str(e)}, ensure_ascii=False),
                    status=400,
                    content_type="application/json; charset=utf-8",
                )
            return HttpResponseBadRequest(str(e))

    stateless_request = json_request or "gen-ddl" in get or "random" in get
    if not stateless_request and request.user.is_authenticated and parameters != existing_parameters:
        request.session["parameters"] = parameters

    if "random" in get:
        count = results.count()
        if count > 0:
            random_index = randint(0, count - 1)
            return redirect(results[random_index])
    elif "gen-ddl" in get:
        archive_pks = results.values_list("pk", flat=True).iterator(chunk_size=2000)
        links = [request.build_absolute_uri(reverse("viewer:archive-download", args=(pk,))) for pk in archive_pks]
        return HttpResponse("\n".join(links), content_type="text/plain; charset=utf-8")

    if json_request:
        results = (
            results.select_related("gallery")
            .prefetch_related("tags")
            .defer("gallery__comment", "gallery__provider_metadata")
        )

    # make paginator
    if parameters["view"] == "list" or json_request:
        archives_per_page = 100
    elif parameters["view"] == "cover":
        archives_per_page = cover_view_per_page(request)
    else:
        archives_per_page = 24

    read_from_zip = not json_request and read_from_zip_enabled(request.user.is_authenticated)
    if read_from_zip:
        results = annotate_streamable(results)

    paginator = Paginator(results, archives_per_page)
    try:
        results_page = paginator.page(page)
    except (InvalidPage, EmptyPage):
        results_page = paginator.page(1)

    if json_request:
        response = json.dumps(
            {
                "archives": archive_search_result_to_json(request, results_page, request.user.is_authenticated),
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

    # Whether each archive can be opened in the image viewer: extracted, or read from its zip.
    page_archives = list(results_page.object_list)
    for archive in page_archives:
        setattr(archive, "readable", is_readable(archive, request.user.is_authenticated))
    results_page.object_list = page_archives
    # The image viewer's queue repeats the search. Without reading from the zip, it's limited to extracted archives.
    viewer_params = request.GET.copy()
    if not read_from_zip:
        viewer_params["extracted"] = "1"
    viewer_query = viewer_params.urlencode()

    display_prms["page_range"] = list(
        range(
            max(1, results_page.number - 3 - max(0, results_page.number - (paginator.num_pages - 3))),
            min(paginator.num_pages + 1, results_page.number + 3 + 1 - min(0, results_page.number - 3 - 1)),
        )
    )

    search_presets = SimpleLazyObject(
        lambda: visible_presets(
            request.user,
            SavedFilterPreset.Target.ARCHIVE,
            allow_public_for_anonymous=True,
        )
    )
    d = {
        "results": results_page,
        "extra_options": view_options,
        "prm": parameters,
        "display_prms": display_prms,
        "form": form,
        "form_simple": form_simple,
        "active_preset": active_preset,
        "search_presets": search_presets,
        "viewer_query": viewer_query,
    }
    html_response = render(request, "viewer/archive_search.html", d)
    if not request.user.is_authenticated and explicit_view_change:
        if parameters["view"] == "list":
            if "panda_view" in request.COOKIES:
                html_response.delete_cookie("panda_view", samesite="Lax")
        elif request.COOKIES.get("panda_view") != parameters["view"]:
            html_response.set_cookie("panda_view", parameters["view"], max_age=30 * 24 * 3600, samesite="Lax")
    return html_response


def cover_view_per_page(request: HttpRequest) -> int:
    """Archives per page in the cover view: the user's own value, or the default for anonymous users."""
    profile = getattr(request.user, "profile", None) if request.user.is_authenticated else None
    if profile is None:
        return COVER_VIEW_DEFAULT_PER_PAGE
    return profile.get_cover_view_per_page()


def filter_archives(
    request: HttpRequest,
    session_filters: dict[str, str],
    request_filters: dict[str, str],
    authenticated: bool,
    force_private: bool = False,
    max_tags: int | None = None,
    user: User | AnonymousUser | None = None,
) -> QuerySet[Archive]:
    """Filter results through parameters
    and return results list.
    """

    if not authenticated and not force_private:
        results: QuerySet[Archive] = Archive.objects.filter(public=True)
        to_use_order_fields = archive_public_order_fields
    else:
        results = Archive.objects.all()
        to_use_order_fields = archive_order_fields

    results = results.filter(binned=False)

    session_filters = {"sort": "posted", "asc_desc": "desc"} | dict(session_filters)
    request_filters = {k: "" for k in archive_filter_keys} | dict(request_filters)

    # sort and filter results by parameters
    order = "posted"
    sorting_field = order
    if session_filters["sort"] and session_filters["sort"] in to_use_order_fields:
        order = session_filters["sort"]
        sorting_field = order
    if order == "rating":
        order = "gallery__" + order
    elif order == "posted":
        order = "gallery__" + order
    elif order == "category":
        order = "gallery__" + order

    if session_filters["asc_desc"] == "desc":
        results = results.order_by(F(order).desc(nulls_last=True), "-pk")
    else:
        results = results.order_by(F(order).asc(nulls_last=True), "pk")

    if request_filters["title"]:
        q_formatted = "%" + request_filters["title"].replace(" ", "%") + "%"
        results = results.filter(Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted))
    if request_filters["filename"]:
        results = results.filter(zipped__icontains=request_filters["filename"])
    if request_filters["rating_from"]:
        results = results.filter(gallery__rating__gte=float(request_filters["rating_from"]))
    if request_filters["rating_to"]:
        results = results.filter(gallery__rating__lte=float(request_filters["rating_to"]))
    if request_filters["filecount_from"]:
        results = results.filter(filecount__gte=int(float(request_filters["filecount_from"])))
    if request_filters["filecount_to"]:
        results = results.filter(filecount__lte=int(float(request_filters["filecount_to"])))
    if request_filters["filesize_from"]:
        results = results.filter(filesize__gte=int(float(request_filters["filesize_from"])))
    if request_filters["filesize_to"]:
        results = results.filter(filesize__lte=int(float(request_filters["filesize_to"])))
    if request_filters["posted_from"]:
        results = results.filter(gallery__posted__gte=request_filters["posted_from"])
    if request_filters["posted_to"]:
        results = results.filter(gallery__posted__lte=request_filters["posted_to"])
    if request_filters["match_type"]:
        results = results.filter(match_type__icontains=request_filters["match_type"])
    if request_filters["source_type"]:
        results = results.filter(source_type__icontains=request_filters["source_type"])
    if request_filters["reason"]:
        results = results.filter(reason__icontains=request_filters["reason"])
    if request_filters["uploader"]:
        results = results.filter(gallery__uploader__icontains=request_filters["uploader"])
    if request_filters["category"]:
        results = results.filter(gallery__category__icontains=request_filters["category"])
    if request_filters["provider"]:
        results = results.filter(gallery__provider__icontains=request_filters["provider"])
    if authenticated and request_filters["extracted"]:
        results = results.filter(extracted=True)

    relative_params = {
        "posted_within_days": request_filters["posted_within_days"],
        "posted_older_than_days": request_filters["posted_older_than_days"],
    }
    if authenticated:
        relative_params["created_within_days"] = request_filters["created_within_days"]
        relative_params["created_older_than_days"] = request_filters["created_older_than_days"]
    if any(relative_params.values()):
        from viewer.services.archive_selection import apply_relative_date_filters

        results = apply_relative_date_filters(results, relative_params)

    if request_filters["tags"]:
        results = apply_tag_filters(
            results,
            request_filters["tags"],
            through_model=ArchiveTag,
            fk_field="archive_id",
            max_tags=max_tags,
        )

    effective_user = user if user is not None else request.user
    raw_only_favorites = request_filters.get("only_favorites", "")
    only_favorites_enabled = bool(raw_only_favorites) and str(raw_only_favorites).strip().lower() not in (
        "0",
        "false",
    )
    if only_favorites_enabled and authenticated and isinstance(effective_user.id, int):
        results = filter_favorite_archives(results, effective_user.id)

    if "archive-group" in request_filters and request_filters["archive-group"]:
        try:
            archive_group_instance = ArchiveGroup.objects.select_related("filter_preset").get(
                title_slug=request_filters["archive-group"]
            )
            if archive_group_instance.public or authenticated:
                if archive_group_instance.is_dynamic:
                    from viewer.services.archive_groups import resolve_group_archives

                    dynamic_qs = resolve_group_archives(
                        archive_group_instance,
                        authenticated=authenticated,
                        user=effective_user if authenticated else None,
                    )
                    results = results.filter(pk__in=dynamic_qs.values("pk"))
                    if "group-order" in request_filters and request_filters["group-order"]:
                        eff_params = archive_group_instance.effective_filter_params
                        dyn_sort = eff_params.get("sort", "")
                        dyn_asc_desc = eff_params.get("asc_desc", "desc")
                        allowed_sort = archive_order_fields if authenticated else archive_public_order_fields
                        if dyn_sort in allowed_sort:
                            dyn_order = dyn_sort
                            if dyn_order in ("rating", "posted", "category"):
                                dyn_order = "gallery__" + dyn_order
                            elif dyn_order == "file_size":
                                dyn_order = "filesize"
                            elif dyn_order == "file_count":
                                dyn_order = "filecount"
                            if dyn_asc_desc == "desc":
                                results = results.order_by(F(dyn_order).desc(nulls_last=True), "-pk")
                            else:
                                results = results.order_by(F(dyn_order).asc(nulls_last=True), "pk")
                else:
                    results = results.filter(archive_groups=archive_group_instance)
                    if "group-order" in request_filters and request_filters["group-order"]:
                        results = results.order_by("archivegroupentry")
        except ArchiveGroup.DoesNotExist:
            pass

    if "non_public" in request_filters and request_filters["non_public"]:
        results = results.filter(public=False)

    if "public" in request_filters and request_filters["public"]:
        results = results.filter(public=True)

    results = results.select_related("gallery").defer(
        "details", "origin", "gallery__comment", "gallery__provider_metadata"
    )
    if session_filters.get("view") == "extended":
        results = results.prefetch_related("tags", "archivetag_set__tag")

    return results


def quick_search(request: HttpRequest, parameters: DataDict, display_parameters: DataDict) -> QuerySet[Archive]:
    """Quick search of archives."""
    # sort and filter results by parameters
    allowed_sort = archive_order_fields if request.user.is_authenticated else archive_public_order_fields
    order = "posted"
    if parameters.get("sort") in allowed_sort:
        order = parameters["sort"]
    if order == "rating":
        order = "gallery__" + order
    elif order == "posted":
        order = "gallery__" + order
    elif order == "category":
        order = "gallery__" + order

    if parameters["asc_desc"] == "desc":
        # order = '-' + order
        results: QuerySet[Archive] = Archive.objects.order_by(F(order).desc(nulls_last=True), "-pk")
    else:
        results = Archive.objects.order_by(F(order).asc(nulls_last=True), "pk")

    if not request.user.is_authenticated:
        results = results.filter(public=True)

    results = results.filter(binned=False)

    q_search = display_parameters["qsearch"]

    # URL search
    gallery_ids_providers = crawler_settings.provider_context.match_gallery_url(q_search, crawler_settings)

    if gallery_ids_providers:
        query = reduce(
            operator.or_, (Q(gallery__gid=gid, gallery__provider=provider) for gid, provider in gallery_ids_providers)
        )

        results_url: QuerySet[Archive] | None = results.filter(query)
    else:
        results_url = None

    # SHA1 search
    is_valid_sha1_string = valid_sha1_string(q_search)
    if is_valid_sha1_string:
        results_sha1 = results.filter(image__sha1=q_search)
    else:
        results_sha1 = None

    if not gallery_ids_providers and not is_valid_sha1_string:
        clean_up_qsearch = display_parameters["qsearch"].replace("	", " ")

        q_formatted = "%" + clean_up_qsearch.replace(" ", "%") + "%"
        results = results.filter(Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted))

    if gallery_ids_providers:
        results = results_url or Archive.objects.none()
    if is_valid_sha1_string:
        results = results_sha1 or Archive.objects.none()

    if "non_public" in display_parameters and display_parameters["non_public"]:
        results = results.filter(public=False)

    if "public" in display_parameters and display_parameters["public"]:
        results = results.filter(public=True)

    results = results.select_related("gallery").defer(
        "details", "origin", "gallery__comment", "gallery__provider_metadata"
    )
    if parameters.get("view") == "extended":
        results = results.prefetch_related("tags", "archivetag_set__tag")

    return results



def public_stats(request: HttpRequest) -> HttpResponse:
    """Display public galleries and archives stats."""
    if not crawler_settings.urls.enable_public_stats:
        if not request.user.is_staff:
            raise Http404("Page not found")
        else:
            return render_error(request, "Page disabled by settings (urls: enable_public_stats).")

    stats_dict = {
        "n_archives": Archive.objects.filter(public=True).count(),
        "n_galleries": Gallery.objects.filter(public=True).count(),
        "archive": Archive.objects.filter(public=True)
        .filter(filesize__gt=0)
        .aggregate(
            Avg("filesize"), Max("filesize"), Min("filesize"), Sum("filesize"), Avg("filecount"), Sum("filecount")
        ),
        "gallery": Gallery.objects.filter(public=True)
        .filter(filesize__gt=0)
        .aggregate(
            Avg("filesize"), Max("filesize"), Min("filesize"), Sum("filesize"), Avg("filecount"), Sum("filecount")
        ),
        "n_tags": Tag.objects.filter(archive_tags__public=True).distinct().count(),
        "top_10_tags": Tag.objects.filter(archive_tags__public=True)
        .distinct()
        .annotate(num_archive=Count("archive_tags"))
        .order_by("-num_archive")[:10],
        "top_10_artist_tags": Tag.objects.filter(scope="artist", archive_tags__public=True)
        .distinct()
        .annotate(num_archive=Count("archive_tags"))
        .order_by("-num_archive")[:10],
    }

    # Per category
    category_stats = (
        Gallery.objects.filter(public=True)
        .order_by("category")
        .values("category")
        .annotate(
            n_galleries=Count("id"),
            filesize__avg=Avg("filesize", filter=Q(filesize__gt=0)),
            filesize__max=Max("filesize", filter=Q(filesize__gt=0)),
            filesize__min=Min("filesize", filter=Q(filesize__gt=0)),
            filesize__sum=Sum("filesize", filter=Q(filesize__gt=0)),
            filecount__avg=Avg("filecount", filter=Q(filesize__gt=0)),
            filecount__sum=Sum("filecount", filter=Q(filesize__gt=0)),
        )
    )

    categories_dict = {
        row["category"]: {
            "n_galleries": row["n_galleries"],
            "gallery": {
                "filesize__avg": row["filesize__avg"],
                "filesize__max": row["filesize__max"],
                "filesize__min": row["filesize__min"],
                "filesize__sum": row["filesize__sum"],
                "filecount__avg": row["filecount__avg"],
                "filecount__sum": row["filecount__sum"],
            },
        }
        for row in category_stats
    }

    # Per language tag
    untranslated_stats = (
        Gallery.objects.filter(public=True)
        .exclude(tags__scope="language")
        .aggregate(
            n_galleries=Count("id", distinct=True),
            filesize__avg=Avg("filesize", filter=Q(filesize__gt=0)),
            filesize__max=Max("filesize", filter=Q(filesize__gt=0)),
            filesize__min=Min("filesize", filter=Q(filesize__gt=0)),
            filesize__sum=Sum("filesize", filter=Q(filesize__gt=0)),
            filecount__avg=Avg("filecount", filter=Q(filesize__gt=0)),
            filecount__sum=Sum("filecount", filter=Q(filesize__gt=0)),
        )
    )

    languages_dict = {
        "untranslated": {
            "n_galleries": untranslated_stats["n_galleries"],
            "gallery": {
                "filesize__avg": untranslated_stats["filesize__avg"],
                "filesize__max": untranslated_stats["filesize__max"],
                "filesize__min": untranslated_stats["filesize__min"],
                "filesize__sum": untranslated_stats["filesize__sum"],
                "filecount__avg": untranslated_stats["filecount__avg"],
                "filecount__sum": untranslated_stats["filecount__sum"],
            },
        }
    }

    language_stats = (
        Tag.objects.filter(scope="language")
        .exclude(name="translated")
        .order_by()
        .values("name")
        .annotate(
            n_galleries=Count("gallery", filter=Q(gallery__public=True), distinct=True),
            filesize__avg=Avg("gallery__filesize", filter=Q(gallery__public=True, gallery__filesize__gt=0)),
            filesize__max=Max("gallery__filesize", filter=Q(gallery__public=True, gallery__filesize__gt=0)),
            filesize__min=Min("gallery__filesize", filter=Q(gallery__public=True, gallery__filesize__gt=0)),
            filesize__sum=Sum("gallery__filesize", filter=Q(gallery__public=True, gallery__filesize__gt=0)),
            filecount__avg=Avg("gallery__filecount", filter=Q(gallery__public=True, gallery__filesize__gt=0)),
            filecount__sum=Sum("gallery__filecount", filter=Q(gallery__public=True, gallery__filesize__gt=0)),
            total_galleries=Count("gallery", distinct=True),
        )
        .order_by("-total_galleries", "name")
    )

    for row in language_stats:
        languages_dict[str(row["name"])] = {
            "n_galleries": row["n_galleries"],
            "gallery": {
                "filesize__avg": row["filesize__avg"],
                "filesize__max": row["filesize__max"],
                "filesize__min": row["filesize__min"],
                "filesize__sum": row["filesize__sum"],
                "filecount__avg": row["filecount__avg"],
                "filecount__sum": row["filecount__sum"],
            },
        }

    d = {"stats": stats_dict, "gallery_categories": categories_dict, "gallery_languages": languages_dict}

    return render(request, "viewer/public_stats.html", d)


def filter_archives_simple(
    params: dict[str, Any], authenticated=False, show_binned=False, max_tags: int | None = None
) -> ArchiveQuerySet:
    """Filter results through parameters
    and return a result list.
    """
    params = {k: "" for k in archive_filter_keys} | dict(params)
    if "sort_by" in params and params["sort_by"]:
        if authenticated:
            to_use_order_fields = archive_sort_by_fields
        else:
            to_use_order_fields = archive_public_sort_by_fields
        try:
            sort_objs = json.loads(params["sort_by"])
        except ValueError:
            sort_objs = [{"id": "posted", "desc": True}]
        order_arguments = [
            (
                F(x["id"].replace(".", "__")).desc(nulls_last=True)
                if x["desc"]
                else F(x["id"].replace(".", "__")).asc(nulls_last=True)
            )
            for x in sort_objs
            if x["id"] in to_use_order_fields
        ]
        if order_arguments:
            results: ArchiveQuerySet = Archive.objects.order_by(*order_arguments, "-pk")
        else:
            results = Archive.objects.order_by(F("gallery__posted").desc(nulls_last=True), "-pk")
    else:
        if authenticated:
            to_use_order_fields = archive_order_fields
        else:
            to_use_order_fields = archive_public_order_fields
        # sort and filter results by parameters
        order = "posted"
        if params.get("sort") and params["sort"] in to_use_order_fields:
            order = params["sort"]
        if order == "rating":
            order = "gallery__" + order
        elif order == "posted":
            order = "gallery__" + order
        elif order == "category":
            order = "gallery__" + order

        if params.get("asc_desc") == "desc":
            # order = '-' + order
            order_argument = F(order).desc(nulls_last=True)
        else:
            order_argument = F(order).asc(nulls_last=True)

        results = Archive.objects.order_by(order_argument, "-pk" if params.get("asc_desc") == "desc" else "pk")

    if authenticated and "gallery__status" in params and params["gallery__status"] and params["gallery__status"] != "0":
        results = results.filter(gallery__status=params["gallery__status"])

    if params["title"]:
        q_formatted = "%" + params["title"].replace(" ", "%") + "%"
        results = results.filter(Q(title__ss=q_formatted) | Q(title_jpn__ss=q_formatted))
    if params["filename"]:
        results = results.filter(zipped__icontains=params["filename"])
    if params["rating_from"]:
        results = results.filter(gallery__rating__gte=float(params["rating_from"]))
    if params["rating_to"]:
        results = results.filter(gallery__rating__lte=float(params["rating_to"]))
    if params["filecount_from"]:
        results = results.filter(filecount__gte=int(float(params["filecount_from"])))
    if params["filecount_to"]:
        results = results.filter(filecount__lte=int(float(params["filecount_to"])))
    if params["filesize_from"]:
        results = results.filter(filesize__gte=int(float(params["filesize_from"])))
    if params["filesize_to"]:
        results = results.filter(filesize__lte=int(float(params["filesize_to"])))
    if params["posted_from"]:
        results = results.filter(gallery__posted__gte=params["posted_from"])
    if params["posted_to"]:
        results = results.filter(gallery__posted__lte=params["posted_to"])

    if authenticated:

        if "extracted" in params and params["extracted"]:
            results = results.filter(extracted=True)
        if "created_from" in params and params["created_from"]:
            results = results.filter(create_date__gte=params["created_from"])
        if "created_to" in params and params["created_to"]:
            results = results.filter(create_date__lte=params["created_to"])
        if "extra_files" in params and params["extra_files"]:
            results = results.filter(
                Exists(
                    ArchiveFileEntry.objects.filter(
                        archive=OuterRef("pk"), file_name__icontains=params["extra_files"]
                    )
                )
            )

    if params["match_type"]:
        results = results.filter(match_type__icontains=params["match_type"])
    if params["source_type"]:
        if "," in params["source_type"]:
            source_types = params["source_type"].split(",")
            for source_type in source_types:
                source_type = source_type.strip()
                if source_type.startswith("-"):
                    results = results.exclude(source_type__icontains=source_type[1:])
                else:
                    results = results.filter(source_type__icontains=source_type)
        else:
            if params["source_type"].startswith("-"):
                results = results.exclude(source_type__icontains=params["source_type"][1:])
            else:
                results = results.filter(source_type__icontains=params["source_type"])
    if params["reason"]:
        if "," in params["reason"]:
            reasons = params["reason"].split(",")
            for reason in reasons:
                reason = reason.strip()
                if reason.startswith("-"):
                    results = results.exclude(reason__icontains=reason[1:])
                else:
                    results = results.filter(reason__icontains=reason)
        else:
            if params["reason"].startswith("-"):
                results = results.exclude(reason__icontains=params["reason"][1:])
            else:
                results = results.filter(reason__icontains=params["reason"])
    if params["uploader"]:
        results = results.filter(gallery__uploader__icontains=params["uploader"])
    if params["category"]:
        results = results.filter(gallery__category__icontains=params["category"])
    if params["provider"]:
        results = results.filter(gallery__provider__icontains=params["provider"])

    if params["tags"]:
        results = apply_tag_filters(
            results,
            params["tags"],
            through_model=ArchiveTag,
            fk_field="archive_id",
            max_tags=max_tags,
        )

    if "non_public" in params and params["non_public"]:
        results = results.filter(public=False)

    if "public" in params and params["public"]:
        results = results.filter(public=True)

    if "hidden" in params and params["hidden"]:
        results = results.filter(gallery__hidden=True)

    if "expunged" in params and params["expunged"]:
        results = results.filter(gallery__expunged=True)

    if not show_binned:
        results = results.filter(binned=False)

    if "view" in params:
        results = results.select_related("gallery").prefetch_related("tags").defer(
            "gallery__comment", "gallery__provider_metadata"
        )

    return results



def filter_wanted_galleries_simple(params: dict[str, Any], max_tags: int | None = None) -> QuerySet[WantedGallery]:
    """Filter results through parameters
    and return results list.
    """
    # sort and filter results by parameters
    order = "release_date"
    if "sort" in params and params["sort"] and params["sort"] in wanted_gallery_order_fields:
        order = params["sort"]
    if "asc_desc" in params and params["asc_desc"] == "desc":
        order = "-" + order

    results: QuerySet[WantedGallery] = WantedGallery.objects.order_by(order)

    if params["title"]:
        q_formatted = "%" + params["title"].replace(" ", "%") + "%"
        results = results.filter(
            Q(title__ss=q_formatted)
            | Q(title_jpn__ss=q_formatted)
            | Q(search_title__ss=q_formatted)
            | Q(unwanted_title__ss=q_formatted)
        )
    if params["wanted_page_count_lower"]:
        results = results.filter(wanted_page_count_lower=int(params["wanted_page_count_lower"]))
    if params["wanted_page_count_upper"]:
        results = results.filter(wanted_page_count_upper=int(params["wanted_page_count_upper"]))
    if params["provider"]:
        results = results.filter(wanted_providers__slug=params["provider"]).distinct()
    if params["not_used"]:
        results = results.filter(Q(archive__isnull=True))
    if params["wanted-should-search"]:
        results = results.filter(should_search=True)
    if params["restricted-to-links"]:
        results = results.filter(restricted_to_links=True)
    if params["wanted-should-search-not"]:
        results = results.filter(should_search=False)
    if params["book_type"]:
        results = results.filter(book_type=params["book_type"])
    if params["publisher"]:
        results = results.filter(publisher=params["publisher"])
    if params["reason"]:
        results = results.filter(reason=params["reason"])
    if params["wanted-found"]:
        results = results.filter(found=True)
    if params["wanted-not-found"]:
        results = results.filter(found=False)
    if params["wanted-no-found-galleries"]:
        results = results.annotate(founds=Count("found_galleries")).filter(founds=0)
    if params["with-possible-matches"]:
        results = results.annotate(num_possible=Count("possible_matches")).filter(num_possible__gt=0)
    if params["mention-source"]:
        results = results.filter(mentions__source=params["mention-source"]).distinct()

    if params["tags"]:
        results = apply_tag_filters(
            results,
            params["tags"],
            through_models=(
                (WantedGallery.wanted_tags.through, "wantedgallery_id"),
                (WantedGallery.unwanted_tags.through, "wantedgallery_id"),
            ),
            max_tags=max_tags,
        )

    return results



