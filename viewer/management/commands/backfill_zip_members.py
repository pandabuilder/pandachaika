from __future__ import annotations

import argparse
import time
from typing import Any

from django.core.management.base import BaseCommand

from viewer.services.archive_page_order import ArchivePageOrderService


class Command(BaseCommand):
    help = (
        "Store the zip entry of every page (Image.zip_member) of archives ingested before it existed, keeping the "
        "page each row points to now. Archives whose pages from different folders are interleaved get the "
        "folder_page_order mark (fix them with \"Fix page order\" in /manage-archives/). Pages inside nested zips "
        "keep no entry: flatten those archives. Safe to run again: only archives with pages without an entry are "
        "read. Also available in /tools/ as \"Store the zip entry of pages\"."
    )

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--id", action="extend", nargs="+", type=int, help="Only these archive IDs.")
        parser.add_argument("--limit", type=int, default=0, help="Stop after this many archives (0: all).")

    def handle(self, *args: Any, **options: Any) -> None:
        start = time.perf_counter()
        totals = ArchivePageOrderService.backfill_all(
            archive_ids=options["id"] or None,
            limit=options["limit"],
            on_interleaved=lambda pk: self.stdout.write(f"Archive {pk}: pages from different folders are interleaved"),
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"{totals['archives']} archives, {totals['filled']} pages filled, {totals['interleaved']} with "
                f"interleaved folders, {totals['unreadable']} without a readable local file, {totals['remaining']} "
                f"still with pages without an entry (nested zips or unreadable), in {time.perf_counter() - start:.1f}s"
            )
        )
