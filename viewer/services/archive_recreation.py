"""Recreate (optimize) archive files with external recreation tools, driven by archive analysis verdicts.

Two ways, both recorded as ``ArchiveRecreation`` rows:

- From ``/archive-analysis/`` results, ``/archive-recreations/`` or the archive manager (``recreate_archive``, run by
  the ``recreate_archive_worker`` task), in one of three modes. ``review``: the new file becomes a **new archive**,
  private, and the original stays until it is accepted (``accept_recreation``: the original goes to the recycle
  bin, its groups, bookmarks and reading history move to the new one) or rejected (``reject_recreation``: the new
  archive is deleted). ``replace``: the same, accepted right away. ``in_place``: like at ingestion, the archive's
  file is replaced (same archive, the original file deleted).
- At ingestion (``optimize_in_place``, run by the ``archive_ingest_optimize`` task queued by
  ``schedule_ingest_optimization`` when an upload, a download or a folder crawl adds an archive): when the analyzer
  recommends one of ``archive_recreation.ingest.actions``, the archive's file is **replaced in place**: same archive,
  its pages updated, the original file deleted.

The new file is always checked page by page against the original (``core.base.zip_recreate``) before it's used.
"""

import contextlib
import dataclasses
import datetime
import logging
import os
import shutil
import tempfile
import typing
import zipfile
import zlib
from collections.abc import Callable

from django.conf import settings
from django.db import transaction
import django.utils.timezone as django_tz

from core.base.config_models import ArchiveRecreationSettings, ArchiveRecreationToolConfig
from core.base.utilities import available_filename, calc_crc32, get_images_from_zip, get_zip_fileinfo, ZipImageLocator
from core.base.zip_recreate import (
    RecreationCheck,
    RecreationError,
    check_recreated_archive,
    has_nested_zips,
    run_recreation_tool,
)
from viewer.models import Archive, ArchiveAnalysisResult, ArchiveRecreation
from viewer.services.archive_replacement import copy_archive_data, copy_properties, create_archive_copy, move_reader_data

if typing.TYPE_CHECKING:
    from django.contrib.auth.models import User

    from workers.models import TaskQueue

logger = logging.getLogger(__name__)

RECREATE_TASK_TYPE = "recreate_archive_worker"
INGEST_TASK_TYPE = "archive_ingest_optimize"
INGEST_SOURCES = ("upload", "download", "folder")
# Actions whose pages may come out smaller.
RESIZE_ACTIONS = ("downscale",)
# System mark of archives flagged at ingestion that weren't optimized.
INGEST_MARK_FALLBACK = "bloated_archive"
# Modes of recreate_archive (ingestion is optimize_in_place's).
MANUAL_MODES = (ArchiveRecreation.Mode.REVIEW, ArchiveRecreation.Mode.REPLACE, ArchiveRecreation.Mode.IN_PLACE)


# Actions of the bundled scripts/archive_recreator.py, offered when a tool handles every action.
KNOWN_ACTIONS = ("convert_png_l", "optimize_png", "convert_webp", "convert_jpg", "reencode_jpg", "downscale")


def known_actions(cfg: ArchiveRecreationSettings | None = None) -> list[str]:
    """Actions the enabled tools handle, to pick one instead of the recommended action."""
    cfg = cfg or get_recreation_settings()
    actions: list[str] = []
    for tool in cfg.enabled_tools().values():
        actions.extend(tool.actions or KNOWN_ACTIONS)
    return list(dict.fromkeys(actions))


def get_recreation_settings(settings_override: typing.Any = None) -> ArchiveRecreationSettings:
    if isinstance(settings_override, ArchiveRecreationSettings):
        return settings_override
    for source in (settings_override, getattr(settings, "CRAWLER_SETTINGS", None)):
        cfg = getattr(source, "archive_recreation", None) if source is not None else None
        if isinstance(cfg, ArchiveRecreationSettings):
            return cfg
    return ArchiveRecreationSettings()


def allows_resize(action: str) -> bool:
    return action.startswith(RESIZE_ACTIONS)


def resolve_mode(mode: str | None, cfg: ArchiveRecreationSettings | None = None) -> str:
    """The ``recreate_archive`` mode: ``mode``, or ``review``/``replace`` from ``review_by_default``. Raises
    ValueError for an unknown one."""
    if not mode:
        cfg = cfg or get_recreation_settings()
        return ArchiveRecreation.Mode.REVIEW if cfg.review_by_default else ArchiveRecreation.Mode.REPLACE
    if mode not in MANUAL_MODES:
        raise ValueError(f"Unknown recreation mode '{mode}'")
    return str(mode)


