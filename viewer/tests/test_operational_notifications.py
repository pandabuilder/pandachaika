"""Operational notifications: failed tasks, provider bans, scheduler errors, file check issues, new submissions."""

import datetime
import time
import typing
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.base import utilities
from core.workers.schedulers import BaseScheduler
from viewer.models import ArchiveFileCheck, NotificationDelivery
from viewer.notifications import dispatch
from viewer.notifications.events import (
    FILE_CHECK_ISSUES,
    PROVIDER_BANNED,
    SCHEDULER_ERROR,
    SUBMISSION_NEW,
    TASK_FAILED,
    WANTED_GALLERY_FOUND,
    user_can_receive,
)
from viewer.notifications.forms import NotificationChannelForm
from viewer.notifications.payloads import build_message
from viewer.services.archive_file_check import run_file_check
from viewer.tests.factories import ArchiveFactory
from viewer.tests.support import TempMediaMixin
from viewer.tests.test_notifications import NotificationTestMixin, grant, response
from workers.models import SchedulerState, TaskQueue
from workers.tests.factories import TaskQueueFactory

Status = NotificationDelivery.Status


class OperationalTestMixin(NotificationTestMixin):
    @classmethod
    def make_staff(cls, username: str = "staff") -> User:
        user = cls.make_user(username, wanted=False)
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        return user

    def setUp(self) -> None:
        super().setUp()  # type: ignore[misc]
        # The receivers use the global settings.
        notifications = settings.CRAWLER_SETTINGS.notifications
        for name, value in (("enable", True), ("operational_cooldown_minutes", 60.0)):
            patcher = mock.patch.object(notifications, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)  # type: ignore[attr-defined]


