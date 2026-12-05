# Notifications

Users choose on their profile (**Profile > Notifications**, `/profile/notifications/`) where they get notified (*channels*) and of what (*events*). The server settings are in the `notifications` section of `settings.yaml`.

## Channels

| Kind | Settings | Needs |
| :--- | :--- | :--- |
| **Pushover** | User key, application token (optional when `notifications.pushover_app_token` is set), device, sound, priority | - |
| **Webhook** | URL, optional signing secret, **Allow self-signed certificates** (don't verify HTTPS certificates, for services on your own network) | `viewer.use_webhook_notifications` permission |
| **Email** | Address (blank: the account email) | `mail_logging` enabled on the server |

A user can have any number of channels, each subscribed to its own events. **Test** on a channel sends a test notification through the same path as the real ones.

## Events

| Key | Sent when | Needs |
| :--- | :--- | :--- |
| `wanted_gallery.found` | A gallery matching a wanted gallery with **Notify when found** was processed, once its archive download finished (or right away when no archive was downloaded) | `viewer.wanted_gallery_found` |
| `test` | **Test** was clicked on the channel | - |

## How notifications are sent

Nothing is sent where the event happens. The event is queued as one `NotificationDelivery` row per channel (`viewer.notifications.dispatch.queue_event`), and the `notification_dispatcher` scheduler of the worker process sends the due ones every `dispatch_interval_seconds`. So:

- A slow or failing service never blocks or breaks a crawl.
- A failed send is retried with exponential backoff (1 minute, 2, 4... up to 1 hour), `max_attempts` times. Client errors (bad user key, 4xx other than 429) fail right away.
- A channel gets each event once: deliveries are unique per channel and event (`dedup_key`, e.g. one per archive). When more wanted galleries match the same archive before it's sent, they are added to the same notification.
- A notification about an archive **waits** for the archive download to finish: torrents, H@H, queued downloads and transfers finish long after the gallery is processed. It's sent when the archive has its file (CRC32) and no download of it is in progress, and cancelled if the download fails, the archive is recycled or deleted, or it takes longer than `wait_for_archive_hours`.
- The message is built when it's sent, from the current data: it includes the final archive state (size, file count, CRC32, marks, image statistics).
- Sent, failed and cancelled notifications are kept `history_days` days, and listed on the user's notifications page and in the Django admin.

## Webhook format

Each notification is a `POST` with a JSON body:

```json
{
  "event": "wanted_gallery.found",
  "delivery_id": 123,
  "sent_at": "2026-12-04T21:00:00+00:00",
  "title": "Wanted gallery found",
  "message": "Title: ...\nArchive: https://.../archive/45/ (120.0 MB, 30 files, CRC32 ABCD1234)\n...",
  "url": "https://.../archive/45/",
  "data": {
    "archive": {"id": 45, "title": "...", "url": "...", "thumbnail_url": "...", "crc32": "ABCD1234", "filesize": 125829120, "filecount": 30, "match_type": "...", "source_type": "...", "reason": "...", "public": false, "create_date": "...", "gallery_id": 12, "tags": ["..."], "marks": [{"reason": "...", "comment": "...", "extra": "", "priority": 4.3, "origin": "System", "status": "Normal", "date": "..."}], "image_statistics": {"width_mode": 1280, "height_mode": 1810, "file_type_mode": "jpg", "...": "..."}},
    "gallery": {"id": 12, "gid": "...", "provider": "panda", "title": "...", "category": "...", "posted": "...", "source_url": "...", "url": "...", "tags": ["..."]},
    "wanted_galleries": [{"id": 7, "title": "...", "reason": "...", "book_type": "...", "publisher": "...", "url": "..."}]
  }
}
```

Headers: `X-Panda-Event` (the event key), `X-Panda-Delivery` (the delivery id, the same on retries) and, when the channel has a signing secret, `X-Panda-Signature: sha256=<hex HMAC-SHA256 of the raw body with the secret>`. Verify it with a constant-time comparison:

```python
import hashlib, hmac

def is_valid(body: bytes, header: str, secret: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)
```

Redirects are not followed, and any 2xx answer counts as sent. HTTPS certificates are verified, unless the channel has **Allow self-signed certificates** on.

## Adding an event or a channel kind

- **Event**: add an `EventType` to `viewer/notifications/events.py` (with the permission needed to receive it), its message builder to `BUILDERS` in `viewer/notifications/payloads.py`, and queue it where it happens with `queue_event()` (preferably from a signal receiver in `viewer/notifications/receivers.py`, so that code doesn't depend on notifications).
- **Channel kind**: add it to `NotificationChannel.Kind`, subclass `BaseChannel` in `viewer/notifications/channels.py` (registered in `CHANNEL_TYPES`), and add its settings to `KIND_FIELDS` and the fields of `viewer/notifications/forms.py`.

## Upgrading from the global Pushover settings

The old global `pushover:` section of `settings.yaml` is deprecated. Migration `0244_import_notification_settings` imports it, when enabled, as a Pushover channel of the first active superuser, and turns the profile option "Wanted gallery found" (emails) into an email channel for each user that had it on. After that, the section can be removed from `settings.yaml`.
