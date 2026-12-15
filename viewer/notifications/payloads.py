"""Builds the message of a delivery from the objects it's about, when it's sent (so it has their final state)."""

import datetime
import typing
from collections.abc import Callable
from urllib.parse import urlencode, urljoin

from django.template.defaultfilters import filesizeformat
from django.urls import reverse
from django.utils import timezone

from viewer.services.archive_marks import ArchiveMarkService
from viewer.notifications.events import (
    FILE_CHECK_ISSUES,
    PROVIDER_BANNED,
    SCHEDULER_ERROR,
    SUBMISSION_NEW,
    TASK_FAILED,
    TEST,
    WANTED_GALLERY_FOUND,
    NotificationMessage,
)

if typing.TYPE_CHECKING:
    from core.base.setup import Settings
    from viewer.models import Archive, Gallery, NotificationDelivery, WantedGallery


class MessageUnavailable(Exception):
    """The objects the notification is about are gone: there's nothing to send."""


def absolute_url(crawler_settings: "Settings", path: str) -> str:
    if not path:
        return ""
    base = crawler_settings.urls.main_webserver_url or ""
    return urljoin(base, path) if base else path


def _isoformat(value: typing.Any) -> str | None:
    return value.isoformat() if value else None


def gallery_data(gallery: "Gallery", crawler_settings: "Settings") -> dict[str, typing.Any]:
    return {
        "id": gallery.pk,
        "gid": gallery.gid,
        "provider": gallery.provider,
        "title": gallery.title,
        "title_jpn": gallery.title_jpn,
        "category": gallery.category,
        "uploader": gallery.uploader,
        "posted": _isoformat(gallery.posted),
        "filecount": gallery.filecount,
        "filesize": gallery.filesize,
        "source_url": gallery.get_link(),
        "url": absolute_url(crawler_settings, gallery.get_absolute_url()),
        "tags": gallery.tag_list_sorted(),
    }


def archive_data(archive: "Archive", crawler_settings: "Settings") -> dict[str, typing.Any]:
    from viewer.models import ArchiveStatistics

    statistics = ArchiveStatistics.objects.filter(archive=archive).first()
    marks = archive.manage_entries.order_by("-mark_priority", "-mark_date")
    return {
        "id": archive.pk,
        "title": archive.title,
        "title_jpn": archive.title_jpn,
        "url": absolute_url(crawler_settings, archive.get_absolute_url()),
        "thumbnail_url": absolute_url(crawler_settings, archive.thumbnail.url) if archive.thumbnail else None,
        "crc32": archive.crc32,
        "filesize": archive.filesize,
        "filecount": archive.filecount,
        "match_type": archive.match_type,
        "source_type": archive.source_type,
        "reason": archive.reason,
        "public": archive.public,
        "create_date": _isoformat(archive.create_date),
        "gallery_id": archive.gallery_id,
        "tags": archive.tag_list_sorted(),
        "marks": [
            {
                "reason": mark.mark_reason,
                # References as "label <url>".
                "comment": ArchiveMarkService.plain(mark.mark_comment, lambda url: absolute_url(crawler_settings, url)),
                "extra": mark.mark_extra,
                "priority": mark.mark_priority,
                "origin": mark.get_origin_display(),
                "status": mark.get_status_display(),
                "date": _isoformat(mark.mark_date),
            }
            for mark in marks
        ],
        "image_statistics": (
            {
                "width_mode": statistics.width_mode,
                "height_mode": statistics.height_mode,
                "width_average": statistics.width_average,
                "height_average": statistics.height_average,
                "filesize_average": statistics.filesize_average,
                "file_type_mode": statistics.file_type_mode,
                "file_type_match": statistics.file_type_match,
                "image_mode_mode": statistics.image_mode_mode,
                "is_horizontal_mode": statistics.is_horizontal_mode,
            }
            if statistics
            else None
        ),
    }


def wanted_gallery_data(wanted_gallery: "WantedGallery", crawler_settings: "Settings") -> dict[str, typing.Any]:
    return {
        "id": wanted_gallery.pk,
        "title": wanted_gallery.title,
        "title_jpn": wanted_gallery.title_jpn,
        "reason": wanted_gallery.reason,
        "book_type": wanted_gallery.book_type,
        "publisher": wanted_gallery.publisher,
        "url": absolute_url(crawler_settings, wanted_gallery.get_absolute_url()),
    }


