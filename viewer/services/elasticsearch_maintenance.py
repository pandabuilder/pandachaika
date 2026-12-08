"""Elasticsearch index maintenance: recreate and fill the indices, and report on the cluster's health.

Shared by the Elasticsearch Maintenance page (through the ``elasticsearch_maintenance`` worker task) and the
``push-to-index`` management command, so both run the same operations.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import logging
import time
import typing
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings
from django.db import models

from core.base.types import DataDict
from viewer.services.elasticsearch_index import ElasticsearchIndexService

logger = logging.getLogger(__name__)

TASK_TYPE = "elasticsearch_maintenance"
DEFAULT_BULK_SIZE = 500
MAX_BULK_SIZE = 10000
# Seconds the page waits on each Elasticsearch call; the overview must not hang the request when the cluster is down.
OVERVIEW_TIMEOUT = 5


@dataclass(frozen=True)
class ManagedIndex:
    """An index this application owns, and how it's built."""

    key: str
    label: str
    icon: str
    description: str
    enabled_setting: str
    name_setting: str
    default_name: str
    # Whether the index can be filled from the database (the match index only holds temporary documents).
    can_push: bool

    @property
    def index_name(self) -> str:
        return str(getattr(settings, self.name_setting, self.default_name))

    @property
    def enabled(self) -> bool:
        return bool(getattr(settings, self.enabled_setting, False))


MANAGED_INDICES: tuple[ManagedIndex, ...] = (
    ManagedIndex(
        key="archive",
        label="Archives",
        icon="fa-file-archive",
        description="Advanced search (Archive) and the archive API.",
        enabled_setting="ES_ENABLED",
        name_setting="ES_INDEX_NAME",
        default_name="viewer",
        can_push=True,
    ),
    ManagedIndex(
        key="gallery",
        label="Galleries",
        icon="fa-images",
        description="Advanced search (Gallery) and the gallery API.",
        enabled_setting="ES_ENABLED",
        name_setting="ES_GALLERY_INDEX_NAME",
        default_name="viewer_gallery",
        can_push=True,
    ),
    ManagedIndex(
        key="content",
        label="Content",
        icon="fa-comment-dots",
        description="Content Search: page transcripts and metrics from manga-extractor.",
        enabled_setting="ES_CONTENT_ENABLED",
        name_setting="ES_CONTENT_INDEX_NAME",
        default_name="viewer_content",
        can_push=True,
    ),
    ManagedIndex(
        key="match",
        label="Match",
        icon="fa-crosshairs",
        description="Scratch index for wanted match expressions and banned queries. Documents are temporary.",
        enabled_setting="ES_MATCH_ENABLED",
        name_setting="ES_MATCH_INDEX_NAME",
        default_name="viewer_match",
        can_push=False,
    ),
)
MANAGED_INDICES_BY_KEY: dict[str, ManagedIndex] = {index.key: index for index in MANAGED_INDICES}

# Every operation, in the order they run: each index is recreated before it's filled.
OPERATION_ORDER: tuple[str, ...] = (
    "recreate_match",
    "recreate_archive",
    "push_archive",
    "recreate_gallery",
    "push_gallery",
    "recreate_content",
    "push_content",
)

# Named sets of operations the page offers.
PRESETS: dict[str, tuple[str, ...]] = {
    **{op: (op,) for op in OPERATION_ORDER},
    "rebuild_archive": ("recreate_archive", "push_archive"),
    "rebuild_gallery": ("recreate_gallery", "push_gallery"),
    "rebuild_content": ("recreate_content", "push_content"),
    "rebuild_all": OPERATION_ORDER,
}


def operation_index(operation: str) -> ManagedIndex:
    return MANAGED_INDICES_BY_KEY[operation.split("_", 1)[1]]


def operation_label(operation: str) -> str:
    verb, _, key = operation.partition("_")
    return "{} {} index".format("Recreate" if verb == "recreate" else "Push", MANAGED_INDICES_BY_KEY[key].label.lower())