@dataclasses.dataclass
class Outcome:
    """What happened to one archive: ``status`` is an ``ArchiveRecreation.Status`` value, or "" when nothing was
    recorded (clean archive at ingestion, already optimized...)."""

    status: str
    message: str = ""
    recreation: ArchiveRecreation | None = None

    @property
    def applied(self) -> bool:
        return self.status in ArchiveRecreation.APPLIED_STATUSES


# ---------------------------------------------------------------------------- shared steps


def _archive_problem(archive: Archive) -> str:
    """Why the archive's file can't be recreated, or ""."""
    if archive.is_recycled():
        return "The archive is in the recycle bin"
    if not archive.zipped.name or archive.is_cold_stored:
        return "The archive has no local file"
    try:
        path = archive.zipped.path
    except ValueError:
        return "The archive has no local file"
    if not os.path.isfile(path):
        return "The archive has no local file"
    try:
        with zipfile.ZipFile(path, "r") as current_zip:
            if has_nested_zips(current_zip):
                return "The archive has nested zips, flatten them first"
    except (zipfile.BadZipFile, NotImplementedError, zlib.error, OSError) as e:
        return f"Could not read the zip file: {e}"
    return ""


def _analysis_payload(archive: Archive, action: str, verdict: dict[str, typing.Any]) -> dict[str, typing.Any]:
    payload = dict(verdict)
    payload.update({"archive_id": archive.pk, "title": archive.title or "", "action": action})
    return payload


def _result_verdict(result: ArchiveAnalysisResult) -> dict[str, typing.Any]:
    return {
        "flagged": True,
        "category": result.category,
        "recommended_action": result.recommended_action,
        "severity": result.severity,
        "current_size": result.current_size,
        "estimated_new_size": result.estimated_new_size,
        "estimated_savings_bytes": result.estimated_savings_bytes,
        "estimated_savings_pct": result.estimated_savings_pct,
        "mark_reason": result.mark_reason,
        "mark_extra": result.mark_extra,
        "summary": result.summary,
        "details": result.details or {},
    }


def analyze_now(
    archive: Archive, tool_key: str = "", settings_override: typing.Any = None
) -> tuple[dict[str, typing.Any] | None, str, str]:
    """Run an analysis tool on the archive. Returns (verdict, tool key, error)."""
    from viewer.services.archive_analysis import get_analysis_settings, run_external_tool

    analysis_cfg = get_analysis_settings(settings_override)
    key = tool_key or analysis_cfg.resolve_default_tool_key()
    tool = analysis_cfg.get_tool(key) if key else None
    if tool is None:
        return None, key, "No archive analysis tool is enabled"
    path = archive.zipped.path
    verdict, error = run_external_tool(
        tool, archive_path=path, archive_id=archive.pk, title=archive.title or "", disk_size=os.path.getsize(path)
    )
    if verdict is None:
        return None, key, error or "Unknown analyzer error"
    return dataclasses.asdict(verdict), key, ""


@dataclasses.dataclass
class _RecreatedFile:
    path: str
    check: RecreationCheck
    summary: str


def _recreate_file(
    archive: Archive,
    tool: ArchiveRecreationToolConfig,
    action: str,
    verdict: dict[str, typing.Any],
    cfg: ArchiveRecreationSettings,
    activity_cb: Callable[[], None] | None = None,
) -> tuple[_RecreatedFile | None, str, str, RecreationCheck | None]:
    """Run the tool into a temporary file next to the archive's and check it. Returns (file, status, message,
    check): with a file, the caller moves or removes it; without, status says why (skipped or failed)."""
    source_path = archive.zipped.path
    fd, temp_path = tempfile.mkstemp(dir=os.path.dirname(source_path), prefix=".recreate_", suffix=".zip")
    os.close(fd)
    os.remove(temp_path)
    keep = False
    try:
        try:
            output = run_recreation_tool(
                tool,
                source_path,
                temp_path,
                _analysis_payload(archive, action, verdict),
                action,
                archive_id=archive.pk,
                title=archive.title or "",
                temp_dir=settings.CRAWLER_SETTINGS.temp_directory_path or None,
            )
        except RecreationError as e:
            return None, ArchiveRecreation.Status.FAILED, str(e), None
        if not output.changed:
            return None, ArchiveRecreation.Status.SKIPPED, output.summary or "The tool had nothing to change", None
        check = check_recreated_archive(
            source_path,
            temp_path,
            max_phash_distance=cfg.max_phash_distance,
            allow_resize=allows_resize(action),
            activity_cb=activity_cb,
            min_psnr=cfg.min_psnr,
        )
        if not check.ok:
            return None, ArchiveRecreation.Status.FAILED, f"The new file was rejected: {check.error}", check
        if check.identical == check.pages:
            return None, ArchiveRecreation.Status.SKIPPED, "The tool didn't change any page", check
        before, after = os.path.getsize(source_path), os.path.getsize(temp_path)
        saved_pct = 100.0 * (before - after) / before if before else 0.0
        if saved_pct < cfg.min_savings_pct:
            return (
                None,
                ArchiveRecreation.Status.SKIPPED,
                f"The new file saves {saved_pct:.1f}%, less than {cfg.min_savings_pct:g}% ({before} -> {after} bytes)",
                check,
            )
        with contextlib.suppress(OSError):
            shutil.copymode(source_path, temp_path)
        keep = True
        return _RecreatedFile(temp_path, check, output.summary), "", "", check
    finally:
        if not keep:
            with contextlib.suppress(OSError):
                os.remove(temp_path)


