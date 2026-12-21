"""Crawler configuration kept in the database: crawler defaults, backlog sources, and the settings.yaml import."""

import copy
import importlib
import os
import tempfile

import yaml
from django.apps import apps as django_apps
from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse

from core.base.setup import Settings
from viewer.models import BacklogSource, BanRule, CrawlerDefaults
from viewer.services import release_series as rs
from viewer.services.crawler_defaults import (
    refresh_crawler_defaults,
    reset_crawler_defaults,
    save_crawler_defaults,
    saved_overrides,
)
from workers.serialization import deserialize_settings_options, serialize_settings_options

import_migration = importlib.import_module("viewer.migrations.0274_import_ban_rules_and_backlog_sources")

CONFIG = {
    "allowed": {"replace_metadata": False, "non_current_links_as_deleted": False},
    "downloaders": {"panda_archive": 4, "panda_torrent": 3},
    "matchers": {"panda_title": -2},
}


class CrawlerDefaultsTests(TestCase):
    def _settings(self) -> Settings:
        return Settings(load_from_config=copy.deepcopy(CONFIG))

    def test_saved_defaults_reach_another_process(self):
        web, worker = self._settings(), self._settings()
        save_crawler_defaults(
            web,
            downloaders={"panda_archive": 9, "panda_torrent": 3},
            matchers={"panda_title": 2},
            replace_metadata=True,
            non_current_links_as_deleted=False,
        )
        # Only what differs from the file is stored.
        saved = CrawlerDefaults.objects.get()
        self.assertEqual(saved.downloaders, {"panda_archive": 9})
        self.assertEqual(saved.matchers, {"panda_title": 2})
        self.assertTrue(saved.replace_metadata)
        self.assertIsNone(saved.non_current_links_as_deleted)
        self.assertEqual(web.downloaders["panda_archive"], 9)

        # The worker runner's settings pick it up on its next refresh (throttled unless forced).
        worker.crawler_defaults_checked_at = 10**12
        self.assertFalse(refresh_crawler_defaults(worker))
        self.assertTrue(refresh_crawler_defaults(worker, force=True))
        self.assertEqual(worker.downloaders["panda_archive"], 9)
        self.assertEqual(worker.downloaders["panda_torrent"], 3)
        self.assertEqual(worker.matchers["panda_title"], 2)
        self.assertTrue(worker.replace_metadata)
        self.assertFalse(refresh_crawler_defaults(worker, force=True))  # same version: nothing to do

        # Both have the same base, so a task queued by the web server keeps only its own changes.
        task = copy.deepcopy(web)
        task.replace_metadata = False
        options = serialize_settings_options(task, base_settings=web)
        self.assertEqual(options, {"replace_metadata": False})
        self.assertNotIn("crawler_defaults_version", options)
        hydrated = deserialize_settings_options(worker, options)
        self.assertFalse(hydrated.replace_metadata)
        self.assertEqual(hydrated.downloaders["panda_archive"], 9)

        # Setting a value back to the file's drops it; resetting restores the file values everywhere.
        save_crawler_defaults(web, downloaders={"panda_archive": 4})
        self.assertEqual(CrawlerDefaults.objects.get().downloaders, {})
        reset_crawler_defaults(web)
        self.assertTrue(refresh_crawler_defaults(worker, force=True))
        self.assertEqual(worker.downloaders["panda_archive"], 4)
        self.assertEqual(worker.matchers["panda_title"], -2)
        self.assertFalse(worker.replace_metadata)

    def test_overrides_shown_on_the_crawler_pages(self):
        web = self._settings()
        self.assertEqual(saved_overrides(web), {})
        save_crawler_defaults(web, downloaders={"panda_archive": 9}, replace_metadata=True)
        shown = saved_overrides(web)
        self.assertEqual(shown["downloaders"], {"panda_archive": (4, 9)})
        self.assertEqual(shown["replace_metadata"], (False, True))
        self.assertNotIn("matchers", shown)

    def test_reloading_the_file_keeps_the_saved_defaults_on_top(self):
        with tempfile.TemporaryDirectory() as config_dir:
            path = os.path.join(config_dir, "settings.yaml")
            with open(path, "w", encoding="utf-8") as f:
                yaml.safe_dump(CONFIG, f)
            web = Settings(load_from_disk=True, default_dir=config_dir)
            save_crawler_defaults(web, downloaders={"panda_archive": 9}, replace_metadata=True)

            changed = copy.deepcopy(CONFIG)
            changed["downloaders"]["panda_torrent"] = 7
            del changed["allowed"]["replace_metadata"]
            with open(path, "w", encoding="utf-8") as f:
                yaml.safe_dump(changed, f)
            web.load_config_from_file()
            # The file values first (replace_metadata isn't left at the saved value although the file lost the key)...
            self.assertEqual(web.downloaders["panda_archive"], 4)
            self.assertFalse(web.replace_metadata)
            self.assertEqual(web.downloaders["panda_torrent"], 7)
            # ...then the saved defaults again on the next refresh.
            self.assertTrue(refresh_crawler_defaults(web))
            self.assertEqual(web.downloaders["panda_archive"], 9)
            self.assertEqual(web.downloaders["panda_torrent"], 7)
            self.assertTrue(web.replace_metadata)
            self.assertEqual(web.config, changed)

    def test_worker_runner_refreshes_before_starting_a_job(self):
        from workers.runner import WorkerRunner

        worker = self._settings()
        runner = WorkerRunner(worker, enable_schedulers=False)
        save_crawler_defaults(self._settings(), downloaders={"panda_archive": 9})
        runner.refresh_settings(force=True)
        self.assertEqual(worker.downloaders["panda_archive"], 9)


class BacklogSourcesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser("backlog_su", "su@example.com", "pw")
        cls.staff = User.objects.create_user("backlog_staff_only", password="pw", is_staff=True)

    def _formset_data(self, rows, initial=0):
        data = {
            "form-TOTAL_FORMS": str(len(rows)),
            "form-INITIAL_FORMS": str(initial),
            "form-MIN_NUM_FORMS": "0",
            "form-MAX_NUM_FORMS": "1000",
        }
        for i, row in enumerate(rows):
            for key, value in row.items():
                data[f"form-{i}-{key}"] = value
        return data

    def test_page_edits_sources_and_backlog_search_uses_active_ones(self):
        url = reverse("viewer:backlog-sources")
        self.client.force_login(self.superuser)
        resp = self.client.post(
            url,
            self._formset_data(
                [
                    {"name": "second", "url": "https://b.example/?q=", "active": "on", "position": "2"},
                    {"name": "first", "url": "https://a.example/?q=", "active": "on", "position": "1"},
                    {"name": "off", "url": "https://c.example/?q=", "position": "0"},
                ]
            ),
        )
        self.assertRedirects(resp, url)
        self.assertEqual(BacklogSource.objects.get(name="first").user, self.superuser)
        self.assertEqual(
            rs.backlog_sources(),
            [{"name": "first", "url": "https://a.example/?q="}, {"name": "second", "url": "https://b.example/?q="}],
        )

        first = BacklogSource.objects.get(name="first")
        resp = self.client.post(
            url,
            self._formset_data(
                [{"id": str(first.pk), "name": "first", "url": "https://a.example/?q=", "position": "1", "DELETE": "on"}],
                initial=1,
            ),
        )
        self.assertRedirects(resp, url)
        self.assertFalse(BacklogSource.objects.filter(name="first").exists())

    def test_editing_needs_the_permissions(self):
        url = reverse("viewer:backlog-sources")
        self.client.force_login(self.staff)
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, '<i class="fas fa-save me-1"></i>Save')
        self.client.post(url, self._formset_data([{"name": "x", "url": "https://x.example/?q=", "position": "0"}]))
        self.assertFalse(BacklogSource.objects.exists())

        self.staff.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="viewer",
                codename__in=["add_backlogsource", "change_backlogsource", "delete_backlogsource"],
            )
        )
        self.client.force_login(User.objects.get(pk=self.staff.pk))
        self.client.post(url, self._formset_data([{"name": "x", "url": "https://x.example/?q=", "position": "0"}]))
        self.assertTrue(BacklogSource.objects.filter(name="x").exists())


class ImportFromSettingsTests(TestCase):
    def _run_import(self, config):
        import_migration.import_settings(django_apps, Settings(load_from_config=config))

    def test_imports_ban_filters_and_backlog_sources(self):
        BanRule.objects.create(kind="tag", value="language:korean")
        self._run_import(
            {
                "general": {
                    "discard_tags": ["language:korean", "language:chinese", " ", "language:chinese"],
                    "banned_uploaders": ["spammer"],
                    "banned_search_queries": ['title:"x"'],
                },
                "backlog_search": {
                    "urls": [{"name": "b", "url": "https://b.example/?q="}, {"name": "a", "url": "https://a.example/?q="}]
                },
            }
        )
        self.assertEqual(
            set(BanRule.objects.values_list("kind", "value")),
            {("tag", "language:korean"), ("tag", "language:chinese"), ("uploader", "spammer"), ("search_query", 'title:"x"')},
        )
        self.assertEqual(list(BacklogSource.objects.values_list("name", "position")), [("b", 0), ("a", 1)])

    def test_backlog_default_when_not_set(self):
        self._run_import({})
        self.assertEqual(list(BacklogSource.objects.values_list("name", flat=True)), ["panda_backlog", "chaika_backlog"])
        self.assertFalse(BanRule.objects.exists())
