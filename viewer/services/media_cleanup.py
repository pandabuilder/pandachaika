"""Removal of the empty folders left behind under the generated media folders."""

import logging
import os
import time
import typing
from collections.abc import Callable

from django.conf import settings as django_settings

from core.base.cancellation import TaskCancelledError

logger = logging.getLogger(__name__)

# Folders (relative to MEDIA_ROOT) holding one generated subfolder per object. Only folders *below* these are
# removed, never the roots themselves.
GENERATED_MEDIA_ROOTS: tuple[str, ...] = (
    "images/extracted",
    "images/thumbs",
    "images/gallery_thumbs",
    "mentions",
)

# Folders modified more recently than this are left alone, so a folder that was just created to receive files
# (e.g. by an extraction in progress) isn't removed before the files are written.
DEFAULT_MIN_AGE_SECONDS = 3600

# Number of scanned folders between two activity pings, so the worker doesn't flag the task as stalled.
_ACTIVITY_EVERY = 500


def remove_dirs_if_empty(*rel_paths: str, media_root: str | None = None) -> int:
    """Remove each folder (relative to MEDIA_ROOT), in the given order, if it's empty.

    Missing and non-empty folders are left alone. Returns the number of folders removed.
    """
    media_root = media_root or django_settings.MEDIA_ROOT
    removed = 0
    for rel_path in rel_paths:
        try:
            os.rmdir(os.path.join(media_root, rel_path))
            removed += 1
        except OSError:
            pass
    return removed


def remove_archive_extracted_dirs(archive_pk: int, media_root: str | None = None) -> int:
    """Remove the extracted image folders of an archive (``images/extracted/archive_<pk>``) if they're empty."""
    base = f"images/extracted/archive_{archive_pk}"
    return remove_dirs_if_empty(f"{base}/full", f"{base}/thumb", base, media_root=media_root)


def remove_empty_parent_dirs(file_name: str | None, media_root: str | None = None) -> int:
    """Remove the empty folders holding a deleted media file, up to (excluding) its generated media root.

    ``file_name`` is the storage name of the file (relative to MEDIA_ROOT). Files outside the generated media roots
    are ignored, so archive folders and the like are never touched.
    """
    if not file_name:
        return 0
    parent = os.path.dirname(os.path.normpath(file_name).replace(os.sep, "/"))
    root = next((r for r in GENERATED_MEDIA_ROOTS if parent.startswith(r + "/")), None)
    if root is None:
        return 0
    parents = []
    while parent != root:
        parents.append(parent)
        parent = os.path.dirname(parent)
    return remove_dirs_if_empty(*parents, media_root=media_root)


def delete_file_and_empty_dirs(field_file: typing.Any) -> None:
    """Delete the file of a FileField/ImageField (without saving the model), then its emptied folders."""
    name = field_file.name
    field_file.delete(save=False)
    remove_empty_parent_dirs(name)


def cleanup_empty_media_dirs(
    dry_run: bool = False,
    min_age_seconds: float = DEFAULT_MIN_AGE_SECONDS,
    media_root: str | None = None,
    roots: tuple[str, ...] = GENERATED_MEDIA_ROOTS,
    activity_cb: Callable[[], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> dict[str, dict[str, int]]:
    """Remove the empty folders below each generated media root, deepest first.

    A folder is removed when it holds nothing once its own empty subfolders are removed, and it wasn't modified
    within ``min_age_seconds`` before the scan reached it. Removal uses ``os.rmdir``, which refuses non-empty
    folders, so files written meanwhile are never touched.

    Returns the stats per root: ``scanned``, ``removed``, ``skipped_recent`` and ``errors``.
    """
    media_root = media_root or django_settings.MEDIA_ROOT
    cutoff = time.time() - min_age_seconds
    results: dict[str, dict[str, int]] = {}
    scanned_total = 0

    def ping() -> None:
        nonlocal scanned_total
        scanned_total += 1
        if scanned_total % _ACTIVITY_EVERY == 0:
            if is_cancelled is not None and is_cancelled():
                raise TaskCancelledError("Media folder cleanup cancelled")
            if activity_cb is not None:
                activity_cb()

    def prune(path: str, stats: dict[str, int]) -> bool:
        """Prune the empty folders below ``path``. Returns whether ``path`` itself is now empty."""
        has_entries = False
        try:
            with os.scandir(path) as it:
                entries = list(it)
        except OSError as e:
            logger.warning("Media folder cleanup: could not list %s: %s", path, e)
            stats["errors"] += 1
            return False
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            if not is_dir:
                has_entries = True
                continue
            ping()
            stats["scanned"] += 1
            try:
                # Taken before pruning the children, since removing them updates the folder's mtime.
                mtime = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                has_entries = True
                continue
            if not prune(entry.path, stats):
                has_entries = True
                continue
            if mtime > cutoff:
                stats["skipped_recent"] += 1
                has_entries = True
                continue
            if dry_run:
                stats["removed"] += 1
                continue
            try:
                os.rmdir(entry.path)
                stats["removed"] += 1
            except OSError as e:
                # Most likely something was written into it meanwhile.
                logger.info("Media folder cleanup: could not remove %s: %s", entry.path, e)
                stats["errors"] += 1
                has_entries = True
        # In a dry run, the folders counted as removed are still there, but they count as gone for the parent.
        return not has_entries

    for root in roots:
        stats = {"scanned": 0, "removed": 0, "skipped_recent": 0, "errors": 0}
        results[root] = stats
        root_path = os.path.join(media_root, root)
        if not os.path.isdir(root_path):
            continue
        prune(root_path, stats)
        logger.info(
            "Media folder cleanup%s on %s: %d scanned, %d removed, %d skipped (recent), %d errors",
            " (dry run)" if dry_run else "",
            root,
            stats["scanned"],
            stats["removed"],
            stats["skipped_recent"],
            stats["errors"],
        )
        if activity_cb is not None:
            activity_cb()

    return results
