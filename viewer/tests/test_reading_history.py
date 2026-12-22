import json
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from viewer.forms import ProfileChangeForm
from viewer.models import ArchivePageStat, ArchiveReadSession, Profile, UserLongLivedToken
from viewer.services import reading_history
from viewer.services.retention import resolve_prune_targets
from viewer.tests.factories import ArchiveFactory
from viewer.tests.support import make_user

V1 = "/api/v1/"


def view(positions, ago_ms, duration_ms):
    return {"positions": positions, "ago_ms": ago_ms, "duration_ms": duration_ms}


class ReadingHistoryTestData:
    @classmethod
    def setUpTestData(cls):
        cls.reader = make_user("history_reader")
        Profile.objects.filter(user=cls.reader).update(track_reading_history=True)
        cls.other = make_user("history_other")
        Profile.objects.filter(user=cls.other).update(track_reading_history=True)
        cls.archive = ArchiveFactory.create(gallery=None, title="Long book", filecount=10)
        cls.archive.create_images(10)
        cls.other_archive = ArchiveFactory.create(gallery=None, title="Short book", filecount=3)
        cls.other_archive.create_images(3)

    def setUp(self):
        cfg = settings.CRAWLER_SETTINGS.reading_history
        for name, value in {
            "enable": True,
            "min_view_seconds": 1.5,
            "max_view_seconds": 300.0,
            "session_gap_minutes": 30.0,
            "max_session_views": 5000,
        }.items():
            patcher = mock.patch.object(cfg, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = Client()
        self.client.force_login(self.reader)

    def send(self, views, archive=None, client=None, **headers):
        body = {"archive": (archive or self.archive).pk, "views": views}
        return (client or self.client).post(
            f"{V1}?reading-progress", json.dumps(body), content_type="application/json", **headers
        )


class RecordProgressTests(ReadingHistoryTestData, TestCase):
    def test_records_a_session_and_page_totals(self):
        response = self.send([view([1], 20_000, 5_000), view([2], 15_000, 4_000), view([1], 8_000, 2_000)])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["recorded"])

        session = ArchiveReadSession.objects.get(user=self.reader)
        self.assertEqual(session.views, 3)
        self.assertEqual(session.active_ms, 11_000)
        self.assertEqual(session.last_position, 1)
        self.assertEqual(session.max_position, 2)
        self.assertEqual([entry[1:] for entry in session.pages], [[5_000, 1], [4_000, 2], [2_000, 1]])
        self.assertEqual([entry[0] for entry in session.pages], [0, 5_000, 12_000])

        stats = {s.position: (s.view_count, s.dwell_ms) for s in ArchivePageStat.objects.filter(user=self.reader)}
        self.assertEqual(stats, {1: (2, 7_000), 2: (1, 4_000)})

    def test_page_totals_add_up_across_requests(self):
        self.send([view([3], 10_000, 3_000)])
        self.send([view([3], 4_000, 2_000)])
        stat = ArchivePageStat.objects.get(user=self.reader, archive=self.archive, position=3)
        self.assertEqual((stat.view_count, stat.dwell_ms), (2, 5_000))

    def test_short_views_dont_count_and_long_ones_are_capped(self):
        response = self.send([view([1], 900_000, 1_000), view([2], 600_000, 500_000)])
        self.assertEqual(response.status_code, 200)
        session = ArchiveReadSession.objects.get(user=self.reader)
        self.assertEqual(session.views, 1)
        self.assertEqual(session.active_ms, 300_000)
        self.assertFalse(ArchivePageStat.objects.filter(position=1).exists())

    def test_nothing_long_enough_records_nothing(self):
        response = self.send([view([1], 2_000, 1_000)])
        self.assertEqual(response.json(), {"result": "success", "session": None, "recorded": False})
        self.assertFalse(ArchiveReadSession.objects.exists())

    def test_double_page_views_count_both_pages_and_the_time_once(self):
        self.send([view([5, 4], 10_000, 6_000)])
        session = ArchiveReadSession.objects.get(user=self.reader)
        self.assertEqual(session.active_ms, 6_000)
        self.assertEqual(session.last_position, 4)
        self.assertEqual(session.max_position, 5)
        self.assertEqual(session.pages[0][1:], [6_000, 5, 4])
        self.assertEqual(ArchivePageStat.objects.filter(user=self.reader).count(), 2)

    def test_continues_the_session_within_the_gap_and_starts_a_new_one_after(self):
        self.send([view([1], 10_000, 5_000)])
        self.send([view([2], 4_000, 3_000)])
        self.assertEqual(ArchiveReadSession.objects.count(), 1)

        ArchiveReadSession.objects.update(
            started=timezone.now() - timedelta(hours=2), last_activity=timezone.now() - timedelta(hours=1)
        )
        self.send([view([3], 4_000, 3_000)])
        self.assertEqual(ArchiveReadSession.objects.count(), 2)
        latest = ArchiveReadSession.objects.order_by("-last_activity").first()
        assert latest is not None
        self.assertEqual((latest.views, latest.last_position), (1, 3))

    def test_sessions_are_per_archive(self):
        self.send([view([1], 10_000, 5_000)])
        self.send([view([1], 5_000, 3_000)], archive=self.other_archive)
        self.assertEqual(ArchiveReadSession.objects.count(), 2)

    def test_a_late_batch_moves_the_start_back_and_keeps_the_order(self):
        # ago_ms counts from each request, so the time between both would move the pages.
        with mock.patch("django.utils.timezone.now", return_value=timezone.now()):
            self.send([view([4], 10_000, 3_000)])
            self.send([view([3], 30_000, 3_000)])
        session = ArchiveReadSession.objects.get()
        self.assertEqual([entry[2] for entry in session.pages], [3, 4])
        self.assertEqual([entry[0] for entry in session.pages], [0, 20_000])
        # The resume position stays at the page read last.
        self.assertEqual(session.last_position, 4)

    def test_the_page_sequence_is_capped_but_the_totals_keep_counting(self):
        with mock.patch.object(settings.CRAWLER_SETTINGS.reading_history, "max_session_views", 2):
            self.send([view([1], 30_000, 2_000), view([2], 20_000, 2_000), view([3], 10_000, 2_000)])
        session = ArchiveReadSession.objects.get()
        self.assertEqual(len(session.pages), 2)
        self.assertEqual(session.views, 3)
        self.assertEqual(ArchivePageStat.objects.filter(user=self.reader).count(), 3)

    def test_invalid_bodies(self):
        cases = [
            ({"archive": self.archive.pk}, "views must be a list"),
            ({"archive": "x", "views": []}, "archive must be an archive ID"),
            ({"archive": self.archive.pk, "views": [view([11], 1_000, 2_000)]}, "between 1 and 10"),
            ({"archive": self.archive.pk, "views": [view([0], 1_000, 2_000)]}, "between 1 and 10"),
            ({"archive": self.archive.pk, "views": [view([1, 1], 1_000, 2_000)]}, "can't repeat"),
            ({"archive": self.archive.pk, "views": [view([1, 2, 3], 1_000, 2_000)]}, "1 to 2 pages"),
            ({"archive": self.archive.pk, "views": [view([1], -5, 2_000)]}, "ago_ms"),
            ({"archive": self.archive.pk, "views": [view([1], 1_000, True)]}, "duration_ms must be an integer"),
            ({"archive": self.archive.pk, "views": [view([1], 2 * 86_400_000, 2_000)]}, "ago_ms"),
        ]
        for body, message in cases:
            with self.subTest(message=message):
                response = self.client.post(
                    f"{V1}?reading-progress", json.dumps(body), content_type="application/json"
                )
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn(message, response.json()["error"]["message"])
        self.assertFalse(ArchiveReadSession.objects.exists())

    def test_unknown_archive(self):
        response = self.client.post(
            f"{V1}?reading-progress",
            json.dumps({"archive": 999999, "views": []}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)

    def test_refused_when_the_site_has_it_off(self):
        with mock.patch.object(settings.CRAWLER_SETTINGS.reading_history, "enable", False):
            response = self.send([view([1], 10_000, 5_000)])
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "reading_history_disabled")
        self.assertFalse(ArchiveReadSession.objects.exists())

    def test_refused_when_the_user_has_it_off(self):
        Profile.objects.filter(user=self.reader).update(track_reading_history=False)
        response = self.send([view([1], 10_000, 5_000)])
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "reading_history_disabled")

    def test_anonymous_visitors_are_never_recorded(self):
        response = self.send([view([1], 10_000, 5_000)], client=Client())
        self.assertEqual(response.status_code, 401)
        self.assertFalse(ArchiveReadSession.objects.exists())

    def test_a_read_scoped_token_is_enough(self):
        _, secret = UserLongLivedToken.create_for_user(self.reader, "viewer", scopes=["read"])
        response = self.send([view([1], 10_000, 5_000)], client=Client(), HTTP_AUTHORIZATION=f"Bearer {secret}")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(ArchiveReadSession.objects.filter(user=self.reader).exists())

    def test_other_writes_still_need_the_write_scope(self):
        _, secret = UserLongLivedToken.create_for_user(self.reader, "viewer", scopes=["read"])
        response = Client().post(
            f"{V1}?bookmark",
            json.dumps({"archive": self.archive.pk, "start_position": 1}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {secret}",
        )
        self.assertEqual(response.status_code, 403)


class ReadHistoryTests(ReadingHistoryTestData, TestCase):
    def setUp(self):
        super().setUp()
        self.send([view([1], 60_000, 5_000), view([2], 50_000, 5_000)])
        self.send([view([1], 30_000, 4_000)], archive=self.other_archive)
        other_client = Client()
        other_client.force_login(self.other)
        self.send([view([7], 10_000, 5_000)], client=other_client)

    def test_lists_own_sessions_most_recent_first(self):
        response = self.client.get(V1, {"reading-history": ""})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["count"], 2)
        self.assertEqual([s["archive"]["id"] for s in data["objects"]], [self.other_archive.pk, self.archive.pk])
        self.assertNotIn("pages", data["objects"][0])

    def test_filters_by_archive_and_includes_the_pages(self):
        response = self.client.get(V1, {"reading-history": "", "archive": self.archive.pk, "include_pages": "1"})
        data = response.json()
        self.assertEqual(data["count"], 1)
        session = data["objects"][0]
        self.assertEqual(session["last_position"], 2)
        self.assertEqual(session["active_ms"], 10_000)
        self.assertEqual([entry[2] for entry in session["pages"]], [1, 2])

    def test_searches_archive_titles(self):
        data = self.client.get(V1, {"reading-history": "", "q": "short"}).json()
        self.assertEqual([s["archive"]["id"] for s in data["objects"]], [self.other_archive.pk])
        self.assertEqual(self.client.get(V1, {"reading-history": "", "q": "nothing like it"}).json()["count"], 0)

    def test_thumbnail_falls_back_to_the_archive_s(self):
        session = self.client.get(V1, {"reading-history": "", "archive": self.archive.pk}).json()["objects"][0]
        # Not extracted: no page thumbnails, and this archive has no thumbnail either.
        self.assertIsNone(session["thumbnail"])

    def test_archive_stats(self):
        response = self.client.get(V1, {"reading-stats": self.archive.pk})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["sessions"], 1)
        self.assertEqual(data["active_ms"], 10_000)
        self.assertEqual(data["last_position"], 2)
        self.assertEqual([(p["position"], p["view_count"], p["dwell_ms"]) for p in data["pages"]], [(1, 1, 5_000), (2, 1, 5_000)])

    def test_archive_stats_of_an_unknown_archive(self):
        self.assertEqual(self.client.get(V1, {"reading-stats": 999999}).status_code, 404)

    def test_reading_needs_the_site_setting(self):
        with mock.patch.object(settings.CRAWLER_SETTINGS.reading_history, "enable", False):
            response = self.client.get(V1, {"reading-history": ""})
        self.assertEqual(response.status_code, 403)

    def test_anonymous_callers_get_nothing(self):
        self.assertEqual(Client().get(V1, {"reading-history": ""}).status_code, 401)

    def test_delete_one_archive(self):
        response = self.client.delete(f"{V1}?reading-history&archive={self.archive.pk}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["deleted_sessions"], 1)
        self.assertEqual(response.json()["deleted_pages"], 2)
        self.assertEqual(ArchiveReadSession.objects.filter(user=self.reader).count(), 1)
        self.assertEqual(ArchiveReadSession.objects.filter(user=self.other).count(), 1)

    def test_delete_everything_even_with_the_site_setting_off(self):
        with mock.patch.object(settings.CRAWLER_SETTINGS.reading_history, "enable", False):
            response = self.client.delete(f"{V1}?reading-history")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ArchiveReadSession.objects.filter(user=self.reader).exists())
        self.assertFalse(ArchivePageStat.objects.filter(user=self.reader).exists())
        self.assertTrue(ArchivePageStat.objects.filter(user=self.other).exists())

    def test_me_tells_the_viewer_whether_to_record(self):
        info = self.client.get(V1, {"me": ""}).json()["reading_history"]
        self.assertEqual(info, {"available": True, "enabled": True, "min_view_ms": 1500, "max_view_ms": 300000})
        Profile.objects.filter(user=self.reader).update(track_reading_history=False)
        self.assertFalse(self.client.get(V1, {"me": ""}).json()["reading_history"]["enabled"])

    def test_archive_reader_gives_where_to_resume(self):
        data = self.client.get(V1, {"archive-reader": self.archive.pk}).json()
        self.assertEqual(data["lastRead"]["position"], 2)
        other_client = Client()
        other_client.force_login(self.other)
        self.assertIsNone(other_client.get(V1, {"archive-reader": self.other_archive.pk}).json()["lastRead"])
        with mock.patch.object(settings.CRAWLER_SETTINGS.reading_history, "enable", False):
            self.assertIsNone(self.client.get(V1, {"archive-reader": self.archive.pk}).json()["lastRead"])

    def test_history_goes_with_the_archive(self):
        self.archive.delete()
        self.assertFalse(ArchiveReadSession.objects.filter(archive_id=self.archive.pk).exists())
        self.assertFalse(ArchivePageStat.objects.filter(archive_id=self.archive.pk).exists())