def normalize_operations(operations: Iterable[str]) -> list[str]:
    """Validate the operations and sort them in running order. Raises ValueError on an unknown one."""
    requested = set(operations)
    unknown = requested.difference(OPERATION_ORDER)
    if unknown:
        raise ValueError("Unknown Elasticsearch operation(s): {}".format(", ".join(sorted(unknown))))
    if not requested:
        raise ValueError("No Elasticsearch operation selected.")
    return [op for op in OPERATION_ORDER if op in requested]


def operations_for_preset(preset: str) -> list[str]:
    if preset not in PRESETS:
        raise ValueError("Unknown Elasticsearch operation: {}".format(preset))
    return list(PRESETS[preset])


def parse_bulk_size(value: typing.Any) -> int:
    try:
        size = int(value)
    except (TypeError, ValueError):
        return DEFAULT_BULK_SIZE
    if size <= 0:
        return DEFAULT_BULK_SIZE
    return min(size, MAX_BULK_SIZE)


def describe_operations(operations: Iterable[str]) -> str:
    ops = list(operations)
    if set(ops) == set(OPERATION_ORDER):
        return "Rebuild all indices"
    keys: dict[str, set[str]] = {}
    for op in ops:
        verb, _, key = op.partition("_")
        keys.setdefault(key, set()).add(verb)
    parts = []
    for key, verbs in keys.items():
        label = MANAGED_INDICES_BY_KEY[key].label.lower()
        if verbs == {"recreate", "push"}:
            parts.append("rebuild {}".format(label))
        elif "recreate" in verbs:
            parts.append("recreate {}".format(label))
        else:
            parts.append("push {}".format(label))
    text = ", ".join(parts)
    return text[:1].upper() + text[1:]


def get_client() -> typing.Any:
    """The configured client, or a new one when no Elasticsearch feature is enabled in this process."""
    return ElasticsearchIndexService.get_client() or ElasticsearchIndexService.create_client()


def is_configured() -> bool:
    return bool(ElasticsearchIndexService.get_client())


# Operations


ProgressCallback = Callable[[str, int, int], None]


def recreate(operation_key: str, *, client: typing.Any) -> None:
    """Delete the index and create it again, empty, with its current mapping and settings."""
    from viewer.models import Archive, Gallery

    if operation_key == "archive":
        ElasticsearchIndexService.recreate_model_index(Archive, client=client)
    elif operation_key == "gallery":
        ElasticsearchIndexService.recreate_model_index(Gallery, client=client)
    elif operation_key == "match":
        from viewer.utils.elasticsearch import ES_MATCH_MAPPING

        ElasticsearchIndexService.recreate_index(
            MANAGED_INDICES_BY_KEY["match"].index_name, ES_MATCH_MAPPING, client=client
        )
    elif operation_key == "content":
        from viewer.services.content_index import ContentIndexService

        ContentIndexService.recreate_index(client=client)
    else:
        raise ValueError("Unknown index: {}".format(operation_key))


