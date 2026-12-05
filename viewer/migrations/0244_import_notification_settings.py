"""Import the old notification settings as notification channels.

- Users with the profile option "wanted gallery found" (emails) get an email channel for that event.
- The old global ``pushover:`` section of settings.yaml, when enabled, becomes a Pushover channel of the first active
  superuser.
"""

import logging

from django.db import migrations

logger = logging.getLogger(__name__)

WANTED_GALLERY_FOUND = "wanted_gallery.found"


def import_notification_settings(apps, schema_editor):
    Profile = apps.get_model("viewer", "Profile")
    NotificationChannel = apps.get_model("viewer", "NotificationChannel")
    User = apps.get_model("auth", "User")

    emails = 0
    for profile in Profile.objects.filter(notify_wanted_gallery_found=True).select_related("user"):
        NotificationChannel.objects.create(
            user=profile.user,
            name="Email",
            kind="email",
            enabled=True,
            config={},
            event_types=[WANTED_GALLERY_FOUND],
        )
        emails += 1
    if emails:
        logger.info("Created %d email notification channels from the profile option.", emails)

    try:
        from django.conf import settings

        pushover = settings.CRAWLER_SETTINGS.pushover
        enabled, user_key, token = bool(pushover.enable), pushover.user_key, pushover.token
        device, sound = pushover.device, pushover.sound
    except Exception:
        return
    if not (enabled and user_key and token):
        return
    superuser = User.objects.filter(is_superuser=True, is_active=True).order_by("pk").first()
    if superuser is None:
        logger.warning("The pushover settings were not imported: there's no active superuser.")
        return
    config = {"user_key": user_key, "token": token}
    if device:
        config["device"] = device
    if sound:
        config["sound"] = sound
    NotificationChannel.objects.create(
        user=superuser,
        name="Pushover",
        kind="pushover",
        enabled=True,
        config=config,
        event_types=[WANTED_GALLERY_FOUND],
    )
    logger.info("Imported the pushover settings as a Pushover notification channel of %s.", superuser.username)


class Migration(migrations.Migration):

    dependencies = [
        ('viewer', '0243_notification_channels'),
    ]

    operations = [
        migrations.RunPython(import_notification_settings, migrations.RunPython.noop),
    ]
