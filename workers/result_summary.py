"""One-line summaries of ``TaskQueue.result`` (e.g. ``"3 updated, 1 failed"``) for the dashboards and task badges.

A summary also has a level, so a task that completed without raising but didn't do its job (every link failed, every
archive failed to extract...) can be flagged: ``ok``, ``partial`` (some items failed or need a look) or ``failed``
(a soft failure: nothing worked).
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from workers.client import get_task_type_aliases
from workers.models import TaskQueue

OK = "ok"
PARTIAL = "partial"
FAILED = "failed"

# Bootstrap contextual class of each level.
LEVEL_CONTEXT = {OK: "success", PARTIAL: "warning", FAILED: "danger"}


@dataclass(frozen=True)
class ResultSummary:
    text: str
    level: str = OK

    @property
    def context(self) -> str:
        return LEVEL_CONTEXT.get(self.level, "success")

    @property
    def needs_attention(self) -> bool:
        return self.level != OK

    def as_dict(self) -> dict[str, str]:
        return {"text": self.text, "level": self.level}


def _int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    return 0


def _counts(result: dict[str, Any], labels: Iterable[tuple[str, str]], always: str | None = None) -> str:
    """``"3 updated, 1 failed"`` from the given (key, label) pairs, leaving out zeros.

    ``always`` is the key shown even when it's zero (so there's always something to read).
    """
    parts = []
    for key, label in labels:
        value = _int(result.get(key))
        if value or key == always:
            parts.append(f"{value} {label}")
    return ", ".join(parts)


def _level(done: int, failed: int) -> str:
    if failed <= 0:
        return OK
    if done <= 0:
        return FAILED
    return PARTIAL


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def _per_item(done_key: str, done_label: str, extra: Iterable[tuple[str, str]] = ()) -> Callable[[dict[str, Any]], ResultSummary]:
    """Formatter for results that count items done, skipped and failed."""
    labels = [(done_key, done_label), *extra, ("skipped", "skipped"), ("failed", "failed")]

    def summarize(result: dict[str, Any]) -> ResultSummary:
        return ResultSummary(
            _counts(result, labels, always=done_key),
            _level(_int(result.get(done_key)), _int(result.get("failed"))),
        )

    return summarize


def _gallery_updater(result: dict[str, Any]) -> ResultSummary:
    unsupported = result.get("unsupported") or []
    text = _counts(result, [("updated", "updated"), ("failed", "failed")], always="updated")
    if unsupported:
        text += f", {len(unsupported)} unsupported"
    return ResultSummary(text, _level(_int(result.get("updated")), _int(result.get("failed"))))


def _gallery_thumbnails(result: dict[str, Any]) -> ResultSummary:
    return ResultSummary(
        _counts(result, [("fetched", "fetched"), ("failed", "failed")], always="fetched"),
        _level(_int(result.get("fetched")), _int(result.get("failed"))),
    )


def _fill_image_data(result: dict[str, Any]) -> ResultSummary:
    archives = _int(result.get("archives"))
    failed = _int(result.get("failed"))
    text = _plural(archives, "archive")
    detail = _counts(result, [("images", "images"), ("phash", "phashes"), ("failed", "failed")])
    if detail:
        text += f": {detail}"
    return ResultSummary(text, _level(archives - failed, failed))


def _wanted_local_search(result: dict[str, Any]) -> ResultSummary:
    wanted = _plural(_int(result.get("wanted_count")), "wanted gallery", "wanted galleries")
    if result.get("mode") == "found_matches":
        return ResultSummary(f"{wanted}, {_int(result.get('found_galleries'))} found")
    return ResultSummary(f"{wanted}, {_int(result.get('possible_matches'))} possible matches")


def _database_prune(result: dict[str, Any]) -> ResultSummary:
    deleted = _plural(_int(result.get("total_deleted")), "row")
    if result.get("dry_run"):
        return ResultSummary(f"{deleted} to delete (dry run)")
    return ResultSummary(f"{deleted} deleted")


def _auto_wanted(result: dict[str, Any]) -> ResultSummary:
    sources = [s for s in result.get("sources") or [] if isinstance(s, dict)]
    errors = sum(len(s.get("errors") or []) for s in sources)
    failed_sources = sum(1 for s in sources if s.get("errors"))
    text = _plural(len(sources), "source") + ": " + _counts(
        {**result, "errors": errors}, [("created", "created"), ("mentions", "mentions"), ("errors", "errors")], always="created"
    )
    return ResultSummary(text, _level(len(sources) - failed_sources, failed_sources))


def _archive_file_check(result: dict[str, Any]) -> ResultSummary:
    problems = sum(
        _int(result.get(key)) for key in ("missing", "size_mismatch", "crc32_mismatch", "errors")
    )
    text = _counts(
        result,
        [
            ("checked", "checked"),
            ("ok", "ok"),
            ("missing", "missing"),
            ("size_mismatch", "size mismatch"),
            ("crc32_mismatch", "CRC32 mismatch"),
            ("errors", "errors"),
        ],
        always="checked",
    )
    # Problems are findings of the check, not failures of the task: flag them, but as partial at most.
    return ResultSummary(text, PARTIAL if problems else OK)


def _archive_analysis(result: dict[str, Any]) -> ResultSummary:
    findings = _int(result.get("flagged")) + _int(result.get("errors"))
    text = _counts(
        result,
        [
            ("checked", "checked"),
            ("ok", "ok"),
            ("flagged", "flagged"),
            ("skipped", "skipped"),
            ("errors", "errors"),
        ],
        always="checked",
    )
    return ResultSummary(text, PARTIAL if findings else OK)


def _archive_ingest_optimize(result: dict[str, Any]) -> ResultSummary:
    text = _counts(
        result,
        [("optimized", "optimized"), ("clean", "clean"), ("skipped", "not optimized"), ("failed", "failed")],
        always="optimized",
    )
    return ResultSummary(text, PARTIAL if _int(result.get("failed")) else OK)


def _batch(result: dict[str, Any]) -> ResultSummary:
    text = _counts(result, [("processed", "processed"), ("skipped", "skipped")], always="processed")
    operation = str(result.get("operation") or "").replace("_", " ")
    return ResultSummary(f"{operation}: {text}" if operation else text)


def _reconcile_downloads(result: dict[str, Any]) -> ResultSummary:
    rescued = _int(result.get("rescued_from_disk")) + _int(result.get("rescued_from_staging"))
    recycled = sum(
        _int(result.get(key)) for key in ("recycled_failed", "recycled_orphaned", "recycled_false_completed")
    )
    text = _counts(
        {**result, "rescued": rescued, "recycled": recycled},
        [("total_checked", "checked"), ("rescued", "rescued"), ("requeued", "requeued"), ("recycled", "recycled")],
        always="total_checked",
    )
    return ResultSummary(text)


def _zip_members_backfill(result: dict[str, Any]) -> ResultSummary:
    text = _plural(_int(result.get("archives")), "archive")
    detail = _counts(
        result,
        [
            ("filled", "pages filled"),
            ("interleaved", "with interleaved folders"),
            ("unreadable", "unreadable"),
            ("remaining", "with pages left"),
        ],
    )
    if detail:
        text += f": {detail}"
    return ResultSummary(text, PARTIAL if _int(result.get("unreadable")) else OK)


def _image_sizes_backfill(result: dict[str, Any]) -> ResultSummary:
    text = _plural(_int(result.get("filled")), "image size") + " stored"
    detail = _counts(result, [("missing", "missing"), ("unreadable", "unreadable")])
    if detail:
        text += f" ({detail})"
    return ResultSummary(text, PARTIAL if _int(result.get("unreadable")) else OK)


def _media_cleanup(result: dict[str, Any]) -> ResultSummary:
    totals = {"removed": 0, "scanned": 0, "errors": 0}
    for stats in result.values():
        if isinstance(stats, dict):
            for key in totals:
                totals[key] += _int(stats.get(key))
    text = _counts(
        totals, [("removed", "folders removed"), ("scanned", "scanned"), ("errors", "errors")], always="removed"
    )
    return ResultSummary(text, PARTIAL if totals["errors"] else OK)


def _elasticsearch(result: dict[str, Any]) -> ResultSummary:
    steps = [s for s in result.get("steps") or [] if isinstance(s, dict)]
    indexed = sum(_int(s.get("indexed")) for s in steps)
    errors = sum(_int(s.get("errors")) for s in steps)
    text = _plural(len(steps), "step")
    detail = _counts({"indexed": indexed, "errors": errors}, [("indexed", "indexed"), ("errors", "errors")])
    if detail:
        text += f": {detail}"
    return ResultSummary(text, _level(indexed or len(steps), errors))


def _provider_wanted(result: dict[str, Any]) -> ResultSummary:
    text = _plural(_int(result.get("artists_count")), "artist")
    if result.get("wanted_publisher"):
        text += f" of {result['wanted_publisher']}"
    return ResultSummary(text)


def _send_email(result: dict[str, Any]) -> ResultSummary:
    attempted = _int(result.get("attempted"))
    sent = _int(result.get("sent"))
    return ResultSummary(f"{sent}/{attempted} emails sent", _level(sent, attempted - sent))


def _web_crawler(result: dict[str, Any]) -> ResultSummary:
    evaluated = _int(result.get("evaluated"))
    errors = _int(result.get("errors"))
    accepted = _int(result.get("accepted"))
    links = _int(result.get("links"))
    parts = []
    if links:
        parts.append(_plural(links, "link"))
    counts = _counts(
        result,
        [("new", "new"), ("existing", "existing"), ("to_download", "to download"), ("banned", "banned"), ("errors", "errors")],
    )
    if counts:
        parts.append(counts)
    text = ": ".join(parts) if parts else "nothing found"
    if errors and evaluated and errors >= evaluated and not accepted:
        return ResultSummary(f"{text} (all links failed)", FAILED)
    return ResultSummary(text, PARTIAL if errors else OK)


def _folder_crawler(result: dict[str, Any]) -> ResultSummary:
    mode = result.get("mode")
    if mode == "match":
        text = _plural(_int(result.get("files")), "file")
        detail = _counts(
            result,
            [
                ("matched", "matched"),
                ("unmatched", "unmatched"),
                ("copied", "copied"),
                ("corrupt", "corrupt"),
                ("already_matched", "already matched"),
                ("errors", "errors"),
            ],
        )
        if detail:
            text += f": {detail}"
        skipped_providers = result.get("skipped_providers") or {}
        if skipped_providers:
            text += f", {_plural(len(skipped_providers), 'provider')} skipped"
        flagged = _int(result.get("corrupt")) or _int(result.get("errors")) or skipped_providers
        return ResultSummary(text, PARTIAL if flagged else OK)
    if mode == "internal_gallery_titles":
        return ResultSummary(_counts(result, [("processed", "processed"), ("linked", "linked")], always="processed"))
    return _generic(result)


def _single_archive(verb: str) -> Callable[[dict[str, Any]], ResultSummary]:
    """Clone / split: one source archive, new archives or an error."""

    def summarize(result: dict[str, Any]) -> ResultSummary:
        new_ids = [i for i in result.get("new_archive_ids") or [] if isinstance(i, int)]
        if new_ids:
            return ResultSummary(f"{verb} into {', '.join(f'#{i}' for i in new_ids[:5])}")
        error = str(result.get("error") or "no archive created")
        return ResultSummary(f"{verb} failed: {error}", FAILED)

    return summarize


def _cold_storage(verb: str) -> Callable[[dict[str, Any]], ResultSummary]:
    def summarize(result: dict[str, Any]) -> ResultSummary:
        if _int(result.get("transferred")):
            size = _int(result.get("size"))
            return ResultSummary(f"{verb} ({_format_size(size)})" if size else verb)
        message = str(result.get("message") or "")
        return ResultSummary(f"skipped: {message}" if message else "skipped")

    return summarize


def _format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


# Keys that count failures, for results without a formatter of their own.
_FAILURE_KEYS = ("failed", "errors", "error_count")


def _generic(result: dict[str, Any]) -> ResultSummary:
    """The first few counters of the result, failures last."""
    counters = [
        (key, value)
        for key, value in result.items()
        if isinstance(value, int) and not isinstance(value, bool) and not key.endswith("_id")
    ]
    if not counters:
        return ResultSummary("")
    counters.sort(key=lambda kv: kv[0] in _FAILURE_KEYS)
    shown = [(k, v) for k, v in counters if v] or counters[:1]
    text = ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in shown[:4])
    failed = sum(v for k, v in counters if k in _FAILURE_KEYS)
    done = sum(v for k, v in counters if k not in _FAILURE_KEYS)
    return ResultSummary(text, _level(done, failed))


FORMATTERS: dict[str, Callable[[dict[str, Any]], ResultSummary]] = {
    "web_crawler": _web_crawler,
    "folder_crawler": _folder_crawler,
    "gallery_updater": _gallery_updater,
    "gallery_thumbnail_worker": _gallery_thumbnails,
    "fill_image_data_worker": _fill_image_data,
    "fileinfo_worker": _per_item("processed", "recalculated"),
    "thumbnails_worker": _per_item("processed", "regenerated"),
    "calculate_sha1_worker": _per_item("processed", "hashed"),
    "mark_similar_worker": _per_item("processed", "checked"),
    "extract_worker": _per_item("extracted", "extracted"),
    "reduce_worker": _per_item("reduced", "reduced"),
    "convert_archive_worker": _per_item("converted", "converted"),
    "flatten_nested_worker": _per_item("flattened", "flattened"),
    "fix_page_order_worker": _per_item("fixed", "reordered"),
    "publish_worker": _per_item("published", "published", extra=[("already_public", "already public")]),
    "contextual_extractor_worker": _per_item("extracted", "extracted", extra=[("unchanged", "unchanged")]),
    "clone_archive_worker": _single_archive("cloned"),
    "split_archive_worker": _single_archive("split"),
    "delete_archive_worker": lambda r: ResultSummary(_plural(_int(r.get("deleted")), "archive") + " deleted"),
    "cold_storage_offload_worker": _cold_storage("offloaded"),
    "cold_storage_restore_worker": _cold_storage("restored"),
    "wanted_local_search_worker": _wanted_local_search,
    "database_prune": _database_prune,
    "auto_wanted_worker": _auto_wanted,
    "archive_file_check": _archive_file_check,
    "archive_analysis": _archive_analysis,
    "recreate_archive_worker": _per_item("recreated", "recreated"),
    "archive_ingest_optimize": _archive_ingest_optimize,
    "archive_batch_worker": _batch,
    "gallery_batch_worker": _batch,
    "reconcile_downloads_worker": _reconcile_downloads,
    "media_cleanup_worker": _media_cleanup,
    "zip_members_backfill_worker": _zip_members_backfill,
    "image_sizes_backfill_worker": _image_sizes_backfill,
    "elasticsearch_maintenance": _elasticsearch,
    "update_provider_wanted_worker": _provider_wanted,
    "send_email_worker": _send_email,
}


def summarize_result(task_type: str, result: Any) -> ResultSummary | None:
    """Summary of a task's result, or None if there's nothing to say (no result, or nothing countable in it)."""
    if not isinstance(result, dict) or not result:
        return None
    formatter: Callable[[dict[str, Any]], ResultSummary] = _generic
    for alias in get_task_type_aliases(task_type):
        if alias in FORMATTERS:
            formatter = FORMATTERS[alias]
            break
    try:
        summary = formatter(result)
    except Exception:
        # A result saved by an older version may not have the shape the formatter expects.
        summary = _generic(result)
    return summary if summary.text else None


def summarize_task(task: Any) -> ResultSummary | None:
    """Summary of a finished TaskQueue row (None while it's pending or running: its result may be progress)."""
    if getattr(task, "status", None) != TaskQueue.Status.COMPLETED:
        return None
    return summarize_result(task.task_type, task.result)
