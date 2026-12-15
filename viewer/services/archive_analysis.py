"""Run external archive quality / bloat / upscale analyzers in a background worker and review the results.

Each configured tool (``settings.CRAWLER_SETTINGS.archive_analysis.tools``) is invoked once per archive without a
shell, receiving the archive path and printing a single JSON verdict object to stdout. Flagged archives and errors
are stored as ``ArchiveAnalysisResult`` rows linked to an ``ArchiveAnalysisRun``; writing system marks
(``ArchiveManageEntry``) is opt-in per run or via bulk actions on the results table.
"""

from dataclasses import dataclass, field
import json
import logging
import os
import shlex
import stat
import subprocess
import time
import typing
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

from django.conf import settings
from django.db.models import Q, QuerySet
import django.utils.timezone as django_tz

from core.base.cancellation import TaskCancelledError, ping_activity
from core.base.config_models import ArchiveAnalysisSettings, ArchiveAnalysisToolConfig
from viewer.models import Archive, ArchiveAnalysisResult, ArchiveAnalysisRun
from viewer.services.archive_marks import ArchiveMarkService

if typing.TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser, User

logger = logging.getLogger(__name__)

TASK_TYPE = "archive_analysis"
BATCH_SIZE = 200
PROGRESS_FLUSH_SECONDS = 1.0


@dataclass
class ParsedAnalysisVerdict:
    flagged: bool
    category: str = ArchiveAnalysisResult.Category.OTHER
    recommended_action: str = ""
    severity: float = 2.0
    current_size: int = 0
    estimated_new_size: int | None = None
    estimated_savings_bytes: int = 0
    estimated_savings_pct: float | None = None
    mark_reason: str = ""
    mark_extra: str = ""
    summary: str = ""
    details: dict[str, typing.Any] = field(default_factory=dict)


def get_analysis_settings(settings_override: typing.Any = None) -> ArchiveAnalysisSettings:
    if isinstance(settings_override, ArchiveAnalysisSettings):
        return settings_override
    if settings_override is not None and hasattr(settings_override, "archive_analysis"):
        cfg = getattr(settings_override, "archive_analysis")
        if isinstance(cfg, ArchiveAnalysisSettings):
            return cfg
    crawler_settings = getattr(settings, "CRAWLER_SETTINGS", None)
    if crawler_settings is not None and hasattr(crawler_settings, "archive_analysis"):
        cfg = crawler_settings.archive_analysis
        if isinstance(cfg, ArchiveAnalysisSettings):
            return cfg
    return ArchiveAnalysisSettings()


def build_analysis_command(
    tool: ArchiveAnalysisToolConfig,
    archive_path: str,
    archive_id: int,
    title: str = "",
) -> list[str]:
    """Build an argv list for an external analysis tool without invoking a shell.

    The command template is tokenized with ``shlex.split`` *before* placeholder substitution so untrusted archive
    paths or titles always become single literal arguments and can never inject shell syntax or extra flags.
    """
    tokens = shlex.split(tool.executable_path or "")
    if not tokens:
        raise ValueError(f"Analysis tool '{tool.name or 'unnamed'}' has an empty executable_path.")

    extra_tokens: list[str]
    if isinstance(tool.extra_arguments, str):
        extra_tokens = shlex.split(tool.extra_arguments) if tool.extra_arguments.strip() else []
    else:
        extra_tokens = [str(x) for x in (tool.extra_arguments or []) if str(x) != ""]

    combined = tokens + extra_tokens
    had_archive_placeholder = any("{archive}" in tok for tok in combined)

    archive_id_str = str(archive_id)
    argv = [
        tok.replace("{archive}", archive_path).replace("{archive_id}", archive_id_str).replace("{title}", title)
        for tok in combined
    ]
    if not had_archive_placeholder:
        argv.append(archive_path)
    return argv


