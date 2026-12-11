# -*- coding: utf-8 -*-
import logging
from collections.abc import Iterable
from typing import Any

from core.base.setup import Settings

logger = logging.getLogger(__name__)


class WebQueue:
    """Queue handler for web downloads backed by database TaskQueue in separate worker processes."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.thread_name = "web_queue"

    def remove_by_index(self, index: int) -> bool:
        """Remove/cancel a pending task by its index."""
        try:
            from workers.client import remove_by_index
            return remove_by_index(index, task_type="web_crawler")
        except Exception:
            return False

    def enqueue_request(
        self,
        request: Any,
        override_options: Any = None,
        user: Any = None,
        reason: str | None = None,
        event_action: str | None = None,
        priority: int = 10,
        deduplicate: bool = True,
    ) -> Any:
        """Enqueue a typed ``WebCrawlRequest`` to the database TaskQueue."""
        from workers.client import enqueue_web_crawler

        task_user = user
        if not task_user and override_options:
            if isinstance(override_options, dict):
                task_user = override_options.get("archive_user")
            elif getattr(override_options, "archive_user", None):
                task_user = override_options.archive_user

        task_reason = reason or request.reason
        if not task_reason and override_options:
            if isinstance(override_options, dict):
                task_reason = override_options.get("archive_reason") or override_options.get("gallery_reason") or ""
            else:
                task_reason = getattr(override_options, "archive_reason", "") or getattr(
                    override_options, "gallery_reason", ""
                )

        task_action = event_action
        if not task_action and override_options:
            if isinstance(override_options, dict):
                task_action = override_options.get("event_action") or ""
            else:
                task_action = getattr(override_options, "event_action", "")

        return enqueue_web_crawler(
            request,
            override_options=override_options,
            user=task_user,
            reason=task_reason,
            event_action=task_action,
            priority=priority,
            deduplicate=deduplicate,
            base_settings=self.settings,
        )

    def enqueue_args_list(
        self,
        args: Iterable[str],
        override_options: Any = None,
        use_argparser: bool = True,
        user: Any = None,
        reason: str | None = None,
        event_action: str | None = None,
        priority: int = 10,
        deduplicate: bool = True,
    ) -> None:
        """Enqueue a web_crawler task from raw CLI-style args (legacy adapter)."""
        from core.base.crawl_requests import ArgumentParserError, WebCrawlRequest
        from workers.client import enqueue

        args_list = list(args)
        if use_argparser:
            try:
                request = WebCrawlRequest.from_argv(args_list)
                self.enqueue_request(
                    request,
                    override_options=override_options,
                    user=user,
                    reason=reason,
                    event_action=event_action,
                    priority=priority,
                    deduplicate=deduplicate,
                )
                return
            except ArgumentParserError:
                pass

        task_user = user
        if not task_user and override_options and getattr(override_options, "archive_user", None):
            task_user = override_options.archive_user

        task_reason = reason
        if not task_reason and override_options:
            task_reason = getattr(override_options, "archive_reason", "") or getattr(override_options, "gallery_reason", "")

        task_action = event_action
        if not task_action and override_options:
            task_action = getattr(override_options, "event_action", "")

        enqueue(
            args=args_list,
            task_type="web_crawler",
            override_options=override_options,
            user=task_user,
            reason=task_reason,
            event_action=task_action,
            priority=priority,
            deduplicate=deduplicate,
            base_settings=self.settings,
        )
