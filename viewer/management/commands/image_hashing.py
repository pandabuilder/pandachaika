from __future__ import annotations

import argparse
import time
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from viewer.models import Archive, Gallery, Image
from viewer.services.compare import CompareObjectsService


class Command(BaseCommand):
    help = "Batch process thumbnail hashes via CompareObjectsService."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("-a", "--archive", required=False, action="store_true", help="Create for Archives.")
        parser.add_argument("-g", "--gallery", required=False, action="store_true", help="Create for Galleries.")
        parser.add_argument("-i", "--image", required=False, action="store_true", help="Create for Images.")
        parser.add_argument(
            "-f",
            "--force",
            required=False,
            action="store_true",
            help="Force recalculation for all rows. Otherwise run for missing hashes only.",
        )
        parser.add_argument(
            "-al",
            "--algorithm",
            required=True,
            action="store",
            help="Algorithm to hash ({}).".format(", ".join(CompareObjectsService.available_hash_algorithms())),
        )

    def handle(self, *args: Any, **options: Any) -> None:
        start = time.perf_counter()

        algorithm: str = options["algorithm"]
        force = bool(options["force"])

        if algorithm not in CompareObjectsService.available_hash_algorithms():
            available = ", ".join(CompareObjectsService.available_hash_algorithms())
            raise CommandError(f"Unknown hash algorithm '{algorithm}'. Available: {available}.")

        targets: list[tuple[str, type[Archive] | type[Gallery] | type[Image]]] = []
        if options["archive"]:
            targets.append(("Archives", Archive))
        if options["gallery"]:
            targets.append(("Galleries", Gallery))
        if options["image"]:
            targets.append(("Images", Image))

        if not targets:
            self.stdout.write("Nothing to do, pass at least one target flag (--archive, --gallery, --image).")
            return

        for label, model in targets:
            stats = CompareObjectsService.batch_hash_thumbnails(model, algorithm, force=force)
            self.stdout.write(
                f"Create hashes for {stats['total']} {label} using hash: {algorithm} "
                f"(hashed: {stats['hashed']}, skipped: {stats['skipped']})"
            )

        end = time.perf_counter()
        self.stdout.write(
            self.style.SUCCESS(
                "Time taken (seconds, minutes): {0:.2f}, {1:.2f}".format(end - start, (end - start) / 60)
            )
        )
