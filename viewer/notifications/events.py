"""The events users can be notified of, and the message sent for each.

To add an event: add an ``EventType`` to ``EVENT_TYPES`` (with the permission needed to receive it), a builder that
turns a delivery's ``context`` into a ``NotificationMessage`` in ``viewer.notifications.payloads``, and queue it from
where it happens with ``viewer.notifications.dispatch.queue_event``.

Operational events (failed tasks, provider bans, scheduler errors, file check issues, new submissions) can happen in
bursts: they're queued with a cooldown (``notifications.operational_cooldown_minutes``), so a channel gets at most one
notification per cooldown for the same thing, and what happened in between is sent together at its end.
"""

import dataclasses
import typing

if typing.TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser, User

WANTED_GALLERY_FOUND = "wanted_gallery.found"
TASK_FAILED = "task.failed"
PROVIDER_BANNED = "provider.banned"
SCHEDULER_ERROR = "scheduler.error"
FILE_CHECK_ISSUES = "archive_file_check.issues"
SUBMISSION_NEW = "submission.new"
TEST = "test"


@dataclasses.dataclass(frozen=True)
class EventType:
    key: str
    label: str
    description: str
    # Permission ("app_label.codename") the channel's user needs to receive the event. None: anyone.
    permission: str | None = None
    # Only staff users receive it (it links to staff pages, like the workers status).
    staff_only: bool = False
    # Shown as an option of the channels (the test notification isn't).
    subscribable: bool = True
    # Selected on a new channel. The operational events aren't: they're opt-in.
    default: bool = True


EVENT_TYPES: dict[str, EventType] = {
    WANTED_GALLERY_FOUND: EventType(
        key=WANTED_GALLERY_FOUND,
        label="Wanted gallery found",
        description=(
            "A gallery matching a wanted gallery that has 'Notify when found' was added. Sent once its archive is "
            "downloaded (after torrents, queued downloads and transfers finish), with the archive data."
        ),
        permission="viewer.wanted_gallery_found",
    ),
    SUBMISSION_NEW: EventType(
        key=SUBMISSION_NEW,
        label="New submission",
        description="Someone submitted galleries to the submit queue.",
        permission="viewer.approve_gallery",
        default=False,
    ),
    TASK_FAILED: EventType(
        key=TASK_FAILED,
        label="Task failed",
        description="A worker task (crawl, archive task, file check...) failed, timed out or crashed its worker.",
        staff_only=True,
        default=False,
    ),
    PROVIDER_BANNED: EventType(
        key=PROVIDER_BANNED,
        label="Provider ban",
        description="A provider temporarily banned the server. Requests to it wait until the ban expires.",
        staff_only=True,
        default=False,
    ),
    SCHEDULER_ERROR: EventType(
        key=SCHEDULER_ERROR,
        label="Scheduler error",
        description="A run of a background scheduler (auto updater, download queue, link monitor...) failed.",
        staff_only=True,
        default=False,
    ),
    FILE_CHECK_ISSUES: EventType(
        key=FILE_CHECK_ISSUES,
        label="Archive file check issues",
        description="An archive file check finished and found missing, changed or unreadable files.",
        staff_only=True,
        default=False,
    ),
    TEST: EventType(
        key=TEST,
        label="Test notification",
        description="Sent from the profile to check a channel.",
        subscribable=False,
    ),
}


@dataclasses.dataclass
class NotificationMessage:
    """What a channel sends: a short text message for people, and the structured data for webhooks."""

    event_type: str
    title: str
    message: str
    # Absolute URL of the object the notification is about (the archive, or the gallery).
    url: str = ""
    url_title: str = ""
    data: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    # The site it's sent from (``urls.site_name``, or the host of ``main_webserver_url``) and its base URL, to tell
    # several instances apart. Set by ``build_message``, for every event.
    site: str = ""
    site_url: str = ""

    @property
    def display_title(self) -> str:
        """The title as people see it (email subject, push title): with the site, when there is one."""
        return "[{}] {}".format(self.site, self.title) if self.site else self.title


def user_can_receive(user: "User | AnonymousUser", event_type: str) -> bool:
    event = EVENT_TYPES.get(event_type)
    if event is None or not user.is_active:
        return False
    if event.staff_only and not user.is_staff:
        return False
    return event.permission is None or user.has_perm(event.permission)


def subscribable_event_types(user: "User | AnonymousUser") -> list[EventType]:
    return [event for event in EVENT_TYPES.values() if event.subscribable and user_can_receive(user, event.key)]


def event_label(event_type: str) -> str:
    event = EVENT_TYPES.get(event_type)
    return event.label if event else event_type
