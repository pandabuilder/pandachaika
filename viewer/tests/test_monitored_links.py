# -*- coding: utf-8 -*-
import threading
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse

import django.utils.timezone as django_tz
from core.base.setup import Settings
from viewer.models import MonitoredLink, Provider, WantedGallery
from workers.models import SchedulerState, TaskQueue
from viewer.templatetags.dict_key import dict_key
from viewer.tests.support import mute_db_log_handler
from workers.runner import WorkerRunner

User = get_user_model()


class MonitoredLinkModelTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user = User.objects.create_user(username="linkuser", password="password123")
        cls.provider = Provider.objects.create(name="Test Provider", slug="test-prov")

    def test_save_creates_scheduler_state(self):
        link = MonitoredLink.objects.create(
            name="RSS Feed",
            url="https://example.com/feed.xml",
            frequency=timedelta(minutes=30),
            provider=self.provider,
            enabled=True,
            auto_start=False,
            user=self.user,
        )
        state = SchedulerState.objects.filter(name=link.scheduler_name).first()
        self.assertIsNotNone(state)
        self.assertEqual(state.cycle_timer, 1800.0)
        self.assertEqual(state.display_name, f"MonitoredLink: {link.name}")
        self.assertEqual(state.command_requested, "reload")

    def test_priority_default_and_custom(self):
        link_default = MonitoredLink.objects.create(
            name="Default Priority",
            url="https://example.com/def.xml",
            frequency=timedelta(minutes=10),
        )
        self.assertEqual(link_default.priority, 10)

        link_custom = MonitoredLink.objects.create(
            name="Custom Priority",
            url="https://example.com/custom.xml",
            frequency=timedelta(minutes=10),
            priority=5,
        )
        self.assertEqual(link_custom.priority, 5)

    def test_save_auto_start_requests_start_command(self):
        link = MonitoredLink.objects.create(
            name="Auto Link",
            url="https://example.com/auto.xml",
            frequency=timedelta(hours=1),
            enabled=True,
            auto_start=True,
        )
        state = SchedulerState.objects.get(name=link.scheduler_name)
        self.assertEqual(state.command_requested, "start")
        self.assertEqual(state.command_arg, "3600.0")

    def test_save_disabled_requests_stop_command(self):
        link = MonitoredLink.objects.create(
            name="Disabled Link",
            url="https://example.com/disabled.xml",
            frequency=timedelta(hours=2),
            enabled=False,
            auto_start=True,
        )
        state = SchedulerState.objects.get(name=link.scheduler_name)
        self.assertEqual(state.command_requested, "stop")

    def test_start_running_requests_command(self):
        link = MonitoredLink.objects.create(
            name="Start Test",
            url="https://example.com/start.xml",
            frequency=timedelta(minutes=15),
            enabled=True,
        )
        link.start_running()
        state = SchedulerState.objects.get(name=link.scheduler_name)
        self.assertEqual(state.command_requested, "start")
        self.assertEqual(state.command_arg, "900.0")

    def test_stop_running_requests_command(self):
        link = MonitoredLink.objects.create(
            name="Stop Test",
            url="https://example.com/stop.xml",
            frequency=timedelta(minutes=15),
            enabled=True,
        )
        link.stop_running()
        state = SchedulerState.objects.get(name=link.scheduler_name)
        self.assertEqual(state.command_requested, "stop")

    def test_force_run_requests_command(self):
        link = MonitoredLink.objects.create(
            name="Force Run Test",
            url="https://example.com/force.xml",
            frequency=timedelta(minutes=15),
            enabled=True,
        )
        link.force_run()
        state = SchedulerState.objects.get(name=link.scheduler_name)
        self.assertEqual(state.command_requested, "force_run")

    def test_delete_requests_delete_command_and_removes_link(self):
        link = MonitoredLink.objects.create(
            name="Delete Test",
            url="https://example.com/delete.xml",
            frequency=timedelta(minutes=15),
            enabled=True,
        )
        sched_name = link.scheduler_name
        link_pk = link.pk
        link.delete()

        self.assertFalse(MonitoredLink.objects.filter(pk=link_pk).exists())
        state = SchedulerState.objects.filter(name=sched_name).first()
        self.assertIsNotNone(state)
        self.assertEqual(state.command_requested, "delete")

    def test_is_running_property(self):
        link = MonitoredLink.objects.create(
            name="Running Check",
            url="https://example.com/run.xml",
            frequency=timedelta(hours=1),
            enabled=True,
        )
        self.assertFalse(link.is_running)

        SchedulerState.objects.filter(name=link.scheduler_name).update(
            is_running=True,
            last_heartbeat=django_tz.now(),
        )
        self.assertTrue(link.is_running)