def _member_map(source_path: str, target_path: str) -> dict[str, str]:
    """New zip member of each page of the original, by original member (the check made sure they pair up)."""
    with zipfile.ZipFile(source_path, "r") as source_zip, zipfile.ZipFile(target_path, "r") as target_zip:
        return {
            source[0]: target[0]
            for source, target in zip(get_images_from_zip(source_zip), get_images_from_zip(target_zip))
        }


def _changed_members(source_path: str, check: RecreationCheck) -> set[str]:
    with zipfile.ZipFile(source_path, "r") as source_zip:
        pages = get_images_from_zip(source_zip)
    return {pages[position - 1][0] for position in check.changed_pages if 0 < position <= len(pages)}


def _record(
    *,
    archive: Archive | None,
    original: Archive,
    mode: str,
    status: str,
    message: str = "",
    action: str = "",
    verdict: dict[str, typing.Any] | None = None,
    analysis_tool_key: str = "",
    tool_key: str = "",
    analysis_result: ArchiveAnalysisResult | None = None,
    check: RecreationCheck | None = None,
    before_size: int | None = None,
    after_size: int | None = None,
    before_crc32: str = "",
    after_crc32: str = "",
    before_filesize: int | None = None,
    source: str = "",
    user: "User | None" = None,
    task: "TaskQueue | None" = None,
) -> ArchiveRecreation:
    verdict = verdict or {}
    return ArchiveRecreation.objects.create(
        original_archive=original,
        archive=archive,
        analysis_result=analysis_result,
        mode=mode,
        status=status,
        source=source,
        tool_key=tool_key,
        analysis_tool_key=analysis_tool_key,
        action=action[:60],
        category=str(verdict.get("category") or "")[:40],
        analysis={k: verdict.get(k) for k in ("category", "recommended_action", "summary", "estimated_savings_pct", "details") if k in verdict},
        lossy=bool(check and check.is_lossy),
        resized=bool(check and check.resized),
        before_size=before_size,
        after_size=after_size,
        before_crc32=before_crc32,
        after_crc32=after_crc32,
        before_filesize=before_filesize if before_filesize is not None else original.filesize,
        page_check=check.to_dict() if check else {},
        message=message[:4000],
        user=user if user is not None and getattr(user, "is_authenticated", False) else None,
        task=task,
    )


def _log_event(user: "User | None", archive: Archive, outcome: Outcome) -> None:
    if user is None or not getattr(user, "is_authenticated", False):
        return
    from viewer.utils.actions import event_log

    event_log(
        user,
        "RECREATE_ARCHIVE",
        content_object=archive,
        result="success" if outcome.applied else outcome.status,
        data=outcome.message[:500],
    )


# ---------------------------------------------------------------------------- new archive (review / replace)


def latest_analysis_result(archive: Archive) -> ArchiveAnalysisResult | None:
    return (
        ArchiveAnalysisResult.objects.filter(archive=archive)
        .exclude(category=ArchiveAnalysisResult.Category.ERROR)
        .order_by("-created_at", "-pk")
        .first()
    )


