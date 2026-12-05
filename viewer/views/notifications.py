"""The user's notification channels (Profile > Notifications): where they get notified, and of what."""

from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from viewer.forms import DivErrorList
from viewer.models import NotificationChannel, NotificationDelivery
from viewer.notifications.channels import CHANNEL_TYPES, user_can_use_kind
from viewer.notifications.dispatch import queue_test
from viewer.notifications.events import event_label, subscribable_event_types
from viewer.notifications.forms import NotificationChannelForm
from viewer.utils.types import AuthenticatedHttpRequest

crawler_settings = settings.CRAWLER_SETTINGS

RECENT_DELIVERIES = 30


@login_required
def notification_settings(request: AuthenticatedHttpRequest) -> HttpResponse:
    channels = list(request.user.notification_channels.all())
    for channel in channels:
        channel_type = CHANNEL_TYPES.get(channel.kind)
        channel.summary = channel_type.summary(channel.config or {}) if channel_type else ""  # type: ignore[attr-defined]
        channel.icon = channel_type.icon if channel_type else "fas fa-bell"  # type: ignore[attr-defined]
        channel.event_labels = [event_label(x) for x in channel.event_types or []]  # type: ignore[attr-defined]
        channel.usable = user_can_use_kind(request.user, channel.kind)  # type: ignore[attr-defined]
        # The last error, unless something was sent after it.
        channel.show_error = bool(  # type: ignore[attr-defined]
            channel.last_error
            and channel.last_error_at
            and (channel.last_sent_at is None or channel.last_error_at > channel.last_sent_at)
        )

    own_deliveries = NotificationDelivery.objects.filter(channel__user=request.user)
    deliveries = list(own_deliveries.select_related("channel")[:RECENT_DELIVERIES])
    for delivery in deliveries:
        delivery.event_label = event_label(delivery.event_type)  # type: ignore[attr-defined]
    since = timezone.now() - timedelta(days=30)

    context = {
        "channels": channels,
        "deliveries": deliveries,
        "channel_kinds": [
            (kind, channel_type.label, channel_type.icon)
            for kind, channel_type in CHANNEL_TYPES.items()
            if user_can_use_kind(request.user, kind)
        ],
        "events": subscribable_event_types(request.user),
        "notifications_enabled": crawler_settings.notifications.enable,
        "mail_enabled": crawler_settings.mail_logging.enable,
        "counts": {
            "channels": sum(1 for x in channels if x.enabled),
            "sent": own_deliveries.filter(status=NotificationDelivery.Status.SENT, sent_at__gte=since).count(),
            "waiting": own_deliveries.filter(status__in=NotificationDelivery.OPEN_STATUSES).count(),
            "failed": own_deliveries.filter(status=NotificationDelivery.Status.FAILED, create_date__gte=since).count(),
        },
    }
    return render(request, "viewer/accounts/notifications.html", context)


@login_required
def notification_channel_edit(request: AuthenticatedHttpRequest, kind: str = "", pk: int | None = None) -> HttpResponse:
    channel = None
    if pk is not None:
        channel = get_object_or_404(NotificationChannel, pk=pk, user=request.user)
        kind = channel.kind
    elif kind not in CHANNEL_TYPES:
        raise Http404("Unknown channel kind")
    if not user_can_use_kind(request.user, kind):
        raise PermissionDenied

    form = NotificationChannelForm(
        request.POST or None,
        instance=channel,
        user=request.user,
        kind=kind,
        crawler_settings=crawler_settings,
        error_class=DivErrorList,
    )
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, "Channel '{}' {}.".format(saved.name, "updated" if channel else "created"))
        return redirect("viewer:notification-settings")

    channel_type = CHANNEL_TYPES[kind]
    context = {
        "form": form,
        "channel": channel,
        "kind": kind,
        "kind_label": channel_type.label,
        "kind_icon": channel_type.icon,
        "notifications_enabled": crawler_settings.notifications.enable,
        "mail_enabled": crawler_settings.mail_logging.enable,
    }
    return render(request, "viewer/accounts/notification_channel_form.html", context)


@login_required
@require_POST
def notification_channel_action(request: AuthenticatedHttpRequest, pk: int, action: str) -> HttpResponse:
    channel = get_object_or_404(NotificationChannel, pk=pk, user=request.user)
    if action == "delete":
        channel.delete()
        messages.success(request, "Channel '{}' deleted.".format(channel.name))
    elif action == "toggle":
        channel.enabled = not channel.enabled
        channel.save(update_fields=["enabled", "last_modified"])
        messages.success(request, "Channel '{}' {}.".format(channel.name, "enabled" if channel.enabled else "disabled"))
    elif action == "test":
        if not crawler_settings.notifications.enable:
            messages.error(request, "Notifications are disabled on this server (notifications.enable).")
        elif not channel.enabled:
            messages.error(request, "Enable the channel to test it.")
        elif not user_can_use_kind(request.user, channel.kind):
            messages.error(request, "You can't use this kind of channel anymore.")
        else:
            queue_test(channel)
            messages.success(
                request,
                "Test notification queued for '{}'. The worker sends it within {:g} seconds, its result is listed "
                "below.".format(channel.name, crawler_settings.notifications.dispatch_interval_seconds),
            )
    else:
        raise Http404("Unknown action")
    return redirect("viewer:notification-settings")
