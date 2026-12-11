from __future__ import annotations

import argparse
import time
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand

from core.workers.archive_work import ArchiveWorker
from viewer.models import Archive


class Command(BaseCommand):
    help = "Batch process Archive image hashes and metadata via the archive services/worker layer."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "-id",
            "--id",
            required=False,
            action="extend",
            nargs="+",
            type=int,
            help="Process specific Archive ID(s).",
        )
        parser.add_argument(
            "-a",
            "--all",
            required=False,
            action="store_true",
            help="Process all non-deleted Archives with a CRC32.",
        )
        parser.add_argument(
            "-data",
            "--data",
            required=False,
            action="store_true",
            help="Run full SHA1, pHash, and image data calculation for Archive images.",
        )
        parser.add_argument(
            "--fill-missing",
            required=False,
            action="store_true",
            help="Fill only missing image SHA1/dimensions/pHash data for Archive images.",
        )
        parser.add_argument(
            "--enqueue",
            required=False,
            action="store_true",
            help="Enqueue the work to the background TaskQueue instead of running synchronously.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        start = time.perf_counter()

        run_data = bool(options["data"])
        fill_missing = bool(options["fill_missing"])
        enqueue_bg = bool(options["enqueue"])

        if not run_data and not fill_missing:
            self.stdout.write("Nothing to do, pass --data or --fill-missing (see --help).")
            return

        if options["all"]:
            archives = Archive.objects.exclude(crc32="").filter(file_deleted=False)
        elif options["id"]:
            archives = Archive.objects.exclude(crc32="").filter(file_deleted=False, pk__in=options["id"])
        else:
            self.stdout.write("No archives selected, pass --id or --all (see --help).")
            return

        archive_pks = list(archives.values_list("pk", flat=True))
        if not archive_pks:
            self.stdout.write("No matching archives found.")
            return

        worker = ArchiveWorker(settings.CRAWLER_SETTINGS)

        if run_data:
            self.stdout.write(f"Create hashes and data for {len(archive_pks)} Archives")
            result = worker.calculate_images_sha1(archives=archive_pks, force_local=not enqueue_bg)
            if enqueue_bg:
                task_id = getattr(result, "pk", None)
                self.stdout.write(f"Enqueued calculate_sha1_worker task #{task_id} for {len(archive_pks)} archive(s).")
            elif isinstance(result, dict):
                self.stdout.write(
                    f"Processed {result.get('processed', 0)} archive(s), failed: {result.get('failed', 0)}."
                )

        if fill_missing:
            self.stdout.write(f"Fill missing image data for {len(archive_pks)} Archives")
            result = worker.fill_missing_image_data(archives=archive_pks, force_local=not enqueue_bg)
            if enqueue_bg:
                task_id = getattr(result, "pk", None)
                self.stdout.write(
                    f"Enqueued fill_image_data_worker task #{task_id} for {len(archive_pks)} archive(s)."
                )
            elif isinstance(result, dict):
                self.stdout.write(
                    f"Processed {result.get('archives', 0)} archive(s): "
                    f"{result.get('images', 0)} image(s), {result.get('phash', 0)} pHash(es), "
                    f"failed: {result.get('failed', 0)}."
                )

        end = time.perf_counter()
        self.stdout.write(
            self.style.SUCCESS(
                "Time taken (seconds, minutes): {0:.2f}, {1:.2f}".format(end - start, (end - start) / 60)
            )
        )
