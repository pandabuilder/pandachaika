from __future__ import annotations

import argparse
from typing import Any

from django.core.management.base import BaseCommand

from viewer.models import Archive, Gallery
from viewer.services import elasticsearch_maintenance
from viewer.services.elasticsearch_index import ElasticsearchIndexService


class Command(BaseCommand):
    help = "Recreate index and push data in bulk. The Elasticsearch Maintenance page (Settings menu) runs the same operations."

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.es_client = ElasticsearchIndexService.create_client()

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "-r",
            "--recreate_index",
            required=False,
            action="store_true",
            default=False,
            help="Creates index and puts mapping in it.",
        )
        parser.add_argument(
            "-p",
            "--push_to_index",
            required=False,
            action="store_true",
            default=False,
            help="Calls converter and uploads data to the index.",
        )
        parser.add_argument(
            "-rg",
            "--recreate_index_gallery",
            required=False,
            action="store_true",
            default=False,
            help="Creates index and puts mapping in it (Gallery).",
        )
        parser.add_argument(
            "-pg",
            "--push_to_index_gallery",
            required=False,
            action="store_true",
            default=False,
            help="Calls converter and uploads data to the index (Gallery).",
        )
        parser.add_argument(
            "-bs",
            "--bulk_size",
            required=False,
            action="store",
            type=int,
            help="Rows sent per bulk request when adding to the index (default: 500).",
        )
        parser.add_argument(
            "-rm",
            "--recreate_match_index",
            required=False,
            action="store_true",
            default=False,
            help="Creates the match index and puts mapping in it.",
        )
        parser.add_argument(
            "-rc",
            "--recreate_content_index",
            required=False,
            action="store_true",
            default=False,
            help="Creates the content index (page transcripts and contextual metrics) and puts mapping in it.",
        )
        parser.add_argument(
            "-pc",
            "--push_to_index_content",
            required=False,
            action="store_true",
            default=False,
            help="Indexes the contextual info (manga-extractor data) of every archive that has it (Content Search).",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        flags = (
            ("recreate_match_index", "recreate_match"),
            ("recreate_index", "recreate_archive"),
            ("push_to_index", "push_archive"),
            ("recreate_index_gallery", "recreate_gallery"),
            ("push_to_index_gallery", "push_gallery"),
            ("recreate_content_index", "recreate_content"),
            ("push_to_index_content", "push_content"),
        )
        operations = [operation for flag, operation in flags if options[flag]]
        if not operations:
            self.stdout.write("Nothing to do, pass at least one operation (see --help).")
            return

        last_reported: dict[str, int] = {}

        def progress(operation: str, done: int, total: int) -> None:
            if not total:
                return
            # Report about every 10%, and at the end.
            step = max(1, total // 10)
            if done == total or done - last_reported.get(operation, 0) >= step:
                last_reported[operation] = done
                self.stdout.write(
                    "{}: {} of {}.".format(elasticsearch_maintenance.operation_label(operation), done, total)
                )

        result = elasticsearch_maintenance.run_operations(
            operations,
            client=self.es_client,
            bulk_size=options["bulk_size"] or elasticsearch_maintenance.DEFAULT_BULK_SIZE,
            progress=progress,
        )
        for step in result["steps"]:
            line = "{} ({}) done in {}s".format(step["label"], step["index"], step["seconds"])
            if "indexed" in step:
                line += ": {} documents indexed, {} errors".format(step["indexed"], step["errors"])
            self.stdout.write(line + ".")

    def recreate_match_index_model(self) -> None:
        elasticsearch_maintenance.recreate("match", client=self.es_client)

    def recreate_index_model(self, model: type[Gallery] | type[Archive]) -> None:
        ElasticsearchIndexService.recreate_model_index(model, client=self.es_client)

    def push_db_to_index_model(self, model: type[Gallery] | type[Archive], bulk_size: int | None = None) -> None:
        elasticsearch_maintenance.push_model(
            model,
            client=self.es_client,
            bulk_size=bulk_size or elasticsearch_maintenance.DEFAULT_BULK_SIZE,
        )
