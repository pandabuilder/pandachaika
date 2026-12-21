# -*- coding: utf-8 -*-
"""The backlog-search tool of a wanted gallery: what it queues, and its feedback when it can't."""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from core.base.setup import Settings
from viewer.models import BacklogSource, WantedGallery
from workers.models import TaskQueue

BACKLOG_URLS = [
    {"name": "chaika_backlog", "url": "https://panda.chaika.moe/meta/es-gallery-json/?sort=posted_date&order=desc&q="},
    {"name": "other_backlog", "url": "https://example.org/?q="},
]


class WantedBacklogSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user(username="backlog_staff", password="password123", is_staff=True)
        for position, source in enumerate(BACKLOG_URLS):
            BacklogSource.objects.create(name=source["name"], url=source["url"], position=position)
        cls.wanted = WantedGallery.objects.create(
            title="COMIC LO",
            search_title=r"\(COMIC LO \d{4}-\d{2}\)",
            regexp_search_title=True,
            backlog_url_query='title:"COMIC LO"',
            should_search=True,
        )
        # Another eligible wanted gallery, which the backlog search of the first one must not check.
        WantedGallery.objects.create(title="Other", search_title="Other", should_search=True)

    def setUp(self):
        self.client.force_login(self.staff)
        self.url = reverse("viewer:wanted-gallery", args=[self.wanted.pk])
        # The backlog default the view reads, unset unless a test sets it.
        default_patch = patch.object(_view_backlog_settings(), "non_current_links_as_deleted", None)
        default_patch.start()
        self.addCleanup(default_patch.stop)

    def _post(self, **data):
        return self.client.post(self.url, {"tool": "backlog-search", **data})

    def _messages(self, response) -> list[str]:
        return [str(m) for m in get_messages(response.wsgi_request)]

    def test_queues_crawl_restricted_to_this_wanted_gallery(self):
        resp = self._post(**{"urls-to-match": ["chaika_backlog"]})

        self.assertEqual(resp.status_code, 302)
        task = TaskQueue.objects.get(task_type="web_crawler")
        self.assertEqual(
            task.args,
            ["https://panda.chaika.moe/meta/es-gallery-json/?sort=posted_date&order=desc&q=title%3A%22COMIC+LO%22"],
        )
        crawl_req = task.options["crawl_request"]
        self.assertTrue(crawl_req["wanted_only"])
        self.assertEqual(crawl_req["restrict_wanted_gallery_ids"], [self.wanted.pk])
        self.assertEqual(self._messages(resp), ['Queued backlog search on chaika_backlog for: title:"COMIC LO"'])

    def test_no_query_reports_error(self):
        self.wanted.backlog_url_query = ""
        self.wanted.save()

        resp = self._post(**{"urls-to-match": ["chaika_backlog"]})

        self.assertEqual(resp.status_code, 302)
        self.assertFalse(TaskQueue.objects.exists())
        self.assertIn("No backlog query", self._messages(resp)[0])

    def test_no_source_selected_reports_error(self):
        resp = self._post()

        self.assertFalse(TaskQueue.objects.exists())
        self.assertEqual(self._messages(resp), ["Select at least one backlog source."])

    def test_unknown_source_reports_error(self):
        resp = self._post(**{"urls-to-match": ["missing_backlog"]})

        self.assertFalse(TaskQueue.objects.exists())
        self.assertEqual(self._messages(resp), ["None of the selected backlog sources are configured."])

    def _queued_non_current_option(self):
        return TaskQueue.objects.get(task_type="web_crawler").options["non_current_links_as_deleted"]

    def test_non_current_checkbox_checked_adds_them_as_deleted(self):
        self._post(**{"urls-to-match": ["chaika_backlog"], "non-current-option": "1", "skip-non-current": "1"})

        self.assertTrue(self._queued_non_current_option())

    def test_non_current_checkbox_unchecked_overrides_default(self):
        with patch.object(_view_backlog_settings(), "non_current_links_as_deleted", True):
            self._post(**{"urls-to-match": ["chaika_backlog"], "non-current-option": "1"})

        self.assertFalse(self._queued_non_current_option())

    def test_non_current_option_not_sent_uses_backlog_default(self):
        with patch.object(_view_backlog_settings(), "non_current_links_as_deleted", True):
            self._post(**{"urls-to-match": ["chaika_backlog"]})

        self.assertTrue(self._queued_non_current_option())

    def test_backlog_default_falls_back_to_global_setting(self):
        from viewer.views.wanted import backlog_non_current_default

        settings_obj = Settings(load_from_disk=False)
        settings_obj.non_current_links_as_deleted = True
        settings_obj.backlog_search.non_current_links_as_deleted = None
        self.assertTrue(backlog_non_current_default(settings_obj))

        settings_obj.backlog_search.non_current_links_as_deleted = False
        self.assertFalse(backlog_non_current_default(settings_obj))

    def test_page_checks_box_from_backlog_default(self):
        from viewer.views import wanted as wanted_views

        backlog = wanted_views.crawler_settings.backlog_search
        with patch.object(backlog, "non_current_links_as_deleted", True):
            checked = self.client.get(self.url).content.decode()
        with patch.object(backlog, "non_current_links_as_deleted", False):
            unchecked = self.client.get(self.url).content.decode()

        self.assertRegex(checked, r'name="skip-non-current"[^>]*checked')
        self.assertNotRegex(unchecked, r'name="skip-non-current"[^>]*checked')


def _view_backlog_settings():
    from viewer.views import wanted as wanted_views

    return wanted_views.crawler_settings.backlog_search
