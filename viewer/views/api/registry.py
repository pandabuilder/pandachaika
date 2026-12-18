"""Command registry for the JSON API (``/api/v1/``, and the legacy ``/api/`` and ``/jsearch/``).

A request is routed to the first command of its HTTP method whose key is in the query string (see dispatch.py), so
the order inside each method matters when a request carries several command keys. Each command also describes its
parameters, permission and body, which is what the OpenAPI document (openapi.py) is generated from.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from django.http import HttpResponse

from viewer.models import UserLongLivedToken
from viewer.views.api.handlers.bookmarks import (
    handle_delete_bookmark,
    handle_get_bookmarks,
    handle_post_bookmark,
    handle_put_bookmark,
)
from viewer.views.api.handlers.reading_history import (
    handle_delete_reading_history,
    handle_get_reading_history,
    handle_get_reading_stats,
    handle_post_reading_progress,
)
from viewer.views.api.handlers.compare import MAX_COMPARED_ARCHIVES, handle_get_compare_archives
from viewer.views.api.handlers.delete import (
    handle_delete_archive,
    handle_delete_archive_group,
    handle_delete_archive_group_entry,
    handle_delete_gallery,
    handle_delete_gid,
    handle_delete_wanted_gallery,
)
from viewer.views.api.handlers.get import (
    handle_get_archive,
    handle_get_archives,
    handle_get_at,
    handle_get_ah,
    handle_get_aof,
    handle_get_aid,
    handle_get_gallery,
    handle_get_gids,
    handle_get_gid,
    handle_get_gt,
    handle_get_sha1,
    handle_get_qa,
    handle_get_q,
    handle_get_match,
    handle_get_g,
    handle_get_gc,
    handle_get_gs,
    handle_get_gsp,
    handle_get_gd,
    handle_get_as,
    handle_get_archive_group,
    handle_get_archive_group_entry,
    handle_get_archive_group_entry_archive,
    handle_get_archive_groups,
    handle_get_downloads,
    handle_get_wanted_gallery,
    handle_get_wanted_galleries,
    handle_get_wanted_galleries_search,
    handle_get_wanted_tags,
)
from viewer.views.api.handlers.post import (
    handle_post_archive_group,
    handle_post_archive_group_entry,
    handle_post_update_metadata,
    handle_post_wanted_gallery,
)
from viewer.views.api.handlers.put import (
    handle_put_archive_group,
    handle_put_archive_group_entry,
    handle_put_gallery,
    handle_put_gid,
    handle_put_wanted_gallery,
)
from viewer.views.api.handlers.reader import (
    handle_get_archive_images,
    handle_get_archive_reader,
    handle_get_archives_browse,
    handle_get_archives_quick,
    handle_get_archives_simple,
    handle_get_me,
    handle_post_cold_storage_restore,
    handle_post_extract_archive,
    handle_post_reduce_archive,
    handle_set_archive_favorite,
)
from viewer.views.api.handlers.search import handle_get_es_facets, handle_get_es_histogram, handle_get_es_search
from viewer.services.es_search import MAX_HISTOGRAM_BUCKETS
from viewer.views.api.handlers.tasks import handle_get_task, handle_get_tasks
from viewer.views.head import archive_filter_keys, gallery_filter_keys, wanted_gallery_filter_keys


@dataclass(frozen=True)
class Param:
    """A query string parameter, as documented in the OpenAPI document."""

    name: str
    description: str = ""
    type: str = "string"
    required: bool = False
    multi: bool = False
    example: Any = None


@dataclass(frozen=True)
class Command:
    method: str
    key: str
    handler: Callable[..., HttpResponse]
    summary: str
    tag: str
    # The command key's own value. None documents a flag whose value is ignored (``?gsp`` or ``?gsp=``).
    key_param: Param | None = None
    params: tuple[Param, ...] = ()
    # Django permission(s) needed; with several, any one of them is enough.
    perm: str | tuple[str, ...] | None = None
    # GET commands are open to anonymous callers (who only see public data) unless this is set.
    auth_required: bool = False
    description: str = ""
    # JSON schema of the request body (POST/PUT/DELETE).
    body: dict[str, Any] | None = None
    # JSON schema of a successful response; a generic object/array when not given.
    response: dict[str, Any] | None = None
    # The command queues background worker tasks and answers with task_id(s) and status_url.
    queues_tasks: bool = False
    # Token scope needed, when it isn't the method's (read for GET, write for the rest).
    token_scope: str | None = None

    @property
    def requires_auth(self) -> bool:
        return self.auth_required or self.method != "GET"


def _id(key: str, what: str, multi: bool = False) -> Param:
    return Param(key, f"{what} ID{'s (repeat the parameter)' if multi else ''}.", "integer", True, multi)


def _filters(keys: Sequence[str], sortable: bool = True) -> tuple[Param, ...]:
    params = [Param(key, "Filter, same as the search page.") for key in keys if key != "tags"]
    params.append(
        Param("tags", "Comma-separated tags (at most 100 per request); prefix with ^ for exact, - to exclude, -^ for both.")
    )
    if sortable:
        params.append(Param("sort", "Sort field."))
        params.append(Param("asc_desc", "asc or desc."))
    return tuple(params)


GALLERY_FILTERS = _filters(gallery_filter_keys)
ARCHIVE_FILTERS = _filters(archive_filter_keys)
WANTED_FILTERS = _filters(wanted_gallery_filter_keys)
WANTED_TAGS = Param("tags", "Comma-separated tags (or repeat the parameter). At most 100 without authentication.")
PROVIDER = Param("provider", "Provider slug, to disambiguate a GID shared by several providers.")
INCLUDE_DOWNLOADS = Param(
    "include_downloads",
    "Include download status and progress (download_status) for each archive. "
    "Requires authentication and viewer.download_history.",
    type="boolean",
)
INCLUDE_DELETED = Param(
    "include_deleted",
    "Also return deleted galleries (only normal ones otherwise), e.g. to copy every gallery to another instance. "
    "Requires authentication.",
    type="boolean",
)
DOWNLOADING_ONLY = Param(
    "downloading_only",
    "Only include archives that are currently downloading (incomplete / active download).",
    type="boolean",
)
GALLERY_STATUS_BODY: dict[str, Any] = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string", "enum": ["deleted", "denied", "normal"]},
        "reason": {"type": "string", "maxLength": 200},
    },
}
DELETE_OPTIONS_BODY: dict[str, Any] = {
    "type": "object",
    "description": "Flags can also be passed as query parameters. Without archive flags, the archive entry and its "
    "file are deleted. delete_zipped recycles the archive instead.",
    "properties": {
        "delete_archive": {"type": "boolean"},
        "delete_file": {"type": "boolean"},
        "delete_zipped": {"type": "boolean"},
        "mark_gallery_deleted": {"type": "boolean", "description": "Needs viewer.mark_delete_gallery."},
        "mark_gallery_denied": {"type": "boolean", "description": "Needs viewer.approve_gallery."},
        "delete_gallery": {"type": "boolean", "description": "Needs viewer.delete_gallery."},
        "reason": {"type": "string", "maxLength": 200},
    },
}
ARCHIVE_REF = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
BOOKMARK_FIELDS: dict[str, Any] = {
    "start_position": {"type": "integer", "minimum": 1},
    "end_position": {"type": ["integer", "null"], "minimum": 1, "description": "Defaults to start_position."},
    "title": {"type": "string", "maxLength": 200},
    "notes": {"type": "string", "maxLength": 10000},
}
BOOKMARK_CREATE_BODY: dict[str, Any] = {
    "type": "object",
    "required": ["archive", "start_position"],
    "properties": {"archive": {"type": "integer", "description": "Archive ID."}, **BOOKMARK_FIELDS},
}
BOOKMARK_UPDATE_BODY: dict[str, Any] = {
    "type": "object",
    "description": "Fields to set; missing fields are left as they are. The archive can't be changed.",
    "properties": BOOKMARK_FIELDS,
}
BOOKMARK_RESPONSE: dict[str, Any] = {"$ref": "#/components/schemas/Bookmark"}
READING_SESSION_RESPONSE: dict[str, Any] = {"$ref": "#/components/schemas/ReadingSession"}
READING_PROGRESS_BODY: dict[str, Any] = {
    "type": "object",
    "required": ["archive", "views"],
    "properties": {
        "archive": {"type": "integer", "description": "Archive ID."},
        "views": {
            "type": "array",
            "maxItems": 500,
            "items": {
                "type": "object",
                "required": ["positions", "ago_ms", "duration_ms"],
                "properties": {
                    "positions": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1},
                        "minItems": 1,
                        "maxItems": 2,
                        "description": "The pages shown together (two in double page mode).",
                    },
                    "ago_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 86400000,
                        "description": "Milliseconds since the view started, when sent.",
                    },
                    "duration_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Milliseconds on screen. Shorter than reading_history.min_view_seconds "
                        "doesn't count; longer than max_view_seconds is capped.",
                    },
                },
            },
        },
    },
}
ARCHIVE_GROUP_ENTRY_BODY: dict[str, Any] = {
    "type": "object",
    "required": ["archive"],
    "properties": {"title": {"type": "string"}, "position": {"type": "integer"}, "archive": ARCHIVE_REF},
}
ARCHIVE_GROUP_BODY: dict[str, Any] = {
    "type": "object",
    "required": ["title"],
    "properties": {
        "title": {"type": "string"},
        "title_slug": {"type": "string", "description": "Create only."},
        "details": {"type": "string"},
        "position": {"type": "integer"},
        "public": {"type": "boolean"},
        "group_type": {"type": "string", "enum": ["static", "dynamic"]},
        "filter_params": {"type": "object", "description": "Archive filter rules (dynamic groups only)."},
        "filter_preset_id": {"type": ["integer", "null"], "description": "Linked Archive Smart View ID (dynamic groups only)."},
        "display_options": {
            "type": "object",
            "description": "Default detail page display settings.",
            "properties": {
                "view": {"type": "string", "enum": ["grid", "list", "extended"]},
                "per_page": {"type": "integer", "enum": [24, 48, 96]},
                "show_thumbnails": {"type": "boolean"},
            },
        },
        "archive_group_entries": {"type": "array", "items": ARCHIVE_GROUP_ENTRY_BODY},
    },
}
WANTED_GALLERY_BODY: dict[str, Any] = {
    "type": "object",
    "description": "Fields to set; on update, missing fields are left as they are.",
    "properties": {
        **{
            name: {"type": "string"}
            for name in (
                "title",
                "title_jpn",
                "search_title",
                "unwanted_title",
                "category",
                "reason",
                "book_type",
                "publisher",
                "match_expression",
                "exclusive_scope_name",
                "wanted_tags_accept_if_none_scope",
            )
        },
        **{
            name: {"type": "boolean"}
            for name in (
                "regexp_search_title",
                "regexp_search_title_icase",
                "regexp_unwanted_title",
                "regexp_unwanted_title_icase",
                "wanted_tags_exclusive_scope",
                "should_search",
                "keep_searching",
                "notify_when_found",
                "restricted_to_links",
                "public",
                "found",
            )
        },
        **{name: {"type": "integer"} for name in ("wanted_page_count_lower", "wanted_page_count_upper", "page_count")},
        "wait_for_time": {"type": "string", "description": "Seconds or an ISO 8601 / Django duration."},
        "release_date": {"type": "string", "description": "Timestamp, date or datetime."},
        "date_found": {"type": "string", "description": "Timestamp, date or datetime."},
        "add_to_archive_group": {"type": ["integer", "null"]},
        "wanted_tags": {"type": "array", "items": {"type": "string"}},
        "unwanted_tags": {"type": "array", "items": {"type": "string"}},
        "wanted_providers": {"type": "array", "items": {"type": "string"}},
        "unwanted_providers": {"type": "array", "items": {"type": "string"}},
        "categories": {"type": "array", "items": {"type": "string"}},
    },
}
UPDATE_METADATA_BODY: dict[str, Any] = {
    "type": "object",
    "description": "Identify the gallery with gid (plus provider), gids, gallery or archive; these can also be "
    "query parameters.",
    "properties": {
        "gid": {"type": "string"},
        "gids": {"type": "array", "items": {"type": "string"}},
        "provider": {"type": "string"},
        "gallery": {"type": "integer"},
        "archive": {"type": "integer"},
        "reason": {"type": "string", "maxLength": 200},
    },
}
TAG_ARCHIVES = "Archives"
TAG_GALLERIES = "Galleries"
TAG_GROUPS = "Archive groups"
TAG_WANTED = "Wanted galleries"
TAG_READER = "Reader"
TAG_TASKS = "Tasks"
TAG_USER = "User"
TAG_SEARCH = "Search"

ES_SEARCH_PARAMS = (
    Param("q", "Text searched in titles and tags (simple query syntax: \"phrase\", -exclude, a | b, prefix*)."),
    Param("tag", "Full tag (scope:name) the results must have; prefix with - to exclude. Comma-separated or repeated.", multi=True),
    Param("category", "Facet value; repeat for several (OR-ed), prefix with - to exclude.", multi=True),
    Param("reason", "Facet value; repeat for several (OR-ed), prefix with - to exclude.", multi=True),
    Param("source_type", "Archives only. Facet value; repeat for several, prefix with - to exclude.", multi=True),
    Param("provider", "Galleries only. Facet value; repeat for several, prefix with - to exclude.", multi=True),
    Param("uploader", "Galleries only. Facet value; repeat for several, prefix with - to exclude.", multi=True),
    Param("expunged", "Galleries only. true or false.", multi=True),
    Param("disowned", "Galleries only. true or false.", multi=True),
    Param("public", "Authenticated callers only. true or false.", multi=True),
    Param("size_from", "File size in bytes, inclusive.", "integer"),
    Param("size_to", "File size in bytes, inclusive.", "integer"),
    Param("image_count_from", type="integer"),
    Param("image_count_to", type="integer"),
    Param("rating_from", "Galleries only.", "number"),
    Param("rating_to", "Galleries only.", "number"),
    Param("posted_from", "Date (YYYY-MM-DD) the gallery was posted."),
    Param("posted_to", "Date (YYYY-MM-DD), inclusive."),
    Param("published_from", "Archives only. Date (YYYY-MM-DD) the archive was made public."),
    Param("published_to", "Archives only. Date (YYYY-MM-DD), inclusive."),
    Param("created_from", "Authenticated callers only. Date (YYYY-MM-DD) the item was added."),
    Param("created_to", "Authenticated callers only. Date (YYYY-MM-DD), inclusive."),
)
# Paging and ordering the hits.
ES_HITS_PARAMS = (
    Param("sort", "relevance, size, image_count, and per index public_date, original_date (archives), "
          "posted_date, rating (galleries), create_date (authenticated callers)."),
    Param("order", "asc or desc (default)."),
    Param("page", type="integer"),
    Param("limit", "1-100, default 24.", "integer"),
)
# What the facets list.
ES_FACET_PARAMS = (
    Param("facet_size", "Number of values listed per facet, 1-200, default 10 (boolean facets list both).", "integer"),
    Param("tag_facet_size", "Number of tags in the tag facet, 0-500, default 40.", "integer"),
    Param("tag_filter", "Only list tags containing this text in the tag facet."),
    Param("facets", "Only count these facets (comma-separated names, tags for the tag facet), without the range "
          "bounds and totals: to list more values of one facet.", multi=True),
)

GET_COMMANDS: list[Command] = [
    # Newer commands go first: their keys can't appear in older requests, and a request such as
    # ?archives-simple&q=... must not be taken by the q command.
    Command(
        "GET",
        "es-histogram",
        handle_get_es_histogram,
        "Histogram of the archive or gallery Elasticsearch index over a date field",
        TAG_SEARCH,
        key_param=Param("es-histogram", "Index: archive or gallery.", required=True),
        params=(
            *ES_SEARCH_PARAMS,
            Param("field", "Date to count by: posted (default), published (archives), created (authenticated)."),
            Param("interval", "year (default), quarter, month, week or day."),
            Param("stack", "Split each bar by tags or by a facet (category, reason, source_type, provider, ...)."),
            Param("stack_filter", "Only stack by values containing this text."),
            Param("stack_size", "Number of values to stack by, 1-8 (default 8), the most frequent ones.", "integer"),
        ),
        description="Counts the items matching the same filters as es-search (all selections applied) per period. "
        "With stack, each bar is split by the most frequent values over the whole result, the same values in every "
        "bar; other is the rest (not given for tags, where an item counts once per tag). Answers 400 when the "
        f"histogram would have more than {MAX_HISTOGRAM_BUCKETS} bars.",
    ),
    Command(
        "GET",
        "es-search",
        handle_get_es_search,
        "Faceted search of the archive or gallery Elasticsearch index",
        TAG_SEARCH,
        key_param=Param("es-search", "Index to search: archive or gallery.", required=True),
        params=(
            *ES_SEARCH_PARAMS,
            *ES_HITS_PARAMS,
            Param("aggs", "0 to skip the facets, range bounds and totals (faster: see es-facets)."),
            *ES_FACET_PARAMS,
        ),
        description="Search with facets (counts per value, ignoring the facet's own selection), range bounds and "
        "totals. The query is built by the server from these parameters only. Anonymous callers only match public "
        "items; authenticated callers match every indexed item and can filter and sort by public and create date. "
        "The schema key lists the facets, ranges and sorts available to the caller. Pages stop at the index's "
        "max_result_window. Answers 404 index_not_found when the index doesn't exist on this instance, and 503 "
        "search_unavailable when Elasticsearch is disabled or unreachable. Counting the facets over a large index takes "
        "much longer than the hits: a client can ask for the hits with aggs=0 and the facets with es-facets, and show "
        "each as it arrives.",
    ),
    Command(
        "GET",
        "es-facets",
        handle_get_es_facets,
        "Facets, range bounds and totals of an Elasticsearch search, without the hits",
        TAG_SEARCH,
        key_param=Param("es-facets", "Index: archive or gallery.", required=True),
        params=(*ES_SEARCH_PARAMS, *ES_FACET_PARAMS),
        description="The facets, ranges and totals keys of es-search for the same filters, plus facets_more (whether "
        "a facet has more values than listed, to ask for them with a larger facet_size or tag_facet_size). With "
        "facets, only those facets are counted. Elasticsearch keeps these answers cached until the index changes.",
    ),
    Command(
        "GET",
        "task",
        handle_get_task,
        "Status of a background task",
        TAG_TASKS,
        key_param=_id("task", "Task"),
        auth_required=True,
        description="Status, timestamps (Unix seconds), error message and result summary of a task queued by a "
        "write command. Only staff and the user who queued the task can see it.",
        response={"$ref": "#/components/schemas/Task"},
    ),
    Command(
        "GET",
        "tasks",
        handle_get_tasks,
        "Status of several background tasks",
        TAG_TASKS,
        key_param=Param("tasks", "Comma-separated task IDs (or repeat the parameter), at most 500.", required=True),
        auth_required=True,
        description="Tasks you can't see, or that don't exist, are reported with status missing.",
        response={"$ref": "#/components/schemas/TaskBatch"},
    ),
    Command("GET", "me", handle_get_me, "The authenticated user", TAG_USER, auth_required=True),
    # Before the archive and q commands: those keys are also this command's parameters.
    Command(
        "GET",
        "bookmarks",
        handle_get_bookmarks,
        "The authenticated user's bookmarked pages",
        TAG_USER,
        params=(
            Param("archive", "Only this archive's bookmarks, in page order.", "integer"),
            Param("q", "Text in the bookmark's title or notes, or the archive's title."),
            Param("page", type="integer"),
            Param("limit", "1-100, default 48.", "integer"),
        ),
        auth_required=True,
        description="Most recently changed first, unless filtered by archive.",
        response={
            "type": "object",
            "properties": {
                "objects": {"type": "array", "items": BOOKMARK_RESPONSE},
                "has_previous": {"type": "boolean"},
                "has_next": {"type": "boolean"},
                "num_pages": {"type": "integer"},
                "count": {"type": "integer"},
                "number": {"type": "integer"},
            },
        },
    ),
    # Before the archive and q commands: those keys are also this command's parameters.
    Command(
        "GET",
        "reading-history",
        handle_get_reading_history,
        "The authenticated user's reading sessions in the image viewer",
        TAG_USER,
        params=(
            Param("archive", "Only this archive's sessions.", "integer"),
            Param("q", "Text in the archive's title (or Japanese title)."),
            Param("include_pages", "Include each session's sequence of page views.", "boolean"),
            Param("page", type="integer"),
            Param("limit", "1-100, default 48.", "integer"),
        ),
        auth_required=True,
        description="Most recent first. 403 reading_history_disabled when the site has reading history off.",
        response={
            "type": "object",
            "properties": {
                "objects": {"type": "array", "items": READING_SESSION_RESPONSE},
                "has_previous": {"type": "boolean"},
                "has_next": {"type": "boolean"},
                "num_pages": {"type": "integer"},
                "count": {"type": "integer"},
                "number": {"type": "integer"},
            },
        },
    ),
    Command(
        "GET",
        "reading-stats",
        handle_get_reading_stats,
        "The authenticated user's reading history of one archive",
        TAG_USER,
        key_param=_id("reading-stats", "Archive"),
        auth_required=True,
        description="Session totals, and how many times and how long each page was viewed (pages never viewed are "
        "left out). 403 reading_history_disabled when the site has reading history off.",
        response={
            "type": "object",
            "properties": {
                "archive": {"type": "integer"},
                "sessions": {"type": "integer"},
                "active_ms": {"type": "integer"},
                "first_read": {"type": ["integer", "null"], "description": "Unix timestamp."},
                "last_read": {"type": ["integer", "null"], "description": "Unix timestamp."},
                "last_position": {"type": ["integer", "null"]},
                "pages": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "position": {"type": "integer"},
                            "view_count": {"type": "integer"},
                            "dwell_ms": {"type": "integer"},
                            "last_viewed": {"type": "integer", "description": "Unix timestamp."},
                        },
                    },
                },
            },
        },
    ),
    Command(
        "GET",
        "downloads",
        handle_get_downloads,
        "Paginated server download events",
        TAG_ARCHIVES,
        params=(
            Param(
                "status",
                "Filter by status: in_progress (default, active queued+in_progress), queued, downloading, completed, failed, cancelled, or all.",
            ),
            Param("page", type="integer"),
            Param("limit", "1-100, default 48.", "integer"),
        ),
        auth_required=True,
        perm="viewer.download_history",
        description="Lists server DownloadEvent items (active downloads by default), mirroring `/downloads/` with Bearer token support.",
    ),
    # Before the archive command: its archive filter uses the archive parameter.
    Command(
        "GET",
        "archive-groups",
        handle_get_archive_groups,
        "Paginated archive groups",
        TAG_GROUPS,
        params=(
            Param("title", "Substring match on the group title."),
            Param("archive", "Only static groups containing this archive ID.", "integer"),
            Param("group_type", "static or dynamic."),
            Param("page", type="integer"),
            Param("limit", "1-100, default 48.", "integer"),
        ),
        description="Lists public archive groups for anonymous callers, or all groups when authenticated.",
        response={
            "type": "object",
            "properties": {
                "objects": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "title": {"type": "string"},
                            "title_slug": {"type": "string"},
                            "details": {"type": "string"},
                            "position": {"type": ["integer", "null"]},
                            "public": {"type": "boolean"},
                            "group_type": {"type": "string", "enum": ["static", "dynamic"]},
                            "entry_count": {"type": "integer"},
                            "image": {"type": ["string", "null"]},
                            "create_date": {"type": "integer"},
                            "last_modified": {"type": "integer"},
                            "url": {"type": "string"},
                        },
                    },
                },
                "has_previous": {"type": "boolean"},
                "has_next": {"type": "boolean"},
                "num_pages": {"type": "integer"},
                "count": {"type": "integer"},
                "number": {"type": "integer"},
            },
        },
    ),
    Command(
        "GET",
        "archive-reader",
        handle_get_archive_reader,
        "Archive details for the image viewer",
        TAG_READER,
        key_param=_id("archive-reader", "Archive"),
        params=(Param("position", "Position of the startImage to include (default 1).", "integer"),),
        auth_required=True,
        description=(
            "`readable` tells whether the viewer can show the archive: it's extracted, or the instance has "
            "`viewer_read_from_zip` on and every page has its zip entry stored. `startImage` is null when it isn't "
            "readable."
        ),
    ),
    Command(
        "GET",
        "archive-images",
        handle_get_archive_images,
        "Images of an archive, extracted or read from the zip",
        TAG_READER,
        key_param=_id("archive-images", "Archive"),
        params=(Param("i", "Image position (repeat the parameter); results keep this order.", "integer", True, True),),
        auth_required=True,
        description=(
            "Extracted images link to their file. With `viewer_read_from_zip` on, the images that aren't extracted "
            "are listed too, linking to the image view, which reads them from the zip."
        ),
    ),
    Command(
        "GET",
        "archives-browse",
        handle_get_archives_browse,
        "Paginated archive list, filtered like the archive search page",
        TAG_READER,
        params=(*ARCHIVE_FILTERS, Param("page", type="integer"), Param("limit", "1-100, default 48.", "integer")),
        auth_required=True,
    ),
    Command(
        "GET",
        "archives-quick",
        handle_get_archives_quick,
        "Paginated quick archive search",
        TAG_READER,
        params=(
            Param("title"),
            Param("q", "Space-separated tag terms (^ exact, - exclude)."),
            Param("filename"),
            Param("rating_from", type="number"),
            Param("rating_to", type="number"),
            Param("filecount_from", type="integer"),
            Param("filecount_to", type="integer"),
            Param("filesize_from", type="integer"),
            Param("filesize_to", type="integer"),
            Param("posted_from"),
            Param("posted_to"),
            Param("match_type"),
            Param("source_type"),
            Param("extracted", "Only extracted archives."),
            Param("favorites", "Favorite group of the authenticated user.", "integer"),
            Param("order", "create_date (default), rating, posted, or another archive field."),
            Param("asc", "Ascending order."),
            Param("page", type="integer"),
            Param("limit", "1-100, default 48.", "integer"),
        ),
        auth_required=True,
    ),
    Command(
        "GET",
        "compare-archives",
        handle_get_compare_archives,
        "Archives, their images and image hashes, to compare them",
        TAG_ARCHIVES,
        params=(
            Param("pk", f"Archive ID (repeat the parameter), at most {MAX_COMPARED_ARCHIVES}.", "integer", True, True),
            Param(
                "algos",
                "Hash algorithm (repeat the parameter): sha1 or phash; others are ignored. Defaults to both.",
                multi=True,
            ),
        ),
        description="Images and hashes are keyed by image position. Hashes come from stored Image.sha1 and Image.phash "
        "values. Anonymous callers only see public archives, and only get image URLs for extracted images.",
        response={
            "type": "object",
            "properties": {
                "archives": {"type": "array", "items": {"type": "object"}},
                "algorithms": {"type": "array", "items": {"type": "string"}, "description": "Algorithms used."},
                "hashes": {
                    "type": "object",
                    "description": "Algorithm -> archive ID -> image position -> hash.",
                    "additionalProperties": {
                        "type": "object",
                        "additionalProperties": {"type": "object", "additionalProperties": {"type": "string"}},
                    },
                },
            },
        },
    ),
    Command(
        "GET",
        "archives-simple",
        handle_get_archives_simple,
        "Archive IDs and titles matching a title or tags",
        TAG_READER,
        params=(Param("q", "Title words or comma-separated tags."),),
    ),
    Command(
        "GET",
        "archive",
        handle_get_archive,
        "Archive details",
        TAG_ARCHIVES,
        key_param=_id("archive", "Archive"),
    ),
    Command(
        "GET",
        "archives",
        handle_get_archives,
        "Several archives",
        TAG_ARCHIVES,
        key_param=_id("archives", "Archive", multi=True),
    ),
    Command("GET", "at", handle_get_at, "Sorted tags of an archive", TAG_ARCHIVES, key_param=_id("at", "Archive")),
    Command("GET", "ah", handle_get_ah, "Image SHA-1 hashes of an archive", TAG_ARCHIVES, key_param=_id("ah", "Archive")),
    Command(
        "GET",
        "aof",
        handle_get_aof,
        "Non-image files inside an archive",
        TAG_ARCHIVES,
        key_param=_id("aof", "Archive"),
    ),
    Command(
        "GET",
        "aid",
        handle_get_aid,
        "Per-image metadata of archives",
        TAG_ARCHIVES,
        key_param=_id("aid", "Archive", multi=True),
    ),
    Command(
        "GET",
        "gallery",
        handle_get_gallery,
        "Gallery by internal ID",
        TAG_GALLERIES,
        key_param=_id("gallery", "Gallery"),
        params=(INCLUDE_DOWNLOADS, DOWNLOADING_ONLY),
    ),
    Command(
        "GET",
        "gids",
        handle_get_gids,
        "Galleries by provider GID",
        TAG_GALLERIES,
        key_param=Param(
            "gids",
            "Provider GID (repeat the parameter). At most 100 without authentication.",
            required=True,
            multi=True,
        ),
        params=(PROVIDER, INCLUDE_DOWNLOADS, DOWNLOADING_ONLY),
    ),
    Command(
        "GET",
        "gid",
        handle_get_gid,
        "Gallery by provider GID",
        TAG_GALLERIES,
        key_param=Param("gid", "Provider GID.", required=True),
        params=(PROVIDER, INCLUDE_DOWNLOADS, DOWNLOADING_ONLY),
    ),
    Command("GET", "gt", handle_get_gt, "Sorted tags of a gallery", TAG_GALLERIES, key_param=_id("gt", "Gallery")),
    Command(
        "GET",
        "sha1",
        handle_get_sha1,
        "Archives containing an image with this SHA-1",
        TAG_ARCHIVES,
        key_param=Param("sha1", "Image SHA-1 hash.", required=True),
    ),
    Command(
        "GET",
        "qa",
        handle_get_qa,
        "Filtered archive search (compact results)",
        TAG_ARCHIVES,
        params=ARCHIVE_FILTERS,
    ),
    Command(
        "GET",
        "q",
        handle_get_q,
        "Title and tag archive search (compact results)",
        TAG_ARCHIVES,
        key_param=Param("q", "Title words or comma-separated tags.", required=True),
    ),
    Command(
        "GET",
        "match",
        handle_get_match,
        "Filtered gallery search for matchers",
        TAG_GALLERIES,
        params=GALLERY_FILTERS,
    ),
    Command("GET", "g", handle_get_g, "Filtered gallery search (minimal results)", TAG_GALLERIES, params=GALLERY_FILTERS),
    Command(
        "GET",
        "gc",
        handle_get_gc,
        "Filtered gallery search (crawler metadata)",
        TAG_GALLERIES,
        params=GALLERY_FILTERS,
    ),
    Command(
        "GET",
        "gs",
        handle_get_gs,
        "Filtered gallery search with archives",
        TAG_GALLERIES,
        params=(*GALLERY_FILTERS, INCLUDE_DELETED),
    ),
    Command(
        "GET",
        "gsp",
        handle_get_gsp,
        "Paginated gallery search with archives",
        TAG_GALLERIES,
        params=(
            *GALLERY_FILTERS,
            INCLUDE_DELETED,
            Param("page", type="integer"),
            Param("count", "Page size: 24, 48 (default), 100, 200 or 300.", "integer"),
        ),
    ),
    Command(
        "GET",
        "gd",
        handle_get_gd,
        "Gallery details with archive downloads",
        TAG_GALLERIES,
        key_param=_id("gd", "Gallery"),
    ),
    Command(
        "GET",
        "as",
        handle_get_as,
        "Archive search, grouped by gallery",
        TAG_ARCHIVES,
        params=ARCHIVE_FILTERS,
    ),
    Command(
        "GET",
        "archive-group",
        handle_get_archive_group,
        "Archive group with its entries",
        TAG_GROUPS,
        key_param=_id("archive-group", "Archive group"),
    ),
    Command(
        "GET",
        "archive-group-entry",
        handle_get_archive_group_entry,
        "Archive group entry",
        TAG_GROUPS,
        key_param=_id("archive-group-entry", "Archive group entry"),
    ),
    Command(
        "GET",
        "archive-group-entry-archive",
        handle_get_archive_group_entry_archive,
        "Archive formatted as an archive group entry",
        TAG_GROUPS,
        key_param=_id("archive-group-entry-archive", "Archive"),
    ),
    Command(
        "GET",
        "wanted-gallery",
        handle_get_wanted_gallery,
        "Wanted gallery",
        TAG_WANTED,
        key_param=_id("wanted-gallery", "Wanted gallery"),
        params=(Param("include_found_galleries", "Include the found galleries."),),
    ),
    Command(
        "GET",
        "wanted-galleries",
        handle_get_wanted_galleries,
        "Several wanted galleries",
        TAG_WANTED,
        key_param=Param(
            "wanted-galleries",
            "Wanted gallery IDs (repeat the parameter). At most 100 without authentication.",
            "integer",
            True,
            True,
        ),
        params=(Param("include_found_galleries", "Include the found galleries."),),
    ),
    Command(
        "GET",
        "wanted-galleries-search",
        handle_get_wanted_galleries_search,
        "Filtered wanted gallery search",
        TAG_WANTED,
        params=WANTED_FILTERS,
        description="Unpaginated. Without authentication, only the first 200 results are returned.",
    ),
    Command(
        "GET",
        "wanted-tags",
        handle_get_wanted_tags,
        "Wanted galleries by wanted tag",
        TAG_WANTED,
        params=(WANTED_TAGS,),
    ),
    Command(
        "GET",
        "wanted-tags-search",
        handle_get_wanted_tags,
        "Wanted galleries by wanted tag (alias of wanted-tags)",
        TAG_WANTED,
        params=(WANTED_TAGS,),
    ),
]

POST_COMMANDS: list[Command] = [
    Command(
        "POST",
        "reading-progress",
        handle_post_reading_progress,
        "Record pages viewed in the image viewer",
        TAG_USER,
        description="Sent by the image viewer when the site (reading_history.enable) and the user's profile have "
        "reading history on; 403 reading_history_disabled otherwise. Tokens with the read scope are enough: it "
        "only records the caller's own history. The views continue the user's latest session of the archive "
        "unless reading_history.session_gap_minutes passed since it.",
        body=READING_PROGRESS_BODY,
        response={
            "type": "object",
            "properties": {
                "result": {"type": "string"},
                "session": {"type": ["integer", "null"], "description": "The session the views were added to."},
                "recorded": {"type": "boolean", "description": "False when no view was long enough to count."},
            },
        },
        token_scope=UserLongLivedToken.SCOPE_READ,
    ),
    Command(
        "POST",
        "bookmark",
        handle_post_bookmark,
        "Bookmark a page or range of pages of an archive",
        TAG_USER,
        body=BOOKMARK_CREATE_BODY,
        response=BOOKMARK_RESPONSE,
    ),
    Command(
        "POST",
        "update-metadata",
        handle_post_update_metadata,
        "Queue a gallery metadata update",
        TAG_GALLERIES,
        perm="viewer.update_metadata",
        params=(Param("gid"), Param("gids", multi=True), PROVIDER, Param("gallery", type="integer"), Param("archive")),
        body=UPDATE_METADATA_BODY,
        queues_tasks=True,
    ),
    Command(
        "POST",
        "archive-favorite",
        handle_set_archive_favorite,
        "Favorite or unfavorite an archive for the authenticated user",
        TAG_USER,
        key_param=_id("archive-favorite", "Archive"),
        params=(Param("favorite_group", "Favorite group (default 1; 0 unfavorites).", "integer"),),
        body={
            "type": "object",
            "properties": {
                "favorite_group": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Favorite group number (default 1; 0 removes favorite).",
                },
            },
        },
        response={
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "favorite_group": {"type": "integer"},
                "favorite": {"type": "boolean"},
            },
        },
    ),
    Command(
        "POST",
        "cold-storage-restore",
        handle_post_cold_storage_restore,
        "Queue a cold storage restore for an offloaded archive",
        TAG_ARCHIVES,
        key_param=_id("cold-storage-restore", "Archive"),
        params=(Param("reason", "Optional reason recorded on the event and task."),),
        body={
            "type": "object",
            "properties": {"reason": {"type": "string", "maxLength": 200}},
        },
        description="Staff only. Requires cold storage to be enabled and configured.",
        queues_tasks=True,
    ),
    Command(
        "POST",
        "extract-archive",
        handle_post_extract_archive,
        "Queue extraction of an archive's images",
        TAG_READER,
        key_param=_id("extract-archive", "Archive"),
        perm="viewer.expand_archive",
        params=(Param("resized", type="boolean", description="Extract resized images when enabled."),),
        queues_tasks=True,
    ),
    Command(
        "POST",
        "reduce-archive",
        handle_post_reduce_archive,
        "Queue removal of an archive's extracted images",
        TAG_READER,
        key_param=_id("reduce-archive", "Archive"),
        perm="viewer.expand_archive",
        queues_tasks=True,
    ),
    Command(
        "POST",
        "archive-group",
        handle_post_archive_group,
        "Create an archive group",
        TAG_GROUPS,
        perm="viewer.change_archivegroup",
        body=ARCHIVE_GROUP_BODY,
    ),
    Command(
        "POST",
        "archive-group-entry",
        handle_post_archive_group_entry,
        "Add an entry to an archive group",
        TAG_GROUPS,
        key_param=_id("archive-group-entry", "Archive group"),
        perm="viewer.change_archivegroupentry",
        body=ARCHIVE_GROUP_ENTRY_BODY,
    ),
    Command(
        "POST",
        "wanted-gallery",
        handle_post_wanted_gallery,
        "Create a wanted gallery",
        TAG_WANTED,
        perm="viewer.add_wantedgallery",
        body=WANTED_GALLERY_BODY,
    ),
]

PUT_COMMANDS: list[Command] = [
    Command(
        "PUT",
        "archive-favorite",
        handle_set_archive_favorite,
        "Set the authenticated user's favorite group for an archive",
        TAG_USER,
        key_param=_id("archive-favorite", "Archive"),
        params=(Param("favorite_group", "Favorite group (default 1; 0 unfavorites).", "integer"),),
        body={
            "type": "object",
            "properties": {
                "favorite_group": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Favorite group number (default 1; 0 removes favorite).",
                },
            },
        },
        response={
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "favorite_group": {"type": "integer"},
                "favorite": {"type": "boolean"},
            },
        },
    ),
    Command(
        "PUT",
        "bookmark",
        handle_put_bookmark,
        "Update one of your bookmarks",
        TAG_USER,
        key_param=_id("bookmark", "Bookmark"),
        body=BOOKMARK_UPDATE_BODY,
        response=BOOKMARK_RESPONSE,
    ),
    Command(
        "PUT",
        "archive-group",
        handle_put_archive_group,
        "Update an archive group and its entries",
        TAG_GROUPS,
        key_param=_id("archive-group", "Archive group"),
        perm="viewer.change_archivegroup",
        body=ARCHIVE_GROUP_BODY,
    ),
    Command(
        "PUT",
        "archive-group-entry",
        handle_put_archive_group_entry,
        "Update an archive group entry",
        TAG_GROUPS,
        key_param=_id("archive-group-entry", "Archive group entry"),
        perm="viewer.change_archivegroupentry",
        body=ARCHIVE_GROUP_ENTRY_BODY,
    ),
    Command(
        "PUT",
        "wanted-gallery",
        handle_put_wanted_gallery,
        "Update a wanted gallery",
        TAG_WANTED,
        key_param=_id("wanted-gallery", "Wanted gallery"),
        perm="viewer.change_wantedgallery",
        body=WANTED_GALLERY_BODY,
    ),
    Command(
        "PUT",
        "gid",
        handle_put_gid,
        "Change a gallery's status, by provider GID",
        TAG_GALLERIES,
        key_param=Param("gid", "Provider GID.", required=True),
        params=(PROVIDER,),
        perm=("viewer.mark_delete_gallery", "viewer.approve_gallery"),
        description="deleted and normal need viewer.mark_delete_gallery, denied needs viewer.approve_gallery.",
        body=GALLERY_STATUS_BODY,
    ),
    Command(
        "PUT",
        "gallery",
        handle_put_gallery,
        "Change a gallery's status, by internal ID",
        TAG_GALLERIES,
        key_param=_id("gallery", "Gallery"),
        perm=("viewer.mark_delete_gallery", "viewer.approve_gallery"),
        description="deleted and normal need viewer.mark_delete_gallery, denied needs viewer.approve_gallery.",
        body=GALLERY_STATUS_BODY,
    ),
]

DELETE_COMMANDS: list[Command] = [
    Command(
        "DELETE",
        "reading-history",
        handle_delete_reading_history,
        "Delete your reading history",
        TAG_USER,
        params=(Param("archive", "Only this archive's history.", "integer"),),
        description="Deletes the sessions and the page totals.",
        response={
            "type": "object",
            "properties": {
                "result": {"type": "string"},
                "deleted_sessions": {"type": "integer"},
                "deleted_pages": {"type": "integer"},
            },
        },
    ),
    Command(
        "DELETE",
        "bookmark",
        handle_delete_bookmark,
        "Delete one of your bookmarks",
        TAG_USER,
        key_param=_id("bookmark", "Bookmark"),
    ),
    Command(
        "DELETE",
        "archive-group",
        handle_delete_archive_group,
        "Delete an archive group",
        TAG_GROUPS,
        key_param=_id("archive-group", "Archive group"),
        perm="viewer.delete_archivegroup",
    ),
    Command(
        "DELETE",
        "archive-group-entry",
        handle_delete_archive_group_entry,
        "Delete an archive group entry",
        TAG_GROUPS,
        key_param=_id("archive-group-entry", "Archive group entry"),
        perm="viewer.delete_archivegroupentry",
    ),
    Command(
        "DELETE",
        "wanted-gallery",
        handle_delete_wanted_gallery,
        "Delete a wanted gallery",
        TAG_WANTED,
        key_param=_id("wanted-gallery", "Wanted gallery"),
        perm="viewer.delete_wantedgallery",
    ),
    Command(
        "DELETE",
        "archive",
        handle_delete_archive,
        "Queue an archive's deletion",
        TAG_ARCHIVES,
        key_param=_id("archive", "Archive"),
        perm="viewer.delete_archive",
        body=DELETE_OPTIONS_BODY,
        queues_tasks=True,
    ),
    Command(
        "DELETE",
        "gid",
        handle_delete_gid,
        "Queue the deletion of a gallery's archives, by provider GID",
        TAG_GALLERIES,
        key_param=Param("gid", "Provider GID.", required=True),
        params=(PROVIDER, Param("archive_ids", "Only these archives of the gallery.", "integer", multi=True)),
        perm="viewer.delete_archive",
        body=DELETE_OPTIONS_BODY,
        queues_tasks=True,
    ),
    Command(
        "DELETE",
        "gallery",
        handle_delete_gallery,
        "Queue the deletion of a gallery's archives, by internal ID",
        TAG_GALLERIES,
        key_param=_id("gallery", "Gallery"),
        params=(Param("archive_ids", "Only these archives of the gallery.", "integer", multi=True),),
        perm="viewer.delete_archive",
        body=DELETE_OPTIONS_BODY,
        queues_tasks=True,
    ),
]

COMMANDS: dict[str, list[Command]] = {
    "GET": GET_COMMANDS,
    "POST": POST_COMMANDS,
    "PUT": PUT_COMMANDS,
    "DELETE": DELETE_COMMANDS,
}
