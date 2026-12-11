"""Reading history recorded by the image viewer: reading sessions and per page totals (see
``viewer.models.reading_history``).

The viewer measures how long pages are on screen and sends the views in batches (``POST ?reading-progress``). A view
gives the time since it started (``ago_ms``) instead of a date, so the browser's clock doesn't matter.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.core.files.storage import default_storage
from django.db.models import Count, Max, Min, OuterRef, Q, QuerySet, Subquery, Sum
from django.http import HttpRequest
from django.urls import reverse

from core.base.utilities import timestamp_or_zero
from viewer.models import Archive, ArchivePageStat, ArchiveReadSession, Image, Profile
from viewer.services.bookmarks import archive_page_count

# Views in one request: the viewer sends them every ~30 seconds, so this is far more than it needs.
MAX_VIEWS_PER_REQUEST = 500
# Pages shown together in one view (double page mode).
MAX_POSITIONS_PER_VIEW = 2
# Views older than this are refused: a viewer that couldn't send them for a day isn't worth trusting.
MAX_VIEW_AGE_MS = 24 * 60 * 60 * 1000


class ReadingHistoryError(ValueError):
    """The request body is invalid; the message is meant for the API caller."""


@dataclass(frozen=True)
class PageView:
    positions: tuple[int, ...]
    started: datetime
    duration_ms: int

    @property
    def ended(self) -> datetime:
        return self.started + timedelta(milliseconds=self.duration_ms)


def reading_history_settings() -> Any:
    return settings.CRAWLER_SETTINGS.reading_history


def instance_enabled() -> bool:
    return bool(reading_history_settings().enable)


def user_enabled(user: User) -> bool:
    """Whether ``user`` turned on their reading history (regardless of the instance setting)."""
    return Profile.objects.filter(user=user, track_reading_history=True).exists()


def tracking_enabled(user: User) -> bool:
    """Whether the image viewer records what ``user`` reads."""
    return instance_enabled() and user_enabled(user)


def tracking_info(user: User) -> dict[str, Any]:
    """What the image viewer needs to know to record views (part of ``GET ?me``)."""
    cfg = reading_history_settings()
    available = bool(cfg.enable)
    return {
        "available": available,
        "enabled": available and user_enabled(user),
        "min_view_ms": int(cfg.min_view_seconds * 1000),
        "max_view_ms": int(cfg.max_view_seconds * 1000),
    }


def _int(value: Any, field: str, minimum: int, maximum: int | None = None) -> int:
    # bool is an int subclass; true/false are not numbers here.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReadingHistoryError(f"{field} must be an integer.")
    if value < minimum or (maximum is not None and value > maximum):
        limits = f"between {minimum} and {maximum}" if maximum is not None else f"{minimum} or higher"
        raise ReadingHistoryError(f"{field} must be {limits}.")
    return value


def clean_views(body: dict[str, Any], archive: Archive, now: datetime) -> list[PageView]:
    """The views of a ``reading-progress`` body, oldest first, validated against the archive's pages."""
    raw_views = body.get("views")
    if not isinstance(raw_views, list):
        raise ReadingHistoryError("views must be a list.")
    if len(raw_views) > MAX_VIEWS_PER_REQUEST:
        raise ReadingHistoryError(f"Send at most {MAX_VIEWS_PER_REQUEST} views per request.")
    page_count = archive_page_count(archive)
    views: list[PageView] = []
    for index, raw in enumerate(raw_views):
        field = f"views[{index}]"
        if not isinstance(raw, dict):
            raise ReadingHistoryError(f"{field} must be an object.")
        positions = raw.get("positions")
        if not isinstance(positions, list) or not 1 <= len(positions) <= MAX_POSITIONS_PER_VIEW:
            raise ReadingHistoryError(f"{field}.positions must be a list of 1 to {MAX_POSITIONS_PER_VIEW} pages.")
        cleaned = tuple(_int(p, f"{field}.positions", 1, page_count) for p in positions)
        if len(set(cleaned)) != len(cleaned):
            raise ReadingHistoryError(f"{field}.positions can't repeat a page.")
        ago_ms = _int(raw.get("ago_ms"), f"{field}.ago_ms", 0, MAX_VIEW_AGE_MS)
        duration_ms = _int(raw.get("duration_ms"), f"{field}.duration_ms", 0)
        views.append(PageView(cleaned, now - timedelta(milliseconds=ago_ms), duration_ms))
    views.sort(key=lambda view: view.started)
    return views