# Wanted galleries listed in the wanted gallery found message.
LISTED_WANTED = 5


def _found_details(gallery: "Gallery | None", archive: "Archive | None") -> list[str]:
    """Category, pages, size, provider and posted date of what was found, those that are known."""
    details = []
    if gallery and gallery.category:
        details.append(gallery.category)
    filecount = (archive.filecount if archive else None) or (gallery.filecount if gallery else None)
    if filecount:
        details.append("{} page{}".format(filecount, "" if filecount == 1 else "s"))
    filesize = (archive.filesize if archive else None) or (gallery.filesize if gallery else None)
    if filesize:
        details.append(filesizeformat(filesize))
    if gallery:
        if gallery.provider:
            details.append(gallery.provider)
        if gallery.posted:
            details.append("posted {}".format(timezone.localtime(gallery.posted).strftime("%Y-%m-%d")))
    return details


def _build_wanted_gallery_found(delivery: "NotificationDelivery", crawler_settings: "Settings") -> NotificationMessage:
    from viewer.models import Archive, Gallery, WantedGallery

    context = delivery.context or {}
    archive = None
    if context.get("archive_id"):
        archive = delivery.archive or Archive.objects.filter(pk=context["archive_id"]).first()
    gallery = Gallery.objects.filter(pk=context["gallery_id"]).first() if context.get("gallery_id") else None
    if gallery is None and archive is not None:
        gallery = archive.gallery
    if gallery is None and archive is None:
        raise MessageUnavailable("The gallery and archive of this notification don't exist anymore.")
    wanted_galleries = list(WantedGallery.objects.filter(pk__in=context.get("wanted_gallery_ids") or []).order_by("pk"))

    # Most relevant first: the message is cut to fit some services (Pushover: 1024 characters). The title has the
    # gallery's name and the link to open (the archive, or the gallery without one) is the message's ``url``.
    title = (archive.title if archive else None) or (gallery.title if gallery else None) or "(no title)"
    lines = []
    # Why it was found: the wanted galleries it matched.
    for wanted in wanted_galleries[:LISTED_WANTED]:
        lines.append(
            "Wanted: {}{}".format(
                wanted.title or wanted.title_jpn or "#{}".format(wanted.pk),
                " ({})".format(wanted.reason) if wanted.reason else "",
            )
        )
    _more(lines, len(wanted_galleries), LISTED_WANTED)
    title_jpn = (archive.title_jpn if archive else None) or (gallery.title_jpn if gallery else None)
    if title_jpn and title_jpn != title:
        lines.append(title_jpn)
    details = _found_details(gallery, archive)
    if details:
        lines.append(" · ".join(details))
    if archive:
        marks = list(archive.manage_entries.order_by("-mark_priority", "-mark_date").values_list("mark_reason", flat=True))
        if marks:
            lines.append("Marks: {}".format(", ".join(x or "(no reason)" for x in marks)))
    if gallery:
        if archive:
            lines.append("Gallery: {}".format(absolute_url(crawler_settings, gallery.get_absolute_url())))
        lines.append("Source: {}".format(gallery.get_link()))
    # Last, the first to be cut.
    tags = gallery.tag_list_sorted() if gallery else archive.tag_list_sorted()  # type: ignore[union-attr]
    if tags:
        lines.append("Tags: {}".format(", ".join(tags)))

    url = absolute_url(crawler_settings, (archive or gallery).get_absolute_url())  # type: ignore[union-attr]
    return NotificationMessage(
        event_type=WANTED_GALLERY_FOUND,
        title="Wanted found: {}".format(title),
        message="\n".join(lines),
        url=url,
        url_title="Open archive" if archive else "Open gallery",
        data={
            "archive": archive_data(archive, crawler_settings) if archive else None,
            "gallery": gallery_data(gallery, crawler_settings) if gallery else None,
            "wanted_galleries": [wanted_gallery_data(x, crawler_settings) for x in wanted_galleries],
        },
    )


