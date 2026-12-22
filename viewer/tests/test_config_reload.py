"""settings.yaml reload in every process (``viewer.services.config_reload``)."""

import json
import os
import shutil
import tempfile
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone as django_tz

from core.base.setup import Settings
from viewer.models import CrawlerDefaults
from viewer.services import config_reload
from viewer.services.config_reload import changed_paths, check_config_reload, request_config_reload, restart_needed
from workers.models import ConfigGeneration, WorkerProcess
from workers.runner import WorkerRunner

BASE_YAML = """
general:
  timeout_timer: 25
webserver:
  bind_port: 8090
"""


class GlobalSettingsUntouchedMixin:
    """Keep the middleware from reloading the global settings while a test changes the generation (the change is
    rolled back with the test, the global settings would stay reloaded)."""

    def setUp(self) -> None:
        super().setUp()  # type: ignore[misc]
        global_settings = settings.CRAWLER_SETTINGS
        saved = (global_settings.config_generation, global_settings.config_checked_at)
        global_settings.config_checked_at = float("inf")

        def restore() -> None:
            global_settings.config_generation, global_settings.config_checked_at = saved

        self.addCleanup(restore)  # type: ignore[attr-defined]


class SettingsFileMixin(GlobalSettingsUntouchedMixin):
    def setUp(self) -> None:
        super().setUp()
        self.config_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.config_dir, True)  # type: ignore[attr-defined]
        self.write_settings(BASE_YAML)

    def write_settings(self, text: str) -> None:
        with open(os.path.join(self.config_dir, "settings.yaml"), "w", encoding="utf-8") as handle:
            handle.write(text)

    def make_settings(self) -> Settings:
        return Settings(load_from_disk=True, default_dir=self.config_dir)


class ChangedPathsTests(SimpleTestCase):
    def test_nested_values_added_and_removed_keys(self) -> None:
        old = {"general": {"a": 1, "b": [1, 2]}, "urls": {"x": "y"}}
        new = {"general": {"a": 2, "b": [1, 2], "c": True}, "webserver": {"bind_port": 1}}
        self.assertEqual(changed_paths(old, new), ["general.a", "general.c", "urls", "webserver"])

    def test_equal_configs_have_no_changes(self) -> None:
        config = {"general": {"a": 1}}
        self.assertEqual(changed_paths(config, {"general": {"a": 1}}), [])

    def test_lists_compare_as_a_whole(self) -> None:
        self.assertEqual(changed_paths({"a": [1, 2]}, {"a": [2, 1]}), ["a"])


class RestartNeededTests(SimpleTestCase):
    def test_reloadable_keys_need_no_restart(self) -> None:
        self.assertEqual(restart_needed(["general.timeout_timer", "allowed.replace_metadata"]), {})

    def test_startup_keys_by_process(self) -> None:
        result = restart_needed(
            ["webserver.bind_port", "database.postgresql_name", "urls.static_url", "general.sql_log_level"]
        )
        self.assertEqual(result["server"], ["webserver.bind_port"])
        self.assertEqual(result["web"], ["database.postgresql_name", "urls.static_url", "general.sql_log_level"])
        self.assertEqual(result["workers"], ["database.postgresql_name", "general.sql_log_level"])

    def test_prefix_keys_match_whole_names_only(self) -> None:
        # "urls.cors_" is a name prefix, "urls.media_url" a whole key.
        self.assertEqual(restart_needed(["urls.cors_allowed_origins"]), {"web": ["urls.cors_allowed_origins"]})
        self.assertEqual(restart_needed(["urls.media_url_extra"]), {})

    def test_section_added_or_removed_covers_its_startup_keys(self) -> None:
        result = restart_needed(["general"])
        self.assertEqual(result, {"web": ["general"], "workers": ["general"]})