def recreate_archive(
    archive: Archive,
    *,
    mode: str | None = None,
    tool_key: str = "",
    action: str = "",
    analysis_result: ArchiveAnalysisResult | None = None,
    verdict: dict[str, typing.Any] | None = None,
    user: "User | None" = None,
    task: "TaskQueue | None" = None,
    activity_cb: Callable[[], None] | None = None,
    settings_override: typing.Any = None,
) -> Outcome:
    """Recreate the archive's file. ``mode`` (default: ``review`` or ``replace``, by ``review_by_default``):
    ``review`` makes a new private archive and keeps the original until it is accepted, ``replace`` makes a new
    archive that takes the original's place right away (it goes to the recycle bin), ``in_place`` replaces the
    archive's file (same archive, the original file is deleted). The verdict given to the tool is ``verdict``, the
    ``analysis_result``'s, the archive's latest analysis result's, or a new analysis's. ``action`` overrides the
    recommended action."""
    cfg = get_recreation_settings(settings_override)
    mode = resolve_mode(mode, cfg)
    review = mode == ArchiveRecreation.Mode.REVIEW

    def finish(
        status: str,
        message: str,
        *,
        check: RecreationCheck | None = None,
        before_size: int | None = None,
        before_crc32: str = "",
    ) -> Outcome:
        recreation = _record(
            archive=None,
            original=archive,
            mode=mode,
            status=status,
            message=message,
            action=action,
            verdict=verdict,
            analysis_tool_key=analysis_tool_key,
            tool_key=used_tool_key,
            analysis_result=analysis_result,
            check=check,
            before_size=before_size,
            before_crc32=before_crc32,
            user=user,
            task=task,
        )
        outcome = Outcome(status, message, recreation)
        _log_event(user, archive, outcome)
        return outcome

    analysis_tool_key = ""
    used_tool_key = tool_key
    if not cfg.enabled_tools():
        return finish(ArchiveRecreation.Status.FAILED, "No archive recreation tool is enabled")
    problem = _archive_problem(archive)
    if not problem and mode == ArchiveRecreation.Mode.IN_PLACE:
        problem = _in_place_problem(archive)
    if problem:
        return finish(ArchiveRecreation.Status.SKIPPED, problem)
    pending = ArchiveRecreation.objects.filter(original_archive=archive, status=ArchiveRecreation.Status.REVIEW)
    if pending.exclude(archive=None).exists():
        return finish(ArchiveRecreation.Status.SKIPPED, "A recreation of this archive is waiting for review")

    if verdict is None:
        if analysis_result is None:
            analysis_result = latest_analysis_result(archive)
        if analysis_result is not None:
            verdict = _result_verdict(analysis_result)
            analysis_tool_key = analysis_result.run.tool_key
        else:
            verdict, analysis_tool_key, error = analyze_now(archive, settings_override=settings_override)
            if verdict is None:
                return finish(ArchiveRecreation.Status.FAILED, f"Analysis failed: {error}")
    if not action:
        if not verdict.get("flagged", True):
            return finish(ArchiveRecreation.Status.SKIPPED, "The analysis found nothing to optimize")
        action = str(verdict.get("recommended_action") or "")
    if not action:
        return finish(ArchiveRecreation.Status.SKIPPED, "The analysis has no recommended action")
    found = cfg.tool_for_action(action, tool_key)
    if found is None:
        return finish(ArchiveRecreation.Status.SKIPPED, f"No recreation tool handles '{action}'")
    used_tool_key, tool = found

    source_path = archive.zipped.path
    before_size = os.path.getsize(source_path)
    recreated, status, message, check = _recreate_file(archive, tool, action, verdict, cfg, activity_cb)
    if recreated is None:
        return finish(status, message, check=check, before_size=before_size, before_crc32=archive.crc32 or "")

    if mode == ArchiveRecreation.Mode.IN_PLACE:
        common: dict[str, typing.Any] = {
            "original": archive,
            "mode": mode,
            "action": action,
            "verdict": verdict,
            "analysis_tool_key": analysis_tool_key,
            "tool_key": used_tool_key,
            "analysis_result": analysis_result,
            "before_size": before_size,
            "before_crc32": archive.crc32 or "",
            "user": user,
            "task": task,
        }
        try:
            recreation = _replace_file_in_place(archive, recreated, common)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(recreated.path)
            raise
        logger.info(
            "Recreated archive %s in place (%s): %s -> %s bytes",
            archive.pk,
            action,
            recreation.before_size,
            recreation.after_size,
        )
        outcome = Outcome(recreation.status, recreation.message, recreation)
        _log_event(user, archive, outcome)
        return outcome

    new_file_name = available_filename(settings.MEDIA_ROOT, archive.zipped.name or "")
    new_file_path = os.path.join(settings.MEDIA_ROOT, new_file_name)
    try:
        member_map = _member_map(source_path, recreated.path)
        changed = _changed_members(source_path, recreated.check)
        os.replace(recreated.path, new_file_path)
        with transaction.atomic():
            new_archive = _create_recreated_archive(archive, new_file_name, member_map, changed, review)
            outcome_status = ArchiveRecreation.Status.REVIEW if review else ArchiveRecreation.Status.DONE
            summary = recreated.check.describe() + (f". {recreated.summary}" if recreated.summary else "")
            recreation = _record(
                archive=new_archive,
                original=archive,
                mode=mode,
                status=outcome_status,
                message=summary,
                action=action,
                verdict=verdict,
                analysis_tool_key=analysis_tool_key,
                tool_key=used_tool_key,
                analysis_result=analysis_result,
                check=recreated.check,
                before_size=before_size,
                after_size=os.path.getsize(new_file_path),
                before_crc32=archive.crc32 or "",
                after_crc32=new_archive.crc32 or "",
                user=user,
                task=task,
            )
            if not review:
                _replace_original(recreation, user)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(recreated.path)
        if os.path.exists(new_file_path) and not Archive.objects.filter(zipped=new_file_name).exists():
            with contextlib.suppress(OSError):
                os.remove(new_file_path)
        raise
    logger.info(
        "Recreated archive %s (%s) into archive %s, %s: %s -> %s bytes",
        archive.pk,
        action,
        new_archive.pk,
        "for review" if review else "replacing it",
        recreation.before_size,
        recreation.after_size,
    )
    outcome = Outcome(recreation.status, summary, recreation)
    _log_event(user, archive, outcome)
    return outcome


