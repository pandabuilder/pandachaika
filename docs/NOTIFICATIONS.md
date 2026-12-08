# Notifications

Users choose on their profile (**Profile > Notifications**, `/profile/notifications/`) where they get notified (*channels*) and of what (*events*). The server settings are in the `notifications` section of `settings.yaml`.

## Channels

| Kind | Settings | Needs |
| :--- | :--- | :--- |
| **Pushover** | User key, application token (optional when `notifications.pushover_app_token` is set), device, sound, priority | - |
| **Webhook** | URL, optional signing secret, **Allow self-signed certificates** (don't verify HTTPS certificates, for services on your own network) | `viewer.use_webhook_notifications` permission |
| **Email** | Address (blank: the account email) | `mail_logging` enabled on the server |

A user can have any number of channels, each subscribed to its own events. **Test** on a channel sends a test notification through the same path as the real ones.

Every notification names the site it's sent from, to tell several instances apart: `urls.site_name`, or the host of `urls.main_webserver_url` when it's empty. Emails and Pushover have it in front of the title (`[panda.example] Wanted found: ...`) and emails end with it; webhooks get it as `site`. The admin report emails have it too.

## Events

| Key | Sent when | Needs |
| :--- | :--- | :--- |
| `wanted_gallery.found` | A gallery matching a wanted gallery with **Notify when found** was processed, once its archive download finished (or right away when no archive was downloaded) | `viewer.wanted_gallery_found` |
| `submission.new` | Galleries were submitted to the submit queue (`/submit/`). The text that isn't a gallery URL is only included for staff users | `viewer.approve_gallery` |
| `task.failed` | A worker task failed: it raised an error, timed out, or crashed its worker more than `max_attempts` times | staff |
| `provider.banned` | A provider started banning the server (a new ban: more requests hitting the same ban, from any worker process, aren't one) | staff |
| `scheduler.error` | A run of a scheduler failed, or a scheduler thread stopped on an error | staff |
| `archive_file_check.issues` | An archive file check finished and found missing, changed or unreadable files | staff |
| `test` | **Test** was clicked on the channel | - |

A new channel has `wanted_gallery.found` selected; the other events are opt-in.

### Cooldown of the operational events

Failed tasks, provider bans, scheduler errors and submissions can come in bursts (a provider outage fails every crawl, a broken database fails every scheduler run). For these, a channel gets at most one notification per `notifications.operational_cooldown_minutes` (default 60) about the same thing:

| Event | Same thing |
| :--- | :--- |
| `task.failed` | Task type (e.g. `web_crawler`) |
| `provider.banned` | Provider |
| `scheduler.error` | Scheduler |
| `submission.new` | All submissions |

The first one is sent right away. Until it's sent, more occurrences are added to it. After it's sent, the next occurrence starts a notification that is sent at the end of the cooldown, with everything that happened until then: the message says how many (`failed_count`, `ban_count`, `error_count`, `submission_count`) and lists the latest. Set the cooldown to `0` to send each one as soon as the previous one was sent.

`archive_file_check.issues` has no cooldown: each check gets its own notification.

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
  "title": "Wanted found: <archive title>",
  "message": "Wanted: ... (backup)\nDoujinshi · 30 pages · 120.0 MB · panda · posted 2026-12-01\nGallery: https://.../gallery/12/\n...",
  "url": "https://.../archive/45/",
  "site": {"name": "panda.example", "url": "https://panda.example/"},
  "data": {
    "archive": {"id": 45, "title": "...", "url": "...", "thumbnail_url": "...", "crc32": "ABCD1234", "filesize": 125829120, "filecount": 30, "match_type": "...", "source_type": "...", "reason": "...", "public": false, "create_date": "...", "gallery_id": 12, "tags": ["..."], "marks": [{"reason": "...", "comment": "...", "extra": "", "priority": 4.3, "origin": "System", "status": "Normal", "date": "..."}], "image_statistics": {"width_mode": 1280, "height_mode": 1810, "file_type_mode": "jpg", "...": "..."}},
    "gallery": {"id": 12, "gid": "...", "provider": "panda", "title": "...", "category": "...", "posted": "...", "source_url": "...", "url": "...", "tags": ["..."]},
    "wanted_galleries": [{"id": 7, "title": "...", "reason": "...", "book_type": "...", "publisher": "...", "url": "..."}]
  }
}
```

The `data` of the other events:

| Event | `data` |
| :--- | :--- |
| `submission.new` | `submission_count`, `submissions`: `[{"group": "<submit group uuid>", "at": "...", "reason": "...", "user": "<username, empty for anonymous>", "urls": [{"url": "...", "status": "new", "link": "<existing gallery, if any>", "reason": "<existing gallery's reason>"}], "extra": ["<non-URL lines>"]}]`. `status` is one of `new`, `in_queue`, `in_queue_no_archive`, `present_private`, `present_public`, `denied`, `deleted`. `extra` is only sent to staff users |
| `task.failed` | `task_type`, `failed_count`, `tasks`: `[{"id": 123, "error": "...", "reason": "...", "at": "..."}]` |
| `provider.banned` | `provider`, `ban_count`, `bans`: `[{"at": "...", "seconds": 3605, "url": "..."}]` |
| `scheduler.error` | `scheduler` (thread name), `display_name`, `error_count`, `errors`: `[{"at": "...", "error": "ValueError: ..."}]` |
| `archive_file_check.issues` | `check`: `{"id", "scope", "scope_description", "status", "check_crc32", "total", "checked", "ok", "no_crc32", "issues", "missing", "size_mismatch", "crc32_mismatch", "errors", "finished_at", "url"}`, `issues`: the first 10, `[{"archive_id", "archive_title", "kind", "zip_test", "message", "path"}]` |

The lists keep the latest 50 items; the counts include them all.

Headers: `X-Panda-Event` (the event key), `X-Panda-Delivery` (the delivery id, the same on retries) and, when the channel has a signing secret, `X-Panda-Signature: sha256=<hex HMAC-SHA256 of the raw body with the secret>`. Verify it with a constant-time comparison:

```python
import hashlib, hmac

def is_valid(body: bytes, header: str, secret: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)
```

Redirects are not followed, and any 2xx answer counts as sent. HTTPS certificates are verified, unless the channel has **Allow self-signed certificates** on.

### Blocking private addresses

By default a webhook can be any `http(s)` URL, including services on the server's own network (Home Assistant, ntfy...). On an instance where users other than the operator have `viewer.use_webhook_notifications`, that lets them make the server send requests to its local network or to the cloud metadata service. To prevent it:

```yaml
notifications:
  webhook_block_private_addresses: true
  # Optional: hosts webhooks may still reach.
  webhook_allowed_hosts:
    - homeassistant.lan      # this host name
    - '*.home.lan'           # every subdomain of home.lan
    - 192.168.1.0/24         # an IP address or CIDR network (also covers names that resolve into it)
```

Webhooks then can't reach loopback, private, link-local (`169.254.169.254`), shared (CGNAT, `100.64.0.0/10`), multicast or other non-public addresses, IPv6 included (`::1`, `fc00::/7`, `fe80::/10`, IPv4-mapped addresses). The check runs:

- When a channel is saved: the URL's host is resolved, and the form refuses it if any of its addresses is blocked.
- On each send: the host is resolved and checked again (a channel saved before the setting was turned on fails, without retries, with the reason as its error), and the address the connection is actually made to is checked too, so a name that resolves to a public address for the check and to a private one for the request (DNS rebinding) is still blocked.

Through an HTTP(S) proxy (`HTTP_PROXY`, `HTTPS_PROXY`), only the check of the resolved host applies: the proxy connects to the host itself.

## Adding an event or a channel kind

- **Event**: add an `EventType` to `viewer/notifications/events.py` (with the permission needed to receive it), its message builder to `BUILDERS` in `viewer/notifications/payloads.py`, and queue it where it happens with `queue_event()` (preferably from a signal receiver in `viewer/notifications/receivers.py`, so that code doesn't depend on notifications; the signals are in `viewer/signals.py`). For an event that can come in bursts, use `queue_operational()`: its `dedup_key` names what's throttled together, and `*_count` values and lists in the context are added up when occurrences are merged.
- **Channel kind**: add it to `NotificationChannel.Kind`, subclass `BaseChannel` in `viewer/notifications/channels.py` (registered in `CHANNEL_TYPES`), and add its settings to `KIND_FIELDS` and the fields of `viewer/notifications/forms.py`.

## Upgrading from the global Pushover settings

The old global `pushover:` section of `settings.yaml` is deprecated. Migration `0244_import_notification_settings` imports it, when enabled, as a Pushover channel of the first active superuser, and turns the profile option "Wanted gallery found" (emails) into an email channel for each user that had it on. After that, the section can be removed from `settings.yaml`.

The profile option "New submissions" (emails) is replaced the same way by migration `0249_import_submission_notification_settings`: each active user who had it on, has an email address and can approve galleries gets the `submission.new` event on an email channel to their account address (an existing one, or a new one). Migration `0250` then removes the option.
