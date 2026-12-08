"""Turn the profile option "New submissions" (emails) into the "submission.new" event of an email channel.

Only users who could get those emails are imported: active, with an email address, and allowed to approve galleries.
An existing email channel to the account address gets the event; otherwise a new one is created.
"""

import logging

from django.db import migrations
from django.db.models import Q

logger = logging.getLogger(__name__)

SUBMISSION_NEW = "submission.new"


def import_submission_notifications(apps, schema_editor):
    Profile = apps.get_model("viewer", "Profile")
    NotificationChannel = apps.get_model("viewer", "NotificationChannel")

    can_approve = (
        Q(user__is_superuser=True)
        | Q(user__user_permissions__codename="approve_gallery", user__user_permissions__content_type__app_label="viewer")
        | Q(user__groups__permissions__codename="approve_gallery", user__groups__permissions__content_type__app_label="viewer")
    )
    profiles = (
        Profile.objects.filter(can_approve, notify_new_submissions=True, user__is_active=True)
        .exclude(user__email="")
        .select_related("user")
        .distinct()
    )
    added = created = 0
    for profile in profiles:
        channel = (
            NotificationChannel.objects.filter(user=profile.user, kind="email", enabled=True)
            .filter(Q(config__address__isnull=True) | Q(config__address=""))
            .order_by("pk")
            .first()
        )
        if channel is not None:
            if SUBMISSION_NEW not in (channel.event_types or []):
                channel.event_types = list(channel.event_types or []) + [SUBMISSION_NEW]
                channel.save(update_fields=["event_types"])
            added += 1
            continue
        NotificationChannel.objects.create(
            user=profile.user,
            name="Email",
            kind="email",
            enabled=True,
            config={},
            event_types=[SUBMISSION_NEW],
        )
        created += 1
    if added or created:
        logger.info(
            "New submission notifications: added to %d email channels, created %d email channels.", added, created
        )


class Migration(migrations.Migration):

    dependencies = [
        ('viewer', '0248_backfill_contextual_info_marker'),
    ]

    operations = [
        migrations.RunPython(import_submission_notifications, migrations.RunPython.noop),
    ]