def _create_recreated_archive(
    original: Archive, new_file_name: str, member_map: dict[str, str], changed: set[str], review: bool
) -> Archive:
    from viewer.models import Image

    original = Archive.objects.get(pk=original.pk)
    overrides: dict[str, typing.Any] = {"public": False, "public_date": None} if review else {}
    new_archive = create_archive_copy(original, new_file_name, **overrides)
    copy_archive_data(original, new_archive)

    # Page edits (order, deleted pages) follow the page, found by its zip member.
    original_images = list(original.image_set.all())
    with zipfile.ZipFile(original.zipped.path, "r") as original_zip:
        locator = ZipImageLocator(original_zip)
        entries = [locator.entry_for(image) for image in original_images]
    new_by_member = {image.zip_member: image for image in new_archive.image_set.all() if image.zip_member}
    image_ids: dict[int, int] = {}
    to_update = []
    for old_image, entry in zip(original_images, entries):
        new_member = member_map.get(entry[0]) if entry else None
        new_image = new_by_member.pop(new_member, None) if new_member else None
        if new_image is None:
            continue
        new_image.position = old_image.position
        to_update.append(new_image)
        image_ids[old_image.pk] = new_image.pk
    if to_update:
        Image.objects.bulk_update(to_update, ["position"])
    if new_by_member:
        Image.objects.filter(pk__in=[image.pk for image in new_by_member.values()]).delete()
    copy_properties(original, new_archive, image_ids)

    new_archive.refresh_from_db()
    new_archive.simple_save()
    return new_archive


def _replace_original(recreation: ArchiveRecreation, user: "User | None") -> None:
    """The new archive takes the place of the original, which goes to the recycle bin."""
    original, new_archive = recreation.original_archive, recreation.archive
    assert original is not None and new_archive is not None
    move_reader_data(original, new_archive)
    if new_archive.public != original.public or new_archive.public_date != original.public_date:
        Archive.objects.filter(pk=new_archive.pk).update(public=original.public, public_date=original.public_date)
        new_archive.refresh_from_db()
        new_archive.simple_save()
    reason = f"Replaced by archive #{new_archive.pk}, recreated with {recreation.action or 'a recreation tool'}"
    original.move_to_recycle_bin(reason=reason[:200], user=user)


def accept_recreation(recreation: ArchiveRecreation, user: "User | None" = None) -> str:
    """The reviewed archive replaces the original. Returns why it couldn't, or ""."""
    if recreation.status != ArchiveRecreation.Status.REVIEW:
        return f"Recreation #{recreation.pk} isn't waiting for review"
    if recreation.archive is None:
        return f"The recreated archive of #{recreation.pk} was deleted"
    if recreation.original_archive is None:
        return f"The original archive of #{recreation.pk} was deleted"
    with transaction.atomic():
        if not recreation.original_archive.is_recycled():
            _replace_original(recreation, user)
        else:
            new_archive = recreation.archive
            new_archive.public = recreation.original_archive.public
            new_archive.simple_save()
        recreation.status = ArchiveRecreation.Status.ACCEPTED
        recreation.reviewed_at = django_tz.now()
        recreation.save(update_fields=["status", "reviewed_at"])
    return ""


def reject_recreation(recreation: ArchiveRecreation, user: "User | None" = None) -> str:
    """Delete the reviewed archive and its file. Returns why it couldn't, or ""."""
    if recreation.status != ArchiveRecreation.Status.REVIEW:
        return f"Recreation #{recreation.pk} isn't waiting for review"
    new_archive = recreation.archive
    if new_archive is not None:
        new_archive.delete_all_files()
        new_archive.delete()
    recreation.archive = None
    recreation.status = ArchiveRecreation.Status.REJECTED
    recreation.reviewed_at = django_tz.now()
    recreation.save(update_fields=["archive", "status", "reviewed_at"])
    return ""


# ---------------------------------------------------------------------------- in place, at ingestion


