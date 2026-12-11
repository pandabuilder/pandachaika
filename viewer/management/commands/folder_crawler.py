from __future__ import annotations

import argparse
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand

from core.base.crawl_requests import FolderCrawlRequest, add_folder_crawler_arguments
from core.local.foldercrawler import FolderCrawler


class Command(BaseCommand):
    help = "Run the local folder crawler from the command line."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        add_folder_crawler_arguments(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        request = FolderCrawlRequest.from_namespace(argparse.Namespace(**options))
        folder_crawler = FolderCrawler(settings.CRAWLER_SETTINGS)
        folder_crawler.crawl(request)
