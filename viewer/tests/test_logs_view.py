import datetime
from django.contrib.auth.models import User
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone
from viewer.models import ServerLog as StatusLog


class LogsViewTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin_user = User.objects.create_superuser(
            username="admin_user",
            email="admin@example.com",
            password="testpassword",
        )
        cls.normal_user = User.objects.create_user(
            username="normal_user",
            email="normal@example.com",
            password="testpassword",
        )

        now = timezone.now()
        # Create sample StatusLog entries with different dates
        # Log 1: 10 days old
        cls.log_old_10 = StatusLog.objects.create(
            logger_name="test_logger",
            msg="Log from 10 days ago",
            level=20,
        )
        StatusLog.objects.filter(id=cls.log_old_10.id).update(
            create_datetime=now - datetime.timedelta(days=10)
        )

        # Log 2: 3 days old
        cls.log_old_3 = StatusLog.objects.create(
            logger_name="test_logger",
            msg="Log from 3 days ago",
            level=30,
        )
        StatusLog.objects.filter(id=cls.log_old_3.id).update(
            create_datetime=now - datetime.timedelta(days=3)
        )

        # Log 3: 2 hours old (today)
        cls.log_recent = StatusLog.objects.create(
            logger_name="test_logger",
            msg="Recent log entry",
            level=40,
        )
        StatusLog.objects.filter(id=cls.log_recent.id).update(
            create_datetime=now - datetime.timedelta(hours=2)
        )

    def setUp(self):
        self.client = Client()

    def test_logs_view_requires_admin(self):
        # Anonymous user gets redirected to login
        response = self.client.get(reverse("viewer:logs"))
        self.assertEqual(response.status_code, 302)

        # Normal non-staff user gets redirected with error message
        self.client.force_login(self.normal_user)
        response = self.client.get(reverse("viewer:logs"), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "You need to be an admin to see logs.")

    def test_logs_view_admin_access(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("viewer:logs"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Server Logs")
        self.assertContains(response, "Delete logs")
        self.assertContains(response, "deleteLogsModal")
        self.assertContains(response, "Recent log entry")

    def test_delete_logs_older_than_7_days(self):
        self.client.force_login(self.admin_user)
        response = self.client.post(
            reverse("viewer:logs"),
            {"action": "delete_logs", "delete_type": "7_days"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        # 10 days old log should be deleted, 3 days and recent should remain
        self.assertFalse(StatusLog.objects.filter(id=self.log_old_10.id).exists())
        self.assertTrue(StatusLog.objects.filter(id=self.log_old_3.id).exists())
        self.assertTrue(StatusLog.objects.filter(id=self.log_recent.id).exists())

    def test_delete_logs_older_than_1_day(self):
        self.client.force_login(self.admin_user)
        response = self.client.post(
            reverse("viewer:logs"),
            {"action": "delete_logs", "delete_type": "1_day"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        # 10 days and 3 days old logs should be deleted, recent remains
        self.assertFalse(StatusLog.objects.filter(id=self.log_old_10.id).exists())
        self.assertFalse(StatusLog.objects.filter(id=self.log_old_3.id).exists())
        self.assertTrue(StatusLog.objects.filter(id=self.log_recent.id).exists())

    def test_delete_logs_custom_date(self):
        self.client.force_login(self.admin_user)
        # Target cutoff between 10 days ago and 3 days ago (e.g. 5 days ago)
        cutoff_date = (timezone.now() - datetime.timedelta(days=5)).strftime("%Y-%m-%d")
        response = self.client.post(
            reverse("viewer:logs"),
            {
                "action": "delete_logs",
                "delete_type": "custom",
                "custom_date": cutoff_date,
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(StatusLog.objects.filter(id=self.log_old_10.id).exists())
        self.assertTrue(StatusLog.objects.filter(id=self.log_old_3.id).exists())
        self.assertTrue(StatusLog.objects.filter(id=self.log_recent.id).exists())

    def test_delete_all_logs(self):
        self.client.force_login(self.admin_user)
        response = self.client.post(
            reverse("viewer:logs"),
            {"action": "delete_logs", "delete_type": "all"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StatusLog.objects.count(), 0)

    def test_delete_logs_json_request(self):
        self.client.force_login(self.admin_user)
        response = self.client.post(
            reverse("viewer:logs"),
            {"action": "delete_logs", "delete_type": "all", "json": "1"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["deleted"], 3)

    def test_logs_view_context_filter(self):
        # Create a sequence of 7 logs with identifiable content
        # Clear existing logs for clarity
        StatusLog.objects.all().delete()
        now = timezone.now()
        logs_created = []
        for i in range(1, 8):
            l = StatusLog.objects.create(
                logger_name="test_logger",
                msg=f"Log sequence step {i}" if i != 4 else "CRITICAL error occurred at step 4",
                level=50 if i == 4 else 20,
            )
            StatusLog.objects.filter(id=l.id).update(
                create_datetime=now + datetime.timedelta(seconds=i)
            )
            logs_created.append(l)

        self.client.force_login(self.admin_user)

        # 1. Filter without context: only matching log (step 4) should be returned
        response = self.client.get(reverse("viewer:logs"), {"filter": "CRITICAL", "context": "0"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["display_logs"]), 1)
        self.assertEqual(response.context["display_logs"][0].id, logs_created[3].id)
        self.assertTrue(response.context["display_logs"][0].is_match)

        # 2. Filter with context=1: step 4 plus 1 before (step 3) and 1 after (step 5)
        response = self.client.get(reverse("viewer:logs"), {"filter": "CRITICAL", "context": "1"})
        self.assertEqual(response.status_code, 200)
        display_logs = response.context["display_logs"]
        self.assertEqual(len(display_logs), 3)
        display_ids = [l.id for l in display_logs]
        self.assertIn(logs_created[2].id, display_ids)  # step 3
        self.assertIn(logs_created[3].id, display_ids)  # step 4 (match)
        self.assertIn(logs_created[4].id, display_ids)  # step 5

        # Check is_match property
        for log_entry in display_logs:
            if log_entry.id == logs_created[3].id:
                self.assertTrue(log_entry.is_match)
            else:
                self.assertFalse(log_entry.is_match)

        # 3. Filter with JSON output and context=2
        response = self.client.get(
            reverse("viewer:logs"),
            {"filter": "CRITICAL", "context": "2", "json": "1"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        results = data["results"]
        # With context=2 around step 4: steps 2, 3, 4, 5, 6 should be returned (5 total)
        self.assertEqual(len(results), 5)
        matched_results = [r for r in results if r["is_match"]]
        self.assertEqual(len(matched_results), 1)
        self.assertEqual(matched_results[0]["id"], logs_created[3].id)

    def test_logs_view_focus_jumps_to_entry_page_in_full_log(self):
        StatusLog.objects.all().delete()
        now = timezone.now()
        # Create 125 logs: newest is index 124 (page 1), oldest is index 0 (page 2).
        # Give indices 24 and 25 the exact same timestamp to verify deterministic -id tie-breaking
        # across the page 1 / page 2 boundary (indices 124..25 -> 100 items on page 1; 24..0 -> page 2).
        logs_created = []
        for i in range(125):
            entry = StatusLog.objects.create(
                logger_name="worker" if i == 15 else "test_logger",
                msg=f"Needle event at {i}" if i == 15 else f"Bulk log entry {i}",
                level=40 if i == 15 else 20,
            )
            ts_offset = 24 if i == 25 else i
            StatusLog.objects.filter(id=entry.id).update(
                create_datetime=now + datetime.timedelta(seconds=ts_offset)
            )
            logs_created.append(entry)

        self.client.force_login(self.admin_user)
        logs_url = reverse("viewer:logs")
        target = logs_created[15]

        # Filtered search renders the full-log focus link for the matching line.
        search_resp = self.client.get(logs_url, {"filter": "Needle"})
        self.assertEqual(search_resp.status_code, 200)
        self.assertContains(search_resp, f'{logs_url}?focus={target.id}#log-{target.id}')

        # Focusing without filters jumps straight to page 2 (full context around target).
        focus_resp = self.client.get(logs_url, {"focus": str(target.id)})
        self.assertEqual(focus_resp.status_code, 200)
        self.assertEqual(focus_resp.context["log_lines"].number, 2)
        self.assertEqual(focus_resp.context["focused_page"], 2)
        self.assertEqual(focus_resp.context["focus_status"], "found")
        self.assertTrue(focus_resp.context["focused_on_page"])
        self.assertEqual(len(focus_resp.context["display_logs"]), 25)
        focused_items = [x for x in focus_resp.context["display_logs"] if x.is_focus]
        self.assertEqual([x.id for x in focused_items], [target.id])
        self.assertContains(focus_resp, "log-focused-row")
        self.assertContains(focus_resp, "FOCUS")

        # Equal-timestamp tie-breaking across the 100-item boundary:
        # index 25 (higher id) lands on page 1; index 24 (lower id) lands on page 2.
        tie_page1 = self.client.get(logs_url, {"focus": str(logs_created[25].id)})
        self.assertEqual(tie_page1.context["log_lines"].number, 1)
        self.assertTrue(tie_page1.context["focused_on_page"])
        tie_page2 = self.client.get(logs_url, {"focus": str(logs_created[24].id)})
        self.assertEqual(tie_page2.context["log_lines"].number, 2)
        self.assertTrue(tie_page2.context["focused_on_page"])

        # Explicit page parameter allows paging away while keeping the jump-back link.
        paged_resp = self.client.get(logs_url, {"focus": str(target.id), "page": "1"})
        self.assertEqual(paged_resp.status_code, 200)
        self.assertEqual(paged_resp.context["log_lines"].number, 1)
        self.assertEqual(paged_resp.context["focused_page"], 2)
        self.assertEqual(paged_resp.context["focus_status"], "found")
        self.assertFalse(paged_resp.context["focused_on_page"])
        self.assertContains(paged_resp, f"Jump to focused #{target.id}")

        # JSON response exposes focus metadata and flags only the focused row.
        json_resp = self.client.get(logs_url, {"focus": str(target.id), "json": "1"})
        self.assertEqual(json_resp.status_code, 200)
        data = json_resp.json()
        self.assertEqual(data["number"], 2)
        self.assertEqual(data["focus_id"], target.id)
        self.assertEqual(data["focus_page"], 2)
        self.assertEqual(data["focus_status"], "found")
        self.assertEqual([r["id"] for r in data["results"] if r["is_focus"]], [target.id])

    def test_logs_view_focus_edge_cases(self):
        self.client.force_login(self.admin_user)
        logs_url = reverse("viewer:logs")

        # Entry exists, matches active filter.
        resp_match = self.client.get(logs_url, {"log-level": "ERROR", "focus": str(self.log_recent.id)})
        self.assertEqual(resp_match.status_code, 200)
        self.assertEqual(resp_match.context["focus_status"], "found")
        self.assertTrue(resp_match.context["focused_on_page"])

        # Entry exists, but is excluded by active filters.
        resp_filtered = self.client.get(logs_url, {"log-level": "ERROR", "focus": str(self.log_old_10.id)})
        self.assertEqual(resp_filtered.status_code, 200)
        self.assertEqual(resp_filtered.context["focus_status"], "filtered_out")
        self.assertFalse(resp_filtered.context["focused_on_page"])
        self.assertContains(resp_filtered, "is hidden by the active filters")
        self.assertContains(resp_filtered, "Show in full log")

        # Non-existent entry id.
        resp_missing = self.client.get(logs_url, {"focus": "999999999"})
        self.assertEqual(resp_missing.status_code, 200)
        self.assertEqual(resp_missing.context["focus_status"], "not_found")
        self.assertContains(resp_missing, "was not found")

        # Invalid (non-numeric) focus parameter is ignored cleanly.
        resp_invalid = self.client.get(logs_url, {"focus": "not-an-id"})
        self.assertEqual(resp_invalid.status_code, 200)
        self.assertIsNone(resp_invalid.context["focus_id"])
        self.assertEqual(resp_invalid.context["focus_status"], "")

    def test_logs_view_time_range_preset(self):
        self.client.force_login(self.admin_user)
        logs_url = reverse("viewer:logs")

        # 24h preset returns only log_recent (2h old), excluding 3d and 10d logs.
        resp_24h = self.client.get(logs_url, {"time-range": "24h"})
        self.assertEqual(resp_24h.status_code, 200)
        self.assertTrue(resp_24h.context["has_filters"])
        self.assertEqual([x.id for x in resp_24h.context["display_logs"]], [self.log_recent.id])

        # 7d preset returns log_recent and log_old_3, excluding log_old_10.
        resp_7d = self.client.get(logs_url, {"time-range": "7d"})
        self.assertEqual(resp_7d.status_code, 200)
        self.assertEqual(
            {x.id for x in resp_7d.context["display_logs"]},
            {self.log_recent.id, self.log_old_3.id},
        )

    def test_logs_view_date_from_and_to_filters(self):
        StatusLog.objects.all().delete()
        tz = timezone.get_current_timezone()
        entries = []
        timestamps = [
            datetime.datetime(2026, 6, 10, 9, 15, 30, 500000, tzinfo=tz),
            datetime.datetime(2026, 6, 10, 14, 30, 42, 250000, tzinfo=tz),
            datetime.datetime(2026, 6, 11, 18, 0, 0, 0, tzinfo=tz),
        ]
        for idx, ts in enumerate(timestamps):
            entry = StatusLog.objects.create(logger_name="time_logger", msg=f"Entry {idx}", level=20)
            StatusLog.objects.filter(id=entry.id).update(create_datetime=ts)
            entries.append(entry)

        self.client.force_login(self.admin_user)
        logs_url = reverse("viewer:logs")

        # Minute-precision date-to includes seconds within that minute (14:30:42.25).
        resp_min = self.client.get(
            logs_url,
            {"date-from": "2026-06-10T14:30", "date-to": "2026-06-10T14:30"},
        )
        self.assertEqual(resp_min.status_code, 200)
        self.assertTrue(resp_min.context["has_upper_time_bound"])
        self.assertEqual([x.id for x in resp_min.context["display_logs"]], [entries[1].id])

        # Second-precision date-to includes microseconds within that second (14:30:42.25).
        resp_sec = self.client.get(
            logs_url,
            {"date-from": "2026-06-10T14:30:42", "date-to": "2026-06-10T14:30:42"},
        )
        self.assertEqual(resp_sec.status_code, 200)
        self.assertEqual([x.id for x in resp_sec.context["display_logs"]], [entries[1].id])

        # Date-only range covers the full calendar day.
        resp_day = self.client.get(
            logs_url,
            {"date-from": "2026-06-10", "date-to": "2026-06-10"},
        )
        self.assertEqual(resp_day.status_code, 200)
        self.assertEqual(
            {x.id for x in resp_day.context["display_logs"]},
            {entries[0].id, entries[1].id},
        )

        # Focused entry outside active time filter reports filtered_out.
        resp_focus_out = self.client.get(
            logs_url,
            {"date-from": "2026-06-11", "focus": str(entries[0].id)},
        )
        self.assertEqual(resp_focus_out.status_code, 200)
        self.assertEqual(resp_focus_out.context["focus_status"], "filtered_out")

        # Invalid date/time parameters do not error and surface warnings.
        resp_invalid = self.client.get(
            logs_url,
            {"date-from": "not-a-date", "date-to": "also-bad"},
        )
        self.assertEqual(resp_invalid.status_code, 200)
        self.assertEqual(len(resp_invalid.context["time_filter_errors"]), 2)
        self.assertContains(resp_invalid, "Invalid &#x27;From&#x27; date/time")

    def test_context_filters_and_json_fields(self):
        self.client.force_login(self.admin_user)
        logs_url = reverse("viewer:logs")
        StatusLog.objects.all().delete()

        web_log = StatusLog.objects.create(
            logger_name="viewer.views",
            msg="Web request log",
            level=20,
            source=StatusLog.Source.WEB,
            request_id="req123456789",
            pid=101,
        )
        worker_log = StatusLog.objects.create(
            logger_name="workers.runner",
            msg="Worker crawl log",
            level=30,
            source=StatusLog.Source.WORKER,
            task_id=482,
            batch_id="batch-abc",
            pid=202,
        )
        sched_log = StatusLog.objects.create(
            logger_name="core.workers.autoupdate",
            msg="Scheduler run log",
            level=40,
            source=StatusLog.Source.SCHEDULER,
            scheduler_name="auto_updater",
            pid=202,
        )

        resp_source = self.client.get(logs_url, {"source": "worker", "json": "1"})
        self.assertEqual(resp_source.status_code, 200)
        data = resp_source.json()
        self.assertEqual([r["id"] for r in data["results"]], [worker_log.id])
        self.assertEqual(data["results"][0]["source"], "worker")
        self.assertEqual(data["results"][0]["task_id"], 482)
        self.assertEqual(data["results"][0]["batch_id"], "batch-abc")
        self.assertEqual(data["results"][0]["pid"], 202)

        resp_task = self.client.get(logs_url, {"task-id": "#482", "json": "1"})
        self.assertEqual([r["id"] for r in resp_task.json()["results"]], [worker_log.id])

        resp_batch = self.client.get(logs_url, {"batch-id": "batch-abc", "json": "1"})
        self.assertEqual([r["id"] for r in resp_batch.json()["results"]], [worker_log.id])

        resp_sched = self.client.get(logs_url, {"scheduler": "auto_updater", "json": "1"})
        self.assertEqual([r["id"] for r in resp_sched.json()["results"]], [sched_log.id])

        resp_req = self.client.get(logs_url, {"request-id": "req123456789", "json": "1"})
        self.assertEqual([r["id"] for r in resp_req.json()["results"]], [web_log.id])

        resp_bad_task = self.client.get(logs_url, {"task-id": "not-a-number"})
        self.assertEqual(resp_bad_task.status_code, 200)
        self.assertEqual(resp_bad_task.context["display_logs"], [])
        self.assertTrue(any("Invalid task ID" in e for e in resp_bad_task.context["time_filter_errors"]))