def schedule_ingest_optimization(archive: Archive | int, source: str) -> "TaskQueue | None":
    """Queue the in place optimization of a new archive, when ``archive_recreation.ingest`` is enabled for
    ``source`` (upload, download, folder). After the transaction, so the worker sees the archive."""
    cfg = get_recreation_settings()
    ingest = cfg.ingest
    if not (cfg.enable and ingest.enable and source in ingest.sources):
        return None
    archive_id = archive if isinstance(archive, int) else archive.pk
    if not archive_id:
        return None
    queued: list["TaskQueue"] = []

    def enqueue() -> None:
        from workers import client
        from workers.models import TaskQueue

        task = client.enqueue(
            args=[archive_id],
            task_type=INGEST_TASK_TYPE,
            extra_options={"source": source},
            reason=f"Optimize new archive ({source})",
            event_action="OPTIMIZE_ARCHIVE",
            priority=20,
        )
        if ingest.delay_seconds and task.status == TaskQueue.Status.PENDING:
            not_before = django_tz.now() + datetime.timedelta(seconds=ingest.delay_seconds)
            TaskQueue.objects.filter(pk=task.pk).update(not_before=not_before)
        queued.append(task)

    try:
        transaction.on_commit(enqueue)
    except Exception:
        logger.exception("Could not queue the optimization of archive %s", archive_id)
    return queued[0] if queued else None


def _in_place_problem(archive: Archive) -> str:
    """Why the archive's file can't be replaced in place, or ""."""
    from viewer.models import DownloadEvent

    if DownloadEvent.objects.in_progress(archive=archive).exists():
        return "Its download isn't finished"
    if not archive.crc32:
        return "It wasn't ingested"
    return ""


def _ingest_wait_reason(archive: Archive) -> str:
    """Why the archive shouldn't be optimized (yet), or ""."""
    from viewer.models import ArchiveManageEntry

    problem = _in_place_problem(archive)
    if problem:
        return problem
    if archive.extracted:
        return "It's extracted"
    if ArchiveManageEntry.objects.filter(archive=archive, mark_reason="wrong_file").exists():
        return "It's marked as the wrong file"
    if ArchiveRecreation.objects.filter(archive=archive, status__in=ArchiveRecreation.APPLIED_STATUSES).exists():
        return "It was already optimized"
    if ArchiveRecreation.objects.filter(original_archive=archive, mode=ArchiveRecreation.Mode.INGEST).exists():
        return "It was already analyzed at ingestion"
    if archive.image_set.filter(zip_member=None).exists():
        return "Some of its pages have no zip member"
    return ""


def optimize_in_place(
    archive: Archive,
    source: str = "",
    activity_cb: Callable[[], None] | None = None,
    task: "TaskQueue | None" = None,
    settings_override: typing.Any = None,
) -> Outcome:
    """Analyze a new archive and, when the verdict is one of ``ingest.actions``, replace its file with the
    recreated one. Clean archives aren't recorded."""
    cfg = get_recreation_settings(settings_override)
    ingest = cfg.ingest
    if not (cfg.enable and ingest.enable):
        return Outcome("", "Ingest optimization is disabled")
    problem = _archive_problem(archive) or _ingest_wait_reason(archive)
    if problem:
        return Outcome("", problem)

    mode = ArchiveRecreation.Mode.INGEST
    verdict, analysis_tool_key, error = analyze_now(archive, ingest.analysis_tool, settings_override)
    if verdict is None:
        return Outcome(
            ArchiveRecreation.Status.FAILED,
            error,
            _record(archive=archive, original=archive, mode=mode, status=ArchiveRecreation.Status.FAILED,
                    message=f"Analysis failed: {error}", analysis_tool_key=analysis_tool_key, source=source, task=task),
        )
    if not verdict.get("flagged"):
        return Outcome("", "The analysis found nothing to optimize")
    action = str(verdict.get("recommended_action") or "")
    common: dict[str, typing.Any] = {
        "original": archive,
        "mode": mode,
        "action": action,
        "verdict": verdict,
        "analysis_tool_key": analysis_tool_key,
        "source": source,
        "task": task,
        "before_size": os.path.getsize(archive.zipped.path),
        "before_crc32": archive.crc32 or "",
    }

    def not_applied(status: str, message: str, **kwargs: typing.Any) -> Outcome:
        if ingest.write_marks:
            from viewer.services.archive_marks import ArchiveMarkService

            ArchiveMarkService.set_system_mark(
                archive,
                reason=str(verdict.get("mark_reason") or INGEST_MARK_FALLBACK)[:200],
                comment=str(verdict.get("summary") or verdict.get("category") or ""),
                priority=float(verdict.get("severity") or 2.0),
                extra=str(verdict.get("mark_extra") or ""),
            )
        recreation = _record(archive=archive, status=status, message=message, **{**common, **kwargs})
        return Outcome(status, message, recreation)

    if action not in ingest.actions:
        return not_applied(
            ArchiveRecreation.Status.SKIPPED,
            f"'{action or 'no action'}' isn't applied at ingestion: {verdict.get('summary') or ''}".strip(": "),
        )
    found = cfg.tool_for_action(action, ingest.recreation_tool)
    if found is None:
        return not_applied(ArchiveRecreation.Status.SKIPPED, f"No recreation tool handles '{action}'")
    tool_key, tool = found
    common["tool_key"] = tool_key

    recreated, status, message, check = _recreate_file(archive, tool, action, verdict, cfg, activity_cb)
    if recreated is None:
        return not_applied(status, message, check=check)
    if recreated.check.is_lossy and not ingest.allow_lossy:
        with contextlib.suppress(OSError):
            os.remove(recreated.path)
        return not_applied(
            ArchiveRecreation.Status.SKIPPED,
            f"Some pages aren't pixel identical ({recreated.check.describe()}) and allow_lossy is off",
            check=recreated.check,
        )
    try:
        recreation = _replace_file_in_place(archive, recreated, common)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(recreated.path)
        raise
    logger.info(
        "Optimized new archive %s in place (%s): %s -> %s bytes",
        archive.pk,
        action,
        recreation.before_size,
        recreation.after_size,
    )
    return Outcome(recreation.status, recreation.message, recreation)