def push_model(
    model: type[models.Model],
    *,
    client: typing.Any,
    bulk_size: int = DEFAULT_BULK_SIZE,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[int, int, int]:
    """Send every indexable row of the model to its index, newest first, ``bulk_size`` rows per request.

    Documents are written with the ``index`` operation, so existing ones are replaced and missing ones added; rows
    deleted from the database stay in the index until it's recreated. Returns (rows, indexed, errors).
    """
    queryset = ElasticsearchIndexService.get_queryset_for_indexing(model, order_by_pk_desc=True)
    total = queryset.count()
    done = indexed = errors = 0
    last_pk: typing.Any = None
    if progress:
        progress(0, total)
    while True:
        # Keyset pagination: an OFFSET gets slower with every page on big tables.
        page_qs = queryset if last_pk is None else queryset.filter(pk__lt=last_pk)
        chunk = list(page_qs[:bulk_size])
        if not chunk:
            break
        ok, failed = ElasticsearchIndexService.bulk_index(
            chunk,
            op_type="index",
            doc_as_upsert=False,
            chunk_size=bulk_size,
            client=client,
            force=True,
            respect_public_only=False,
        )
        indexed += ok
        errors += failed if isinstance(failed, int) else len(failed)
        done += len(chunk)
        last_pk = chunk[-1].pk
        if progress:
            progress(done, max(total, done))
        if len(chunk) < bulk_size:
            break
    return done, indexed, errors


def push(
    operation_key: str,
    *,
    client: typing.Any,
    bulk_size: int = DEFAULT_BULK_SIZE,
    progress: Callable[[int, int], None] | None = None,
) -> DataDict:
    from viewer.models import Archive, Gallery

    if operation_key in ("archive", "gallery"):
        model: type[models.Model] = Archive if operation_key == "archive" else Gallery
        rows, indexed, errors = push_model(model, client=client, bulk_size=bulk_size, progress=progress)
        return {"rows": rows, "indexed": indexed, "errors": errors}
    if operation_key == "content":
        from viewer.services.content_index import ContentIndexService

        archives = 0

        def content_progress(done: int, total: int) -> None:
            nonlocal archives
            archives = total
            if progress:
                progress(done, total)

        # Each archive holds a summary document and one document per page, so batches are counted in archives.
        indexed = ContentIndexService.index_all(
            batch_size=max(1, min(bulk_size, 200)), client=client, progress=content_progress
        )
        return {"rows": archives, "indexed": indexed, "errors": 0}
    raise ValueError("Index {} can't be filled from the database.".format(operation_key))


def run_operations(
    operations: Iterable[str],
    *,
    client: typing.Any = None,
    bulk_size: int = DEFAULT_BULK_SIZE,
    progress: ProgressCallback | None = None,
    on_step: Callable[[DataDict], None] | None = None,
) -> DataDict:
    """Run the operations in order. ``progress(operation, done, total)`` is called while pushing, ``on_step`` after
    each operation with the result so far. Returns the summary saved as the task result."""
    ops = normalize_operations(operations)
    es_client = client or get_client()
    bulk_size = parse_bulk_size(bulk_size)
    steps: list[DataDict] = []
    result: DataDict = {"operations": ops, "bulk_size": bulk_size, "steps": steps}
    for op in ops:
        verb, _, key = op.partition("_")
        index = MANAGED_INDICES_BY_KEY[key]
        started = time.monotonic()
        step: DataDict = {"operation": op, "label": operation_label(op), "index": index.index_name}
        if progress:
            progress(op, 0, 0)
        if verb == "recreate":
            recreate(key, client=es_client)
            logger.info("Recreated Elasticsearch index %s", index.index_name)
        else:

            def push_progress(done: int, total: int, op: str = op) -> None:
                if progress:
                    progress(op, done, total)

            step.update(push(key, client=es_client, bulk_size=bulk_size, progress=push_progress))
            try:
                # Make the documents searchable (and counted) now rather than at the next refresh interval.
                es_client.indices.refresh(index=index.index_name)
            except Exception:
                logger.warning("Could not refresh Elasticsearch index %s", index.index_name, exc_info=True)
            logger.info(
                "Pushed %s rows to Elasticsearch index %s (%s indexed, %s errors)",
                step["rows"],
                index.index_name,
                step["indexed"],
                step["errors"],
            )
        step["seconds"] = round(time.monotonic() - started, 2)
        steps.append(step)
        if on_step:
            on_step(result)
    return result


def run_task(task_pk: int, options: DataDict, settings_obj: typing.Any) -> DataDict:
    """Body of the ``elasticsearch_maintenance`` worker task.

    Saves its progress to the task's ``result`` while it runs (the runner replaces it with the final summary), checks
    for cancellation between bulk requests, and keeps the task's activity fresh so long pushes don't time out.
    """
    from core.base.cancellation import TaskCancelledError
    from workers.models import TaskQueue

    operations = options.get("es_operations") or []
    bulk_size = parse_bulk_size(options.get("es_bulk_size"))
    activity_cb = getattr(settings_obj, "activity_callback", None)
    is_cancelled = getattr(settings_obj, "is_cancelled", None)
    state: DataDict = {"steps": []}
    last_save = 0.0

    def save(force: bool = False) -> None:
        nonlocal last_save
        now = time.monotonic()
        if not force and now - last_save < 2.0:
            return
        last_save = now
        TaskQueue.objects.filter(pk=task_pk, status=TaskQueue.Status.PROCESSING).update(result=dict(state))

    def progress(op: str, done: int, total: int) -> None:
        if is_cancelled and is_cancelled():
            raise TaskCancelledError("Elasticsearch maintenance task cancelled")
        if activity_cb:
            activity_cb()
        state["current"] = {"operation": op, "label": operation_label(op), "done": done, "total": total}
        save(force=done == 0)

    def on_step(result: DataDict) -> None:
        state["steps"] = list(result["steps"])
        state.pop("current", None)
        if activity_cb:
            activity_cb()
        save(force=True)

    return run_operations(operations, bulk_size=bulk_size, progress=progress, on_step=on_step)


# Overview


def sanitize_url(url: str) -> str:
    """The URL without its credentials."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    netloc = parts.hostname or ""
    if parts.port:
        netloc = "{}:{}".format(netloc, parts.port)
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _int(value: typing.Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value: typing.Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_watermark(value: typing.Any) -> float | None:
    """A disk watermark as a used-disk percentage, or None when it's an absolute size."""
    if isinstance(value, dict):
        value = value.get("value")
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("%"):
        return _float(text[:-1])
    ratio = _float(text)
    if ratio is not None and 0 <= ratio <= 1:
        return ratio * 100
    return None


def source_counts() -> dict[str, int | None]:
    """Rows each index should hold, counted in the database the way they are pushed."""
    from viewer.models import Archive, Gallery

    counts: dict[str, int | None] = {}
    for key, model in (("archive", Archive), ("gallery", Gallery)):
        try:
            counts[key] = ElasticsearchIndexService.get_queryset_for_indexing(model).count()
        except Exception:
            logger.exception("Could not count the %s rows to index", key)
            counts[key] = None
    try:
        from viewer.services.content_index import has_contextual_info

        counts["content"] = Archive.objects.filter(has_contextual_info()).count()
    except Exception:
        logger.exception("Could not count the archives with contextual info")
        counts["content"] = None
    counts["match"] = None
    return counts


def _expected_properties(key: str) -> DataDict:
    from viewer.models import Archive, Gallery

    if key == "archive":
        return ElasticsearchIndexService.get_mapping(Archive).get("properties", {})
    if key == "gallery":
        return ElasticsearchIndexService.get_mapping(Gallery).get("properties", {})
    if key == "match":
        from viewer.utils.elasticsearch import ES_MATCH_MAPPING

        return typing.cast(DataDict, ES_MATCH_MAPPING.get("properties", {}))
    from viewer.services.content_index import CONTENT_MAPPING

    return typing.cast(DataDict, CONTENT_MAPPING.get("properties", {}))


def compare_mapping(expected: DataDict, actual: DataDict) -> DataDict:
    """Fields the code maps but the index doesn't have, or has with another type (top level only)."""
    missing = sorted(set(expected).difference(actual))
    changed = sorted(
        name
        for name, config in expected.items()
        if name in actual
        and isinstance(config, dict)
        and isinstance(actual[name], dict)
        and config.get("type", "object") != actual[name].get("type", "object")
    )
    return {"missing": missing, "changed": changed, "ok": not missing and not changed}


def _index_rows(es: typing.Any, counts: dict[str, int | None], errors: list[str]) -> list[DataDict]:
    names = [index.index_name for index in MANAGED_INDICES]
    cat_by_name: dict[str, DataDict] = {}
    try:
        for cat_row in es.cat.indices(
            format="json",
            bytes="b",
            h="health,status,index,pri,rep,docs.count,docs.deleted,store.size,pri.store.size,creation.date.string",
        ):
            if cat_row.get("index") in names:
                cat_by_name[cat_row["index"]] = cat_row
    except Exception as e:
        errors.append("Index list: {}".format(e))

    existing = [name for name in names if name in cat_by_name]
    mappings: DataDict = {}
    blocks: DataDict = {}
    stats: DataDict = {}
    content_archives: int | None = None
    if existing:
        try:
            mappings = dict(es.indices.get_mapping(index=",".join(existing)))
        except Exception as e:
            errors.append("Mappings: {}".format(e))
        try:
            blocks = dict(es.indices.get_settings(index=",".join(existing), name="index.blocks.*", flat_settings=True))
        except Exception as e:
            errors.append("Index settings: {}".format(e))
        try:
            stats = dict(es.indices.stats(index=",".join(existing), metric="search,indexing").get("indices", {}))
        except Exception as e:
            errors.append("Index stats: {}".format(e))
        content_name = MANAGED_INDICES_BY_KEY["content"].index_name
        if content_name in existing and cat_by_name[content_name].get("status") == "open":
            try:
                content_archives = _int(es.count(index=content_name, query={"term": {"kind": "archive"}}).get("count"))
            except Exception as e:
                errors.append("Content count: {}".format(e))

    rows: list[DataDict] = []
    for index in MANAGED_INDICES:
        name = index.index_name
        cat = cat_by_name.get(name)
        row: DataDict = {
            "key": index.key,
            "label": index.label,
            "icon": index.icon,
            "description": index.description,
            "name": name,
            "enabled": index.enabled,
            "can_push": index.can_push,
            "exists": cat is not None,
            "source_count": counts.get(index.key),
        }
        if cat is not None:
            docs = _int(cat.get("docs.count"))
            row.update(
                {
                    "health": cat.get("health") or "",
                    "status": cat.get("status") or "",
                    "primaries": _int(cat.get("pri")),
                    "replicas": _int(cat.get("rep")),
                    "docs": docs,
                    "docs_deleted": _int(cat.get("docs.deleted")),
                    "store_bytes": _int(cat.get("store.size")),
                    "primary_store_bytes": _int(cat.get("pri.store.size")),
                    "created": cat.get("creation.date.string") or "",
                }
            )
            # The content index holds one document per page plus one per archive: compare its archive documents.
            indexed_rows = content_archives if index.key == "content" else docs
            row["indexed_rows"] = indexed_rows
            if index.can_push and indexed_rows is not None and row["source_count"] is not None:
                row["drift"] = indexed_rows - row["source_count"]
                row["drift_abs"] = abs(row["drift"])
            actual = mappings.get(name, {}).get("mappings", {}).get("properties", {})
            if name in mappings:
                row["mapping"] = compare_mapping(_expected_properties(index.key), actual)
            index_blocks = {
                setting.rsplit(".", 1)[-1]: value
                for setting, value in blocks.get(name, {}).get("settings", {}).items()
                if str(value).lower() == "true"
            }
            row["blocks"] = sorted(index_blocks)
            primaries = stats.get(name, {}).get("primaries", {})
            search = stats.get(name, {}).get("total", {}).get("search", {})
            query_total = _int(search.get("query_total")) or 0
            row["query_total"] = query_total
            row["query_avg_ms"] = (
                round((_int(search.get("query_time_in_millis")) or 0) / query_total, 1) if query_total else None
            )
            row["index_total"] = _int(primaries.get("indexing", {}).get("index_total"))
        rows.append(row)
    return rows


def get_overview(*, client: typing.Any = None, timeout: int = OVERVIEW_TIMEOUT) -> DataDict:
    """Cluster, node and index information for the maintenance page.

    Each part is fetched on its own, so a failing call leaves the others (and the page) working.
    """
    counts = source_counts()
    base_client = client or ElasticsearchIndexService.get_client()
    overview: DataDict = {
        "configured": base_client is not None,
        "url": sanitize_url(settings.CRAWLER_SETTINGS.elasticsearch.url),
        "reachable": False,
        "errors": [],
        "source_counts": counts,
        "flags": {
            "enable": bool(getattr(settings, "ES_ENABLED", False)),
            "enable_match": bool(getattr(settings, "ES_MATCH_ENABLED", False)),
            "enable_content": bool(getattr(settings, "ES_CONTENT_ENABLED", False)),
            "auto_refresh": bool(getattr(settings, "ES_AUTOREFRESH", False)),
            "auto_refresh_gallery": bool(getattr(settings, "ES_AUTOREFRESH_GALLERY", False)),
            "only_index_public": bool(getattr(settings, "ES_ONLY_INDEX_PUBLIC", False)),
            "max_result_window": getattr(settings, "MAX_RESULT_WINDOW", None),
            "timeout": settings.CRAWLER_SETTINGS.elasticsearch.timeout,
        },
        "indices": [],
        "nodes": [],
        "warnings": [],
        "totals": {
            "indices": 0,
            "docs": 0,
            "store_bytes": 0,
            "out_of_sync": 0,
            "mapping_outdated": 0,
            "missing": 0,
            "blocked": 0,
        },
    }
    if base_client is None:
        overview["indices"] = [
            {
                "key": index.key,
                "label": index.label,
                "icon": index.icon,
                "description": index.description,
                "name": index.index_name,
                "enabled": index.enabled,
                "can_push": index.can_push,
                "exists": False,
                "source_count": counts.get(index.key),
            }
            for index in MANAGED_INDICES
        ]
        return overview

    es = base_client.options(request_timeout=timeout)
    errors: list[str] = overview["errors"]
    try:
        info = es.info()
        version = info.get("version", {})
        overview["reachable"] = True
        overview["cluster_name"] = info.get("cluster_name", "")
        overview["version"] = version.get("number", "")
        overview["lucene_version"] = version.get("lucene_version", "")
    except Exception as e:
        overview["error"] = str(e) or e.__class__.__name__
        overview["indices"] = [
            {
                "key": index.key,
                "label": index.label,
                "icon": index.icon,
                "description": index.description,
                "name": index.index_name,
                "enabled": index.enabled,
                "can_push": index.can_push,
                "exists": None,
                "source_count": counts.get(index.key),
            }
            for index in MANAGED_INDICES
        ]
        return overview

    try:
        health = dict(es.cluster.health())
        overview["health"] = {
            "status": health.get("status", ""),
            "nodes": health.get("number_of_nodes"),
            "data_nodes": health.get("number_of_data_nodes"),
            "active_primary_shards": health.get("active_primary_shards"),
            "active_shards": health.get("active_shards"),
            "relocating_shards": health.get("relocating_shards"),
            "initializing_shards": health.get("initializing_shards"),
            "unassigned_shards": health.get("unassigned_shards"),
            "pending_tasks": health.get("number_of_pending_tasks"),
            "active_shards_percent": _float(health.get("active_shards_percent_as_number")),
        }
    except Exception as e:
        errors.append("Cluster health: {}".format(e))

    watermarks: dict[str, float | None] = {"low": 85.0, "high": 90.0, "flood_stage": 95.0}
    try:
        cluster_settings = dict(
            es.cluster.get_settings(
                include_defaults=True,
                filter_path="*.cluster.routing.allocation.disk.watermark",
            )
        )
        for scope in ("defaults", "persistent", "transient"):
            configured = (
                cluster_settings.get(scope, {})
                .get("cluster", {})
                .get("routing", {})
                .get("allocation", {})
                .get("disk", {})
                .get("watermark", {})
            )
            for level in watermarks:
                if level in configured:
                    watermarks[level] = _parse_watermark(configured[level])
    except Exception as e:
        errors.append("Disk watermarks: {}".format(e))
    overview["watermarks"] = watermarks

    nodes: list[DataDict] = []
    try:
        for node in es.cat.nodes(
            format="json",
            bytes="b",
            h="name,ip,node.role,master,version,heap.percent,heap.max,ram.percent,cpu,load_1m,load_5m,load_15m,"
            "disk.used_percent,disk.used,disk.total,uptime",
        ):
            disk_percent = _float(node.get("disk.used_percent"))
            disk_level = ""
            if disk_percent is not None:
                for level in ("flood_stage", "high", "low"):
                    limit = watermarks.get(level)
                    if limit is not None and disk_percent >= limit:
                        disk_level = level
                        break
            nodes.append(
                {
                    "name": node.get("name", ""),
                    "ip": node.get("ip", ""),
                    "roles": node.get("node.role", ""),
                    "master": node.get("master") == "*",
                    "version": node.get("version", ""),
                    "heap_percent": _int(node.get("heap.percent")),
                    "heap_max": _int(node.get("heap.max")),
                    "ram_percent": _int(node.get("ram.percent")),
                    "cpu": _int(node.get("cpu")),
                    "load": [node.get("load_1m"), node.get("load_5m"), node.get("load_15m")],
                    "disk_percent": disk_percent,
                    "disk_used": _int(node.get("disk.used")),
                    "disk_total": _int(node.get("disk.total")),
                    "disk_level": disk_level,
                    "uptime": node.get("uptime", ""),
                }
            )
    except Exception as e:
        errors.append("Nodes: {}".format(e))
    overview["nodes"] = nodes

    overview["indices"] = _index_rows(es, counts, errors)
    present = [row for row in overview["indices"] if row.get("exists")]
    overview["totals"] = {
        "indices": len(present),
        "docs": sum(row.get("docs") or 0 for row in present),
        "store_bytes": sum(row.get("store_bytes") or 0 for row in present),
        "out_of_sync": sum(1 for row in present if row.get("drift")),
        "mapping_outdated": sum(1 for row in present if row.get("mapping") and not row["mapping"]["ok"]),
        "missing": sum(1 for row in overview["indices"] if row.get("enabled") and not row.get("exists")),
        "blocked": sum(1 for row in present if row.get("blocks")),
    }
    overview["warnings"] = build_warnings(overview)
    return overview


def build_warnings(overview: DataDict) -> list[DataDict]:
    """Problems worth fixing, each with the operation that fixes it when there's one."""
    warnings: list[DataDict] = []
    health = overview.get("health") or {}
    if health.get("status") == "red":
        warnings.append({"level": "danger", "text": "Cluster status is red: some primary shards aren't allocated."})
    elif health.get("status") == "yellow" and (health.get("data_nodes") or 0) > 1:
        warnings.append({"level": "warning", "text": "Cluster status is yellow: some replica shards aren't allocated."})
    for node in overview.get("nodes", []):
        if node["disk_level"] == "flood_stage":
            warnings.append(
                {
                    "level": "danger",
                    "text": "Node {} is past the flood stage disk watermark ({:.0f}% used): its indices are read-only.".format(
                        node["name"], node["disk_percent"]
                    ),
                }
            )
        elif node["disk_level"] in ("high", "low"):
            warnings.append(
                {
                    "level": "warning",
                    "text": "Node {} is past the {} disk watermark ({:.0f}% used): shards stop being allocated to it.".format(
                        node["name"], node["disk_level"], node["disk_percent"]
                    ),
                }
            )
        if node["heap_percent"] is not None and node["heap_percent"] >= 90:
            warnings.append(
                {"level": "warning", "text": "Node {} is using {}% of its heap.".format(node["name"], node["heap_percent"])}
            )
    for row in overview.get("indices", []):
        if row.get("enabled") and row.get("exists") is False:
            warnings.append(
                {
                    "level": "warning",
                    "text": "The {} index ({}) doesn't exist.".format(row["label"].lower(), row["name"]),
                    "preset": "rebuild_{}".format(row["key"]) if row["can_push"] else "recreate_{}".format(row["key"]),
                    "action": "Create it" if not row["can_push"] else "Build it",
                }
            )
            continue
        if not row.get("exists"):
            continue
        mapping = row.get("mapping")
        if mapping and not mapping["ok"]:
            fields = mapping["missing"] + mapping["changed"]
            warnings.append(
                {
                    "level": "warning",
                    "text": "The {} index mapping is outdated ({}{}): recreate it to search those fields.".format(
                        row["label"].lower(), ", ".join(fields[:5]), "…" if len(fields) > 5 else ""
                    ),
                    "preset": "rebuild_{}".format(row["key"]) if row["can_push"] else "recreate_{}".format(row["key"]),
                    "action": "Rebuild" if row["can_push"] else "Recreate",
                }
            )
        if row.get("blocks"):
            warnings.append(
                {
                    "level": "danger",
                    "text": "The {} index has write blocks ({}).".format(row["label"].lower(), ", ".join(row["blocks"])),
                }
            )
        if row.get("enabled") and row.get("drift"):
            drift = row["drift"]
            if drift < 0:
                text = "The {} index is missing {} of {} rows.".format(row["label"].lower(), -drift, row["source_count"])
                warnings.append(
                    {"level": "info", "text": text, "preset": "push_{}".format(row["key"]), "action": "Push"}
                )
            else:
                text = "The {} index has {} more documents than the database (deleted or hidden rows).".format(
                    row["label"].lower(), drift
                )
                warnings.append(
                    {"level": "info", "text": text, "preset": "rebuild_{}".format(row["key"]), "action": "Rebuild"}
                )
    return warnings
