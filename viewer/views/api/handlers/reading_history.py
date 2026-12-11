"""Reading history commands: what the authenticated user read in the image viewer.

``POST ?reading-progress`` (the viewer sends the pages viewed), ``GET ?reading-history[&archive=<id>&q=<text>&page=&limit=]``,
``GET ?reading-stats=<archive id>`` and ``DELETE ?reading-history[&archive=<id>]``. Everything is limited to the
requesting user. Recording needs ``reading_history.enable`` and the user's own profile option; reading and deleting
what was recorded don't.
"""

from django.contrib.auth.models import AnonymousUser, User
from django.core.paginator import EmptyPage, Paginator
from django.http import HttpRequest, HttpResponse
from django.http.request import QueryDict
from django.utils import timezone

from viewer.models import Archive, ArchiveReadSession
from viewer.services.reading_history import (
    ReadingHistoryError,
    archive_reading_stats,
    clean_views,
    clear_history,
    instance_enabled,
    record_views,
    search_sessions,
    serialize_session,
    sessions_for_listing,
    tracking_enabled,
)
from viewer.views.api.auth import require_user
from viewer.views.api.common import _get_int
from viewer.views.api.errors import ApiError, json_response


def _owner(user: User | AnonymousUser | None) -> User:
    # The dispatcher only runs write commands for authenticated callers.
    if not isinstance(user, User):
        raise ApiError.not_authenticated()
    return user


def _optional_archive_id(data: QueryDict) -> int | None:
    if not data.get("archive"):
        return None
    try:
        return _get_int(data, "archive")
    except ValueError:
        raise ApiError.bad_request("archive must be an integer.") from None


def _require_instance_enabled() -> None:
    if not instance_enabled():
        raise ApiError.forbidden("Reading history is disabled on this site.", code="reading_history_disabled")


def handle_post_reading_progress(
    request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None
) -> HttpResponse:
    """Record pages viewed in the image viewer. 403 ``reading_history_disabled`` when the site or the user has it
    off: the viewer stops sending then."""
    owner = _owner(user)
    if not tracking_enabled(owner):
        raise ApiError.forbidden("Reading history is disabled.", code="reading_history_disabled")
    archive_id = body.get("archive")
    if isinstance(archive_id, bool) or not isinstance(archive_id, int):
        raise ApiError.bad_request("archive must be an archive ID.")
    try:
        archive = Archive.objects.get(pk=archive_id)
    except Archive.DoesNotExist:
        raise ApiError.not_found("Archive does not exist.") from None
    now = timezone.now()
    try:
        views = clean_views(body, archive, now)
    except ReadingHistoryError as e:
        raise ApiError.bad_request(str(e)) from None
    session = record_views(owner, archive, views, now)
    return json_response(
        {
            "result": "success",
            "session": session.pk if session else None,
            "recorded": session is not None,
        }
    )


def handle_get_reading_history(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    """The user's reading sessions, most recent first."""
    _require_instance_enabled()
    user = require_user(request)
    sessions = ArchiveReadSession.objects.filter(user=user).order_by("-last_activity", "-pk")
    archive_id = _optional_archive_id(data)
    if archive_id is not None:
        sessions = sessions.filter(archive_id=archive_id)
    text = (data.get("q") or "").strip()
    if text:
        sessions = search_sessions(sessions, text)
    include_pages = data.get("include_pages", "").lower() in ("1", "true", "yes")
    if not include_pages:
        sessions = sessions.defer("pages")

    try:
        per_page = min(100, max(1, int(data.get("limit", "48"))))
    except ValueError:
        per_page = 48
    try:
        page_number = int(data.get("page", "1"))
    except ValueError:
        page_number = 1
    paginator = Paginator(sessions_for_listing(sessions), per_page)
    try:
        page = paginator.page(page_number)
    except EmptyPage:
        page = paginator.page(paginator.num_pages)

    return json_response(
        {
            "objects": [serialize_session(session, request, include_pages) for session in page],
            "has_previous": page.has_previous(),
            "has_next": page.has_next(),
            "num_pages": paginator.num_pages,
            "count": paginator.count,
            "number": page.number,
        }
    )


def handle_get_reading_stats(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    """The user's history of one archive: totals, and the views and time of each page."""
    _require_instance_enabled()
    user = require_user(request)
    try:
        archive = Archive.objects.get(pk=_get_int(data, "reading-stats"))
    except (ValueError, TypeError, Archive.DoesNotExist):
        raise ApiError.not_found("Archive does not exist.") from None
    return json_response(archive_reading_stats(user, archive))


def handle_delete_reading_history(
    request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None
) -> HttpResponse:
    """Delete the user's reading history, all of it or one ``archive``'s. Works with the site setting off too."""
    owner = _owner(user)
    deleted_sessions, deleted_pages = clear_history(owner, _optional_archive_id(data))
    return json_response({"result": "success", "deleted_sessions": deleted_sessions, "deleted_pages": deleted_pages})
