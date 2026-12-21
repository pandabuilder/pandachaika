import copy
import json
import os
import signal
import unittest
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
import django.utils.timezone as django_tz

from core.base.setup import Settings
from viewer.views import admin
from workers.models import SchedulerState, WorkerProcess
from workers.runner import WorkerRunner

User = get_user_model()


class WebCrawlerViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin_user = User.objects.create_superuser(
            username="admin_crawler",
            email="admin_crawler@example.com",
            password="testpassword",
        )
        cls.non_staff_user = User.objects.create_user(
            username="normal_user",
            email="normal_user@example.com",
            password="testpassword",
        )

    def setUp(self):
        self.client = Client()

    def test_crawler_page_get_requires_staff(self):
        self.client.force_login(self.non_staff_user)
        resp = self.client.get(reverse("viewer:crawler"), follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "You need to be an admin")

    def test_crawler_page_renders_options_and_priority(self):
        self.client.force_login(self.admin_user)
        resp = self.client.get(reverse("viewer:crawler"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "viewer/crawler.html")
        # Check priority input exists with default value 10
        self.assertContains(resp, 'name="priority"')
        self.assertContains(resp, 'value="10"')
        self.assertContains(resp, "Priority (1-10)")
        # Check replace metadata explanation
        self.assertContains(resp, "Replace metadata")
        self.assertContains(resp, "Re-fetches and overwrites existing gallery metadata")
        # Check ignore global filters checkbox
        self.assertContains(resp, 'name="ignore_global_filters"')
        self.assertContains(resp, "Ignore global filters")
        # Check the Keep these settings option: saved as crawler defaults, no restart needed
        self.assertContains(resp, "Keep these settings")
        self.assertContains(resp, "Every crawl uses them from now on, no restart needed.")
        # Check localStorage buttons
        self.assertContains(resp, "btn-save-local-settings")
        self.assertContains(resp, "Save current settings")
        self.assertContains(resp, "btn-clear-local-settings")
        # Check multipart form and file upload input
        self.assertContains(resp, 'enctype="multipart/form-data"')
        self.assertContains(resp, 'name="urls_file"')
        self.assertContains(resp, 'type="file"')
        # Check split into groups option
        self.assertContains(resp, 'name="split_size"')
        self.assertContains(resp, "Split into groups")

    @patch("workers.client.enqueue")
    def test_crawler_enqueue_from_uploaded_file(self, mock_enqueue):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.client.force_login(self.admin_user)
        file_content = b"https://example.com/g/file1/abc\nhttps://example.com/g/file2/def\n\n"
        uploaded = SimpleUploadedFile("urls.txt", file_content, content_type="text/plain")
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": "",
                "urls_file": uploaded,
            },
        )
        self.assertEqual(resp.status_code, 302)
        mock_enqueue.assert_called_once()
        kwargs = mock_enqueue.call_args.kwargs
        self.assertEqual(kwargs["priority"], 10)
        self.assertEqual(kwargs["task_type"], "web_crawler")
        self.assertEqual(
            sorted(kwargs["args"]),
            ["https://example.com/g/file1/abc", "https://example.com/g/file2/def"],
        )

    @patch("workers.client.enqueue")
    def test_crawler_enqueue_from_both_textarea_and_uploaded_file(self, mock_enqueue):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.client.force_login(self.admin_user)
        file_content = "https://example.com/g/file/123\r\nhttps://example.com/g/shared/dup\r\n".encode("utf-8-sig")
        uploaded = SimpleUploadedFile("links.txt", file_content, content_type="text/plain")
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": "https://example.com/g/textarea/456\nhttps://example.com/g/shared/dup",
                "urls_file": uploaded,
            },
        )
        self.assertEqual(resp.status_code, 302)
        mock_enqueue.assert_called_once()
        kwargs = mock_enqueue.call_args.kwargs
        self.assertEqual(
            sorted(kwargs["args"]),
            [
                "https://example.com/g/file/123",
                "https://example.com/g/shared/dup",
                "https://example.com/g/textarea/456",
            ],
        )

    @patch("workers.client.enqueue")
    def test_crawler_enqueue_split_links_from_textarea(self, mock_enqueue):
        self.client.force_login(self.admin_user)
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": (
                    "https://example.com/g/1\n"
                    "https://example.com/g/2\n"
                    "https://example.com/g/3\n"
                    "https://example.com/g/4\n"
                    "https://example.com/g/5"
                ),
                "split_size": "2",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(mock_enqueue.call_count, 3)
        calls = mock_enqueue.call_args_list
        self.assertEqual(calls[0].kwargs["args"], ["https://example.com/g/1", "https://example.com/g/2"])
        self.assertEqual(calls[1].kwargs["args"], ["https://example.com/g/3", "https://example.com/g/4"])
        self.assertEqual(calls[2].kwargs["args"], ["https://example.com/g/5"])
        for call in calls:
            self.assertEqual(call.kwargs["priority"], 10)
            self.assertEqual(call.kwargs["task_type"], "web_crawler")

    @patch("workers.client.enqueue")
    def test_crawler_enqueue_split_links_from_uploaded_file(self, mock_enqueue):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.client.force_login(self.admin_user)
        file_content = (
            b"https://example.com/f/1\n"
            b"https://example.com/f/2\n"
            b"https://example.com/f/3\n"
            b"https://example.com/f/4\n"
            b"https://example.com/f/5\n"
            b"https://example.com/f/6\n"
        )
        uploaded = SimpleUploadedFile("urls.txt", file_content, content_type="text/plain")
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": "",
                "urls_file": uploaded,
                "split_size": "3",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(mock_enqueue.call_count, 2)
        calls = mock_enqueue.call_args_list
        self.assertEqual(
            calls[0].kwargs["args"],
            ["https://example.com/f/1", "https://example.com/f/2", "https://example.com/f/3"],
        )
        self.assertEqual(
            calls[1].kwargs["args"],
            ["https://example.com/f/4", "https://example.com/f/5", "https://example.com/f/6"],
        )

    @patch("workers.client.enqueue")
    def test_crawler_enqueue_split_links_from_both_sources_with_flags(self, mock_enqueue):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.client.force_login(self.admin_user)
        file_content = b"https://example.com/f/1\nhttps://example.com/f/2\nhttps://example.com/f/3\n"
        uploaded = SimpleUploadedFile("urls.txt", file_content, content_type="text/plain")
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": "https://example.com/t/1\nhttps://example.com/t/2",
                "urls_file": uploaded,
                "split_size": "2",
                "wanted_only": "1",
                "ignore_global_filters": "1",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(mock_enqueue.call_count, 3)
        calls = mock_enqueue.call_args_list
        # Each call must have clean chunk links in args and wanted_only/ignore_global_filters in extra_options.crawl_request
        self.assertEqual(calls[0].kwargs["args"], ["https://example.com/t/1", "https://example.com/t/2"])
        self.assertEqual(calls[1].kwargs["args"], ["https://example.com/f/1", "https://example.com/f/2"])
        self.assertEqual(calls[2].kwargs["args"], ["https://example.com/f/3"])
        for call in calls:
            crawl_req = call.kwargs["extra_options"]["crawl_request"]
            self.assertTrue(crawl_req["wanted_only"])
            self.assertTrue(crawl_req["ignore_global_filters"])

    @patch("workers.client.enqueue")
    def test_crawler_enqueue_split_size_zero_or_invalid_does_not_split(self, mock_enqueue):
        self.client.force_login(self.admin_user)
        for invalid_size in ("0", "-3", "not_a_number", ""):
            mock_enqueue.reset_mock()
            resp = self.client.post(
                reverse("viewer:crawler"),
                data={
                    "urls": "https://example.com/g/1\nhttps://example.com/g/2",
                    "split_size": invalid_size,
                },
            )
            self.assertEqual(resp.status_code, 302)
            mock_enqueue.assert_called_once()
            self.assertEqual(
                sorted(mock_enqueue.call_args.kwargs["args"]),
                ["https://example.com/g/1", "https://example.com/g/2"],
            )

    @patch("workers.client.enqueue")
    def test_crawler_enqueue_default_priority_10(self, mock_enqueue):
        self.client.force_login(self.admin_user)
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": "https://example.com/g/123/abc\nhttps://example.com/g/456/def",
            },
        )
        self.assertEqual(resp.status_code, 302)
        mock_enqueue.assert_called_once()
        kwargs = mock_enqueue.call_args.kwargs
        self.assertEqual(kwargs["priority"], 10)
        self.assertEqual(kwargs["task_type"], "web_crawler")
        self.assertEqual(sorted(kwargs["args"]), ["https://example.com/g/123/abc", "https://example.com/g/456/def"])

    @patch("workers.client.enqueue")
    def test_crawler_enqueue_custom_priority(self, mock_enqueue):
        self.client.force_login(self.admin_user)
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": "https://example.com/g/123/abc",
                "priority": "3",
            },
        )
        self.assertEqual(resp.status_code, 302)
        mock_enqueue.assert_called_once()
        self.assertEqual(mock_enqueue.call_args.kwargs["priority"], 3)

    @patch("workers.client.enqueue")
    def test_crawler_enqueue_legacy_run_separate_priority_5(self, mock_enqueue):
        self.client.force_login(self.admin_user)
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": "https://example.com/g/123/abc",
                "run_separate": "1",
            },
        )
        self.assertEqual(resp.status_code, 302)
        mock_enqueue.assert_called_once()
        self.assertEqual(mock_enqueue.call_args.kwargs["priority"], 5)

    @patch("workers.client.enqueue")
    def test_crawler_keep_this_settings_saves_transferable_options(self, mock_enqueue):
        from viewer.models import CrawlerDefaults
        from viewer.services.crawler_defaults import reset_crawler_defaults

        self.addCleanup(reset_crawler_defaults, admin.crawler_settings)
        config_before = copy.deepcopy(admin.crawler_settings.config)
        file_values = admin.crawler_settings.file_crawler_defaults()
        new_priority = file_values["downloaders"].get("chaika_archive", 0) + 3
        self.client.force_login(self.admin_user)
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": "https://example.com/g/123/abc",
                "priority": "2",
                "keep_this_settings": "1",
                "replace_metadata": "1",
                "skip-non-current": "1",
                "downloaders-chaika_archive": str(new_priority),
                "reason": "Test crawler reason",
                "gallery_only": "1",
                "wanted_only": "1",
            },
        )
        self.assertEqual(resp.status_code, 302)

        # Saved in the database (only what differs from settings.yaml), not in settings.yaml.
        self.assertEqual(admin.crawler_settings.config, config_before)
        saved = CrawlerDefaults.objects.get()
        self.assertEqual(saved.downloaders, {"chaika_archive": new_priority})
        self.assertEqual(saved.replace_metadata, None if file_values["replace_metadata"] else True)
        self.assertEqual(
            saved.non_current_links_as_deleted, None if file_values["non_current_links_as_deleted"] else True
        )
        self.assertEqual(saved.user, self.admin_user)
        # And applied to this process' settings.
        self.assertEqual(admin.crawler_settings.downloaders["chaika_archive"], new_priority)
        self.assertTrue(admin.crawler_settings.replace_metadata)
        self.assertTrue(admin.crawler_settings.non_current_links_as_deleted)

        # Non-transferable options like gallery_only / wanted_only modify job options, not the defaults
        mock_enqueue.assert_called_once()
        queued_options = mock_enqueue.call_args.kwargs["override_options"]
        self.assertEqual(queued_options["archive_reason"], "Test crawler reason")
        self.assertTrue(queued_options["non_current_links_as_deleted"])
        self.assertTrue(queued_options["replace_metadata"])
        self.assertEqual(queued_options["allow_type_downloaders_only"], "info")
        self.assertTrue(mock_enqueue.call_args.kwargs["extra_options"]["crawl_request"]["wanted_only"])

        page = self.client.get(reverse("viewer:crawler"))
        self.assertContains(page, 'id="crawler-defaults-reset"')
        resp = self.client.post(reverse("viewer:crawler-defaults-reset"), HTTP_REFERER=reverse("viewer:crawler"))
        self.assertRedirects(resp, reverse("viewer:crawler"), fetch_redirect_response=False)
        self.assertFalse(CrawlerDefaults.objects.exists())
        self.assertEqual(admin.crawler_settings.downloaders.get("chaika_archive"), file_values["downloaders"].get("chaika_archive"))
        self.assertEqual(admin.crawler_settings.replace_metadata, file_values["replace_metadata"])

    def test_settings_load_from_config_non_current_links_as_deleted_precedence(self):
        """Ensure settings loaded from config preserve allowed.non_current_links_as_deleted even when general section exists."""
        s = Settings(
            load_from_config={
                "allowed": {"non_current_links_as_deleted": True},
                "general": {"non_current_links_as_deleted": False},
            }
        )
        self.assertTrue(s.non_current_links_as_deleted)

        s2 = Settings(
            load_from_config={
                "allowed": {"non_current_links_as_deleted": True},
                "general": {},
            }
        )
        self.assertTrue(s2.non_current_links_as_deleted)

    def test_panda_parser_post_processing_propagates_override_options_to_chain(self):
        """Ensure chained parent/first galleries enqueued by panda parser preserve caller's override_options."""
        from core.base.types import GalleryData
        from core.providers.panda.parsers import Parser as PandaParser
        from core.providers.panda.settings import OwnSettings as PandaSettings

        settings = Settings(load_from_disk=False)
        settings.providers["panda"] = PandaSettings(settings, {})
        settings.non_current_links_as_deleted = True
        mock_queue = MagicMock()
        # settings.workers is shared by every Settings instance; restore web_queue after the test.
        web_queue_patcher = patch.object(settings.workers, "web_queue", mock_queue)
        web_queue_patcher.start()
        self.addCleanup(web_queue_patcher.stop)

        parser = PandaParser(settings)
        parser.own_settings.auto_process_parent = True
        parser.own_settings.auto_process_first = True

        mock_gallery_entry = MagicMock()
        mock_gallery_entry.gid = 999
        mock_gallery_entry.get_absolute_url.return_value = "https://example.com/g/999"

        gallery_data = GalleryData(
            gid="999",
            provider="panda",
            link="https://example.com/g/999",
        )
        gallery_data.extra_data = {
            "parent_gid": "888",
            "parent_key": "abc",
            "first_gid": "777",
            "first_key": "def",
        }

        with patch("core.providers.panda.parsers.logger"):
            parser.post_gallery_processing(mock_gallery_entry, gallery_data)

        self.assertEqual(mock_queue.enqueue_request.call_count, 2)
        for call in mock_queue.enqueue_request.call_args_list:
            self.assertIn("override_options", call.kwargs)
            self.assertIs(call.kwargs["override_options"], settings)

    def test_panda_parser_post_processing_skips_enqueuing_existing_galleries_and_links_directly(self):
        """Ensure post_gallery_processing skips enqueuing galleries that already exist in DB and links them directly."""
        from core.base.types import GalleryData
        from core.providers.panda.parsers import Parser as PandaParser
        from core.providers.panda.settings import OwnSettings as PandaSettings
        from viewer.models import Gallery

        settings = Settings(load_from_disk=False)
        settings.providers["panda"] = PandaSettings(settings, {})
        mock_queue = MagicMock()
        # settings.workers is shared by every Settings instance; restore web_queue after the test.
        web_queue_patcher = patch.object(settings.workers, "web_queue", mock_queue)
        web_queue_patcher.start()
        self.addCleanup(web_queue_patcher.stop)

        parser = PandaParser(settings)
        parser.own_settings.auto_process_newer = True
        parser.own_settings.auto_process_parent = True
        parser.own_settings.auto_process_first = True

        parent_gallery = Gallery.objects.create(gid="888", provider="panda", title="Parent Gallery")
        first_gallery = Gallery.objects.create(gid="777", provider="panda", title="First Gallery")
        current_gallery = Gallery.objects.create(gid="999", provider="panda", title="Current Gallery")
        entry = Gallery.objects.create(gid="800", provider="panda", title="Child Gallery")

        gallery_data = GalleryData(
            gid="800",
            provider="panda",
            link="https://e-hentai.org/g/800/token800/",
        )
        gallery_data.extra_data = {
            "current_gid": "999",
            "current_key": "key999",
            "parent_gid": "888",
            "parent_key": "key888",
            "first_gid": "777",
            "first_key": "key777",
        }

        with patch("core.providers.panda.parsers.logger"):
            parser.post_gallery_processing(entry, gallery_data)

        # Nothing should be enqueued since all three exist in DB
        self.assertEqual(mock_queue.enqueue_args_list.call_count, 0)

        # Relationships should be linked directly on entry
        entry.refresh_from_db()
        self.assertEqual(entry.parent_gallery_id, parent_gallery.id)
        self.assertEqual(entry.first_gallery_id, first_gallery.id)

    def test_panda_parser_post_processing_skips_caller_and_self_requeue(self):
        """Ensure post_gallery_processing does not re-enqueue caller or self to avoid infinite loops."""
        from core.base.types import GalleryData
        from core.providers.panda.parsers import Parser as PandaParser
        from core.providers.panda.settings import OwnSettings as PandaSettings
        from viewer.models import Gallery

        settings = Settings(load_from_disk=False)
        settings.providers["panda"] = PandaSettings(settings, {})
        # Simulate caller was child gallery 999
        settings.link_child = "999"
        mock_queue = MagicMock()
        # settings.workers is shared by every Settings instance; restore web_queue after the test.
        web_queue_patcher = patch.object(settings.workers, "web_queue", mock_queue)
        web_queue_patcher.start()
        self.addCleanup(web_queue_patcher.stop)

        parser = PandaParser(settings)
        parser.own_settings.auto_process_newer = True
        parser.own_settings.auto_process_parent = True
        parser.own_settings.auto_process_first = True

        entry = Gallery.objects.create(gid="888", provider="panda", title="Parent Gallery")

        gallery_data = GalleryData(
            gid="888",
            provider="panda",
            link="https://e-hentai.org/g/888/key888/",
        )
        # current_gid points to caller 999 (should be skipped due to is_caller check),
        # first_gid is self 888 (should be skipped due to is_self check)
        gallery_data.extra_data = {
            "current_gid": "999",
            "current_key": "key999",
            "first_gid": "888",
            "first_key": "key888",
        }

        with patch("core.providers.panda.parsers.logger"):
            parser.post_gallery_processing(entry, gallery_data)

        self.assertEqual(mock_queue.enqueue_args_list.call_count, 0)

    @patch("workers.client.enqueue")
    def test_crawler_enqueue_with_ignore_global_filters(self, mock_enqueue):
        self.client.force_login(self.admin_user)
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": "https://example.com/g/123/abc",
                "ignore_global_filters": "1",
            },
        )
        self.assertEqual(resp.status_code, 302)
        mock_enqueue.assert_called_once()
        kwargs = mock_enqueue.call_args.kwargs
        self.assertTrue(kwargs["extra_options"]["crawl_request"]["ignore_global_filters"])
        self.assertTrue(kwargs["override_options"]["ignore_global_filters"])

    def test_user_crawler_page_renders_ignore_global_filters(self):
        from django.contrib.auth.models import Permission
        perm = Permission.objects.get(codename="crawler_adder")
        self.non_staff_user.user_permissions.add(perm)
        self.client.force_login(self.non_staff_user)
        for route in ("viewer:user-crawler", "viewer:crawler"):
            resp = self.client.get(reverse(route))
            self.assertEqual(resp.status_code, 200)
            self.assertTemplateUsed(resp, "viewer/crawler.html")
            self.assertContains(resp, 'name="ignore_global_filters"')
            self.assertContains(resp, "Ignore global filters")
            self.assertNotContains(resp, 'name="keep_this_settings"')
            self.assertNotContains(resp, 'name="replace_metadata"')

    @patch("workers.client.enqueue")
    def test_user_crawler_enqueue_with_ignore_global_filters(self, mock_enqueue):
        from django.contrib.auth.models import Permission
        perm = Permission.objects.get(codename="crawler_adder")
        self.non_staff_user.user_permissions.add(perm)
        self.client.force_login(self.non_staff_user)
        resp = self.client.post(
            reverse("viewer:user-crawler"),
            data={
                "urls": "https://example.com/g/123/abc",
                "ignore-global-filters": "1",
            },
            HTTP_REFERER="/upload/",
        )
        self.assertEqual(resp.status_code, 302)
        mock_enqueue.assert_called_once()
        kwargs = mock_enqueue.call_args.kwargs
        self.assertTrue(kwargs["extra_options"]["crawl_request"]["ignore_global_filters"])
        self.assertTrue(kwargs["override_options"]["ignore_global_filters"])

    @patch("workers.client.enqueue")
    def test_user_crawler_add_as_deleted(self, mock_enqueue):
        from django.contrib.auth.models import Permission
        self.non_staff_user.user_permissions.add(Permission.objects.get(codename="crawler_adder"))
        self.client.force_login(self.non_staff_user)
        data = {"urls": "https://e-hentai.org/g/123/abc", "as-deleted": "1"}

        from workers.serialization import deserialize_settings_options

        self.client.post(reverse("viewer:user-crawler"), data=data, HTTP_REFERER="/upload/")
        kwargs = mock_enqueue.call_args.kwargs
        self.assertFalse(kwargs["override_options"].get("add_as_deleted", False))
        self.assertEqual(kwargs["event_action"], "ADD")

        self.non_staff_user.user_permissions.add(Permission.objects.get(codename="add_deleted_gallery"))
        self.client.post(reverse("viewer:user-crawler"), data=data, HTTP_REFERER="/upload/")
        kwargs = mock_enqueue.call_args.kwargs
        resolved = deserialize_settings_options(admin.crawler_settings, kwargs["override_options"])
        self.assertTrue(resolved.add_as_deleted)
        self.assertFalse(resolved.providers["panda"].auto_process_parent)
        self.assertEqual(kwargs["event_action"], "ADD_DELETED_GALLERY")

        data["process-parents-first"] = "1"
        self.client.post(reverse("viewer:user-crawler"), data=data, HTTP_REFERER="/upload/")
        resolved_with_parents = deserialize_settings_options(
            admin.crawler_settings, mock_enqueue.call_args.kwargs["override_options"]
        )
        panda_settings = resolved_with_parents.providers["panda"]
        self.assertTrue(panda_settings.auto_process_parent)
        self.assertFalse(panda_settings.auto_process_newer)

    @patch("workers.client.enqueue")
    def test_user_crawler_drops_entries_that_are_crawler_options(self, mock_enqueue):
        from django.contrib.auth.models import Permission
        perm = Permission.objects.get(codename="crawler_adder")
        self.non_staff_user.user_permissions.add(perm)
        self.client.force_login(self.non_staff_user)
        resp = self.client.post(
            reverse("viewer:user-crawler"),
            data={"urls": "https://example.com/g/123/abc\r\n-f\r\n/etc/passwd\r\n --retry-failed"},
            HTTP_REFERER="/upload/",
        )
        self.assertEqual(resp.status_code, 302)
        mock_enqueue.assert_called_once()
        args = mock_enqueue.call_args.kwargs["args"]
        self.assertFalse([arg for arg in args if arg.lstrip().startswith("-")])
        self.assertIn("https://example.com/g/123/abc", args)

    @patch("workers.client.enqueue")
    def test_crawler_enqueue_with_silent_processing(self, mock_enqueue):
        self.client.force_login(self.admin_user)
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": "https://e-hentai.org/g/123/abc",
                "silent_processing": "1",
            },
        )
        self.assertEqual(resp.status_code, 302)
        mock_enqueue.assert_called_once()
        kwargs = mock_enqueue.call_args.kwargs
        self.assertTrue(kwargs["override_options"]["silent_processing"])

    def test_crawler_page_renders_silent_processing(self):
        self.client.force_login(self.admin_user)
        resp = self.client.get(reverse("viewer:crawler"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'name="silent_processing"')
        self.assertContains(resp, "Fast bulk mode (silent processing)")

    def test_panda_parser_crawl_urls_small_batch_logs_individual_links(self):
        from core.providers.panda.parsers import Parser as PandaParser
        from core.providers.panda.settings import OwnSettings as PandaSettings

        settings = Settings(load_from_disk=False)
        settings.providers["panda"] = PandaSettings(settings, {})
        parser = PandaParser(settings)
        parser.downloaders = [MagicMock()]
        parser.api_request_function = MagicMock(return_value=None)

        urls = [
            "https://e-hentai.org/g/1001/abc1001",
            "https://e-hentai.org/g/1002/abc1002",
        ]

        with patch("core.providers.panda.parsers.logger") as mock_logger:
            parser.crawl_urls(urls)
            info_calls = [c.args[0] for c in mock_logger.info.call_args_list if c.args]
            self.assertTrue(any("Provided URL https://e-hentai.org/g/1001/abc1001 is a gallery link, adding" in str(msg) for msg in info_calls))

    def test_panda_parser_crawl_urls_bulk_batch_summarizes_logging(self):
        from core.providers.panda.parsers import Parser as PandaParser
        from core.providers.panda.settings import OwnSettings as PandaSettings

        settings = Settings(load_from_disk=False)
        settings.providers["panda"] = PandaSettings(settings, {})
        parser = PandaParser(settings)
        parser.downloaders = [MagicMock()]
        parser.api_request_function = MagicMock(return_value=None)

        urls = [f"https://e-hentai.org/g/{i}/abc{i}" for i in range(100, 200)]

        with patch("core.providers.panda.parsers.logger") as mock_logger:
            parser.crawl_urls(urls)
            formatted_messages = [
                (c.args[0] % c.args[1:] if len(c.args) > 1 else c.args[0])
                for c in mock_logger.info.call_args_list
                if c.args
            ]
            # Should NOT log individual gallery link additions in info
            self.assertFalse(any("is a gallery link, adding" in str(msg) for msg in formatted_messages))
            # Should log summarized classification
            self.assertTrue(any("Extracted 100 unique gallery links" in str(msg) for msg in formatted_messages))

    def test_panda_parser_crawl_urls_silent_processing_suppresses_logs(self):
        from core.providers.panda.parsers import Parser as PandaParser
        from core.providers.panda.settings import OwnSettings as PandaSettings

        settings = Settings(load_from_disk=False)
        settings.silent_processing = True
        settings.providers["panda"] = PandaSettings(settings, {})
        parser = PandaParser(settings)
        parser.downloaders = [MagicMock()]
        parser.api_request_function = MagicMock(return_value=None)

        urls = [
            "https://e-hentai.org/g/1001/abc1001",
            "https://e-hentai.org/g/1002/abc1002",
        ]

        with patch("core.providers.panda.parsers.logger") as mock_logger:
            parser.crawl_urls(urls)
            info_calls = [c.args[0] for c in mock_logger.info.call_args_list if c.args]
            self.assertFalse(any("is a gallery link, adding" in str(msg) for msg in info_calls))

    def test_panda_parser_crawl_urls_logging_flow_summary(self):
        from core.providers.panda.parsers import Parser as PandaParser
        from core.providers.panda.settings import OwnSettings as PandaSettings
        import json

        settings = Settings(load_from_disk=False)
        settings.providers["panda"] = PandaSettings(settings, {})
        parser = PandaParser(settings)
        parser.downloaders = [MagicMock()]

        urls = [f"https://e-hentai.org/g/{1000 + i}/tok{1000 + i}" for i in range(100)]

        def make_entry(gid, token, tags):
            return {
                "gid": str(gid),
                "token": token,
                "title": f"Gallery {gid}",
                "title_jpn": f"Gallery {gid} JPN",
                "thumb": "https://example.com/thumb.jpg",
                "category": "Manga",
                "uploader": "test_uploader",
                "posted": 1600000000,
                "filecount": 10,
                "filesize": 1000,
                "expunged": False,
                "rating": "4.5",
                "tags": tags,
                "torrents": [],
                "torrentcount": 0,
            }

        def fake_api(url, request_dict, post=True):
            req_data = json.loads(request_dict["data"])
            glist = req_data.get("gidlist", [])
            gmetadata = []
            for gid, token in glist:
                gid_int = int(gid)
                if gid_int == 1000:
                    gmetadata.append({"gid": str(gid), "error": "Key missing"})
                elif gid_int <= 1014:
                    gmetadata.append(make_entry(gid, token, ["female:sole_female"]))
                else:
                    gmetadata.append(make_entry(gid, token, ["misc:random"]))
            mock_resp = MagicMock()
            mock_resp.text = json.dumps({"gmetadata": gmetadata})
            mock_resp.json.return_value = {"gmetadata": gmetadata}
            return mock_resp

        parser.api_request_function = fake_api

        wanted_filters = MagicMock()
        def mock_compare(gallery_data, link, wf, gallery_wanted_lists):
            if "female:sole_female" in gallery_data.tags:
                gallery_wanted_lists[gallery_data.gid].append(MagicMock())
        parser.compare_gallery_with_wanted_filters = mock_compare

        with patch("core.providers.panda.parsers.logger") as mock_logger:
            parser.crawl_urls(urls, wanted_filters=wanted_filters, wanted_only=True)
            formatted = [
                (c.args[0] % c.args[1:] if len(c.args) > 1 else c.args[0])
                for c in mock_logger.info.call_args_list
                if c.args
            ]
            self.assertTrue(
                any(
                    "Database check for 100 galleries: 0 existing in database (all 100 new)." in msg
                    for msg in formatted
                )
            )
            self.assertTrue(any("Queued 100 galleries to fetch metadata" in msg for msg in formatted))
            self.assertTrue(
                any(
                    "Metadata check for 100 galleries: 14 matched wanted filters, 85 skipped as non-matching (wanted-only mode), 1 API/network errors."
                    in msg
                    for msg in formatted
                )
            )

    def test_panda_parser_crawl_urls_monitored_link_silent_processing_logs_summaries(self):
        from core.providers.panda.parsers import Parser as PandaParser
        from core.providers.panda.settings import OwnSettings as PandaSettings
        import json

        settings = Settings(load_from_disk=False)
        settings.silent_processing = True
        mock_ml = MagicMock()
        mock_ml.name = "My EH Monitored Feed"
        settings.monitored_link = mock_ml
        settings.providers["panda"] = PandaSettings(settings, {})
        parser = PandaParser(settings)
        parser.downloaders = [MagicMock()]

        urls = [f"https://e-hentai.org/g/{2000 + i}/tok{2000 + i}" for i in range(20)]

        def make_entry(gid, token, tags):
            return {
                "gid": str(gid),
                "token": token,
                "title": f"Gallery {gid}",
                "title_jpn": f"Gallery {gid} JPN",
                "thumb": "https://example.com/thumb.jpg",
                "category": "Manga",
                "uploader": "test_uploader",
                "posted": 1600000000,
                "filecount": 10,
                "filesize": 1000,
                "expunged": False,
                "rating": "4.5",
                "tags": tags,
                "torrents": [],
                "torrentcount": 0,
            }

        def fake_api(url, request_dict, post=True):
            req_data = json.loads(request_dict["data"])
            glist = req_data.get("gidlist", [])
            gmetadata = [make_entry(gid, token, ["female:sole_female"]) for gid, token in glist]
            mock_resp = MagicMock()
            mock_resp.text = json.dumps({"gmetadata": gmetadata})
            mock_resp.json.return_value = {"gmetadata": gmetadata}
            return mock_resp

        parser.api_request_function = fake_api

        with patch("core.providers.panda.parsers.logger") as mock_logger:
            parser.crawl_urls(urls)
            formatted = [
                (c.args[0] % c.args[1:] if len(c.args) > 1 else c.args[0])
                for c in mock_logger.info.call_args_list
                if c.args
            ]
            self.assertTrue(any("for monitored link 'My EH Monitored Feed'" in msg for msg in formatted))
            self.assertTrue(any("Database check for 20 galleries:" in msg for msg in formatted))
            self.assertTrue(any("Queued 20 galleries to fetch metadata" in msg for msg in formatted))
            self.assertTrue(any("Metadata check for 20 galleries: 20 to process." in msg for msg in formatted))
            self.assertFalse(any("is a gallery link, adding" in msg for msg in formatted))


class WebCrawlerArgsAndFiltersTest(TestCase):
    def test_webcrawler_cli_argument_parsing(self):
        from core.web.crawler import WebCrawler
        settings = Settings(load_from_disk=False)
        crawler = WebCrawler(settings)

        # Long option
        args = crawler.get_args(["--ignore-global-filters", "https://example.com/g/123/abc"])
        self.assertTrue(args.ignore_global_filters)
        self.assertEqual(args.url, ["https://example.com/g/123/abc"])

        # Short option
        args_short = crawler.get_args(["-igf", "https://example.com/g/456/def"])
        self.assertTrue(args_short.ignore_global_filters)
        self.assertEqual(args_short.url, ["https://example.com/g/456/def"])

        # Default (not set)
        args_default = crawler.get_args(["https://example.com/g/789/ghi"])
        self.assertFalse(args_default.ignore_global_filters)

    def test_discard_by_gallery_data_respects_ignore_global_filters(self):
        from core.base.setup_utilities import GeneralUtils

        from viewer.services.ban_rules import clear_cache, replace_ban_rules

        replace_ban_rules(tags=["banned_tag_1", "banned_tag_2"], uploaders=["bad_uploader"], search_queries=[])
        self.addCleanup(clear_cache)
        settings = Settings(load_from_disk=False)
        utils = GeneralUtils(settings)

        # Normal mode: matching tags should discard
        discarded, reasons = utils.discard_by_gallery_data(["banned_tag_1", "safe_tag"], uploader="normal_user")
        self.assertTrue(discarded)
        self.assertIn("Banned tags: banned_tag_1", reasons[0])

        # Normal mode: matching uploader should discard
        discarded, reasons = utils.discard_by_gallery_data(["safe_tag"], uploader="bad_uploader")
        self.assertTrue(discarded)
        self.assertEqual(reasons, ["Banned uploader: bad_uploader"])

        # When ignore_global_filters is True: neither tags nor uploader discard
        settings.ignore_global_filters = True
        discarded, reasons = utils.discard_by_gallery_data(["banned_tag_1", "safe_tag"], uploader="bad_uploader")
        self.assertFalse(discarded)
        self.assertEqual(reasons, [])

    def test_start_crawling_parse_args_sets_ignore_global_filters_on_settings(self):
        from core.web.crawler import WebCrawler
        settings = Settings(load_from_disk=False)
        crawler = WebCrawler(settings)

        with patch.object(settings.provider_context, "get_parsers", return_value=[]) as mock_get_parsers:
            crawler.start_crawling_parse_args(["--ignore-global-filters"])
        mock_get_parsers.assert_called_once()
        effective_settings = mock_get_parsers.call_args.args[0]
        self.assertTrue(effective_settings.ignore_global_filters)
        # Base settings stay isolated and unmutated
        self.assertFalse(settings.ignore_global_filters)


class RestartWorkersApiAndToolsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin_user = User.objects.create_superuser(
            username="admin_restart",
            email="admin_restart@example.com",
            password="testpassword",
        )
        cls.normal_user = User.objects.create_user(
            username="normal_restart",
            email="normal_restart@example.com",
            password="testpassword",
        )

    def setUp(self):
        self.client = Client()

    def test_api_restart_workers_unauthorized(self):
        self.client.force_login(self.normal_user)
        resp = self.client.post(reverse("viewer:tools-api", args=["restart_workers"]))
        self.assertEqual(resp.status_code, 401)
        data = json.loads(resp.content)
        self.assertEqual(data["error"], "Not allowed")

    def test_restart_workers_require_post(self):
        self.client.force_login(self.admin_user)
        resp_api = self.client.get(reverse("viewer:tools-api", args=["restart_workers"]))
        self.assertEqual(resp_api.status_code, 405)
        resp_id = self.client.get(reverse("viewer:tools-id", args=["restart_workers"]), HTTP_REFERER="/tools/")
        self.assertEqual(resp_id.status_code, 405)

    def test_api_restart_workers_no_running_workers(self):
        self.client.force_login(self.admin_user)
        SchedulerState.objects.filter(name="worker_runner").delete()
        WorkerProcess.objects.all().delete()

        resp = self.client.post(reverse("viewer:tools-api", args=["restart_workers"]))
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertIn("Restart command queued", data["message"])
        self.assertEqual(data["worker_pids"], [])

        # Verify command queued in SchedulerState
        state = SchedulerState.objects.get(name="worker_runner")
        self.assertEqual(state.command_requested, "restart")
        self.assertEqual(state.schedule_type, SchedulerState.TYPE_CONTROL)

    @patch("os.kill")
    def test_api_restart_workers_with_active_workers(self, mock_os_kill):
        import socket
        self.client.force_login(self.admin_user)
        now = django_tz.now()
        wp = WorkerProcess.objects.create(
            pid=98765,
            hostname=socket.gethostname(),
            status="running",
            last_heartbeat=now,
        )

        resp = self.client.post(reverse("viewer:tools-api", args=["restart_workers"]))
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertIn("Restart requested for 1 running worker process", data["message"])
        self.assertEqual(data["worker_pids"], [98765])

        if hasattr(signal, "SIGHUP"):
            mock_os_kill.assert_called_with(98765, signal.SIGHUP)

        state = SchedulerState.objects.get(name="worker_runner")
        self.assertEqual(state.command_requested, "restart")

    @patch("os.kill")
    def test_admin_view_tools_restart_workers(self, mock_os_kill):
        import socket
        self.client.force_login(self.admin_user)
        WorkerProcess.objects.create(
            pid=54321,
            hostname=socket.gethostname(),
            status="running",
            last_heartbeat=django_tz.now(),
        )
        resp = self.client.post(
            reverse("viewer:tools-id", args=["restart_workers"]),
            HTTP_REFERER="/tools/",
        )
        self.assertEqual(resp.status_code, 302)
        if hasattr(signal, "SIGHUP"):
            mock_os_kill.assert_called_with(54321, signal.SIGHUP)

        state = SchedulerState.objects.get(name="worker_runner")
        self.assertEqual(state.command_requested, "restart")

    def test_tools_page_contains_restart_workers_link(self):
        self.client.force_login(self.admin_user)
        resp = self.client.get(reverse("viewer:tools"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, reverse("viewer:tools-id", args=["restart_workers"]))
        self.assertContains(resp, "Restart workers")


class WorkerRunnerRestartTests(TestCase):
    def setUp(self):
        self.settings = Settings(load_from_disk=False)
        self.runner = WorkerRunner(self.settings, enable_schedulers=False)

    def test_check_scheduler_commands_handles_restart_ipc(self):
        SchedulerState.request_command("worker_runner", "restart")
        self.runner.running = True
        self.runner.should_restart = False

        self.runner.check_scheduler_commands()

        self.assertTrue(self.runner.should_restart)
        self.assertFalse(self.runner.running)
        state = SchedulerState.objects.get(name="worker_runner")
        self.assertEqual(state.command_requested, "")

    def test_handle_restart_signal(self):
        self.runner.running = True
        self.runner.should_restart = False

        self.runner._handle_restart(signal.SIGHUP if hasattr(signal, "SIGHUP") else 1, None)

        self.assertTrue(self.runner.should_restart)
        self.assertFalse(self.runner.running)

    @patch.object(WorkerRunner, "_restart_process")
    def test_runner_run_invokes_restart_process_when_requested(self, mock_restart_process):
        runner = WorkerRunner(self.settings, enable_schedulers=False)
        runner.should_restart = True

        def stop_loop():
            runner.running = False
            return None

        with patch.object(runner, "claim_next_job", side_effect=stop_loop):
            runner.run()

        mock_restart_process.assert_called_once()


class RestartWebServerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin_user = User.objects.create_superuser(
            username="admin_webserver",
            email="admin_webserver@example.com",
            password="testpassword",
        )

    def setUp(self):
        self.client = Client()
        self.client.force_login(self.admin_user)

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "requires SIGHUP")
    @patch("os.getppid", return_value=4321)
    @patch("os.kill")
    def test_restart_viewer_under_gunicorn_signals_master(self, mock_os_kill, _mock_getppid):
        resp = self.client.post(
            reverse("viewer:tools-id", args=["restart_viewer"]),
            HTTP_REFERER="/tools/",
            SERVER_SOFTWARE="gunicorn/26.2.0",
        )
        self.assertEqual(resp.status_code, 302)
        mock_os_kill.assert_called_once_with(4321, signal.SIGHUP)

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "requires SIGHUP")
    @patch("os.getppid", return_value=4321)
    @patch("os.kill")
    def test_api_restart_viewer_under_gunicorn_signals_master(self, mock_os_kill, _mock_getppid):
        resp = self.client.post(
            reverse("viewer:tools-api", args=["restart_viewer"]),
            SERVER_SOFTWARE="gunicorn/26.2.0",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Gunicorn", json.loads(resp.content)["message"])
        mock_os_kill.assert_called_once_with(4321, signal.SIGHUP)

    @unittest.skipUnless(hasattr(signal, "SIGUSR2"), "requires SIGUSR2")
    @patch("os.kill")
    def test_restart_viewer_without_gunicorn_signals_current_process(self, mock_os_kill):
        resp = self.client.post(reverse("viewer:tools-id", args=["restart_viewer"]), HTTP_REFERER="/tools/")
        self.assertEqual(resp.status_code, 302)
        mock_os_kill.assert_called_once_with(os.getpid(), signal.SIGUSR2)


class ToolsPageCleanupTests(TestCase):
    def setUp(self):
        self.client = Client()
        admin = User.objects.create_superuser(
            username="admin_tools_page",
            email="admin_tools_page@example.com",
            password="testpassword",
        )
        self.client.force_login(admin)

    def test_tools_page_no_longer_lists_scheduler_controls_or_transfer(self):
        resp = self.client.get(reverse("viewer:tools"))
        self.assertEqual(resp.status_code, 200)
        for removed in (
            "transfer_missing_downloads",
            "start_web_queue",
            "start_timed_dl",
            "force_run_timed_updater",
            "start_archive_download_queue",
            "Stop Web queue",
            "Restart Viewer",
        ):
            self.assertNotContains(resp, removed)

    def test_tools_page_links_to_workers_dashboard_and_web_server_restart(self):
        resp = self.client.get(reverse("viewer:tools"))
        self.assertContains(resp, reverse("viewer:stats-workers"))
        self.assertContains(resp, reverse("viewer:tools-id", args=["restart_viewer"]))
        self.assertContains(resp, "Restart web server")

    def test_removed_scheduler_tools_are_not_actions_anymore(self):
        resp = self.client.post(reverse("viewer:tools-api", args=["start_timed_dl"]))
        self.assertEqual(json.loads(resp.content).get("error"), "Missing parameters")


class CrawlerPerGalleryCounterAndSplitBatchSummaryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin_user = User.objects.create_superuser(
            username="admin_batch_logs",
            email="admin_batch_logs@example.com",
            password="testpassword",
        )

    def setUp(self):
        self.client = Client()

    def test_pass_gallery_data_counts_past_50_when_not_silent(self):
        """When silent_processing is disabled, 'Working with gallery X of Y' must continue past 50."""
        from collections import defaultdict
        from core.base.parsers import BaseParser
        from core.base.types import GalleryData

        settings = Settings(load_from_disk=False)
        settings.silent_processing = False
        settings.is_worker_process = False
        parser = BaseParser(settings)
        parser.name = "panda"
        parser.downloaders = []
        parser.work_gallery_data = MagicMock()

        galleries = [
            GalleryData(gid=str(i), provider="panda", link=f"https://e-hentai.org/g/{i}/tok{i}/")
            for i in range(1, 61)
        ]

        with patch("core.base.parsers.logger") as mock_logger:
            parser.pass_gallery_data_to_downloaders(galleries, defaultdict(list))
            formatted = [
                (c.args[0] % c.args[1:] if len(c.args) > 1 else str(c.args[0]))
                for c in mock_logger.info.call_args_list
                if c.args
            ]

        self.assertIn("Working with gallery 1 of 60", formatted)
        self.assertIn("Working with gallery 50 of 60", formatted)
        self.assertIn("Working with gallery 51 of 60", formatted)
        self.assertIn("Working with gallery 60 of 60", formatted)
        self.assertFalse(any("Suppressing further per-gallery logs" in msg for msg in formatted))
        self.assertEqual(parser.work_gallery_data.call_count, 60)

    def test_pass_gallery_data_silent_processing_logs_milestones_only(self):
        """When silent_processing is enabled, per-gallery counters stay suppressed and milestones are logged."""
        from collections import defaultdict
        from core.base.parsers import BaseParser
        from core.base.types import GalleryData

        settings = Settings(load_from_disk=False)
        settings.silent_processing = True
        settings.is_worker_process = False
        parser = BaseParser(settings)
        parser.name = "panda"
        parser.downloaders = []
        parser.work_gallery_data = MagicMock()

        galleries = [
            GalleryData(gid=str(i), provider="panda", link=f"https://e-hentai.org/g/{i}/tok{i}/")
            for i in range(1, 61)
        ]

        with patch("core.base.parsers.logger") as mock_logger:
            parser.pass_gallery_data_to_downloaders(galleries, defaultdict(list))
            formatted = [
                (c.args[0] % c.args[1:] if len(c.args) > 1 else str(c.args[0]))
                for c in mock_logger.info.call_args_list
                if c.args
            ]

        self.assertFalse(any("Working with gallery" in msg for msg in formatted))
        self.assertTrue(any("Processing gallery 60 of 60 (100.0%)" in msg for msg in formatted))

    @patch("workers.client.enqueue")
    def test_crawler_split_attaches_shared_crawl_batch_metadata(self, mock_enqueue):
        self.client.force_login(self.admin_user)
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": (
                    "https://example.com/g/1\n"
                    "https://example.com/g/2\n"
                    "https://example.com/g/3\n"
                    "https://example.com/g/4\n"
                    "https://example.com/g/5"
                ),
                "split_size": "2",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(mock_enqueue.call_count, 3)

        batch_ids = set()
        for idx, call in enumerate(mock_enqueue.call_args_list, start=1):
            extra = call.kwargs.get("extra_options")
            self.assertIsNotNone(extra)
            batch_meta = extra["crawl_batch"]
            batch_ids.add(batch_meta["id"])
            self.assertEqual(batch_meta["index"], idx)
            self.assertEqual(batch_meta["total"], 3)
            self.assertEqual(batch_meta["total_links"], 5)
            self.assertTrue(batch_meta["created_at"])
        self.assertEqual(len(batch_ids), 1)

    @patch("workers.client.enqueue")
    def test_crawler_unsplit_does_not_attach_crawl_batch_metadata(self, mock_enqueue):
        self.client.force_login(self.admin_user)
        resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": "https://example.com/g/1\nhttps://example.com/g/2",
            },
        )
        self.assertEqual(resp.status_code, 302)
        mock_enqueue.assert_called_once()
        self.assertIsNone(mock_enqueue.call_args.kwargs.get("extra_options"))

    def test_split_crawl_batch_groups_summary_logs_across_blocks(self):
        """Split crawler tasks defer summary INFO logs and emit one grouped summary when the final block ends."""
        from core.base.parsers import BaseParser
        from core.base.types import GalleryData
        from workers import client as worker_client
        from workers.models import TaskQueue

        batch_id = "batchtest123"
        created_at_iso = django_tz.now().isoformat()

        t1 = worker_client.enqueue(
            args=["https://e-hentai.org/g/1/a/", "https://e-hentai.org/g/2/b/"],
            task_type="web_crawler",
            extra_options={
                "crawl_batch": {
                    "id": batch_id,
                    "index": 1,
                    "total": 2,
                    "total_links": 4,
                    "created_at": created_at_iso,
                }
            },
        )
        t2 = worker_client.enqueue(
            args=["https://e-hentai.org/g/3/c/", "https://e-hentai.org/g/4/d/"],
            task_type="web_crawler",
            extra_options={
                "crawl_batch": {
                    "id": batch_id,
                    "index": 2,
                    "total": 2,
                    "total_links": 4,
                    "created_at": created_at_iso,
                }
            },
        )

        settings = Settings(load_from_disk=False)
        runner = WorkerRunner(settings, enable_schedulers=False)

        def fake_start_crawling(crawler_self, arg_line):
            parser = BaseParser(crawler_self.settings)
            parser.name = "panda"
            parser.downloaders = []
            parser.work_gallery_data = MagicMock()
            if "https://e-hentai.org/g/1/a/" in arg_line:
                parser.log_database_check_summary(total=2, existing=1, discarded=1, to_update=0)
                parser.log_metadata_evaluation_summary(
                    total_evaluated=1,
                    accepted=1,
                    matched_wanted=1,
                    unmatched_wanted=0,
                    banned=0,
                    errors=0,
                    wanted_filters=True,
                    wanted_only=True,
                )
                g1 = GalleryData(gid="2", provider="panda", link="https://e-hentai.org/g/2/b/")
                parser.pass_gallery_data_to_downloaders([g1], {"2": [MagicMock(pk=1)]})
            else:
                parser.log_database_check_summary(total=2, existing=0, discarded=0, to_update=0)
                parser.log_metadata_evaluation_summary(
                    total_evaluated=2,
                    accepted=1,
                    matched_wanted=1,
                    unmatched_wanted=1,
                    banned=0,
                    errors=0,
                    wanted_filters=True,
                    wanted_only=True,
                )
                g2 = GalleryData(gid="3", provider="panda", link="https://e-hentai.org/g/3/c/")
                parser.pass_gallery_data_to_downloaders([g2], {"3": [MagicMock(pk=2), MagicMock(pk=3)]})

        with (
            patch("core.web.crawler.WebCrawler.start_crawling", new=fake_start_crawling),
            patch("workers.crawl_batch.logger") as mock_batch_logger,
            patch("core.base.parsers.logger") as mock_parser_logger,
        ):
            # Run block 1: block 2 is still PENDING, so no grouped batch summary yet.
            t1.status = TaskQueue.Status.PROCESSING
            t1.save(update_fields=["status"])
            runner.execute_job(t1)

            self.assertEqual(mock_batch_logger.info.call_count, 0)
            # Per-block DB/metadata summaries should not have been logged at INFO.
            parser_info_msgs = [
                (c.args[0] % c.args[1:] if len(c.args) > 1 else str(c.args[0]))
                for c in mock_parser_logger.info.call_args_list
                if c.args
            ]
            self.assertFalse(any("Database check for" in msg for msg in parser_info_msgs))
            self.assertFalse(any("Metadata check for" in msg for msg in parser_info_msgs))

            # Run block 2: now all blocks are COMPLETED -> grouped summary emitted once.
            t2.status = TaskQueue.Status.PROCESSING
            t2.save(update_fields=["status"])
            runner.execute_job(t2)

            batch_info_msgs = [
                (c.args[0] % c.args[1:] if len(c.args) > 1 else str(c.args[0]))
                for c in mock_batch_logger.info.call_args_list
                if c.args
            ]
            self.assertTrue(
                any("Crawl batch batchtest123 summary (2/2 blocks completed, 4 links):" in m for m in batch_info_msgs)
            )
            self.assertTrue(
                any(
                    "Crawl batch batchtest123 [panda] database check for 4 galleries: 1 existing (1 discarded, 0 to update), 3 new."
                    in m
                    for m in batch_info_msgs
                )
            )
            self.assertTrue(
                any(
                    "Crawl batch batchtest123 [panda] metadata check for 3 galleries: 2 matched wanted filters, 1 skipped as non-matching (wanted-only mode)."
                    in m
                    for m in batch_info_msgs
                )
            )
            self.assertTrue(
                any(
                    "Crawl batch batchtest123 [panda] WantedGallery matching complete: 2 galleries matched (3 total filter matches)."
                    in m
                    for m in batch_info_msgs
                )
            )
            self.assertTrue(
                any(
                    "Crawl batch batchtest123 [panda] 2 galleries for downloaders (2 dispatched across 2 gallery_creator task(s))."
                    in m
                    for m in batch_info_msgs
                )
            )

    def test_split_crawl_batch_emits_partial_summary_when_remaining_blocks_cancelled(self):
        from core.base.parsers import BaseParser
        from workers import client as worker_client
        from workers.models import TaskQueue

        batch_id = "batchcancel01"
        created_at_iso = django_tz.now().isoformat()

        t1 = worker_client.enqueue(
            args=["https://e-hentai.org/g/10/a/"],
            task_type="web_crawler",
            extra_options={
                "crawl_batch": {
                    "id": batch_id,
                    "index": 1,
                    "total": 2,
                    "total_links": 2,
                    "created_at": created_at_iso,
                }
            },
        )
        t2 = worker_client.enqueue(
            args=["https://e-hentai.org/g/11/b/"],
            task_type="web_crawler",
            extra_options={
                "crawl_batch": {
                    "id": batch_id,
                    "index": 2,
                    "total": 2,
                    "total_links": 2,
                    "created_at": created_at_iso,
                }
            },
        )

        settings = Settings(load_from_disk=False)
        runner = WorkerRunner(settings, enable_schedulers=False)

        def fake_start_crawling(crawler_self, arg_line):
            parser = BaseParser(crawler_self.settings)
            parser.name = "panda"
            parser.log_database_check_summary(total=1, existing=0, discarded=0, to_update=0)

        with (
            patch("core.web.crawler.WebCrawler.start_crawling", new=fake_start_crawling),
            patch("workers.crawl_batch.logger") as mock_batch_logger,
        ):
            t1.status = TaskQueue.Status.PROCESSING
            t1.save(update_fields=["status"])
            runner.execute_job(t1)
            self.assertEqual(mock_batch_logger.info.call_count, 0)

            # Cancelling the remaining pending block should emit the grouped summary once.
            worker_client.cancel_by_id(t2.pk)
            batch_info_msgs = [
                (c.args[0] % c.args[1:] if len(c.args) > 1 else str(c.args[0]))
                for c in mock_batch_logger.info.call_args_list
                if c.args
            ]
            self.assertTrue(
                any(
                    "Crawl batch batchcancel01 summary (1/2 blocks completed, 1 cancelled, 2 links):" in m
                    for m in batch_info_msgs
                )
            )
            self.assertTrue(
                any(
                    "Crawl batch batchcancel01 [panda] database check for 1 galleries: 0 existing in database (all 1 new)."
                    in m
                    for m in batch_info_msgs
                )
            )

    def test_split_crawl_batch_delayed_for_ban_does_not_emit_premature_summary(self):
        from core.base.errors import ProviderBannedError
        from workers import client as worker_client
        from workers.models import TaskQueue

        batch_id = "batchban01"
        created_at_iso = django_tz.now().isoformat()

        t1 = worker_client.enqueue(
            args=["https://e-hentai.org/g/20/a/"],
            task_type="web_crawler",
            extra_options={
                "crawl_batch": {
                    "id": batch_id,
                    "index": 1,
                    "total": 1,
                    "total_links": 1,
                    "created_at": created_at_iso,
                }
            },
        )

        settings = Settings(load_from_disk=False)
        runner = WorkerRunner(settings, enable_schedulers=False)

        def fake_ban(crawler_self, arg_line):
            raise ProviderBannedError("panda", 300.0, "temporarily banned")

        with (
            patch("core.web.crawler.WebCrawler.start_crawling", new=fake_ban),
            patch("workers.crawl_batch.logger") as mock_batch_logger,
        ):
            t1.status = TaskQueue.Status.PROCESSING
            t1.save(update_fields=["status"])
            runner.execute_job(t1)
            t1.refresh_from_db()
            self.assertEqual(t1.status, TaskQueue.Status.PENDING)
            self.assertEqual(mock_batch_logger.info.call_count, 0)