class ProfileOptionTests(ReadingHistoryTestData, TestCase):
    def test_form_saves_the_option(self):
        profile = Profile.objects.get(user=self.reader)
        form = ProfileChangeForm({}, instance=profile, reading_history_available=True)
        self.assertTrue(form.is_valid())
        form.save()
        profile.refresh_from_db()
        self.assertFalse(profile.track_reading_history)

    def test_form_keeps_the_option_while_the_site_has_it_off(self):
        profile = Profile.objects.get(user=self.reader)
        form = ProfileChangeForm({}, instance=profile, reading_history_available=False)
        self.assertNotIn("track_reading_history", form.fields)
        self.assertTrue(form.is_valid())
        form.save()
        profile.refresh_from_db()
        self.assertTrue(profile.track_reading_history)

    def test_profile_page_shows_the_option_and_the_totals(self):
        self.send([view([1], 10_000, 5_000)])
        response = self.client.get(reverse("viewer:change-profile"))
        self.assertContains(response, 'name="track_reading_history"')
        self.assertContains(response, "Delete my reading history")
        with mock.patch.object(settings.CRAWLER_SETTINGS.reading_history, "enable", False):
            response = self.client.get(reverse("viewer:change-profile"))
        self.assertNotContains(response, 'name="track_reading_history"')
        self.assertContains(response, "Disabled on this site")

    def test_clear_from_the_profile_page(self):
        self.send([view([1], 10_000, 5_000)])
        response = self.client.post(reverse("viewer:clear-reading-history"))
        self.assertRedirects(response, reverse("viewer:change-profile") + "#reading-history", fetch_redirect_response=False)
        self.assertFalse(ArchiveReadSession.objects.filter(user=self.reader).exists())
        self.assertFalse(ArchivePageStat.objects.filter(user=self.reader).exists())


class RetentionTests(ReadingHistoryTestData, TestCase):
    def test_old_sessions_are_prunable_and_page_totals_are_kept(self):
        self.send([view([1], 10_000, 5_000)])
        ArchiveReadSession.objects.update(last_activity=timezone.now() - timedelta(days=40))
        [entity] = resolve_prune_targets("reading_sessions")
        prunable = entity["build_prunable_qs"](timezone.now() - timedelta(days=30))
        self.assertEqual(prunable.count(), 1)
        self.assertEqual(entity["config_field"], "reading_history_days")
        self.assertEqual(settings.CRAWLER_SETTINGS.retention.reading_history_days, 0)

    def test_summary(self):
        self.send([view([1], 10_000, 5_000), view([2], 4_000, 3_000)])
        summary = reading_history.history_summary(self.reader)
        self.assertEqual((summary["sessions"], summary["archives"], summary["pages"]), (1, 1, 2))