def _extract_json_object(stdout: str) -> dict[str, typing.Any]:
    text = (stdout or "").strip()
    if not text:
        raise ValueError("Analyzer produced empty stdout.")
    try:
        parsed = json.loads(text)
    except ValueError:
        # Allow tools that print diagnostic lines before a final JSON line.
        parsed = None
        for line in reversed(text.splitlines()):
            candidate = line.strip()
            if candidate.startswith("{") and candidate.endswith("}"):
                try:
                    parsed = json.loads(candidate)
                    break
                except ValueError:
                    continue
        if parsed is None:
            raise ValueError(f"Analyzer stdout is not valid JSON: {text[:240]}")
    if not isinstance(parsed, dict):
        raise ValueError("Analyzer JSON output must be an object.")
    return parsed


def _to_int_or_none(value: typing.Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _to_float_or_none(value: typing.Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_tool_output(
    stdout: str,
    tool: ArchiveAnalysisToolConfig,
    disk_size: int = 0,
) -> ParsedAnalysisVerdict:
    """Validate and normalize the JSON verdict returned by an external analyzer."""
    payload = _extract_json_object(stdout)
    flagged = bool(payload.get("flagged", False))

    raw_category = str(payload.get("category") or "").strip().lower()
    if raw_category in ArchiveAnalysisResult.Category.values and raw_category != ArchiveAnalysisResult.Category.ERROR:
        category = raw_category
    else:
        category = ArchiveAnalysisResult.Category.OTHER

    recommended_action = str(payload.get("recommended_action") or "").strip()[:60]

    raw_severity = _to_float_or_none(payload.get("severity", payload.get("priority", payload.get("mark_priority"))))
    severity = tool.default_priority if raw_severity is None else max(0.0, min(5.0, raw_severity))

    current_size = _to_int_or_none(payload.get("current_size"))
    if current_size is None or current_size < 0:
        current_size = max(0, int(disk_size))

    estimated_new_size = _to_int_or_none(payload.get("estimated_new_size"))
    if estimated_new_size is not None and estimated_new_size < 0:
        estimated_new_size = None

    estimated_savings_bytes = _to_int_or_none(payload.get("estimated_savings_bytes"))
    estimated_savings_pct = _to_float_or_none(payload.get("estimated_savings_pct"))

    if estimated_savings_bytes is None:
        if estimated_new_size is not None and current_size > 0:
            estimated_savings_bytes = max(0, current_size - estimated_new_size)
        elif estimated_savings_pct is not None and current_size > 0:
            estimated_savings_bytes = max(0, int(round(current_size * (estimated_savings_pct / 100.0))))
        else:
            estimated_savings_bytes = 0
    else:
        estimated_savings_bytes = max(0, estimated_savings_bytes)

    if estimated_savings_pct is None and current_size > 0 and estimated_savings_bytes > 0:
        estimated_savings_pct = round(100.0 * estimated_savings_bytes / current_size, 1)

    if estimated_new_size is None and current_size > 0 and estimated_savings_bytes > 0:
        estimated_new_size = max(0, current_size - estimated_savings_bytes)

    mark_reason = str(payload.get("mark_reason") or tool.default_mark_reason or "bloated_archive").strip()[:200]
    mark_extra = str(payload.get("mark_extra") or "").strip()[:200]
    summary = str(payload.get("summary") or payload.get("mark_comment") or "").strip()[:2000]

    raw_details = payload.get("details")
    details: dict[str, typing.Any] = dict(raw_details) if isinstance(raw_details, dict) else {}
    if isinstance(payload.get("recommendation"), dict) and "recommendation" not in details:
        details["recommendation"] = payload["recommendation"]

    return ParsedAnalysisVerdict(
        flagged=flagged,
        category=category,
        recommended_action=recommended_action,
        severity=round(severity, 2),
        current_size=current_size,
        estimated_new_size=estimated_new_size,
        estimated_savings_bytes=estimated_savings_bytes,
        estimated_savings_pct=round(estimated_savings_pct, 1) if estimated_savings_pct is not None else None,
        mark_reason=mark_reason,
        mark_extra=mark_extra,
        summary=summary,
        details=details,
    )


def run_external_tool(
    tool: ArchiveAnalysisToolConfig,
    archive_path: str,
    archive_id: int,
    title: str = "",
    disk_size: int = 0,
) -> tuple[ParsedAnalysisVerdict | None, str]:
    """Invoke the configured analyzer on a single archive file. Returns (verdict, error_message)."""
    try:
        argv = build_analysis_command(tool, archive_path, archive_id, title)
    except ValueError as e:
        return None, str(e)

    try:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            timeout=max(5, int(tool.timeout)),
        )
    except FileNotFoundError:
        return None, f"Analyzer executable not found: {argv[0]}"
    except PermissionError:
        return None, f"Permission denied running analyzer: {argv[0]}"
    except subprocess.TimeoutExpired:
        return None, f"Analyzer timed out after {tool.timeout}s."
    except OSError as e:
        return None, f"Could not execute analyzer: {e}"

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return None, f"Analyzer exited with code {proc.returncode}: {err[:500]}"

    try:
        verdict = parse_tool_output(proc.stdout, tool, disk_size=disk_size)
    except ValueError as e:
        return None, str(e)
    return verdict, ""


def archives_for_analysis(run: ArchiveAnalysisRun) -> QuerySet[Archive]:
    qs: QuerySet[Archive] = Archive.objects.all()
    if run.scope == ArchiveAnalysisRun.Scope.ARCHIVES:
        return qs.filter(pk__in=run.archive_ids or [])
    if run.scope == ArchiveAnalysisRun.Scope.FILTER:
        from viewer.services.archive_selection import archives_matching

        return archives_matching(run.filter_params or {})
    qs = qs.filter(file_deleted=False)
    if not run.include_binned:
        qs = qs.filter(binned=False)
    if run.scope == ArchiveAnalysisRun.Scope.FOLDERS:
        folder_filter = Q()
        for folder in run.folders or []:
            folder_filter |= Q(zipped__startswith=folder.rstrip("/") + "/")
        if not folder_filter:
            return qs.none()
        qs = qs.filter(folder_filter)
    return qs


def create_analysis_run(
    tool_key: str,
    scope: str,
    archive_ids: list[int] | None = None,
    folders: list[str] | None = None,
    filter_params: dict[str, str] | None = None,
    filter_preset: typing.Any = None,
    include_binned: bool = False,
    write_marks: bool = False,
    user: "AbstractBaseUser | AnonymousUser | None" = None,
    priority: int = 10,
    settings_override: typing.Any = None,
) -> ArchiveAnalysisRun:
    """Create an ``ArchiveAnalysisRun`` and enqueue it on the background worker queue."""
    from workers import client

    analysis_cfg = get_analysis_settings(settings_override)
    tool = analysis_cfg.get_tool(tool_key)
    if tool is None:
        raise ValueError(f"Analysis tool '{tool_key}' is not enabled or configured.")

    if scope not in ArchiveAnalysisRun.Scope.values:
        raise ValueError(f"Unknown scope: {scope!r}")
    if scope == ArchiveAnalysisRun.Scope.ARCHIVES and not archive_ids:
        raise ValueError("No archives given to analyze.")
    if scope == ArchiveAnalysisRun.Scope.FOLDERS and not folders:
        raise ValueError("No folders given to analyze.")
    filter_count = None
    if scope == ArchiveAnalysisRun.Scope.FILTER:
        from viewer.services.archive_selection import archives_matching

        filter_count = archives_matching(filter_params or {}).count()
        if not filter_count:
            raise ValueError("No archives match the filter.")

    run_user = typing.cast("User", user) if user is not None and getattr(user, "is_authenticated", False) else None
    tool_label = tool.get_label(tool_key)
    run = ArchiveAnalysisRun.objects.create(
        tool_key=tool_key,
        tool_name=tool_label,
        scope=scope,
        archive_ids=list(archive_ids or []) if scope == ArchiveAnalysisRun.Scope.ARCHIVES else [],
        folders=list(folders or []) if scope == ArchiveAnalysisRun.Scope.FOLDERS else [],
        filter_params=dict(filter_params or {}) if scope == ArchiveAnalysisRun.Scope.FILTER else {},
        filter_preset=filter_preset if scope == ArchiveAnalysisRun.Scope.FILTER else None,
        filter_count=filter_count,
        include_binned=include_binned,
        write_marks=write_marks,
        user=run_user,
    )
    task = client.enqueue(
        args=[run.pk],
        task_type=TASK_TYPE,
        extra_options={"run_id": run.pk, "tool_key": tool_key},
        user=run_user,
        reason=f"Archive analysis #{run.pk} ({tool_label}): {run.scope_description}"[:500],
        event_action="ARCHIVE_ANALYSIS",
        priority=priority,
        deduplicate=False,
    )
    run.task = task
    run.save(update_fields=["task", "updated_at"])
    return run


def apply_marks_for_results(
    results: QuerySet[ArchiveAnalysisResult],
    default_reason: str = "bloated_archive",
) -> int:
    """Create or update system marks on the archives of the given non-error analysis results."""
    written = 0
    for result in results.exclude(category=ArchiveAnalysisResult.Category.ERROR).select_related("archive"):
        reason = (result.mark_reason or default_reason or "bloated_archive")[:200]
        comment = result.summary or result.get_category_display()
        ArchiveMarkService.set_system_mark(
            result.archive,
            reason=reason,
            comment=comment,
            priority=result.severity,
            check=True,
            extra=result.mark_extra,
        )
        if not result.marked:
            result.marked = True
            result.save(update_fields=["marked"])
        written += 1
    return written


class _AnalysisRunner:
    def __init__(
        self,
        run: ArchiveAnalysisRun,
        tool: ArchiveAnalysisToolConfig,
        activity_cb: Callable[[], None] | None,
        is_cancelled: Callable[[], bool] | None,
        parallel: int = 1,
    ) -> None:
        self.run = run
        self.tool = tool
        self.parallel = max(1, int(parallel))
        self.activity_cb = activity_cb
        self.is_cancelled = is_cancelled
        self.counters: dict[str, int] = {
            "checked": 0,
            "ok_count": 0,
            "flagged_count": 0,
            "error_count": 0,
            "skipped_count": 0,
            "total_current_bytes": 0,
            "total_estimated_savings_bytes": 0,
        }
        self.current_item = ""
        self.last_flush = 0.0

    def ensure_active(self) -> None:
        if callable(self.is_cancelled) and self.is_cancelled():
            raise TaskCancelledError(f"Archive analysis #{self.run.pk} cancelled")
        ping_activity(self.activity_cb)

    def flush(self, force: bool = False, stopping: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self.last_flush < PROGRESS_FLUSH_SECONDS:
            return
        self.last_flush = now
        runs = ArchiveAnalysisRun.objects.filter(pk=self.run.pk)
        if not stopping:
            runs = runs.filter(status=ArchiveAnalysisRun.Status.RUNNING)
        updated = runs.update(current_item=self.current_item[:500], updated_at=django_tz.now(), **self.counters)
        if not updated and not stopping:
            raise TaskCancelledError(f"Archive analysis #{self.run.pk} is no longer running")

    def _record_error(self, archive: Archive, message: str, current_size: int = 0) -> None:
        self.counters["error_count"] += 1
        ArchiveAnalysisResult.objects.update_or_create(
            run=self.run,
            archive=archive,
            defaults={
                "category": ArchiveAnalysisResult.Category.ERROR,
                "recommended_action": "",
                "severity": 0.0,
                "current_size": current_size,
                "estimated_new_size": None,
                "estimated_savings_bytes": 0,
                "estimated_savings_pct": None,
                "mark_reason": "",
                "mark_extra": "",
                "summary": message[:2000],
                "details": {},
                "marked": False,
            },
        )

    def _archive_file(self, archive: Archive) -> tuple[str, int] | None:
        """(path, size) of the archive's file, or None when there's nothing to analyze (counted as skipped or as an
        error)."""
        name = (archive.zipped.name if archive.zipped else "") or ""
        self.current_item = f"#{archive.pk}: {name or archive.title or '(no file)'}"
        if not name:
            self.counters["skipped_count"] += 1
            return None
        try:
            path = archive.zipped.path
            file_stat = os.stat(path)
        except (FileNotFoundError, ValueError):
            self.counters["skipped_count"] += 1
            return None
        except OSError as e:
            self._record_error(archive, f"Cannot access archive file: {e}")
            return None
        if not stat.S_ISREG(file_stat.st_mode):
            self.counters["skipped_count"] += 1
            return None
        return path, int(file_stat.st_size)

    def _record_verdict(
        self,
        archive: Archive,
        disk_size: int,
        verdict: ParsedAnalysisVerdict | None,
        error_message: str,
    ) -> None:
        if error_message or verdict is None:
            self._record_error(archive, error_message or "Unknown analyzer error.", current_size=disk_size)
            return

        if not verdict.flagged:
            self.counters["ok_count"] += 1
            if self.run.write_marks and self.tool.clear_mark_on_pass and self.tool.default_mark_reason:
                ArchiveMarkService.clear_system_mark(archive, self.tool.default_mark_reason)
            return

        self.counters["flagged_count"] += 1
        self.counters["total_current_bytes"] += verdict.current_size
        self.counters["total_estimated_savings_bytes"] += verdict.estimated_savings_bytes

        marked = False
        if self.run.write_marks:
            ArchiveMarkService.set_system_mark(
                archive,
                reason=verdict.mark_reason or self.tool.default_mark_reason or "bloated_archive",
                comment=verdict.summary or verdict.category,
                priority=verdict.severity,
                check=True,
                extra=verdict.mark_extra,
            )
            marked = True

        ArchiveAnalysisResult.objects.update_or_create(
            run=self.run,
            archive=archive,
            defaults={
                "category": verdict.category,
                "recommended_action": verdict.recommended_action,
                "severity": verdict.severity,
                "current_size": verdict.current_size,
                "estimated_new_size": verdict.estimated_new_size,
                "estimated_savings_bytes": verdict.estimated_savings_bytes,
                "estimated_savings_pct": verdict.estimated_savings_pct,
                "mark_reason": verdict.mark_reason,
                "mark_extra": verdict.mark_extra,
                "summary": verdict.summary,
                "details": verdict.details,
                "marked": marked,
            },
        )

    @staticmethod
    def _archives(archives: QuerySet[Archive]) -> typing.Iterator[Archive]:
        last_pk = 0
        while True:
            batch = list(
                archives.filter(pk__gt=last_pk)
                .order_by("pk")
                .only("pk", "title", "zipped", "filesize")[:BATCH_SIZE]
            )
            if not batch:
                return
            yield from batch
            last_pk = batch[-1].pk

    def _collect(
        self, pending: dict[Future[tuple[ParsedAnalysisVerdict | None, str]], tuple[Archive, int]]
    ) -> None:
        """Wait for at least one analyzer to finish, and save the results of the finished ones."""
        done: set[Future[tuple[ParsedAnalysisVerdict | None, str]]] = set()
        while not done:
            self.ensure_active()
            done, _ = wait(pending, timeout=1.0, return_when=FIRST_COMPLETED)
        for future in done:
            archive, disk_size = pending.pop(future)
            try:
                verdict, error_message = future.result()
            except Exception as e:
                verdict, error_message = None, f"Analyzer failed: {e}"
            try:
                self._record_verdict(archive, disk_size, verdict, error_message)
            finally:
                self.counters["checked"] += 1
        self.flush()

    def execute(self) -> None:
        archives = archives_for_analysis(self.run)
        total = archives.count()
        self.run.results.all().delete()
        ArchiveAnalysisRun.objects.filter(pk=self.run.pk).update(
            status=ArchiveAnalysisRun.Status.RUNNING,
            started_at=django_tz.now(),
            finished_at=None,
            error_message="",
            total=total,
            updated_at=django_tz.now(),
            **{k: 0 for k in self.counters},
        )
        logger.info(
            "Archive analysis #%d (%s) started: %d archives, write_marks=%s",
            self.run.pk,
            self.run.tool_key,
            total,
            self.run.write_marks,
        )

        # The analyzers run in threads (each waits on its own process); the results are saved from this thread.
        pending: dict[Future[tuple[ParsedAnalysisVerdict | None, str]], tuple[Archive, int]] = {}
        pool = ThreadPoolExecutor(max_workers=self.parallel, thread_name_prefix=f"archive-analysis-{self.run.pk}")
        try:
            for archive in self._archives(archives):
                self.ensure_active()
                archive_file = self._archive_file(archive)
                if archive_file is None:
                    self.counters["checked"] += 1
                    self.flush()
                    continue
                path, disk_size = archive_file
                future = pool.submit(
                    run_external_tool,
                    self.tool,
                    archive_path=path,
                    archive_id=archive.pk,
                    title=archive.title or "",
                    disk_size=disk_size,
                )
                pending[future] = (archive, disk_size)
                while len(pending) >= self.parallel:
                    self._collect(pending)
            while pending:
                self._collect(pending)
        finally:
            # On a cancellation the analyzers already running finish (up to the tool's timeout), unsaved.
            pool.shutdown(wait=True, cancel_futures=True)

        self.current_item = ""
        self.flush(force=True)
        ArchiveAnalysisRun.objects.filter(pk=self.run.pk).update(
            status=ArchiveAnalysisRun.Status.COMPLETED,
            finished_at=django_tz.now(),
            updated_at=django_tz.now(),
        )
        logger.info("Archive analysis #%d finished: %s", self.run.pk, self.counters)


def run_analysis(
    run_id: int,
    activity_cb: Callable[[], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    settings_override: typing.Any = None,
) -> ArchiveAnalysisRun:
    """Execute an ``ArchiveAnalysisRun``. Called by the worker that claimed its task."""
    run = ArchiveAnalysisRun.objects.get(pk=run_id)
    if run.status == ArchiveAnalysisRun.Status.CANCELLED:
        logger.info("Archive analysis #%d was cancelled before it started.", run_id)
        return run

    analysis_cfg = get_analysis_settings(settings_override)
    tool = analysis_cfg.get_tool(run.tool_key)
    if tool is None:
        msg = f"Analysis tool '{run.tool_key}' is not enabled or configured."
        ArchiveAnalysisRun.objects.filter(pk=run.pk).update(
            status=ArchiveAnalysisRun.Status.FAILED,
            finished_at=django_tz.now(),
            error_message=msg,
            updated_at=django_tz.now(),
        )
        run.refresh_from_db()
        raise ValueError(msg)

    runner = _AnalysisRunner(run, tool, activity_cb, is_cancelled, parallel=analysis_cfg.parallel_archives)
    try:
        runner.execute()
    except TaskCancelledError:
        runner.current_item = ""
        runner.flush(force=True, stopping=True)
        ArchiveAnalysisRun.objects.filter(pk=run.pk).update(
            status=ArchiveAnalysisRun.Status.CANCELLED,
            finished_at=django_tz.now(),
            updated_at=django_tz.now(),
        )
        logger.info("Archive analysis #%d cancelled after %d archives.", run.pk, runner.counters["checked"])
        raise
    except Exception as e:
        runner.current_item = ""
        runner.flush(force=True, stopping=True)
        ArchiveAnalysisRun.objects.filter(pk=run.pk).update(
            status=ArchiveAnalysisRun.Status.FAILED,
            finished_at=django_tz.now(),
            error_message=str(e)[:2000],
            updated_at=django_tz.now(),
        )
        raise
    run.refresh_from_db()
    return run