class ThrottleTests(OperationalTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.channel = cls.make_channel(cls.make_staff(), event_types=[SCHEDULER_ERROR])

    def setUp(self):
        super().setUp()
        self.cs = self.make_settings()
        self.cs.notifications.operational_cooldown_minutes = 60

    def queue(self, error: str = "Boom") -> NotificationDelivery:
        return dispatch.queue_scheduler_error("auto_updater", error, self.cs)[0]

    def test_occurrences_are_merged_while_not_sent(self):
        first = self.queue("First")
        second = self.queue("Second")
        self.assertEqual(first.pk, second.pk)
        second.refresh_from_db()
        self.assertEqual(second.dedup_key, "scheduler.error:auto_updater#1")
        self.assertEqual(second.status, Status.PENDING)
        self.assertLessEqual(second.next_attempt_at, timezone.now())
        self.assertEqual(second.context["error_count"], 2)
        self.assertEqual([x["error"] for x in second.context["errors"]], ["First", "Second"])

    def test_after_a_notification_was_sent_the_next_one_waits_for_the_cooldown(self):
        first = self.queue()
        sent_at = timezone.now() - datetime.timedelta(minutes=10)
        NotificationDelivery.objects.filter(pk=first.pk).update(status=Status.SENT, sent_at=sent_at)

        second = self.queue("Again")
        third = self.queue("And again")
        self.assertNotEqual(second.pk, first.pk)
        self.assertEqual(second.pk, third.pk)
        second.refresh_from_db()
        self.assertEqual(second.dedup_key, "scheduler.error:auto_updater#2")
        self.assertEqual(second.next_attempt_at, sent_at + datetime.timedelta(minutes=60))
        self.assertEqual(second.context["error_count"], 2)

    def test_the_cooldown_is_over(self):
        first = self.queue()
        NotificationDelivery.objects.filter(pk=first.pk).update(
            status=Status.SENT, sent_at=timezone.now() - datetime.timedelta(hours=2)
        )
        self.assertLessEqual(self.queue().next_attempt_at, timezone.now())

    def test_a_cancelled_notification_does_not_delay_the_next_one(self):
        first = self.queue()
        NotificationDelivery.objects.filter(pk=first.pk).update(status=Status.CANCELLED)
        self.assertLessEqual(self.queue().next_attempt_at, timezone.now())

    def test_without_cooldown(self):
        self.cs.notifications.operational_cooldown_minutes = 0
        first = self.queue()
        NotificationDelivery.objects.filter(pk=first.pk).update(status=Status.SENT, sent_at=timezone.now())
        self.assertLessEqual(self.queue().next_attempt_at, timezone.now())

    def test_each_subject_has_its_own_cooldown(self):
        self.queue()
        dispatch.queue_scheduler_error("link_monitor_1", "Other", self.cs)
        self.assertEqual(NotificationDelivery.objects.count(), 2)

    def test_lists_keep_the_latest_items_but_count_them_all(self):
        for number in range(NotificationDelivery.MAX_CONTEXT_LIST_ITEMS + 5):
            delivery = self.queue("Error {}".format(number))
        delivery.refresh_from_db()
        self.assertEqual(delivery.context["error_count"], NotificationDelivery.MAX_CONTEXT_LIST_ITEMS + 5)
        self.assertEqual(len(delivery.context["errors"]), NotificationDelivery.MAX_CONTEXT_LIST_ITEMS)
        self.assertEqual(delivery.context["errors"][-1]["error"], "Error {}".format(NotificationDelivery.MAX_CONTEXT_LIST_ITEMS + 4))

    def test_nothing_is_queued_when_notifications_are_disabled(self):
        self.cs.notifications.enable = False
        self.assertEqual(dispatch.queue_scheduler_error("auto_updater", "Boom", self.cs), [])


class PermissionTests(OperationalTestMixin, TestCase):
    def test_operational_events_are_for_staff(self):
        user = self.make_user("regular", wanted=False)
        staff = self.make_staff()
        for event in (TASK_FAILED, PROVIDER_BANNED, SCHEDULER_ERROR, FILE_CHECK_ISSUES):
            self.assertFalse(user_can_receive(user, event))
            self.assertTrue(user_can_receive(staff, event))

    def test_submissions_need_the_approve_permission(self):
        user = self.make_user("approver", wanted=False)
        self.assertFalse(user_can_receive(user, SUBMISSION_NEW))
        grant(user, "approve_gallery")
        self.assertTrue(user_can_receive(User.objects.get(pk=user.pk), SUBMISSION_NEW))

    def test_a_channel_of_a_user_who_is_not_staff_gets_nothing(self):
        self.make_channel(self.make_user("regular", wanted=False), event_types=[TASK_FAILED])
        TaskQueueFactory(status=TaskQueue.Status.PROCESSING).mark_failed("Boom")
        self.assertFalse(NotificationDelivery.objects.exists())

    def test_operational_events_are_not_selected_on_a_new_channel(self):
        user = self.make_staff()
        grant(user, "wanted_gallery_found")
        form = NotificationChannelForm(user=User.objects.get(pk=user.pk), kind="email", crawler_settings=self.make_settings())
        choices = [key for key, _ in typing.cast(typing.Any, form.fields["event_types"]).choices]
        self.assertIn(TASK_FAILED, choices)
        self.assertEqual(form.initial["event_types"], [WANTED_GALLERY_FOUND])


class TaskFailedTests(OperationalTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.channel = cls.make_channel(cls.make_staff(), event_types=[TASK_FAILED])

    def test_mark_failed_queues_a_notification_per_task_type(self):
        first = TaskQueueFactory(status=TaskQueue.Status.PROCESSING, reason="crawl")
        second = TaskQueueFactory(status=TaskQueue.Status.PROCESSING)
        other = TaskQueueFactory(status=TaskQueue.Status.PROCESSING, task_type="thumbnails_worker")
        self.assertTrue(first.mark_failed("ValueError: nope", "Traceback..."))
        self.assertTrue(second.mark_failed("Timed out"))
        self.assertTrue(other.mark_failed("Boom"))

        first.refresh_from_db()
        self.assertEqual((first.status, first.error_message, first.traceback), (TaskQueue.Status.FAILED, "ValueError: nope", "Traceback..."))
        crawler = NotificationDelivery.objects.get(dedup_key="task.failed:web_crawler#1")
        self.assertEqual(crawler.context["failed_count"], 2)
        self.assertEqual([x["id"] for x in crawler.context["tasks"]], [first.pk, second.pk])
        self.assertTrue(NotificationDelivery.objects.filter(dedup_key="task.failed:thumbnails_worker#1").exists())

        message = build_message(crawler, self.make_settings())
        self.assertEqual(message.title, "2 tasks failed: web_crawler")
        self.assertIn("#{} (".format(first.pk), message.message)
        self.assertIn("ValueError: nope [crawl]", message.message)
        self.assertEqual(message.url, "https://panda.example" + reverse("viewer:stats-workers"))
        self.assertEqual(message.data["failed_count"], 2)

    def test_a_task_that_already_finished_is_not_failed_again(self):
        task = TaskQueueFactory(status=TaskQueue.Status.CANCELLED)
        self.assertFalse(task.mark_failed("Boom"))
        self.assertFalse(NotificationDelivery.objects.exists())

    def test_tasks_failed_after_their_worker_died_too_often(self):
        task = TaskQueueFactory(status=TaskQueue.Status.PROCESSING, attempts=3, max_attempts=3, worker_pid=4242)
        retried = TaskQueueFactory(status=TaskQueue.Status.PROCESSING, attempts=1, max_attempts=3, worker_pid=4242)
        with self.captureOnCommitCallbacks(execute=True):
            requeued, failed = TaskQueue.release_interrupted(TaskQueue.objects.all(), reason="Worker died")
        self.assertEqual((requeued, failed), (1, 1))
        delivery = NotificationDelivery.objects.get()
        self.assertEqual([x["id"] for x in delivery.context["tasks"]], [task.pk])
        self.assertEqual(delivery.context["tasks"][0]["error"], "Worker died")
        retried.refresh_from_db()
        self.assertEqual(retried.status, TaskQueue.Status.PENDING)

    def test_a_failing_receiver_never_breaks_the_worker(self):
        task = TaskQueueFactory(status=TaskQueue.Status.PROCESSING)
        with mock.patch.object(dispatch, "queue_task_failed", side_effect=RuntimeError("database is gone")):
            self.assertTrue(task.mark_failed("Boom"))

    @mock.patch("viewer.notifications.channels.requests.post")
    def test_sent_by_the_dispatcher(self, post):
        post.return_value = response(200, {"status": 1})
        TaskQueueFactory(status=TaskQueue.Status.PROCESSING).mark_failed("Boom")
        result = dispatch.process_notifications(self.make_settings())
        self.assertEqual(result.sent, 1)
        self.assertEqual(post.call_args.kwargs["data"]["title"], "[panda.example] Task failed: web_crawler")


class ProviderBannedTests(OperationalTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.channel = cls.make_channel(cls.make_staff(), event_types=[PROVIDER_BANNED])

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(utilities.PROVIDER_COOLDOWN_UNTIL, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_new_ban_is_notified_once(self):
        utilities.set_provider_cooldown("fakku", 3600, url="https://fakku.example/g/1")
        # More requests hitting the same ban.
        utilities.set_provider_cooldown("fakku", 3500, url="https://fakku.example/g/2")
        delivery = NotificationDelivery.objects.get()
        self.assertEqual(delivery.context["ban_count"], 1)
        self.assertEqual(delivery.context["bans"][0]["url"], "https://fakku.example/g/1")

        message = build_message(delivery, self.make_settings())
        self.assertEqual(message.title, "Provider ban: fakku")
        self.assertIn("fakku banned the server for 1h, until ", message.message)
        self.assertIn("URL: https://fakku.example/g/1", message.message)

    def test_a_ban_another_worker_process_found_is_not_notified_again(self):
        utilities.set_provider_cooldown("fakku", 3600)
        utilities.PROVIDER_COOLDOWN_UNTIL.clear()
        utilities.set_provider_cooldown("fakku", 3600)
        self.assertEqual(NotificationDelivery.objects.get().context["ban_count"], 1)

    def test_a_ban_after_the_last_one_expired_is_notified(self):
        utilities.set_provider_cooldown("fakku", 3600)
        utilities.PROVIDER_COOLDOWN_UNTIL["fakku"] = time.time() - 1
        from workers.models import ProviderRateLimit

        ProviderRateLimit.objects.filter(name="fakku").update(cooldown_until=time.time() - 1)
        utilities.set_provider_cooldown("fakku", 120)
        delivery = NotificationDelivery.objects.get()
        self.assertEqual(delivery.context["ban_count"], 2)
        message = build_message(delivery, self.make_settings())
        self.assertEqual(message.title, "Provider banned 2 times: fakku")
        self.assertIn("fakku banned the server for 2m", message.message)


class SchedulerErrorTests(OperationalTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.channel = cls.make_channel(cls.make_staff(), event_types=[SCHEDULER_ERROR])

    def test_report_error(self):
        SchedulerState.objects.create(name="auto_updater", display_name="Auto Updater")
        scheduler = BaseScheduler(self.make_settings())
        scheduler.thread_name = "auto_updater"
        scheduler.report_error(ValueError("bad schedule"))
        scheduler.report_error("Traceback (most recent call last):\n  File...\nKeyError: 'x'")

        delivery = NotificationDelivery.objects.get()
        message = build_message(delivery, self.make_settings())
        self.assertEqual(message.title, "Scheduler error: Auto Updater")
        lines = message.message.splitlines()
        self.assertEqual(lines[0], "2 runs failed since the last notification.")
        # The newest first, and only the last line of a traceback.
        self.assertTrue(lines[1].endswith(": KeyError: 'x'"))
        self.assertTrue(lines[2].endswith(": ValueError: bad schedule"))

    def test_a_crashed_scheduler_is_reported(self):
        class Crashing(BaseScheduler):
            thread_name = "crashing"

            def job(self) -> None:
                raise RuntimeError("crash")

        # job_container closes the thread's connections: keep the test's.
        with self.assertLogs("core.workers.schedulers", "CRITICAL"), mock.patch("django.db.connections.close_all"):
            Crashing(self.make_settings()).job_container()
        delivery = NotificationDelivery.objects.get()
        self.assertEqual(delivery.context["errors"][0]["error"], "The scheduler stopped: RuntimeError: crash")


class FileCheckIssuesTests(TempMediaMixin, OperationalTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.channel = cls.make_channel(cls.make_staff(), event_types=[FILE_CHECK_ISSUES])

    def test_a_check_with_issues_is_notified(self):
        archive = ArchiveFactory(gallery=None, title="Lost archive", crc32="ABCD1234")
        check = ArchiveFileCheck.objects.create(scope=ArchiveFileCheck.Scope.ARCHIVES, archive_ids=[archive.pk])
        run_file_check(check.pk)

        delivery = NotificationDelivery.objects.get()
        self.assertEqual(delivery.dedup_key, "archive_file_check.issues:{}".format(check.pk))
        message = build_message(delivery, self.make_settings())
        self.assertEqual(message.title, "Archive file check #{}: 1 issue".format(check.pk))
        self.assertIn("Missing: 1,", message.message)
        self.assertIn("Archive #{} (Lost archive): File missing".format(archive.pk), message.message)
        self.assertTrue(message.url.endswith("?check={}".format(check.pk)))
        self.assertEqual(message.data["issues"][0]["archive_id"], archive.pk)

    def test_a_check_without_issues_is_not_notified(self):
        check = ArchiveFileCheck.objects.create(scope=ArchiveFileCheck.Scope.ARCHIVES, archive_ids=[])
        run_file_check(check.pk)
        self.assertFalse(NotificationDelivery.objects.exists())


def new_url(url: str) -> dict[str, str]:
    return {"url": url, "status": "new"}


class SubmissionTests(OperationalTestMixin, TestCase):
    def test_message(self):
        user = self.make_user("approver", wanted=False)
        grant(user, "approve_gallery")
        self.make_channel(User.objects.get(pk=user.pk), event_types=[SUBMISSION_NEW])
        cs = self.make_settings()
        dispatch.queue_submission("g1", "please", "someone", [new_url("https://x/g/1/")], ["a note"], cs)
        dispatch.queue_submission("g2", "", "", [new_url("https://x/g/2/")], [], cs)

        delivery = NotificationDelivery.objects.get()
        message = build_message(delivery, cs)
        self.assertEqual(message.title, "2 new submissions")
        lines = message.message.splitlines()
        self.assertEqual(lines[0], "2 submissions since the last notification.")
        # The newest first.
        self.assertEqual(lines[2:5], ["Reason: none given", lines[3], "New (1):"])
        self.assertTrue(lines[3].startswith("By anonymous at "), lines)
        self.assertIn("- https://x/g/1/", lines)
        self.assertEqual(message.url, "https://panda.example" + reverse("viewer:submit-queue"))
        # The approver isn't staff: no free text.
        self.assertNotIn("Extra text: a note", lines)
        self.assertNotIn("extra", message.data["submissions"][0])
        self.assertEqual(delivery.context["submissions"][0]["extra"], ["a note"])

    def test_staff_get_the_extra_text(self):
        user = self.make_staff()
        grant(user, "approve_gallery")
        self.make_channel(User.objects.get(pk=user.pk), event_types=[SUBMISSION_NEW])
        cs = self.make_settings()
        dispatch.queue_submission("g1", "please", "someone", [new_url("https://x/g/1/")], ["a note"], cs)
        message = build_message(NotificationDelivery.objects.get(), cs)
        self.assertIn("Extra text: a note", message.message.splitlines())
        self.assertEqual(message.data["submissions"][0]["extra"], ["a note"])

    def test_single_submission_title(self):
        user = self.make_staff()
        user.is_superuser = True
        user.save()
        self.make_channel(user, event_types=[SUBMISSION_NEW])
        cs = self.make_settings()
        dispatch.queue_submission("g1", "please", "someone", [], [], cs)
        self.assertEqual(build_message(NotificationDelivery.objects.get(), cs).title, "New submission: please")

    def test_urls_grouped_by_status(self):
        user = self.make_staff()
        grant(user, "approve_gallery")
        self.make_channel(User.objects.get(pk=user.pk), event_types=[SUBMISSION_NEW])
        cs = self.make_settings()
        urls = [
            {"url": "https://x/g/3/", "status": "present_private", "link": "https://panda.example/gallery/3/"},
            new_url("https://x/g/1/"),
            {"url": "https://x/g/4/", "status": "in_queue", "link": "https://panda.example/gallery/4/", "reason": "r"},
            new_url("https://x/g/2/"),
        ]
        dispatch.queue_submission("g1", "please", "someone", urls, [], cs)
        lines = build_message(NotificationDelivery.objects.get(), cs).message.splitlines()
        self.assertTrue(lines[0].startswith("By someone at "), lines)
        self.assertEqual(
            lines[1:],
            [
                "New (2):",
                "- https://x/g/1/",
                "- https://x/g/2/",
                "Already in the submit queue (1):",
                "- https://x/g/4/ \u2192 https://panda.example/gallery/4/ (reason: r)",
                "Already present, not public (1):",
                "- https://x/g/3/ \u2192 https://panda.example/gallery/3/",
            ],
        )

    def test_submissions_queued_with_text_details(self):
        user = self.make_staff()
        grant(user, "approve_gallery")
        channel = self.make_channel(User.objects.get(pk=user.pk), event_types=[SUBMISSION_NEW])
        cs = self.make_settings()
        # Queued before the URLs were sent structured.
        delivery = NotificationDelivery.objects.create(
            channel=channel,
            event_type=SUBMISSION_NEW,
            dedup_key="legacy",
            context={
                "submission_count": 1,
                "submissions": [{"reason": "old", "user": "", "details": ["https://x/g/1/: New URL"], "extra": []}],
            },
        )
        lines = build_message(delivery, cs).message.splitlines()
        self.assertEqual(lines[1:], ["URLs (1):", "- https://x/g/1/: New URL"])


class ChannelOfOtherKindsTests(OperationalTestMixin, TestCase):
    def test_email_of_a_failed_task(self):
        staff = self.make_staff()
        staff.email = "staff@example.com"
        staff.save()
        self.make_channel(staff, kind="email", event_types=[TASK_FAILED])
        TaskQueueFactory(status=TaskQueue.Status.PROCESSING).mark_failed("Boom")
        cs = self.make_settings()
        cs.mail_logging.enable = True
        with mock.patch("viewer.utils.functions.send_mass_html_mail", return_value=1) as send:
            dispatch.process_notifications(cs)
        self.assertEqual(NotificationDelivery.objects.get().status, Status.SENT)
        sent = list(send.call_args.args[0])[0]
        self.assertEqual(sent[0], "[panda.example] Task failed: web_crawler")
        self.assertIn("Boom", sent[1])
        self.assertEqual(sent[4], ("staff@example.com",))

