from __future__ import annotations

import argparse
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand

from core.base.crawl_requests import WebCrawlRequest, add_web_crawler_arguments
from core.web.crawler import WebCrawler


class Command(BaseCommand):
    help = "Run the web crawler from the command line."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        add_web_crawler_arguments(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        request = WebCrawlRequest.from_namespace(argparse.Namespace(**options))
        web_crawler = WebCrawler(settings.CRAWLER_SETTINGS)
        web_crawler.crawl(request)