def _replace_file_in_place(archive: Archive, recreated: _RecreatedFile, common: dict[str, typing.Any]) -> ArchiveRecreation:
    """Replace the archive's file with the recreated one: its pages point to their new zip members, and their
    data (SHA1, size, format, dimensions, pHash) is computed again. An expanded archive is reduced first: its
    expanded images are the old ones."""
    from viewer.models import Image
    from viewer.services.archive_marks import ArchiveMarkService

    path = archive.zipped.path
    member_map = _member_map(path, recreated.path)
    changed = _changed_members(path, recreated.check) if recreated.check.is_lossy else set()
    with zipfile.ZipFile(path, "r") as current_zip:
        locator = ZipImageLocator(current_zip)
        images = list(archive.image_set.all())
        for image in images:
            entry = locator.entry_for(image)
            new_member = member_map.get(entry[0]) if entry else None
            if entry is None or new_member is None:
                raise RecreationError(f"Page {image.archive_position} of archive {archive.pk} isn't in its zip")
            if entry[0] in changed:
                image.phash = None
            image.zip_member = new_member
    after_size = os.path.getsize(recreated.path)
    after_crc32 = calc_crc32(recreated.path)
    filesize, filecount, _ = get_zip_fileinfo(recreated.path)
    summary = recreated.check.describe() + (f". {recreated.summary}" if recreated.summary else "")
    if archive.extracted:
        archive.reduce()
        summary += ". The archive was reduced: its expanded images were of the original file"
    with transaction.atomic():
        Image.objects.bulk_update(images, ["zip_member", "phash"])
        Archive.objects.filter(pk=archive.pk).update(crc32=after_crc32, filesize=filesize, filecount=filecount)
        mark_reason = str((common.get("verdict") or {}).get("mark_reason") or "")
        if mark_reason:
            ArchiveMarkService.clear_system_mark(archive, mark_reason[:200])
        recreation = _record(
            archive=archive,
            status=ArchiveRecreation.Status.DONE,
            message=summary,
            check=recreated.check,
            after_size=after_size,
            after_crc32=after_crc32,
            **common,
        )
        # Last: when it fails the transaction is rolled back and the original file stays.
        os.replace(recreated.path, path)
    archive.refresh_from_db()
    archive.calculate_sha1_and_data_for_images(process_other_data=False, skip_zip_check=True)
    archive.simple_save()
    return recreation


# ---------------------------------------------------------------------------- worker tasks


def run_ingest_task(
    archive_ids: list[int],
    source: str = "",
    task: "TaskQueue | None" = None,
    activity_cb: Callable[[], None] | None = None,
    settings_override: typing.Any = None,
) -> dict[str, typing.Any]:
    totals: dict[str, typing.Any] = {"optimized": 0, "skipped": 0, "failed": 0, "clean": 0, "messages": []}
    for archive in Archive.objects.filter(pk__in=archive_ids):
        try:
            outcome = optimize_in_place(
                archive, source=source, activity_cb=activity_cb, task=task, settings_override=settings_override
            )
        except Exception as e:
            logger.exception("Could not optimize archive %s in place", archive.pk)
            _record(archive=archive, original=archive, mode=ArchiveRecreation.Mode.INGEST,
                    status=ArchiveRecreation.Status.FAILED, message=f"Unexpected error: {e}", source=source, task=task)
            totals["failed"] += 1
            totals["messages"].append(f"#{archive.pk}: unexpected error, see the log")
            continue
        if outcome.applied:
            totals["optimized"] += 1
            if outcome.recreation is not None and outcome.recreation.saved_bytes:
                totals["saved_bytes"] = totals.get("saved_bytes", 0) + outcome.recreation.saved_bytes
        elif outcome.status == ArchiveRecreation.Status.FAILED:
            totals["failed"] += 1
        elif outcome.status == ArchiveRecreation.Status.SKIPPED:
            totals["skipped"] += 1
        else:
            totals["clean"] += 1
        if outcome.message:
            totals["messages"].append(f"#{archive.pk}: {outcome.message}"[:300])
    totals["messages"] = totals["messages"][:20]
    return totals


