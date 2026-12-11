"""Archive bookmarks: a user's own page, or range of pages, of an archive, with a title and notes.

Used by the image viewer through the JSON API (``bookmarks``/``bookmark`` commands), and by the ``only_favorites``
filters: an archive a user bookmarked counts as one of their favorites.
"""

import typing
from typing import Any

from django.core.files.storage import default_storage
from django.db.models import OuterRef, Q, QuerySet, Subquery
from django.http import HttpRequest
from django.urls import reverse

from core.base.utilities import timestamp_or_zero
from viewer.models import Archive, ArchiveBookmark, Image, UserArchivePrefs

NOTES_MAX_LENGTH = 10000


class BookmarkError(ValueError):
    """A bookmark field is missing or invalid; the message is meant for the API caller."""


def filter_favorite_archives(
    archives: "QuerySet[Archive]", user_id: int, favorite_group: int | None = None
) -> "QuerySet[Archive]":
    """Keep the archives ``user_id`` marked as favorite (any group, or exactly ``favorite_group``), plus the ones
    they bookmarked (unless asking for group 0, the "not a favorite" group).

    Users without bookmarks get the same query as before bookmarks existed: the bookmark subquery is only added
    after a cheap indexed check that they have any.
    """
    prefs = UserArchivePrefs.objects.filter(user_id=user_id)
    if favorite_group is None:
        prefs = prefs.filter(favorite_group__gt=0)
    else:
        prefs = prefs.filter(favorite_group=favorite_group)
    favorites = Q(pk__in=prefs.values("archive"))
    if favorite_group is None or favorite_group > 0:
        bookmarks = ArchiveBookmark.objects.filter(user_id=user_id)
        if bookmarks.exists():
            favorites |= Q(pk__in=bookmarks.values("archive"))
    return archives.filter(favorites)


def archive_page_count(archive: Archive) -> int:
    """Number of pages a bookmark can point at: the archive's Image rows, or its file count when it has none."""
    return archive.image_set.count() or archive.filecount or 0


def _position(value: Any, field: str) -> int:
    # bool is an int subclass; true/false are not positions.
    if isinstance(value, bool) or not isinstance(value, int):
        raise BookmarkError(f"{field} must be an integer.")
    if value < 1:
        raise BookmarkError(f"{field} must be 1 or higher.")
    return value


def _text(value: Any, field: str, max_length: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise BookmarkError(f"{field} must be a string.")
    value = value.strip()
    if len(value) > max_length:
        raise BookmarkError(f"{field} can be at most {max_length} characters long.")
    return value


def clean_bookmark_fields(
    body: dict[str, Any], archive: Archive, current: ArchiveBookmark | None = None
) -> dict[str, typing.Any]:
    """The bookmark fields to set from a request body, validated against the archive's pages.

    Creating (``current`` is None) needs ``start_position``; ``end_position`` defaults to it, for a single page.
    Updating only changes the fields present in the body, and the resulting range must still be valid.
    """
    fields: dict[str, Any] = {}
    if "start_position" in body:
        fields["start_position"] = _position(body["start_position"], "start_position")
    elif current is None:
        raise BookmarkError("start_position is required.")
    if "end_position" in body and body["end_position"] is not None:
        fields["end_position"] = _position(body["end_position"], "end_position")
    elif current is None:
        fields["end_position"] = fields["start_position"]
    if "title" in body:
        fields["title"] = _text(body["title"], "title", ArchiveBookmark.TITLE_MAX_LENGTH)
    if "notes" in body:
        fields["notes"] = _text(body["notes"], "notes", NOTES_MAX_LENGTH)

    start = fields.get("start_position", current.start_position if current else 0)
    end = fields.get("end_position", current.end_position if current else 0)
    if end < start:
        raise BookmarkError("end_position can't be before start_position.")
    if "start_position" in fields or "end_position" in fields:
        page_count = archive_page_count(archive)
        if end > page_count:
            raise BookmarkError(f"The archive has {page_count} pages.")
    return fields


def bookmarks_for_listing(bookmarks: "QuerySet[ArchiveBookmark]") -> "QuerySet[ArchiveBookmark]":
    """``bookmarks`` with what ``serialize_bookmark`` reads: the archive and the start page's thumbnail."""
    start_image = Image.objects.filter(
        archive=OuterRef("archive"), position=OuterRef("start_position"), extracted=True
    ).exclude(thumbnail="")
    return bookmarks.select_related("archive").annotate(
        start_thumbnail=Subquery(start_image.values("thumbnail")[:1]),
    )


def serialize_bookmark(bookmark: ArchiveBookmark, request: HttpRequest) -> dict[str, Any]:
    """A bookmark as the API returns it. ``thumbnail`` is the start page's when the archive is extracted, otherwise
    the archive's own."""
    archive = bookmark.archive
    archive_thumbnail = request.build_absolute_uri(archive.thumbnail.url) if archive.thumbnail else None
    start_thumbnail_name = getattr(bookmark, "start_thumbnail", None)
    thumbnail: str | None
    if start_thumbnail_name:
        thumbnail = request.build_absolute_uri(default_storage.url(start_thumbnail_name))
    else:
        thumbnail = archive_thumbnail
    return {
        "id": bookmark.pk,
        "archive": {
            "id": archive.pk,
            "title": archive.best_title,
            "extracted": archive.extracted,
            "image": archive_thumbnail,
            "url": request.build_absolute_uri(reverse("viewer:archive", args=(archive.pk,))),
        },
        "start_position": bookmark.start_position,
        "end_position": bookmark.end_position,
        "title": bookmark.title,
        "notes": bookmark.notes,
        "thumbnail": thumbnail,
        "create_date": int(timestamp_or_zero(bookmark.create_date)),
        "last_modified": int(timestamp_or_zero(bookmark.last_modified)),
    }