class ReloadAcrossProcessesTests(SettingsFileMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        # Two processes that read the same file when they started.
        self.web = self.make_settings()
        self.worker = self.make_settings()

    def test_first_check_adopts_the_generation_without_reloading(self) -> None:
        with patch.object(self.web, "load_config_from_file") as load:
            self.assertFalse(check_config_reload(self.web, force=True))
        load.assert_not_called()
        self.assertEqual(self.web.config_generation, 0)

    def test_first_check_reloads_when_a_generation_was_applied_before(self) -> None:
        # The process may have started before the file was changed and applied.
        ConfigGeneration.objects.create(pk=ConfigGeneration.SINGLETON_PK, generation=3)
        self.write_settings(BASE_YAML.replace("25", "40"))
        self.assertTrue(check_config_reload(self.web, force=True))
        self.assertEqual(self.web.timeout_timer, 40)
        self.assertEqual(self.web.config_generation, 3)

    def test_apply_reloads_this_process_now_and_the_others_on_their_next_check(self) -> None:
        check_config_reload(self.web, force=True)
        check_config_reload(self.worker, force=True)
        self.write_settings(BASE_YAML.replace("25", "40"))

        result = request_config_reload(self.web)

        self.assertEqual(result.generation, 1)
        self.assertEqual(result.changed, ["general.timeout_timer"])
        self.assertEqual(result.restart_needed, {})
        self.assertEqual(self.web.timeout_timer, 40)
        self.assertEqual(self.web.config_generation, 1)
        # The worker checked less than CHECK_SECONDS ago.
        self.assertFalse(check_config_reload(self.worker))
        self.assertEqual(self.worker.timeout_timer, 25)
        self.worker.config_checked_at -= config_reload.CHECK_SECONDS
        self.assertTrue(check_config_reload(self.worker))
        self.assertEqual(self.worker.timeout_timer, 40)
        self.assertEqual(self.worker.config_generation, 1)
        # Nothing new: no reload.
        with patch.object(self.worker, "load_config_from_file") as load:
            self.assertFalse(check_config_reload(self.worker, force=True))
        load.assert_not_called()

        row = ConfigGeneration.objects.get()
        self.assertEqual(row.changed_keys, ["general.timeout_timer"])
        self.assertIsNotNone(row.requested_at)

    def test_restart_needed_compares_with_the_settings_read_at_start(self) -> None:
        self.write_settings(BASE_YAML.replace("8090", "8091"))
        first = request_config_reload(self.web)
        self.assertEqual(first.restart_needed, {"server": ["webserver.bind_port"]})
        # Applying again changes nothing more, but the port is still not the one the server started with.
        second = request_config_reload(self.web)
        self.assertEqual(second.changed, [])
        self.assertEqual(second.restart_needed, {"server": ["webserver.bind_port"]})
        self.assertEqual(second.generation, 2)

    def test_file_that_cannot_be_loaded_keeps_the_settings_and_is_not_retried(self) -> None:
        check_config_reload(self.worker, force=True)
        self.write_settings("general: [unclosed\n")
        ConfigGeneration.objects.create(pk=ConfigGeneration.SINGLETON_PK, generation=1)

        with self.assertLogs("viewer.services.config_reload", "ERROR"):
            self.assertFalse(check_config_reload(self.worker, force=True))
        self.assertEqual(self.worker.timeout_timer, 25)
        self.assertEqual(self.worker.config_generation, 1)
        with patch.object(self.worker, "load_config_from_file") as load:
            self.assertFalse(check_config_reload(self.worker, force=True))
        load.assert_not_called()

    def test_saved_crawler_defaults_stay_applied_over_the_reloaded_file(self) -> None:
        CrawlerDefaults.objects.create(pk=CrawlerDefaults.SINGLETON_PK, replace_metadata=True)
        self.assertFalse(self.worker.replace_metadata)
        check_config_reload(self.worker, force=True)
        from viewer.services.crawler_defaults import refresh_crawler_defaults

        refresh_crawler_defaults(self.worker, force=True)
        self.assertTrue(self.worker.replace_metadata)

        self.write_settings(BASE_YAML.replace("25", "40"))
        request_config_reload(self.web)
        self.worker.config_checked_at -= config_reload.CHECK_SECONDS
        self.assertTrue(check_config_reload(self.worker))
        self.assertEqual(self.worker.timeout_timer, 40)
        self.assertTrue(self.worker.replace_metadata)


class ConfigReloadMiddlewareTests(GlobalSettingsUntouchedMixin, TestCase):
    def test_each_request_checks_the_global_settings(self) -> None:
        with (
            patch("viewer.services.config_reload.check_config_reload") as check,
            patch("viewer.services.crawler_defaults.refresh_crawler_defaults") as refresh,
        ):
            response = Client().get(reverse("viewer:main-page"))
        self.assertEqual(response.status_code, 200)
        check.assert_called_once_with(settings.CRAWLER_SETTINGS)
        refresh.assert_called_once_with(settings.CRAWLER_SETTINGS)

    def test_the_checks_do_not_add_queries_to_the_tests(self) -> None:
        # conftest.py turns them off: they'd break the tests that count queries, depending on when they run.
        with CaptureQueriesContext(connection) as queries:
            Client().get(reverse("viewer:main-page"))
        tables = (ConfigGeneration._meta.db_table, CrawlerDefaults._meta.db_table)
        self.assertEqual([q["sql"] for q in queries if any(table in q["sql"] for table in tables)], [])

    def test_a_failed_check_does_not_break_the_request(self) -> None:
        with (
            patch("viewer.services.config_reload.check_config_reload", side_effect=RuntimeError("boom")),
            self.assertLogs("viewer.middleware", "ERROR"),
        ):
            response = Client().get(reverse("viewer:main-page"))
        self.assertEqual(response.status_code, 200)


class ReloadToolsTests(SettingsFileMixin, TestCase):
    superuser: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.superuser = User.objects.create_superuser("reload_super", "s@example.com", "password")

    def setUp(self) -> None:
        super().setUp()
        self.tool_settings = self.make_settings()
        patcher = patch("viewer.views.admin_tools.crawler_settings", self.tool_settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = Client()
        self.client.force_login(self.superuser)

    def test_apply_reports_changes_and_restarts(self) -> None:
        self.write_settings(BASE_YAML.replace("25", "40").replace("8090", "8091"))
        response = self.client.post(reverse("viewer:tools-api", args=["reload_settings"]))
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["generation"], 1)
        self.assertEqual(payload["changed"], ["general.timeout_timer", "webserver.bind_port"])
        self.assertEqual(payload["restart_needed"], {"server": ["webserver.bind_port"]})
        self.assertIn("Restart the server process itself", payload["message"])
        self.assertEqual(self.tool_settings.timeout_timer, 40)
        self.assertEqual(ConfigGeneration.objects.get().requested_by, self.superuser)

    def test_invalid_file_is_not_applied(self) -> None:
        self.write_settings("general:\n  timeout_timer: not-a-number\n")
        response = self.client.post(reverse("viewer:tools-api", args=["reload_settings"]))
        self.assertEqual(response.status_code, 400)
        self.assertIn("nothing was reloaded", response.json()["error"])
        self.assertFalse(ConfigGeneration.objects.exists())
        self.assertEqual(self.tool_settings.timeout_timer, 25)

    def test_status_lists_the_generation_each_worker_loaded(self) -> None:
        ConfigGeneration.objects.create(
            pk=ConfigGeneration.SINGLETON_PK,
            generation=3,
            requested_at=django_tz.now(),
            requested_by=self.superuser,
            changed_keys=["general.timeout_timer"],
            restart_needed={},
        )
        now = django_tz.now()
        WorkerProcess.objects.create(pid=11, hostname="a", status="running", last_heartbeat=now, config_generation=3)
        WorkerProcess.objects.create(pid=12, hostname="a", status="running", last_heartbeat=now, config_generation=2)
        WorkerProcess.objects.create(
            pid=13, hostname="a", status="running", last_heartbeat=now - timedelta(minutes=5)
        )

        response = self.client.get(reverse("viewer:tools-api", args=["config_reload_status"]))
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload["generation"], 3)
        self.assertEqual(payload["requested_by"], "reload_super")
        self.assertEqual([w["pid"] for w in payload["workers"]], [11, 12])
        self.assertEqual(payload["workers_current"], 1)


