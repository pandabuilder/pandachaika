from collections.abc import Iterable
from datetime import datetime
from typing import Any

from django.contrib.syndication.views import Feed
from django.core.paginator import Paginator
from django.db.models import F, QuerySet
from django.http import HttpRequest

from viewer.models import Archive, SavedFilterPreset, UserArchivePrefs
from viewer.services.archive_selection import apply_relative_date_filters
from viewer.services.filter_presets import get_usable_preset, merge_preset_into_querydict
from viewer.views.head import archive_filter_keys, filter_archives_simple


class LatestArchivesFeed(Feed):
    link = "/"
    description = "Latest added archives to the Backup."

    def get_object(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpRequest:
        return request

    def title(self, request: HttpRequest) -> str:
        preset = get_usable_preset(
            request.GET.get("preset"),
            request.user,
            SavedFilterPreset.Target.ARCHIVE,
            allow_public_for_anonymous=True,
        )
        if preset is not None:
            return f"Latest submitted archives — {preset.name}"
        return "Latest submitted archives"

    def items(self, request: HttpRequest) -> Iterable[Archive]:
        active_preset = get_usable_preset(
            request.GET.get("preset"),
            request.user,
            SavedFilterPreset.Target.ARCHIVE,
            allow_public_for_anonymous=True,
        )
        args = merge_preset_into_querydict(request.GET, active_preset) if active_preset else request.GET.copy()

        params: dict[str, Any] = {
            "sort": "create_date",
            "asc_desc": "desc",
        }

        for k, v in args.items():
            if isinstance(v, str):
                params[k] = v

        for k in archive_filter_keys:
            if k not in params:
                params[k] = ""

        authenticated = request.user.is_authenticated
        results: QuerySet[Archive] = filter_archives_simple(params, authenticated=authenticated)

        relative_params = {
            "posted_within_days": params.get("posted_within_days", ""),
            "posted_older_than_days": params.get("posted_older_than_days", ""),
        }
        if authenticated:
            relative_params["created_within_days"] = params.get("created_within_days", "")
            relative_params["created_older_than_days"] = params.get("created_older_than_days", "")
        if any(relative_params.values()):
            results = apply_relative_date_filters(results, relative_params)

        if authenticated and params.get("only_favorites") and isinstance(request.user.id, int):
            user_arch_ids = UserArchivePrefs.objects.filter(user=request.user.id, favorite_group__gt=0).values_list(
                "archive"
            )
            results = results.filter(id__in=user_arch_ids)

        if not authenticated:
            results = results.filter(public=True).order_by(F("public_date").desc(nulls_last=True))

        results = results.prefetch_related("tags")

        try:
            page = int(request.GET.get("page", "1"))
        except ValueError:
            page = 1

        if page <= 1:
            return results[:50]

        offset = (page - 1) * 50
        archives = list(results[offset : offset + 50])
        if not archives:
            paginator = Paginator(results, 50)
            return paginator.page(paginator.num_pages)

        return archives

    def item_title(self, item: Archive) -> str:
        return item.title or item.title_jpn or ""

    def item_description(self, item: Archive) -> str:
        return item.tags_str()

    def item_pubdate(self, item: Archive) -> datetime | None:
        return item.public_date
