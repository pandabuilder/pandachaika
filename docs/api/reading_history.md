# Reading history

The image viewer (`/new-image-viewer/`) can record what a user reads: reading sessions (when, for how long, and the
sequence of pages viewed) and, for every page, how many times and for how long it was viewed. It's private: every
command only sees the authenticated user's own history.

Only the viewer records it, and only when all of these are on:

1. The site setting `reading_history.enable` (off by default).
2. The user's profile option "Record my reading history" (off by default).
3. The viewer's own switch, `shift+r` or "Record reading history" in the controls, kept per browser (on by default).

Anonymous visitors are never recorded, and neither are image requests or the other archive pages.

Pages are the reader's image positions (the `position` of `archive-reader` and `archive-images`), as for bookmarks.

## How views are counted

The viewer measures how long pages are on screen. A view ends when the page changes, the tab is hidden, or recording
stops, and the finished views are sent every 30 seconds, when the tab is hidden or closed, and when recording stops.

- A view shorter than `reading_history.min_view_seconds` (1.5 by default) doesn't count, so flipping through pages
  doesn't either.
- A view longer than `reading_history.max_view_seconds` (300 by default) counts as that long: a viewer left open on a
  page doesn't add hours.
- In double page mode a view has both pages. Each page gets the full time, and the session's time counts it once.
- Views continue the user's latest session of the archive unless `reading_history.session_gap_minutes` (30 by
  default) passed since it.
- A session keeps at most `reading_history.max_session_views` views (5000) in its sequence. Later views still count in
  its totals and in the page totals.

The page totals are kept for good. Sessions are pruned after `retention.reading_history_days` (0, keep them forever,
by default), or with `manage.py prune_db --models reading_sessions --reading-history-days N`.

## Record: `POST /api/v1/?reading-progress`

What the viewer sends. A token with the `read` scope is enough: it only records the caller's own history.

```json
{
  "archive": 345,
  "views": [
    {"positions": [18], "ago_ms": 41000, "duration_ms": 6200},
    {"positions": [20, 19], "ago_ms": 34000, "duration_ms": 9100}
  ]
}
```

`ago_ms` is the time since the view started, when it was sent: the server works out the dates itself, so the
browser's clock doesn't matter. At most 500 views per request, 1 or 2 positions each, and none older than a day.

```json
{"result": "success", "session": 87, "recorded": true}
```

`recorded` is false (and `session` null) when no view was long enough to count. When the site or the user has reading
history off, it answers `403` with the error code `reading_history_disabled`, and the viewer stops sending.

## Sessions: `GET /api/v1/?reading-history`

| Parameter | |
| :--- | :--- |
| `archive` | Only this archive's sessions. |
| `q` | Text in the archive's title or Japanese title (case-insensitive). |
| `include_pages` | Include each session's sequence of views (`pages`). |
| `page`, `limit` | Pagination; `limit` is 1-100, 48 by default. |

Most recent first.

```json
{
  "objects": [
    {
      "id": 87,
      "archive": {"id": 345, "title": "Some anthology", "extracted": true, "filecount": 64,
                  "image": "https://example.org/media/thumbs/345.jpg", "url": "https://example.org/archive/345/"},
      "thumbnail": "https://example.org/media/images/thumbs/…/020.jpg",
      "started": 1796869289,
      "last_activity": 1796870102,
      "last_position": 20,
      "max_position": 24,
      "active_ms": 612000,
      "views": 31,
      "pages": [[0, 6200, 18], [7000, 9100, 20, 19]]
    }
  ],
  "has_previous": false, "has_next": false, "num_pages": 1, "count": 1, "number": 1
}
```

Dates are Unix timestamps. `thumbnail` is the resume page's thumbnail when the archive is extracted, otherwise the
archive's. `last_position` is where to resume (the first page of the latest view), and `active_ms` is
the time with pages on screen. Each entry of `pages` is `[offset_ms, duration_ms, position, (second position)]`, in
the order the views started, where `offset_ms` is relative to `started`.

## One archive: `GET /api/v1/?reading-stats=<archive id>`

The session totals and every page viewed (pages never viewed are left out), in page order.

```json
{
  "archive": 345,
  "sessions": 3,
  "active_ms": 1840000,
  "first_read": 1796500000,
  "last_read": 1796870102,
  "last_position": 20,
  "pages": [
    {"position": 18, "view_count": 4, "dwell_ms": 31000, "last_viewed": 1796869295}
  ]
}
```

`archive-reader` also gives `lastRead`, `{"position": 20, "date": 1796870102}` or null, which the viewer uses to offer
resuming where the latest session stopped.

Both commands answer `403 reading_history_disabled` while the site setting is off.

## Delete: `DELETE /api/v1/?reading-history`

Deletes the sessions and page totals, all of them or one `archive`'s (`?reading-history&archive=<id>`). It works
with the site setting off too. The profile page has a button for it as well.

```json
{"result": "success", "deleted_sessions": 3, "deleted_pages": 41}
```