def _build_test(delivery: "NotificationDelivery", crawler_settings: "Settings") -> NotificationMessage:
    channel = delivery.channel
    return NotificationMessage(
        event_type=TEST,
        title="Test notification",
        message="Test notification for the channel '{}' of {}. If you can read this, it works.".format(
            channel.name, channel.user.get_username()
        ),
        url=absolute_url(crawler_settings, reverse("viewer:notification-settings")),
        url_title="Notification settings",
        data={"channel": {"id": channel.pk, "name": channel.name, "kind": channel.kind}},
    )


# Items listed in the text message of the operational events; webhooks get them all in ``data``.
LISTED_ITEMS = 10


def _parse_time(value: typing.Any) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value)
    except ValueError:
        return None


def _local_time(value: typing.Any) -> str:
    """An ISO timestamp from a context, in the server time zone, for people."""
    parsed = _parse_time(value)
    if parsed is None:
        return str(value or "")
    return timezone.localtime(parsed).strftime("%Y-%m-%d %H:%M:%S")


def _duration(seconds: float) -> str:
    seconds = max(int(round(seconds)), 0)
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            parts.append("{}{}".format(seconds // size, unit))
            seconds %= size
    if seconds or not parts:
        parts.append("{}s".format(seconds))
    return " ".join(parts)


def _summary_line(text: str, limit: int = 300) -> str:
    """The last line of an error: the exception, for a traceback."""
    lines = [line for line in (text or "").strip().splitlines() if line.strip()]
    line = lines[-1].strip() if lines else ""
    return line if len(line) <= limit else line[: limit - 1] + "\u2026"


def _more(lines: list[str], total: int, shown: int) -> None:
    if total > shown:
        lines.append("...and {} more.".format(total - shown))


def _build_task_failed(delivery: "NotificationDelivery", crawler_settings: "Settings") -> NotificationMessage:
    context = delivery.context or {}
    task_type = context.get("task_type") or "unknown"
    tasks: list[dict[str, typing.Any]] = list(context.get("tasks") or [])
    count = int(context.get("failed_count") or len(tasks) or 1)
    if count == 1:
        title = "Task failed: {}".format(task_type)
        lines = []
    else:
        title = "{} tasks failed: {}".format(count, task_type)
        lines = ["{} {} tasks failed.".format(count, task_type)]
    shown = tasks[-LISTED_ITEMS:]
    for task in reversed(shown):
        line = "#{} ({}): {}".format(task.get("id"), _local_time(task.get("at")), _summary_line(task.get("error") or "") or "no error message")
        if task.get("reason"):
            line += " [{}]".format(task["reason"])
        lines.append(line)
    _more(lines, count, len(shown))
    url = absolute_url(crawler_settings, reverse("viewer:stats-workers"))
    return NotificationMessage(
        event_type=TASK_FAILED,
        title=title,
        message="\n".join(lines),
        url=url,
        url_title="Workers status",
        data={"task_type": task_type, "failed_count": count, "tasks": tasks},
    )


def _build_provider_banned(delivery: "NotificationDelivery", crawler_settings: "Settings") -> NotificationMessage:
    context = delivery.context or {}
    provider = context.get("provider") or "unknown"
    bans: list[dict[str, typing.Any]] = list(context.get("bans") or [])
    count = int(context.get("ban_count") or len(bans) or 1)
    lines = []
    if bans:
        last = bans[-1]
        started = _parse_time(last.get("at"))
        seconds = float(last.get("seconds") or 0)
        line = "{} banned the server for {}".format(provider, _duration(seconds))
        if started is not None:
            line += ", until {}".format(timezone.localtime(started + datetime.timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S"))
        lines.append(line + ".")
        if last.get("url"):
            lines.append("URL: {}".format(last["url"]))
    else:
        lines.append("{} banned the server.".format(provider))
    if count > 1:
        lines.append("Bans since the last notification: {}.".format(count))
        lines.extend("- {}: {}".format(_local_time(ban.get("at")), _duration(float(ban.get("seconds") or 0))) for ban in reversed(bans[-LISTED_ITEMS:-1]))
    url = absolute_url(crawler_settings, reverse("viewer:admin-report"))
    return NotificationMessage(
        event_type=PROVIDER_BANNED,
        title="Provider ban: {}".format(provider) if count == 1 else "Provider banned {} times: {}".format(count, provider),
        message="\n".join(lines),
        url=url,
        url_title="Admin report",
        data={"provider": provider, "ban_count": count, "bans": bans},
    )


def _build_scheduler_error(delivery: "NotificationDelivery", crawler_settings: "Settings") -> NotificationMessage:
    from workers.models import SchedulerState

    context = delivery.context or {}
    name = context.get("scheduler") or "unknown"
    state = SchedulerState.objects.filter(name=name).only("display_name").first()
    label = (state.display_name if state else "") or name
    errors: list[dict[str, typing.Any]] = list(context.get("errors") or [])
    count = int(context.get("error_count") or len(errors) or 1)
    lines = []
    if count > 1:
        lines.append("{} runs failed since the last notification.".format(count))
    shown = errors[-LISTED_ITEMS:]
    for error in reversed(shown):
        lines.append("{}: {}".format(_local_time(error.get("at")), _summary_line(error.get("error") or "") or "unknown error"))
    _more(lines, count, len(shown))
    return NotificationMessage(
        event_type=SCHEDULER_ERROR,
        title="Scheduler error: {}".format(label),
        message="\n".join(lines),
        url=absolute_url(crawler_settings, reverse("viewer:stats-workers")),
        url_title="Workers status",
        data={"scheduler": name, "display_name": label, "error_count": count, "errors": errors},
    )


def _build_file_check_issues(delivery: "NotificationDelivery", crawler_settings: "Settings") -> NotificationMessage:
    from viewer.models import ArchiveFileCheck

    check_id = (delivery.context or {}).get("check_id")
    check = ArchiveFileCheck.objects.filter(pk=check_id).first() if check_id else None
    if check is None:
        raise MessageUnavailable("The archive file check of this notification doesn't exist anymore.")
    counts = {
        "missing": check.missing_count,
        "size_mismatch": check.size_mismatch_count,
        "crc32_mismatch": check.crc32_mismatch_count,
        "errors": check.error_count,
    }
    lines = [
        "Scope: {}".format(check.scope_description),
        "Checked {} of {} archives{}.".format(check.checked, check.total, " (CRC32)" if check.check_crc32 else ""),
        "Missing: {}, image size mismatch: {}, CRC32 mismatch: {}, read errors: {}.".format(
            counts["missing"], counts["size_mismatch"], counts["crc32_mismatch"], counts["errors"]
        ),
    ]
    issues = list(check.issues.select_related("archive").order_by("archive_id")[:LISTED_ITEMS])
    for issue in issues:
        line = "Archive #{} ({}): {}".format(issue.archive_id, issue.archive.title or "no title", issue.get_kind_display())
        if issue.zip_test:
            line += ", {}".format(issue.get_zip_test_display())
        lines.append(line)
    _more(lines, check.issue_count, len(issues))
    url = absolute_url(
        crawler_settings, "{}?{}".format(reverse("viewer:archive-file-check"), urlencode({"check": check.pk}))
    )
    return NotificationMessage(
        event_type=FILE_CHECK_ISSUES,
        title="Archive file check #{}: {} issue{}".format(check.pk, check.issue_count, "" if check.issue_count == 1 else "s"),
        message="\n".join(lines),
        url=url,
        url_title="Open the file check",
        data={
            "check": {
                "id": check.pk,
                "scope": check.scope,
                "scope_description": check.scope_description,
                "status": check.status,
                "check_crc32": check.check_crc32,
                "total": check.total,
                "checked": check.checked,
                "ok": check.ok_count,
                "no_crc32": check.no_crc32_count,
                "issues": check.issue_count,
                **counts,
                "finished_at": _isoformat(check.finished_at),
                "url": url,
            },
            "issues": [
                {
                    "archive_id": issue.archive_id,
                    "archive_title": issue.archive.title,
                    "kind": issue.kind,
                    "zip_test": issue.zip_test,
                    "message": issue.message,
                    "path": issue.path,
                }
                for issue in issues
            ],
        },
    )


# The submitted URLs are grouped by what happened to them, in this order.
SUBMITTED_URL_STATUSES = {
    "new": "New",
    "in_queue": "Already in the submit queue",
    "in_queue_no_archive": "Already in the submit queue, no archive yet",
    "present_private": "Already present, not public",
    "present_public": "Already present, public",
    "denied": "Denied before",
    "deleted": "Marked as deleted",
}


def _submitted_url_lines(submission: dict[str, typing.Any]) -> list[str]:
    urls: list[dict[str, typing.Any]] = list(submission.get("urls") or [])
    if not urls:
        # Queued before the URLs were sent structured: their details are lines of text.
        details = submission.get("details") or []
        return ["URLs ({}):".format(len(details))] + ["- {}".format(x) for x in details] if details else []
    groups: dict[str, list[dict[str, typing.Any]]] = {}
    for url in urls:
        groups.setdefault(url.get("status") or "", []).append(url)
    order = list(SUBMITTED_URL_STATUSES) + [x for x in groups if x not in SUBMITTED_URL_STATUSES]
    lines = []
    for status in order:
        if status not in groups:
            continue
        lines.append("{} ({}):".format(SUBMITTED_URL_STATUSES.get(status, status or "Unknown"), len(groups[status])))
        for url in groups[status]:
            line = "- {}".format(url.get("url") or "")
            if url.get("link"):
                line += " \u2192 {}".format(url["link"])
            if url.get("reason"):
                line += " (reason: {})".format(url["reason"])
            lines.append(line)
    return lines


def _build_submission(delivery: "NotificationDelivery", crawler_settings: "Settings") -> NotificationMessage:
    context = delivery.context or {}
    submissions: list[dict[str, typing.Any]] = list(context.get("submissions") or [])
    # The text that isn't a gallery URL is free text from anyone (anonymous users included): only staff get it.
    if not delivery.channel.user.is_staff:
        submissions = [{k: v for k, v in submission.items() if k != "extra"} for submission in submissions]
    count = int(context.get("submission_count") or len(submissions) or 1)
    lines = []
    if count > 1:
        lines.append("{} submissions since the last notification.".format(count))
    # The newest first: the message is cut to fit some services (Pushover: 1024 characters).
    for index, submission in enumerate(reversed(submissions[-LISTED_ITEMS:])):
        if index or count > 1:
            lines.append("")
        if count > 1:
            # A single submission has its reason in the title.
            lines.append("Reason: {}".format(submission.get("reason") or "none given"))
        lines.append("By {} at {}".format(submission.get("user") or "anonymous", _local_time(submission.get("at"))))
        lines.extend(_submitted_url_lines(submission))
        if submission.get("extra"):
            lines.append("Extra text: {}".format(" / ".join(submission["extra"])))
    _more(lines, count, min(len(submissions), LISTED_ITEMS))
    if count == 1 and submissions:
        reason = submissions[0].get("reason")
        title = "New submission: {}".format(reason) if reason else "New submission, no reason given"
    else:
        title = "{} new submissions".format(count)
    return NotificationMessage(
        event_type=SUBMISSION_NEW,
        title=title,
        message="\n".join(lines),
        url=absolute_url(crawler_settings, reverse("viewer:submit-queue")),
        url_title="Submit queue",
        data={"submission_count": count, "submissions": submissions},
    )


BUILDERS: dict[str, Callable[["NotificationDelivery", "Settings"], NotificationMessage]] = {
    WANTED_GALLERY_FOUND: _build_wanted_gallery_found,
    TASK_FAILED: _build_task_failed,
    PROVIDER_BANNED: _build_provider_banned,
    SCHEDULER_ERROR: _build_scheduler_error,
    FILE_CHECK_ISSUES: _build_file_check_issues,
    SUBMISSION_NEW: _build_submission,
    TEST: _build_test,
}


def build_message(delivery: "NotificationDelivery", crawler_settings: "Settings") -> NotificationMessage:
    builder = BUILDERS.get(delivery.event_type)
    if builder is None:
        raise MessageUnavailable("Unknown event type: {}".format(delivery.event_type))
    message = builder(delivery, crawler_settings)
    message.site = crawler_settings.urls.site_label()
    message.site_url = crawler_settings.urls.main_webserver_url or ""
    return message
