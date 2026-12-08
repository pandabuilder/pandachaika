"""Backup manifests and restore verification (see docs/BACKUP.md).

``build_manifest()`` records, right before ``pg_dump`` runs, what a backup is expected to contain: row counts and
highest ids per table, applied migrations, a fingerprint of the SECRET_KEY and archive totals.

``verify_restore()`` runs against a restored database and media folder. It compares the database with a manifest
(when given), checks that the migrations and the SECRET_KEY match, and that the archive files referenced by the
database exist with the recorded size (and CRC32, optionally) on a reproducible random sample (or all of them).
"""

import datetime
import os
import random
import tomllib
import typing
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from django.apps import apps
from django.conf import settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import Max, Min, Model, QuerySet, Sum
from django.utils.crypto import salted_hmac

from core.base.utilities import calc_crc32, normalize_crc32

MANIFEST_FORMAT = 1

# Apps whose tables are counted in the manifest.
MANIFEST_APPS = ("auth", "viewer", "workers")

# Tables that only grow in normal operation (rows are rarely deleted). Fewer rows, or a lower highest id, in the
# restored database than in the manifest means the backup lost data, so it fails the verification. The other tables
# (task queue, logs, matches, extracted images...) are cleaned up as part of normal operation, so a difference there
# is only a warning.
DURABLE_TABLES = frozenset(
    {
        "auth.user",
        "viewer.archive",
        "viewer.archivegroup",
        "viewer.gallery",
        "viewer.provider",
        "viewer.savedfilterpreset",
        "viewer.tag",
        "viewer.wantedgallery",
    }
)

OK = "ok"
WARN = "warn"
FAIL = "fail"

MAX_LISTED_PATHS = 20


@dataclass
class CheckResult:
    name: str
    status: str
    message: str
    details: list[str] = field(default_factory=list)


@dataclass
class VerificationReport:
    checks: list[CheckResult] = field(default_factory=list)

    def add(self, name: str, status: str, message: str, details: list[str] | None = None) -> CheckResult:
        result = CheckResult(name, status, message, details or [])
        self.checks.append(result)
        return result

    @property
    def failed(self) -> list[CheckResult]:
        return [c for c in self.checks if c.status == FAIL]

    @property
    def warnings(self) -> list[CheckResult]:
        return [c for c in self.checks if c.status == WARN]

    @property
    def ok(self) -> bool:
        return not self.failed


def _table_label(model: type[Model]) -> str:
    return f"{model._meta.app_label}.{model._meta.model_name}"


def manifest_models() -> list[type[Model]]:
    models: list[type[Model]] = []
    for app_label in MANIFEST_APPS:
        try:
            app_config = apps.get_app_config(app_label)
        except LookupError:
            continue
        for model in app_config.get_models():
            meta = model._meta
            if meta.proxy or not meta.managed or meta.swapped:
                continue
            models.append(model)
    return sorted(models, key=_table_label)


def _max_pk(model: type[Model]) -> typing.Any:
    pk = model._meta.pk
    if pk is None or pk.get_internal_type() not in ("AutoField", "BigAutoField", "SmallAutoField"):
        return None
    return model._default_manager.aggregate(m=Max(pk.attname))["m"]


def table_stats() -> dict[str, dict[str, typing.Any]]:
    stats: dict[str, dict[str, typing.Any]] = {}
    for model in manifest_models():
        stats[_table_label(model)] = {"count": model._default_manager.count(), "max_id": _max_pk(model)}
    return stats


def applied_migrations() -> dict[str, list[str]]:
    applied: dict[str, list[str]] = {}
    for app, name in MigrationRecorder(connection).migration_qs.values_list("app", "name").order_by("app", "name"):
        applied.setdefault(app, []).append(name)
    return applied


def unapplied_migrations() -> list[str]:
    executor = MigrationExecutor(connection)
    plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
    return [f"{migration.app_label}.{migration.name}" for migration, _backwards in plan]


def secret_key_fingerprint() -> str:
    """A short value derived from the SECRET_KEY that doesn't reveal it, to tell whether two installs share the key.

    API tokens (``UserLongLivedToken``) are stored as HMACs keyed with the SECRET_KEY, and sessions are signed with
    it, so a restore with another key logs everyone out and invalidates every token.
    """
    return salted_hmac(
        "pandabackup.backup_manifest", "secret-key-fingerprint", secret=settings.SECRET_KEY, algorithm="sha256"
    ).hexdigest()[:16]


