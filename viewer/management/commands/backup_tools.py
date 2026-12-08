import json
import shlex
import sys

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from viewer.services.backup_verification import (
    FAIL,
    OK,
    WARN,
    build_manifest,
    disable_statement_timeout,
    verify_restore,
)


class Command(BaseCommand):
    help = (
        "Backup helpers used by scripts/backup.sh and scripts/verify-restore.sh (see docs/BACKUP.md): write a "
        "backup manifest, verify a restored database and media folder against it, or print the database "
        "connection and folders as shell variables."
    )

    def add_arguments(self, parser):
        subparsers = parser.add_subparsers(dest="subcommand", required=True)

        manifest = subparsers.add_parser(
            "manifest",
            help="Write the manifest of the current database (run right before pg_dump).",
        )
        manifest.add_argument(
            "-o", "--output", default="-", help="File to write the JSON manifest to (default: standard output)."
        )

        verify = subparsers.add_parser("verify", help="Verify a restored database and media folder.")
        verify.add_argument(
            "-m", "--manifest", help="Manifest written when the backup was taken ('-' reads it from standard input)."
        )
        verify.add_argument(
            "--sample",
            type=int,
            default=200,
            help="Random archives, thumbnails and extracted images to check on disk (default: %(default)s).",
        )
        verify.add_argument(
            "--all-archives", action="store_true", help="Check the file of every archive instead of a sample."
        )
        verify.add_argument("--seed", type=int, default=0, help="Seed of the random sample (default: %(default)s).")
        verify.add_argument(
            "--crc32", action="store_true", help="Also compute the CRC32 of the checked archive files (reads them)."
        )
        verify.add_argument("--no-files", action="store_true", help="Only check the database, not the media folder.")
        verify.add_argument(
            "--allow-missing",
            type=int,
            default=0,
            help="Missing archive files tolerated before failing, e.g. ones already missing before the backup "
            "(default: %(default)s).",
        )
        verify.add_argument("--json", action="store_true", help="Print the report as JSON.")

        subparsers.add_parser(
            "shell-env",
            help="Print the database connection (PG* variables for pg_dump/pg_restore/psql) and the media and config "
            "folders as shell 'export' lines.",
        )

    def handle(self, *args, **options):
        subcommand = options["subcommand"]
        if subcommand == "manifest":
            self.write_manifest(options["output"])
        elif subcommand == "verify":
            self.verify(options)
        elif subcommand == "shell-env":
            self.shell_env()

    def write_manifest(self, output: str) -> None:
        disable_statement_timeout()
        content = json.dumps(build_manifest(), indent=2, sort_keys=True) + "\n"
        if output == "-":
            self.stdout.write(content, ending="")
        else:
            with open(output, "w", encoding="utf-8") as f:
                f.write(content)
            self.stderr.write(f"Manifest written to {output}")

    def verify(self, options) -> None:
        manifest = None
        if options["manifest"]:
            try:
                if options["manifest"] == "-":
                    manifest = json.load(sys.stdin)
                else:
                    with open(options["manifest"], encoding="utf-8") as f:
                        manifest = json.load(f)
            except (OSError, ValueError) as e:
                raise CommandError(f"Can't read the manifest: {e}")

        disable_statement_timeout()
        report = verify_restore(
            manifest=manifest,
            sample=options["sample"],
            all_archives=options["all_archives"],
            seed=options["seed"],
            check_crc32=options["crc32"],
            check_files=not options["no_files"],
            allow_missing=options["allow_missing"],
            progress=lambda n: self.stderr.write(f"  ... {n} archive files checked"),
        )

        if options["json"]:
            payload = {
                "ok": report.ok,
                "checks": [
                    {"name": c.name, "status": c.status, "message": c.message, "details": c.details}
                    for c in report.checks
                ],
            }
            self.stdout.write(json.dumps(payload, indent=2))
        else:
            styles = {OK: self.style.SUCCESS, WARN: self.style.WARNING, FAIL: self.style.ERROR}
            for check in report.checks:
                self.stdout.write(
                    f"{styles[check.status](f'[{check.status.upper():4}]')} {check.name}: {check.message}"
                )
                for detail in check.details:
                    self.stdout.write(f"         - {detail}")

        if not report.ok:
            raise CommandError(f"Restore verification failed ({len(report.failed)} failed checks).")
        if not options["json"]:
            self.stdout.write(self.style.SUCCESS(f"Restore verification passed ({len(report.warnings)} warnings)."))

    def shell_env(self) -> None:
        if connection.vendor != "postgresql":
            raise CommandError(f"Only PostgreSQL is supported, not {connection.vendor}.")
        crawler_settings = settings.CRAWLER_SETTINGS
        db = connection.settings_dict
        cold = crawler_settings.cold_storage
        values = {
            "PGHOST": db.get("HOST") or "",
            "PGPORT": str(db.get("PORT") or ""),
            "PGDATABASE": db.get("NAME") or "",
            "PGUSER": db.get("USER") or "",
            "PGPASSWORD": db.get("PASSWORD") or "",
            "PANDA_BACKUP_MEDIA_ROOT": settings.MEDIA_ROOT or "",
            "PANDA_BACKUP_CONFIG_DIR": crawler_settings.default_dir or "",
            # Offloaded archives live under this folder (often a mounted bucket): backups must skip it.
            "PANDA_BACKUP_COLD_PREFIX": cold.local_prefix.strip("/") if cold.enable else "",
        }
        for key, value in values.items():
            self.stdout.write(f"export {key}={shlex.quote(value)}")