def _counted_views(views: list[PageView]) -> list[PageView]:
    """The views long enough to count, each capped at ``max_view_seconds``."""
    cfg = reading_history_settings()
    min_ms = cfg.min_view_seconds * 1000
    max_ms = int(cfg.max_view_seconds * 1000)
    return [
        PageView(view.positions, view.started, min(view.duration_ms, max_ms))
        for view in views
        if view.duration_ms >= min_ms
    ]


def _offset_ms(moment: datetime, start: datetime) -> int:
    return round((moment - start).total_seconds() * 1000)


def record_views(user: User, archive: Archive, views: list[PageView], now: datetime) -> ArchiveReadSession | None:
    """Add ``views`` (oldest first) to the user's session of the archive, continuing the latest one unless
    ``session_gap_minutes`` passed since it, and to the page totals. Returns the session, or None when no view was
    long enough to count."""
    counted = _counted_views(views)
    if not counted:
        return None
    cfg = reading_history_settings()
    gap = timedelta(minutes=cfg.session_gap_minutes)
    first_start = counted[0].started
    last_end = min(max(view.ended for view in counted), now)
    latest = counted[-1]

    with transaction.atomic():
        session = (
            ArchiveReadSession.objects.select_for_update()
            .filter(user=user, archive=archive, last_activity__gte=first_start - gap)
            .order_by("-last_activity")
            .first()
        )
        if session is None:
            session = ArchiveReadSession(
                user=user,
                archive=archive,
                started=first_start,
                last_activity=last_end,
                last_position=min(latest.positions),
                max_position=0,
                pages=[],
            )
        else:
            if first_start < session.started:
                # Views that started before the session (a batch that arrived late): the offsets are relative to
                # the start, so the earlier ones move.
                shift = _offset_ms(session.started, first_start)
                session.pages = [[entry[0] + shift, *entry[1:]] for entry in session.pages]
                session.started = first_start
            if latest.ended >= session.last_activity:
                session.last_position = min(latest.positions)
            session.last_activity = max(session.last_activity, last_end)

        room = max(cfg.max_session_views - len(session.pages), 0)
        new_entries = [
            [_offset_ms(view.started, session.started), view.duration_ms, *view.positions] for view in counted[:room]
        ]
        if new_entries:
            pages = session.pages + new_entries
            if session.pages and new_entries[0][0] < session.pages[-1][0]:
                pages.sort(key=lambda entry: entry[0])
            session.pages = pages
        session.max_position = max(session.max_position, *(max(view.positions) for view in counted))
        session.active_ms += sum(view.duration_ms for view in counted)
        session.views += len(counted)
        session.save()

        _add_page_totals(user, archive, counted)
    return session


def _add_page_totals(user: User, archive: Archive, views: list[PageView]) -> None:
    totals: dict[int, list[Any]] = {}
    for view in views:
        for position in view.positions:
            count, dwell, last = totals.get(position, (0, 0, view.ended))
            totals[position] = [count + 1, dwell + view.duration_ms, max(last, view.ended)]
    table = connection.ops.quote_name(ArchivePageStat._meta.db_table)
    rows = ", ".join(["(%s, %s, %s, %s, %s, %s)"] * len(totals))
    params: list[Any] = []
    for position, (count, dwell, last) in sorted(totals.items()):
        params.extend([user.pk, archive.pk, position, count, dwell, last])
    # Adds to the existing totals, which bulk_create(update_conflicts=True) can't do: it only replaces them.
    sql = (
        f"INSERT INTO {table} (user_id, archive_id, position, view_count, dwell_ms, last_viewed) VALUES {rows} "
        f"ON CONFLICT (user_id, archive_id, position) DO UPDATE SET "
        f"view_count = {table}.view_count + EXCLUDED.view_count, "
        f"dwell_ms = {table}.dwell_ms + EXCLUDED.dwell_ms, "
        f"last_viewed = GREATEST({table}.last_viewed, EXCLUDED.last_viewed)"
    )
    with connection.cursor() as cursor:
        cursor.execute(sql, params)


def last_read(user: User, archive_id: int) -> ArchiveReadSession | None:
    """The user's latest session of the archive (where to resume)."""
    return (
        ArchiveReadSession.objects.filter(user=user, archive_id=archive_id)
        .order_by("-last_activity")
        .only("last_position", "last_activity")
        .first()
    )


