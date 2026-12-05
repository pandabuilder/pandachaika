"""The events users can be notified of, and the message sent for each.

To add an event: add an ``EventType`` to ``EVENT_TYPES`` (with the permission needed to receive it), a builder that
turns a delivery's ``context`` into a ``NotificationMessage`` in ``viewer.notifications.payloads``, and queue it from
where it happens with ``viewer.notifications.dispatch.queue_event``.
"""

import dataclasses
import typing

if typing.TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser, User

WANTED_GALLERY_FOUND = "wanted_gallery.found"
TEST = "test"


@dataclasses.dataclass(frozen=True)
class EventType:
    key: str
    label: str
    description: str
    # Permission ("app_label.codename") the channel's user needs to receive the event. None: anyone.
    permission: str | None = None
    # Shown as an option of the channels (the test notification isn't).
    subscribable: bool = True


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


def user_can_receive(user: "User | AnonymousUser", event_type: str) -> bool:
    event = EVENT_TYPES.get(event_type)
    if event is None or not user.is_active:
        return False
    return event.permission is None or user.has_perm(event.permission)


def subscribable_event_types(user: "User | AnonymousUser") -> list[EventType]:
    return [event for event in EVENT_TYPES.values() if event.subscribable and user_can_receive(user, event.key)]


def event_label(event_type: str) -> str:
    event = EVENT_TYPES.get(event_type)
    return event.label if event else event_type