class MonitoredLinkWorkerRunnerTests(TestCase):

    def setUp(self):
        # The link monitor threads can't see the test's links and log that, committed, on their own connection.
        mute_db_log_handler(self)
        self.settings = Settings(load_from_disk=False)
        self.settings.is_worker_process = True
        self.settings.monitored_links.enable = True
        self.runner = WorkerRunner(
            settings=self.settings,
            enable_schedulers=True,
        )
        # Ensure fresh timed_link_monitors list
        self.settings.workers.timed_link_monitors = []

    def tearDown(self):
        # Stop any running threads and wait for them to finish
        for lm in list(self.settings.workers.timed_link_monitors):
            lm.stop_running(force_local=True)
            if lm.job_thread and lm.job_thread.is_alive():
                lm.job_thread.join(timeout=2.0)
        self.settings.workers.timed_link_monitors = []
        # Monitors of deleted or pruned links are already off that list, but their threads may still be finishing.
        for thread in threading.enumerate():
            if thread.name.startswith("link_monitor_"):
                thread.join(timeout=2.0)

    def test_worker_runner_handles_start_for_new_link(self):
        link = MonitoredLink.objects.create(
            name="Dynamic Link",
            url="https://example.com/dynamic.xml",
            frequency=timedelta(minutes=10),
            enabled=True,
            auto_start=True,
        )
        self.assertEqual(len(self.settings.workers.timed_link_monitors), 0)

        # Worker runner processes scheduler commands
        self.runner.check_scheduler_commands()

        # Monitor should be dynamically created and running locally
        self.assertEqual(len(self.settings.workers.timed_link_monitors), 1)
        monitor = self.settings.workers.timed_link_monitors[0]
        self.assertEqual(monitor.monitored_link.pk, link.pk)
        self.assertEqual(monitor.timer, 600.0)
        self.assertTrue(monitor.is_running_locally())

        state = SchedulerState.objects.get(name=link.scheduler_name)
        self.assertEqual(state.command_requested, "")
        self.assertTrue(state.is_running)

    def test_worker_runner_handles_stop(self):
        link = MonitoredLink.objects.create(
            name="Stop Dyn Link",
            url="https://example.com/stopdyn.xml",
            frequency=timedelta(minutes=10),
            enabled=True,
            auto_start=True,
        )
        self.runner.check_scheduler_commands()
        monitor = self.settings.workers.timed_link_monitors[0]
        self.assertTrue(monitor.is_running_locally())

        # Now dispatch stop command
        link.stop_running()
        self.runner.check_scheduler_commands()

        self.assertFalse(monitor.is_running_locally())
        state = SchedulerState.objects.get(name=link.scheduler_name)
        self.assertFalse(state.is_running)
        self.assertEqual(state.command_requested, "")

    def test_worker_runner_handles_reload_updates_frequency(self):
        link = MonitoredLink.objects.create(
            name="Reload Dyn Link",
            url="https://example.com/reloaddyn.xml",
            frequency=timedelta(minutes=10),
            enabled=True,
            auto_start=True,
        )
        self.runner.check_scheduler_commands()
        monitor = self.settings.workers.timed_link_monitors[0]
        self.assertEqual(monitor.timer, 600.0)

        # Update frequency to 2 hours (7200s)
        link.frequency = timedelta(hours=2)
        link.save()

        self.runner.check_scheduler_commands()
        self.assertEqual(monitor.timer, 7200.0)
        self.assertTrue(monitor.is_running_locally())

    def test_worker_runner_handles_reload_when_disabled(self):
        link = MonitoredLink.objects.create(
            name="Disable Dyn Link",
            url="https://example.com/disable.xml",
            frequency=timedelta(minutes=10),
            enabled=True,
            auto_start=True,
        )
        self.runner.check_scheduler_commands()
        monitor = self.settings.workers.timed_link_monitors[0]
        self.assertTrue(monitor.is_running_locally())

        link.enabled = False
        link.save()

        self.runner.check_scheduler_commands()
        self.assertFalse(monitor.is_running_locally())

    def test_worker_runner_handles_delete(self):
        link = MonitoredLink.objects.create(
            name="Delete Dyn Link",
            url="https://example.com/deldyn.xml",
            frequency=timedelta(minutes=10),
            enabled=True,
            auto_start=True,
        )
        sched_name = link.scheduler_name
        self.runner.check_scheduler_commands()
        self.assertEqual(len(self.settings.workers.timed_link_monitors), 1)

        link.delete()
        self.runner.check_scheduler_commands()

        self.assertEqual(len(self.settings.workers.timed_link_monitors), 0)
        self.assertFalse(SchedulerState.objects.filter(name=sched_name).exists())

    def test_worker_runner_sync_monitored_links_cleans_deleted(self):
        link = MonitoredLink.objects.create(
            name="Prune Link",
            url="https://example.com/prune.xml",
            frequency=timedelta(minutes=5),
            enabled=True,
            auto_start=True,
        )
        self.runner.check_scheduler_commands()
        self.assertEqual(len(self.settings.workers.timed_link_monitors), 1)

        # Delete row directly from DB without model delete() command
        MonitoredLink.objects.filter(pk=link.pk).delete()
        self.runner.sync_monitored_links()

        self.assertEqual(len(self.settings.workers.timed_link_monitors), 0)

    @patch("core.workers.link_monitor.close_old_connections")
    def test_link_monitor_enqueues_with_configured_priority(self, _mock_close):
        from core.workers.link_monitor import LinkMonitor

        link = MonitoredLink.objects.create(
            name="Priority Queue Test",
            url="https://example.com/priority.xml",
            frequency=timedelta(minutes=10),
            enabled=True,
            priority=3,
        )
        web_queue = MagicMock()
        monitor = LinkMonitor(
            settings=self.settings,
            link_monitor_id=link.pk,
            name=link.name,
            timer=link.frequency,
            monitored_link=link,
            web_queue=web_queue,
        )
        with patch.object(monitor, "wait_until_next_run", return_value=0), \
             patch.object(monitor.stop, "wait", side_effect=[False, True]), \
             patch.object(monitor, "update_last_run"):
            monitor.job()

        web_queue.enqueue_args_list.assert_called_once()
        _, kwargs = web_queue.enqueue_args_list.call_args
        self.assertEqual(kwargs.get("priority"), 3)

    @patch("core.workers.link_monitor.close_old_connections")
    def test_link_monitor_enqueues_with_default_priority(self, _mock_close):
        from core.workers.link_monitor import LinkMonitor

        link = MonitoredLink.objects.create(
            name="Default Priority Queue Test",
            url="https://example.com/default-priority.xml",
            frequency=timedelta(minutes=10),
            enabled=True,
        )
        web_queue = MagicMock()
        monitor = LinkMonitor(
            settings=self.settings,
            link_monitor_id=link.pk,
            name=link.name,
            timer=link.frequency,
            monitored_link=link,
            web_queue=web_queue,
        )
        with patch.object(monitor, "wait_until_next_run", return_value=0), \
             patch.object(monitor.stop, "wait", side_effect=[False, True]), \
             patch.object(monitor, "update_last_run"):
            monitor.job()

        web_queue.enqueue_args_list.assert_called_once()
        _, kwargs = web_queue.enqueue_args_list.call_args
        self.assertEqual(kwargs.get("priority"), 10)


class MonitoredLinkViewsTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user = User.objects.create_user(username="viewer_user", password="password123")
        cls.user.user_permissions.add(
            *Permission.objects.filter(
                codename__in=[
                    "view_monitored_links",
                    "add_monitoredlink",
                    "change_monitoredlink",
                    "delete_monitoredlink",
                ]
            )
        )
        cls.provider = Provider.objects.create(name="Main Provider", slug="main-prov")

    def setUp(self):
        self.client = Client()
        self.client.force_login(self.user)

    def test_monitored_links_view_requires_permission(self):
        anon_client = Client()
        res = anon_client.get(reverse("viewer:monitored-links"))
        # PermissionRequiredMixin redirects anonymous users to login
        self.assertEqual(res.status_code, 302)

    def test_monitored_links_view_returns_200(self):
        link = MonitoredLink.objects.create(
            name="Feed A",
            url="https://example.com/a.xml",
            frequency=timedelta(minutes=30),
            provider=self.provider,
            enabled=True,
            stop_page=None,
        )
        link_zero = MonitoredLink.objects.create(
            name="Feed Zero",
            url="https://example.com/zero.xml",
            frequency=timedelta(minutes=30),
            provider=self.provider,
            enabled=True,
            stop_page=0,
        )
        res = self.client.get(reverse("viewer:monitored-links"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Feed A")
        self.assertContains(res, "https://example.com/a.xml")
        self.assertContains(res, "Feed Zero")

    def test_monitored_links_view_filtering(self):
        MonitoredLink.objects.create(
            name="Alpha RSS",
            url="https://alpha.com/feed",
            frequency=timedelta(minutes=10),
            provider=self.provider,
            enabled=True,
            auto_start=True,
        )
        MonitoredLink.objects.create(
            name="Beta RSS",
            url="https://beta.com/feed",
            frequency=timedelta(minutes=60),
            provider=None,
            enabled=False,
            auto_start=False,
        )

        # Search by name
        res = self.client.get(reverse("viewer:monitored-links"), {"name": "Alpha"})
        self.assertContains(res, "Alpha RSS")
        self.assertNotContains(res, "Beta RSS")

        # Filter by enabled
        res_disabled = self.client.get(reverse("viewer:monitored-links"), {"enabled": "no"})
        self.assertContains(res_disabled, "Beta RSS")
        self.assertNotContains(res_disabled, "Alpha RSS")

    def test_monitored_links_view_filtering_by_priority(self):
        MonitoredLink.objects.create(
            name="Priority 5 Feed",
            url="https://p5.com/feed",
            frequency=timedelta(minutes=10),
            priority=5,
        )
        MonitoredLink.objects.create(
            name="Priority 20 Feed",
            url="https://p20.com/feed",
            frequency=timedelta(minutes=10),
            priority=20,
        )

        res_p5 = self.client.get(reverse("viewer:monitored-links"), {"priority": "5"})
        self.assertContains(res_p5, "Priority 5 Feed")
        self.assertNotContains(res_p5, "Priority 20 Feed")

        res_p20 = self.client.get(reverse("viewer:monitored-links"), {"priority": "20"})
        self.assertContains(res_p20, "Priority 20 Feed")
        self.assertNotContains(res_p20, "Priority 5 Feed")

    def test_monitored_links_view_sorting_by_priority(self):
        MonitoredLink.objects.create(
            name="Low Priority Feed",
            url="https://low.com/feed",
            frequency=timedelta(minutes=10),
            priority=30,
        )
        MonitoredLink.objects.create(
            name="High Priority Feed",
            url="https://high.com/feed",
            frequency=timedelta(minutes=10),
            priority=1,
        )

        res_asc = self.client.get(reverse("viewer:monitored-links"), {"sort": "priority", "asc_desc": "asc"})
        self.assertEqual(res_asc.status_code, 200)
        results = list(res_asc.context["results"])
        self.assertEqual(results[0].name, "High Priority Feed")
        self.assertEqual(results[1].name, "Low Priority Feed")

        res_desc = self.client.get(reverse("viewer:monitored-links"), {"sort": "priority", "asc_desc": "desc"})
        self.assertEqual(res_desc.status_code, 200)
        results_desc = list(res_desc.context["results"])
        self.assertEqual(results_desc[0].name, "Low Priority Feed")
        self.assertEqual(results_desc[1].name, "High Priority Feed")

    def test_monitored_links_inline_create(self):
        post_data = {
            "name": "New Inline Link",
            "url": "https://example.com/inline",
            "provider": self.provider.pk,
            "frequency": "00:45:00",
            "priority": 7,
            "enabled": True,
            "auto_start": True,
            "submit-monitored-link": "1",
        }
        res = self.client.post(reverse("viewer:monitored-links"), post_data)
        self.assertEqual(res.status_code, 302)

        link = MonitoredLink.objects.filter(name="New Inline Link").first()
        self.assertIsNotNone(link)
        self.assertEqual(link.frequency, timedelta(minutes=45))
        self.assertEqual(link.priority, 7)
        self.assertTrue(link.enabled)
        self.assertEqual(link.user, self.user)

    def test_create_monitored_link_view(self):
        res = self.client.get(reverse("viewer:col-create-monitored-link"))
        self.assertEqual(res.status_code, 200)

        post_data = {
            "name": "Page Created Link",
            "url": "https://example.com/page",
            "frequency": "01:30:00",
            "enabled": True,
        }
        res_post = self.client.post(reverse("viewer:col-create-monitored-link"), post_data)
        self.assertEqual(res_post.status_code, 302)
        self.assertTrue(MonitoredLink.objects.filter(name="Page Created Link").exists())

    def test_edit_monitored_link_view(self):
        link = MonitoredLink.objects.create(
            name="Before Edit",
            url="https://example.com/before",
            frequency=timedelta(minutes=20),
            enabled=False,
            priority=10,
        )
        res = self.client.get(reverse("viewer:col-edit-monitored-link", args=[link.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Before Edit")

        post_data = {
            "name": "After Edit",
            "url": "https://example.com/after",
            "frequency": "02:00:00",
            "priority": 2,
            "enabled": True,
            "auto_start": True,
        }
        res_post = self.client.post(reverse("viewer:col-edit-monitored-link", args=[link.pk]), post_data)
        self.assertEqual(res_post.status_code, 302)

        link.refresh_from_db()
        self.assertEqual(link.name, "After Edit")
        self.assertEqual(link.frequency, timedelta(hours=2))
        self.assertEqual(link.priority, 2)
        self.assertTrue(link.enabled)

    def test_monitored_link_admin_configuration(self):
        from django.contrib.admin.sites import AdminSite
        from viewer.admin import MonitoredLinkAdmin

        site = AdminSite()
        admin = MonitoredLinkAdmin(MonitoredLink, site)
        self.assertIn("priority", admin.list_filter)
        self.assertIn("priority", admin.list_display)

    def test_delete_monitored_link_view(self):
        link = MonitoredLink.objects.create(
            name="To Be Deleted",
            url="https://example.com/delete-me",
            frequency=timedelta(minutes=10),
        )
        res_get = self.client.get(reverse("viewer:col-delete-monitored-link", args=[link.pk]))
        self.assertEqual(res_get.status_code, 200)
        self.assertContains(res_get, "To Be Deleted")

        res_post = self.client.post(reverse("viewer:col-delete-monitored-link", args=[link.pk]))
        self.assertEqual(res_post.status_code, 302)
        self.assertFalse(MonitoredLink.objects.filter(pk=link.pk).exists())

    def test_monitored_link_action_view(self):
        link = MonitoredLink.objects.create(
            name="Action Link",
            url="https://example.com/action",
            frequency=timedelta(minutes=25),
            enabled=True,
        )
        # Start
        res = self.client.post(reverse("viewer:col-monitored-link-action", args=[link.pk, "start"]))
        self.assertEqual(res.status_code, 302)
        state = SchedulerState.objects.get(name=link.scheduler_name)
        self.assertEqual(state.command_requested, "start")

        # Stop
        res = self.client.post(reverse("viewer:col-monitored-link-action", args=[link.pk, "stop"]))
        self.assertEqual(res.status_code, 302)
        state.refresh_from_db()
        self.assertEqual(state.command_requested, "stop")

        # Force run
        res = self.client.post(reverse("viewer:col-monitored-link-action", args=[link.pk, "force_run"]))
        self.assertEqual(res.status_code, 302)
        state.refresh_from_db()
        self.assertEqual(state.command_requested, "force_run")

    def test_monitored_link_action_view_rejects_get(self):
        link = MonitoredLink.objects.create(
            name="GET Action Link",
            url="https://example.com/get-action",
            frequency=timedelta(minutes=25),
            enabled=True,
        )
        res = self.client.get(reverse("viewer:col-monitored-link-action", args=[link.pk, "start"]))
        self.assertEqual(res.status_code, 405)
        self.assertFalse(
            SchedulerState.objects.filter(name=link.scheduler_name, command_requested="start").exists()
        )

    def test_monitored_links_inline_actions_ignore_get_parameters(self):
        link = MonitoredLink.objects.create(
            name="Inline GET Link",
            url="https://example.com/inline-get",
            frequency=timedelta(minutes=25),
        )
        res = self.client.get(reverse("viewer:monitored-links"), {"action": "delete", "id": link.pk})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(MonitoredLink.objects.filter(pk=link.pk).exists())

    def test_monitored_links_inline_actions_via_post(self):
        link = MonitoredLink.objects.create(
            name="Inline POST Link",
            url="https://example.com/inline-post",
            frequency=timedelta(minutes=25),
        )
        res = self.client.post(reverse("viewer:monitored-links"), {"action": "delete", "link_id": link.pk})
        self.assertEqual(res.status_code, 302)
        self.assertFalse(MonitoredLink.objects.filter(pk=link.pk).exists())

    def test_monitored_links_view_renders_last_run_and_next_run(self):
        link = MonitoredLink.objects.create(
            name="Run Feed",
            url="https://example.com/runfeed.xml",
            frequency=timedelta(hours=1),
            enabled=True,
        )
        now = django_tz.now()
        past = now - timedelta(minutes=15)
        future = now + timedelta(minutes=45)
        SchedulerState.objects.filter(name=link.scheduler_name).update(
            last_run=past,
            next_run=future,
            is_running=True,
            last_heartbeat=now,
        )

        res = self.client.get(reverse("viewer:monitored-links"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Run Feed")
        self.assertContains(res, past.strftime("%y-%m-%d"))
        self.assertContains(res, future.strftime("%y-%m-%d"))

    def test_monitored_links_view_backfills_last_run_from_task_queue(self):
        link = MonitoredLink.objects.create(
            name="Backfill Link",
            url="https://example.com/backfill.xml",
            frequency=timedelta(hours=1),
            enabled=True,
        )
        # Ensure SchedulerState exists with null last_run
        SchedulerState.objects.filter(name=link.scheduler_name).update(last_run=None, next_run=None)

        task_finished = django_tz.now() - timedelta(minutes=20)
        TaskQueue.objects.create(
            task_type="web_crawler",
            args=[link.url, "-wanted"],
            status=TaskQueue.Status.COMPLETED,
            finished_at=task_finished,
        )

        res = self.client.get(reverse("viewer:monitored-links"))
        self.assertEqual(res.status_code, 200)
        state = SchedulerState.objects.get(name=link.scheduler_name)
        self.assertIsNotNone(state.last_run)
        self.assertIsNotNone(state.next_run)
        self.assertEqual(state.last_run, task_finished)
        self.assertContains(res, task_finished.strftime("%y-%m-%d"))

    def test_dict_key_templatetag(self):
        # Dictionary lookup
        self.assertEqual(dict_key({"a": 10, "b": 20}, "a"), 10)
        self.assertEqual(dict_key({"a": 10}, "c"), "")
        self.assertEqual(dict_key(None, "a"), "")

    def test_wanted_gallery_select_autocomplete_view(self):
        wg1 = WantedGallery.objects.create(title="Special Collection Art", public=True)
        wg2 = WantedGallery.objects.create(title="Secret Private Draft", public=False)
        wg3 = WantedGallery.objects.create(title="Another Japanese Comic", title_jpn="別の漫画", public=True)

        url = reverse("wanted-gallery-select-autocomplete")

        # Authenticated search by title
        res = self.client.get(url, {"q": "Special"})
        self.assertEqual(res.status_code, 200)
        self.assertIn(f"({wg1.pk}) (Special Collection Art)", res.content.decode("utf-8"))
        self.assertNotIn("Secret Private Draft", res.content.decode("utf-8"))

        # Authenticated search by japanese title
        res_jpn = self.client.get(url, {"q": "漫画"})
        self.assertEqual(res_jpn.status_code, 200)
        self.assertIn(f"({wg3.pk})", res_jpn.content.decode("utf-8"))

        # Authenticated search by pk
        res_pk = self.client.get(url, {"q": str(wg2.pk)})
        self.assertEqual(res_pk.status_code, 200)
        self.assertIn(f"({wg2.pk}) (Secret Private Draft)", res_pk.content.decode("utf-8"))

        # Anonymous user should only see public wanted galleries
        anon_client = Client()
        res_anon = anon_client.get(url, {"q": "Secret"})
        self.assertEqual(res_anon.status_code, 200)
        self.assertNotIn("Secret Private Draft", res_anon.content.decode("utf-8"))

    def test_monitored_link_create_and_edit_with_limited_wanted_galleries(self):
        from dal import autocomplete
        from viewer.forms import MonitoredLinkCreateOrEditForm

        wg1 = WantedGallery.objects.create(title="Target Wanted 1", public=True)
        wg2 = WantedGallery.objects.create(title="Target Wanted 2", public=True)

        form = MonitoredLinkCreateOrEditForm()
        widget = form.fields["limited_wanted_galleries"].widget
        self.assertIsInstance(widget, autocomplete.ModelAlightMultiple)
        self.assertEqual(widget.url, "/wanted-gallery-select-autocomplete/")

        # Verify pages render autocomplete media and widget
        res = self.client.get(reverse("viewer:monitored-links"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "autocomplete-light.js")
        self.assertContains(res, "autocomplete-select")

        # Create monitored link with limited_wanted_galleries
        post_data = {
            "name": "Limited Wanted Link",
            "url": "https://example.com/limited",
            "provider": self.provider.pk,
            "frequency": "01:00:00",
            "priority": 5,
            "enabled": True,
            "use_limited_wanted_galleries": True,
            "limited_wanted_galleries": [wg1.pk, wg2.pk],
            "submit-monitored-link": "1",
        }
        res_create = self.client.post(reverse("viewer:monitored-links"), post_data)
        self.assertEqual(res_create.status_code, 302)

        link = MonitoredLink.objects.get(name="Limited Wanted Link")
        self.assertTrue(link.use_limited_wanted_galleries)
        self.assertEqual(set(link.limited_wanted_galleries.values_list("pk", flat=True)), {wg1.pk, wg2.pk})

        # Edit monitored link to remove wg2
        edit_url = reverse("viewer:col-edit-monitored-link", args=[link.pk])
        res_edit_get = self.client.get(edit_url)
        self.assertEqual(res_edit_get.status_code, 200)
        self.assertContains(res_edit_get, "autocomplete-light.js")

        post_edit_data = {
            "name": "Limited Wanted Link",
            "url": "https://example.com/limited",
            "provider": self.provider.pk,
            "frequency": "01:00:00",
            "priority": 5,
            "enabled": True,
            "use_limited_wanted_galleries": True,
            "limited_wanted_galleries": [wg1.pk],
        }
        res_edit_post = self.client.post(edit_url, post_edit_data)
        self.assertEqual(res_edit_post.status_code, 302)

        link.refresh_from_db()
        self.assertEqual(set(link.limited_wanted_galleries.values_list("pk", flat=True)), {wg1.pk})


        # Sequence / tuple indexing
        t = ("item0", "item1", "item2")
        self.assertEqual(dict_key(t, 0), "item0")
        self.assertEqual(dict_key(t, 2), "item2")
        self.assertEqual(dict_key(t, "1"), "item1")
        self.assertEqual(dict_key(t, 99), "")

        # Object attribute lookup
        class Dummy:
            def __init__(self):
                self.title = "test"
        self.assertEqual(dict_key(Dummy(), "title"), "test")


class MonitoredLinksTemplateUnitTests(SimpleTestCase):

    def test_stop_page_column_rendering(self):
        from django.template import Context, Template

        template_snippet = (
            '{% for monitored_link in results %}'
            '<td>{{ monitored_link.stop_page|default_if_none:"-" }}</td>'
            '{% endfor %}'
        )
        t = Template(template_snippet)
        rendered = t.render(Context({
            "results": [
                {"stop_page": None},
                {"stop_page": 0},
                {"stop_page": 42},
            ]
        }))
        self.assertIn("<td>-</td>", rendered)
        self.assertIn("<td>0</td>", rendered)
        self.assertIn("<td>42</td>", rendered)

    def test_monitored_links_template_uses_default_if_none_for_stop_page(self):
        from django.template.loader import get_template

        template = get_template("viewer/collaborators/monitored_links.html")
        with open(template.origin.name, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn('monitored_link.stop_page|default_if_none:"-"', content)
        self.assertNotIn('monitored_link.stop_page|default:"-"', content)


class MonitoredLinkViewOnlyPermissionTests(TestCase):
    """Users with only view_monitored_links can see the list but not change anything."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user = User.objects.create_user(username="view_only_user", password="password123")
        cls.user.user_permissions.add(Permission.objects.get(codename="view_monitored_links"))
        cls.link = MonitoredLink.objects.create(
            name="Protected Link",
            url="https://example.com/protected",
            frequency=timedelta(minutes=10),
        )

    def setUp(self):
        self.client = Client()
        self.client.force_login(self.user)

    def test_list_is_visible_without_management_controls(self):
        res = self.client.get(reverse("viewer:monitored-links"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Protected Link")
        self.assertNotContains(res, reverse("viewer:col-create-monitored-link"))
        self.assertNotContains(res, reverse("viewer:col-edit-monitored-link", args=[self.link.pk]))
        self.assertNotContains(res, reverse("viewer:col-delete-monitored-link", args=[self.link.pk]))
        self.assertNotContains(res, reverse("viewer:col-monitored-link-action", args=[self.link.pk, "force_run"]))

    def test_cannot_create(self):
        post_data = {"name": "Nope", "url": "https://example.com/nope", "frequency": "00:10:00", "enabled": True}
        res = self.client.post(reverse("viewer:col-create-monitored-link"), post_data)
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("viewer:login"), res["Location"])
        res = self.client.post(reverse("viewer:monitored-links"), {**post_data, "submit-monitored-link": "1"})
        self.assertEqual(res.status_code, 403)
        self.assertFalse(MonitoredLink.objects.filter(name="Nope").exists())

    def test_cannot_edit(self):
        post_data = {"name": "Changed", "url": "https://example.com/protected", "frequency": "00:10:00"}
        res = self.client.post(reverse("viewer:col-edit-monitored-link", args=[self.link.pk]), post_data)
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("viewer:login"), res["Location"])
        self.link.refresh_from_db()
        self.assertEqual(self.link.name, "Protected Link")

    def test_cannot_delete(self):
        res = self.client.post(reverse("viewer:col-delete-monitored-link", args=[self.link.pk]))
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("viewer:login"), res["Location"])
        res = self.client.post(reverse("viewer:monitored-links"), {"action": "delete", "link_id": self.link.pk})
        self.assertEqual(res.status_code, 403)
        self.assertTrue(MonitoredLink.objects.filter(pk=self.link.pk).exists())

    def test_cannot_run_actions(self):
        def scheduler_command():
            state = SchedulerState.objects.filter(name=self.link.scheduler_name).first()
            return state.command_requested if state else None

        command_before = scheduler_command()
        for action in ("start", "stop", "force_run"):
            res = self.client.post(reverse("viewer:col-monitored-link-action", args=[self.link.pk, action]))
            self.assertEqual(res.status_code, 403, action)
            res = self.client.post(reverse("viewer:monitored-links"), {"action": action, "link_id": self.link.pk})
            self.assertEqual(res.status_code, 403, action)
        self.assertEqual(scheduler_command(), command_before)
