from django.core.management.base import BaseCommand

from viewer.services.media_cleanup import DEFAULT_MIN_AGE_SECONDS, cleanup_empty_media_dirs


class Command(BaseCommand):
    help = "Remove the empty folders left behind under the generated media folders (thumbnails, extracted images)."

    def add_arguments(self, parser):
        parser.add_argument(
            "-n",
            "--dry-run",
            action="store_true",
            help="Count the folders that would be removed without removing them.",
        )
        parser.add_argument(
            "--min-age",
            type=float,
            default=DEFAULT_MIN_AGE_SECONDS,
            help="Leave alone the folders modified less than this many seconds ago (default: %(default)s).",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        if dry_run:
            self.stdout.write(self.style.WARNING("Running in DRY-RUN mode. Nothing will be removed."))

        results = cleanup_empty_media_dirs(dry_run=dry_run, min_age_seconds=options["min_age"])

        self.stdout.write(f"{'Folder':32} {'Scanned':>9} {'Removed':>9} {'Recent':>8} {'Errors':>8}")
        for root, stats in results.items():
            self.stdout.write(
                f"{root:32} {stats['scanned']:>9} {stats['removed']:>9} "
                f"{stats['skipped_recent']:>8} {stats['errors']:>8}"
            )
        total_removed = sum(stats["removed"] for stats in results.values())
        verb = "would be removed" if dry_run else "removed"
        self.stdout.write(self.style.SUCCESS(f"{total_removed} empty folders {verb}."))