def project_version() -> str:
    try:
        with open(os.path.join(settings.BASE_DIR, "pyproject.toml"), "rb") as f:
            return str(tomllib.load(f)["project"]["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return ""


def _is_cold_name(name: str) -> bool:
    from viewer.services.cold_storage import is_cold_name

    return is_cold_name(name)


def archive_totals() -> dict[str, typing.Any]:
    from viewer.models import Archive

    with_file = Archive.objects.exclude(zipped="").exclude(zipped__isnull=True)
    cold = 0
    if settings.CRAWLER_SETTINGS.cold_storage.enable:
        prefix = settings.CRAWLER_SETTINGS.cold_storage.local_prefix.strip("/") + "/"
        cold = with_file.filter(zipped__startswith=prefix).count()
    return {
        "with_file": with_file.count(),
        "file_deleted": with_file.filter(file_deleted=True).count(),
        "cold_storage": cold,
        "total_filesize": with_file.filter(file_deleted=False).aggregate(s=Sum("filesize"))["s"] or 0,
    }


def server_version() -> str:
    with connection.cursor() as cursor:
        cursor.execute("SHOW server_version")
        row = cursor.fetchone()
    return str(row[0]) if row else ""


def disable_statement_timeout() -> None:
    """Counting big tables can take longer than the web statement_timeout this process may have inherited."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SET statement_timeout = 0")


def build_manifest() -> dict[str, typing.Any]:
    return {
        "format": MANIFEST_FORMAT,
        "created": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "app_version": project_version(),
        "database": {
            "vendor": connection.vendor,
            "name": connection.settings_dict.get("NAME", ""),
            "server_version": server_version(),
        },
        "media_root": settings.MEDIA_ROOT,
        "secret_key_fingerprint": secret_key_fingerprint(),
        "migrations": applied_migrations(),
        "tables": table_stats(),
        "archives": archive_totals(),
    }


# --- Restore verification -----------------------------------------------------------------------------------------


def _check_database(report: VerificationReport) -> None:
    report.add(
        "database",
        OK,
        f"Connected to '{connection.settings_dict.get('NAME', '')}' ({connection.vendor} {server_version()}).",
    )


def _check_migrations(report: VerificationReport, manifest: dict[str, typing.Any] | None) -> None:
    restored = applied_migrations()
    if manifest is not None:
        restored_set = {(app, name) for app, names in restored.items() for name in names}
        missing = sorted(
            f"{app}.{name}"
            for app, names in manifest.get("migrations", {}).items()
            for name in names
            if (app, name) not in restored_set
        )
        if missing:
            report.add(
                "migrations (manifest)",
                FAIL,
                f"{len(missing)} migrations applied at backup time are missing from the restored database.",
                missing[:MAX_LISTED_PATHS],
            )
        else:
            report.add("migrations (manifest)", OK, "All migrations applied at backup time are present.")

    pending = unapplied_migrations()
    if pending:
        report.add(
            "migrations (code)",
            WARN,
            f"{len(pending)} migrations of this code version are not applied yet: run 'manage.py migrate' after "
            "restoring (expected when restoring an older backup into newer code).",
            pending[:MAX_LISTED_PATHS],
        )
    else:
        report.add("migrations (code)", OK, "The database is migrated to this code version.")


def _check_secret_key(report: VerificationReport, manifest: dict[str, typing.Any]) -> None:
    expected = manifest.get("secret_key_fingerprint")
    if not expected:
        return
    if expected == secret_key_fingerprint():
        report.add("secret key", OK, "SECRET_KEY matches the one used at backup time.")
    else:
        report.add(
            "secret key",
            FAIL,
            "SECRET_KEY differs from the one used at backup time: every API token and session would be invalid. "
            "Restore '.django_secret_key' from the config backup, or set DJANGO_SECRET_KEY to the old value.",
        )


def _check_tables(report: VerificationReport, manifest: dict[str, typing.Any]) -> None:
    expected_tables: dict[str, dict[str, typing.Any]] = manifest.get("tables", {})
    restored_tables = table_stats()

    lost_durable: list[str] = []
    lost_other: list[str] = []
    grown: list[str] = []
    for label, expected in sorted(expected_tables.items()):
        restored = restored_tables.get(label)
        if restored is None:
            # A table that the code no longer has (removed model): nothing to compare.
            continue
        exp_count = expected.get("count") or 0
        exp_max = expected.get("max_id")
        lower_count = restored["count"] < exp_count
        lower_max = exp_max is not None and (restored["max_id"] or 0) < exp_max
        if lower_count or lower_max:
            line = (
                f"{label}: {restored['count']} rows (expected {exp_count}), "
                f"max id {restored['max_id']} (expected {exp_max})"
            )
            (lost_durable if label in DURABLE_TABLES else lost_other).append(line)
        elif restored["count"] > exp_count:
            grown.append(f"{label}: {restored['count']} rows (manifest {exp_count})")

    if lost_durable:
        report.add(
            "tables (durable)",
            FAIL,
            f"{len(lost_durable)} core tables have fewer rows or a lower highest id than at backup time.",
            lost_durable,
        )
    else:
        durable = sorted(label for label in expected_tables if label in DURABLE_TABLES)
        summary = ", ".join(
            f"{label.split('.')[1]}={restored_tables[label]['count']}" for label in durable if label in restored_tables
        )
        report.add("tables (durable)", OK, f"Core tables match the manifest ({summary}).")

    if lost_other:
        report.add(
            "tables (other)",
            WARN,
            f"{len(lost_other)} other tables have fewer rows than the manifest (normal if they were cleaned up "
            "between the manifest and the dump).",
            lost_other,
        )
    else:
        report.add("tables (other)", OK, f"{len(expected_tables)} tables compared.")
    if grown:
        report.add(
            "tables (newer rows)",
            OK,
            f"{len(grown)} tables have more rows than the manifest (rows written between the manifest and the dump).",
            grown[:MAX_LISTED_PATHS],
        )


def _check_media_root(report: VerificationReport) -> bool:
    media_root = settings.MEDIA_ROOT
    if not media_root or not os.path.isdir(media_root):
        report.add("media root", FAIL, f"MEDIA_ROOT '{media_root}' is not an existing folder.")
        return False
    report.add("media root", OK, f"MEDIA_ROOT is '{media_root}'.")
    return True


def sample_rows(qs: QuerySet, sample: int | None, rng: random.Random) -> Iterator[typing.Any]:
    """Every row of ``qs`` (``sample=None``), or up to ``sample`` random ones. ``qs`` may be a ``.values()`` one.

    Random rows are picked by probing random ids between the lowest and the highest (one indexed query each), so
    sampling a table with millions of rows doesn't need an ``ORDER BY random()`` over the whole table. The same seed
    gives the same rows on the same data.
    """
    if sample is None:
        yield from qs.order_by("pk").iterator(chunk_size=2000)
        return
    if sample <= 0:
        return
    bounds = qs.aggregate(lo=Min("pk"), hi=Max("pk"))
    lo, hi = bounds["lo"], bounds["hi"]
    if lo is None:
        return
    if qs.count() <= sample:
        yield from qs.order_by("pk").iterator(chunk_size=2000)
        return
    seen: set[int] = set()
    attempts = 0
    while len(seen) < sample and attempts < sample * 4:
        attempts += 1
        row = qs.filter(pk__gte=rng.randint(lo, hi)).order_by("pk").first()
        if row is None:
            continue
        pk = row["pk"] if isinstance(row, dict) else row.pk
        if pk in seen:
            continue
        seen.add(pk)
        yield row


def _media_path(name: str) -> str:
    return os.path.join(settings.MEDIA_ROOT, name)


def _check_archive_files(
    report: VerificationReport,
    sample: int | None,
    rng: random.Random,
    check_crc32: bool,
    allow_missing: int,
    progress: Callable[[int], None] | None,
) -> None:
    from viewer.models import Archive

    # Only the needed columns: loading an image field whose dimensions aren't stored makes Django open the file,
    # which raises for a missing thumbnail.
    qs = (
        Archive.objects.exclude(zipped="")
        .exclude(zipped__isnull=True)
        .exclude(file_deleted=True)
        .only("pk", "zipped", "filesize", "crc32")
    )
    checked = 0
    skipped_cold = 0
    missing: list[str] = []
    size_mismatch: list[str] = []
    crc_mismatch: list[str] = []
    for archive in sample_rows(qs, sample, rng):
        name = archive.zipped.name
        if _is_cold_name(name):
            skipped_cold += 1
            continue
        checked += 1
        if progress is not None and checked % 1000 == 0:
            progress(checked)
        path = _media_path(name)
        try:
            size = os.path.getsize(path)
        except OSError:
            missing.append(f"archive {archive.pk}: {name}")
            continue
        if archive.filesize and size != archive.filesize:
            size_mismatch.append(f"archive {archive.pk}: {name} ({size} bytes, expected {archive.filesize})")
            continue
        if check_crc32 and archive.crc32:
            crc = calc_crc32(path)
            if crc != normalize_crc32(archive.crc32):
                crc_mismatch.append(f"archive {archive.pk}: {name} (CRC32 {crc}, expected {archive.crc32})")

    scope = f"all {checked}" if sample is None else f"{checked} sampled"
    cold_note = f", {skipped_cold} in cold storage skipped" if skipped_cold else ""
    if checked == 0:
        report.add("archive files", WARN, f"No local archive file to check{cold_note}.")
        return
    problems = missing + size_mismatch + crc_mismatch
    message = (
        f"{scope} archive files: {len(missing)} missing, {len(size_mismatch)} with another size"
        + (f", {len(crc_mismatch)} with another CRC32" if check_crc32 else "")
        + cold_note
        + "."
    )
    if size_mismatch or crc_mismatch or len(missing) > allow_missing:
        status = FAIL
    elif missing:
        status = WARN
    else:
        status = OK
    report.add("archive files", status, message, problems[:MAX_LISTED_PATHS])


def _check_generated_files(
    report: VerificationReport, name: str, qs: QuerySet, fields: tuple[str, ...], sample: int, rng: random.Random
) -> None:
    """Thumbnails and extracted images: they can be generated again, so a missing one is only a warning."""
    checked = 0
    missing: list[str] = []
    model_name = qs.model._meta.model_name
    # Plain values, not model instances: loading an image field whose dimensions aren't stored makes Django open
    # the file, which raises for exactly the missing files this looks for.
    for row in sample_rows(qs.values("pk", *fields), sample, rng):
        for field_name in fields:
            file_name = row[field_name]
            if not file_name:
                continue
            checked += 1
            if not os.path.exists(_media_path(file_name)):
                missing.append(f"{model_name} {row['pk']}: {file_name}")
    if checked == 0:
        report.add(name, OK, "Nothing to check.")
        return
    status = WARN if missing else OK
    report.add(name, status, f"{checked} files checked, {len(missing)} missing.", missing[:MAX_LISTED_PATHS])


def verify_restore(
    manifest: dict[str, typing.Any] | None = None,
    sample: int = 200,
    all_archives: bool = False,
    seed: int = 0,
    check_crc32: bool = False,
    check_files: bool = True,
    allow_missing: int = 0,
    progress: Callable[[int], None] | None = None,
) -> VerificationReport:
    """Check that a restored database (and media folder) is complete and usable.

    ``sample`` random archives (or every archive with ``all_archives``) get their file checked, and ``sample`` random
    thumbnails and extracted images. ``seed`` makes the sample reproducible.
    """
    from viewer.models import Archive, Gallery, Image

    report = VerificationReport()
    if manifest is not None and manifest.get("format") != MANIFEST_FORMAT:
        report.add("manifest", FAIL, f"Unsupported manifest format {manifest.get('format')!r}.")
        return report

    _check_database(report)
    if manifest is not None:
        report.add(
            "manifest",
            OK,
            f"Manifest from {manifest.get('created', '?')} (version {manifest.get('app_version') or '?'}, "
            f"PostgreSQL {manifest.get('database', {}).get('server_version', '?')}).",
        )
    _check_migrations(report, manifest)
    if manifest is not None:
        _check_secret_key(report, manifest)
        _check_tables(report, manifest)

    if check_files and _check_media_root(report):
        rng = random.Random(seed)
        _check_archive_files(report, None if all_archives else sample, rng, check_crc32, allow_missing, progress)
        _check_generated_files(
            report,
            "archive thumbnails",
            Archive.objects.exclude(thumbnail=""),
            ("thumbnail",),
            sample,
            rng,
        )
        _check_generated_files(
            report,
            "gallery thumbnails",
            Gallery.objects.exclude(thumbnail=""),
            ("thumbnail",),
            sample,
            rng,
        )
        _check_generated_files(
            report,
            "extracted images",
            Image.objects.filter(extracted=True),
            ("image", "thumbnail"),
            sample,
            rng,
        )
    return report
