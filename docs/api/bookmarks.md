# Bookmarks

A bookmark is a page, or a range of pages, of an archive that a user wants to come back to: a favorite scene, or one
of the works collected in an anthology. Each one has an optional title and notes. Bookmarks are private: every command
only sees the authenticated user's own, and someone else's bookmark answers 404. The image viewer is their UI.

Pages are the reader's image positions (the `position` of `archive-reader` and `archive-images`). A single page has
`start_position == end_position`.

Archives with bookmarks count as the user's favorites in the `only_favorites` filters (search, RSS, archive manager)
and in `archives-quick&favorites=1`.

All commands need an authenticated user. With a token, `GET` needs the `read` scope and the others `write`.

## The Bookmark object

```json
{
  "id": 12,
  "archive": {
    "id": 345,
    "title": "Some anthology",
    "extracted": true,
    "image": "https://example.org/media/thumbs/345.jpg",
    "url": "https://example.org/archive/345/"
  },
  "start_position": 18,
  "end_position": 41,
  "title": "Second story",
  "notes": "The one with the rooftop scene.",
  "thumbnail": "https://example.org/media/images/thumbs/…/018.jpg",
  "create_date": 1796500000,
  "last_modified": 1796500000
}
```

`thumbnail` is the start page's thumbnail when the archive is extracted, otherwise the archive's.

## List: `GET /api/v1/?bookmarks`

| Parameter | |
| :--- | :--- |
| `archive` | Only this archive's bookmarks, in page order. Without it, most recently changed first. |
| `q` | Text in the bookmark's title or notes, or in the archive's title (case-insensitive). |
| `page`, `limit` | Pagination; `limit` is 1-100, 48 by default. |

```json
{"objects": [ /* Bookmark */ ], "has_previous": false, "has_next": false, "num_pages": 1, "count": 3, "number": 1}
```

## Create: `POST /api/v1/?bookmark`

```json
{"archive": 345, "start_position": 18, "end_position": 41, "title": "Second story", "notes": "…"}
```

`archive` and `start_position` are required; `end_position` defaults to `start_position`. The range must be inside
the archive's pages. Answers the new Bookmark.

## Update: `PUT /api/v1/?bookmark=<id>`

Same fields as create, all optional; only the ones sent change. The archive can't be changed, and the resulting range
must still be valid. Answers the updated Bookmark.

## Delete: `DELETE /api/v1/?bookmark=<id>`

```json
{"result": "success", "id": 12}
```