class RunnerConfigGenerationTests(GlobalSettingsUntouchedMixin, TestCase):
    def test_heartbeat_reports_the_loaded_generation(self) -> None:
        cfg = Settings(load_from_disk=False)
        with patch("pandabackup.settings.configure_database"):
            runner = WorkerRunner(cfg, enable_schedulers=False)
        cfg.config_generation = 4
        with (
            patch.object(runner, "sync_schedulers_state"),
            patch.object(runner, "check_stuck_jobs"),
            patch.object(runner, "sync_monitored_links"),
        ):
            runner.update_heartbeat(force=True)
        self.assertEqual(WorkerProcess.objects.get(pid=runner.pid).config_generation, 4)

    def test_refresh_settings_checks_the_file_and_the_crawler_defaults(self) -> None:
        cfg = Settings(load_from_disk=False)
        with patch("pandabackup.settings.configure_database"):
            runner = WorkerRunner(cfg, enable_schedulers=False)
        with (
            patch("viewer.services.config_reload.check_config_reload") as check,
            patch("viewer.services.crawler_defaults.refresh_crawler_defaults", return_value=False) as refresh,
        ):
            runner.refresh_settings(force=True)
        check.assert_called_once_with(cfg, force=True)
        refresh.assert_called_once_with(cfg, force=True)