_TASK_REASONS = {
    ArchiveRecreation.Mode.REVIEW: "Recreate archives for review",
    ArchiveRecreation.Mode.REPLACE: "Recreate archives",
    ArchiveRecreation.Mode.IN_PLACE: "Recreate archive files in place",
}


def enqueue_recreation(
    archive_ids: list[int],
    *,
    mode: str | None = None,
    tool_key: str = "",
    action: str = "",
    result_ids: dict[int, int] | None = None,
    recreation_ids: dict[int, int] | None = None,
    user: typing.Any = None,
    reason: str = "",
) -> "TaskQueue":
    """Queue ``recreate_archive_worker`` for the archives. ``result_ids`` picks the analysis result to use per
    archive id, ``recreation_ids`` a skipped recreation whose verdict to use."""
    from workers import client

    if not archive_ids:
        raise ValueError("No archives to recreate.")
    cfg = get_recreation_settings()
    if not cfg.enabled_tools():
        raise ValueError("No archive recreation tool is enabled in settings.")
    if tool_key and cfg.get_tool(tool_key) is None:
        raise ValueError(f"Recreation tool '{tool_key}' is not enabled.")
    options: dict[str, typing.Any] = {
        "mode": resolve_mode(mode, cfg),
        "tool_key": tool_key,
        "action": action,
    }
    if result_ids:
        options["result_ids"] = {str(k): int(v) for k, v in result_ids.items()}
    if recreation_ids:
        options["recreation_ids"] = {str(k): int(v) for k, v in recreation_ids.items()}
    return client.enqueue(
        args=list(dict.fromkeys(int(x) for x in archive_ids)),
        task_type=RECREATE_TASK_TYPE,
        extra_options=options,
        user=user,
        reason=reason or _TASK_REASONS[options["mode"]],
        event_action="RECREATE_ARCHIVE",
        deduplicate=False,
    )


def run_recreation_task(
    archive_ids: list[int],
    options: dict[str, typing.Any],
    user: "User | None" = None,
    task: "TaskQueue | None" = None,
    activity_cb: Callable[[], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    settings_override: typing.Any = None,
) -> dict[str, typing.Any]:
    result_ids = {int(k): int(v) for k, v in (options.get("result_ids") or {}).items()}
    recreation_ids = {int(k): int(v) for k, v in (options.get("recreation_ids") or {}).items()}
    totals: dict[str, typing.Any] = {"recreated": 0, "skipped": 0, "failed": 0, "saved_bytes": 0, "new_archive_ids": [], "errors": []}
    mode = str(options.get("mode") or "")
    if not mode:
        # Queued before there were modes.
        mode = ArchiveRecreation.Mode.REVIEW if options.get("review", True) else ArchiveRecreation.Mode.REPLACE
    archives = {archive.pk: archive for archive in Archive.objects.filter(pk__in=archive_ids)}
    for archive_id in archive_ids:
        if callable(is_cancelled) and is_cancelled():
            break
        if callable(activity_cb):
            activity_cb()
        archive = archives.get(int(archive_id))
        if archive is None:
            continue
        analysis_result = None
        verdict = None
        if archive.pk in result_ids:
            analysis_result = ArchiveAnalysisResult.objects.filter(pk=result_ids[archive.pk], archive=archive).first()
        if archive.pk in recreation_ids:
            previous = ArchiveRecreation.objects.filter(pk=recreation_ids[archive.pk]).first()
            if previous is not None and previous.analysis:
                verdict = {"flagged": True, **previous.analysis}
        try:
            outcome = recreate_archive(
                archive,
                mode=mode,
                tool_key=str(options.get("tool_key") or ""),
                action=str(options.get("action") or ""),
                analysis_result=analysis_result,
                verdict=verdict,
                user=user,
                task=task,
                activity_cb=activity_cb,
                settings_override=settings_override,
            )
        except Exception:
            logger.exception("Could not recreate archive %s", archive.pk)
            totals["failed"] += 1
            totals["errors"].append(f"#{archive.pk}: unexpected error, see the log")
            continue
        if outcome.applied:
            totals["recreated"] += 1
            if outcome.recreation is not None:
                totals["saved_bytes"] += outcome.recreation.saved_bytes or 0
                if outcome.recreation.archive_id and outcome.recreation.archive_id != archive.pk:
                    totals["new_archive_ids"].append(outcome.recreation.archive_id)
        else:
            totals["failed" if outcome.status == ArchiveRecreation.Status.FAILED else "skipped"] += 1
            totals["errors"].append(f"#{archive.pk}: {outcome.message}"[:300])
    totals["errors"] = totals["errors"][:20]
    return totals
