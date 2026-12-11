"""Bookmark commands: the authenticated user's own bookmarked pages and page ranges of archives.

``GET ?bookmarks[&archive=<id>&q=<text>&page=&limit=]``, ``POST ?bookmark``, ``PUT ?bookmark=<id>`` and
``DELETE ?bookmark=<id>``. Every query is limited to the requesting user: someone else's bookmark is "not found".
"""

from django.contrib.auth.models import AnonymousUser, User
from django.core.paginator import EmptyPage, Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.http.request import QueryDict

from viewer.models import Archive, ArchiveBookmark
from viewer.services.bookmarks import BookmarkError, bookmarks_for_listing, clean_bookmark_fields, serialize_bookmark
from viewer.views.api.auth import require_user
from viewer.views.api.common import _get_int
from viewer.views.api.errors import ApiError, json_response


def _owner(user: User | AnonymousUser | None) -> User:
    # The dispatcher only runs write commands for authenticated callers.
    if not isinstance(user, User):
        raise ApiError.not_authenticated()
    return user


def _bookmark_id(data: QueryDict) -> int:
    try:
        return _get_int(data, "bookmark")
    except (ValueError, TypeError):
        raise ApiError.not_found("Bookmark does not exist.") from None


def _get_own_bookmark(request: HttpRequest, user: User, bookmark_id: int) -> ArchiveBookmark:
    try:
        return bookmarks_for_listing(ArchiveBookmark.objects.filter(user=user)).get(pk=bookmark_id)
    except ArchiveBookmark.DoesNotExist:
        raise ApiError.not_found("Bookmark does not exist.") from None


def handle_get_bookmarks(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    """The user's bookmarks, most recently changed first; for one ``archive``, in page order."""
    user = require_user(request)
    bookmarks = ArchiveBookmark.objects.filter(user=user)
    if data.get("archive"):
        try:
            archive_id = _get_int(data, "archive")
        except ValueError:
            raise ApiError.bad_request("archive must be an integer.") from None
        bookmarks = bookmarks.filter(archive_id=archive_id).order_by("start_position", "end_position", "pk")
    else:
        bookmarks = bookmarks.order_by("-last_modified", "-pk")
    query = (data.get("q") or "").strip()
    if query:
        bookmarks = bookmarks.filter(
            Q(title__icontains=query)
            | Q(notes__icontains=query)
            | Q(archive__title__icontains=query)
            | Q(archive__title_jpn__icontains=query)
        )

    try:
        per_page = min(100, max(1, int(data.get("limit", "48"))))
    except ValueError:
        per_page = 48
    try:
        page_number = int(data.get("page", "1"))
    except ValueError:
        page_number = 1
    paginator = Paginator(bookmarks_for_listing(bookmarks), per_page)
    try:
        page = paginator.page(page_number)
    except EmptyPage:
        page = paginator.page(paginator.num_pages)

    return json_response(
        {
            "objects": [serialize_bookmark(bookmark, request) for bookmark in page],
            "has_previous": page.has_previous(),
            "has_next": page.has_next(),
            "num_pages": paginator.num_pages,
            "count": paginator.count,
            "number": page.number,
        }
    )


def handle_post_bookmark(
    request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None
) -> HttpResponse:
    owner = _owner(user)
    archive_id = body.get("archive")
    if isinstance(archive_id, bool) or not isinstance(archive_id, int):
        raise ApiError.bad_request("archive must be an archive ID.")
    try:
        archive = Archive.objects.get(pk=archive_id)
    except Archive.DoesNotExist:
        raise ApiError.not_found("Archive does not exist.") from None
    try:
        fields = clean_bookmark_fields(body, archive)
    except BookmarkError as e:
        raise ApiError.bad_request(str(e)) from None
    bookmark = ArchiveBookmark.objects.create(user=owner, archive=archive, **fields)
    return json_response(serialize_bookmark(_get_own_bookmark(request, owner, bookmark.pk), request))


def handle_put_bookmark(
    request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None
) -> HttpResponse:
    owner = _owner(user)
    bookmark_id = _bookmark_id(data)
    with transaction.atomic():
        try:
            bookmark = (
                ArchiveBookmark.objects.select_for_update(of=("self",))
                .select_related("archive")
                .get(pk=bookmark_id, user=owner)
            )
        except ArchiveBookmark.DoesNotExist:
            raise ApiError.not_found("Bookmark does not exist.") from None
        try:
            fields = clean_bookmark_fields(body, bookmark.archive, current=bookmark)
        except BookmarkError as e:
            raise ApiError.bad_request(str(e)) from None
        if fields:
            for name, value in fields.items():
                setattr(bookmark, name, value)
            bookmark.save(update_fields=[*fields, "last_modified"])
    return json_response(serialize_bookmark(_get_own_bookmark(request, owner, bookmark.pk), request))


def handle_delete_bookmark(
    request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None
) -> HttpResponse:
    owner = _owner(user)
    bookmark_id = _bookmark_id(data)
    deleted, _ = ArchiveBookmark.objects.filter(pk=bookmark_id, user=owner).delete()
    if not deleted:
        raise ApiError.not_found("Bookmark does not exist.")
    return json_response({"result": "success", "id": bookmark_id})