def clear_history(user: User, archive_id: int | None = None) -> tuple[int, int]:
    """Delete the user's sessions and page totals (of one archive, or all). Returns how many of each."""
    sessions = ArchiveReadSession.objects.filter(user=user)
    pages = ArchivePageStat.objects.filter(user=user)
    if archive_id is not None:
        sessions = sessions.filter(archive_id=archive_id)
        pages = pages.filter(archive_id=archive_id)
    with transaction.atomic():
        deleted_sessions, _ = sessions.delete()
        deleted_pages, _ = pages.delete()
    return deleted_sessions, deleted_pages


def history_summary(user: User) -> dict[str, Any]:
    """Totals of the user's history, for their profile page."""
    totals = ArchiveReadSession.objects.filter(user=user).aggregate(
        sessions=Count("pk"),
        archives=Count("archive", distinct=True),
        active_ms=Sum("active_ms"),
        last=Max("last_activity"),
    )
    return {
        "sessions": totals["sessions"],
        "archives": totals["archives"],
        "hours": round((totals["active_ms"] or 0) / 3_600_000, 1),
        "last": totals["last"],
        "pages": ArchivePageStat.objects.filter(user=user).count(),
    }


def archive_reading_stats(user: User, archive: Archive) -> dict[str, Any]:
    """The user's history of one archive: session totals and every page they viewed, in page order."""
    totals = ArchiveReadSession.objects.filter(user=user, archive=archive).aggregate(
        sessions=Count("pk"),
        active_ms=Sum("active_ms"),
        first=Min("started"),
        last=Max("last_activity"),
    )
    latest = last_read(user, archive.pk)
    return {
        "archive": archive.pk,
        "sessions": totals["sessions"],
        "active_ms": totals["active_ms"] or 0,
        "first_read": int(timestamp_or_zero(totals["first"])) if totals["first"] else None,
        "last_read": int(timestamp_or_zero(totals["last"])) if totals["last"] else None,
        "last_position": latest.last_position if latest else None,
        "pages": [
            {
                "position": stat.position,
                "view_count": stat.view_count,
                "dwell_ms": stat.dwell_ms,
                "last_viewed": int(timestamp_or_zero(stat.last_viewed)),
            }
            for stat in ArchivePageStat.objects.filter(user=user, archive=archive).order_by("position")
        ],
    }


def sessions_for_listing(sessions: "QuerySet[ArchiveReadSession]") -> "QuerySet[ArchiveReadSession]":
    """``sessions`` with what ``serialize_session`` reads: the archive and the thumbnail of the page to resume at."""
    resume_image = Image.objects.filter(
        archive=OuterRef("archive"), position=OuterRef("last_position"), extracted=True
    ).exclude(thumbnail="")
    return sessions.select_related("archive").annotate(
        resume_thumbnail=Subquery(resume_image.values("thumbnail")[:1]),
    )


def search_sessions(sessions: "QuerySet[ArchiveReadSession]", text: str) -> "QuerySet[ArchiveReadSession]":
    """The sessions of archives whose title (or Japanese title) has ``text``."""
    return sessions.filter(Q(archive__title__icontains=text) | Q(archive__title_jpn__icontains=text))


def serialize_session(session: ArchiveReadSession, request: HttpRequest, include_pages: bool = False) -> dict[str, Any]:
    """A session as the API returns it. ``thumbnail`` is the resume page's when the archive is extracted, otherwise
    the archive's."""
    archive = session.archive
    archive_thumbnail = request.build_absolute_uri(archive.thumbnail.url) if archive.thumbnail else None
    resume_thumbnail_name = getattr(session, "resume_thumbnail", None)
    thumbnail = (
        request.build_absolute_uri(default_storage.url(resume_thumbnail_name))
        if resume_thumbnail_name
        else archive_thumbnail
    )
    data: dict[str, Any] = {
        "id": session.pk,
        "archive": {
            "id": archive.pk,
            "title": archive.best_title,
            "extracted": archive.extracted,
            "filecount": archive.filecount,
            "image": archive_thumbnail,
            "url": request.build_absolute_uri(reverse("viewer:archive", args=(archive.pk,))),
        },
        "thumbnail": thumbnail,
        "started": int(timestamp_or_zero(session.started)),
        "last_activity": int(timestamp_or_zero(session.last_activity)),
        "last_position": session.last_position,
        "max_position": session.max_position,
        "active_ms": session.active_ms,
        "views": session.views,
    }
    if include_pages:
        data["pages"] = session.pages
    return data
