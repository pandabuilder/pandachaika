import json
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from core.base.setup import Settings
from core.providers.chaika.parsers import Parser as ChaikaParser
from viewer.models import Archive, EventLog, Gallery, WantedGallery
from workers import client
from workers.models import TaskQueue
from workers.runner import WorkerRunner

User = get_user_model()


def panda_metadata(gid: int, **extra) -> dict:
    return {
        "gid": gid,
        "token": "abcdef1234",
        "archiver_key": "",
        "title": f"Gallery {gid}",
        "title_jpn": "",
        "category": "Manga",
        "thumb": "",
        "uploader": "someone",
        "posted": "1700000000",
        "filecount": "10",
        "filesize": 12345,
        "expunged": False,
        "rating": "4.5",
        "torrentcount": "0",
        "torrents": [],
        "tags": ["language:english"],
        **extra,
    }


class AddAsDeletedTests(TestCase):
    """The whole web_crawler -> gallery_creator flow, with only the provider requests mocked."""

    def setUp(self):
        emit_patcher = patch("django_db_logger.db_log_handler.DatabaseLogHandler.emit")
        emit_patcher.start()
        self.addCleanup(emit_patcher.stop)
        # Nothing here should reach a provider.
        http_patcher = patch("requests.sessions.Session.request", side_effect=AssertionError("Real HTTP request"))
        http_patcher.start()
        self.addCleanup(http_patcher.stop)
        self.user = User.objects.create_user(username="add_deleted_user", password="password")
        self.base_settings = Settings(load_from_disk=True)
        self.base_settings.add_as_public = True
        for option in ("auto_process_newer", "auto_process_first", "auto_process_parent"):
            setattr(self.base_settings.providers["panda"], option, True)

    def link(self, gid: int) -> str:
        return f"https://e-hentai.org/g/{gid}/abcdef1234/"

    def options(self, add_as_deleted: bool = True) -> Settings:
        options = Settings(load_from_config=self.base_settings.config)
        for option in ("auto_process_newer", "auto_process_first", "auto_process_parent"):
            setattr(options.providers["panda"], option, True)
        options.add_as_public = True
        # Would reprocess galleries that are already in the database.
        options.redownload = True
        options.archive_user = self.user
        if add_as_deleted:
            options.set_add_as_deleted()
        return options

    def crawl(self, metadata: list[dict], options: Settings) -> list[str]:
        """Crawl the galleries running every queued task, returns the gids requested to the provider."""
        requested: list[str] = []

        def api_request(url, request_dict, post=False):
            gids = [str(gid) for gid, _ in json.loads(request_dict["data"])["gidlist"]]
            requested.extend(gids)
            response = MagicMock(status_code=200)
            response.json.return_value = {"gmetadata": [x for x in metadata if str(x["gid"]) in gids]}
            response.text = json.dumps(response.json.return_value)
            return response

        # Run the provider threads inline, so that they use the connection of the test transaction.
        def inline_thread(target=None, args=(), kwargs=None, **_):
            thread = MagicMock()
            thread.start.side_effect = lambda: target(*args, **(kwargs or {}))
            return thread

        client.enqueue(
            args=[self.link(x["gid"]) for x in metadata] + ["-reason", "not wanted"],
            override_options=options,
            user=self.user,
            reason="not wanted",
            event_action="ADD_DELETED_GALLERY",
        )
        runner = WorkerRunner(self.base_settings, enable_schedulers=False)
        with (
            patch("core.providers.panda.parsers.request_by_provider", return_value=api_request),
            patch("core.web.crawler.threading", MagicMock(Thread=inline_thread)),
            patch("core.base.parsers.close_old_connections"),
        ):
            for _ in range(10):
                job = runner.claim_next_job()
                if job is None:
                    break
                runner.execute_job(job)
                job.refresh_from_db()
                self.assertEqual(job.status, TaskQueue.Status.COMPLETED, job.error_message)
            else:
                self.fail("Too many tasks were queued")
        return requested

    def test_new_current_gallery_is_created_as_deleted_and_then_skipped(self):
        wanted = WantedGallery.objects.create(title="Gallery", search_title="Gallery", should_search=True)

        self.assertEqual(self.crawl([panda_metadata(5001)], self.options()), ["5001"])

        gallery = Gallery.objects.get(gid="5001", provider="panda")
        self.assertTrue(gallery.is_deleted())
        self.assertFalse(gallery.public)
        self.assertEqual(gallery.dl_type, "info")
        self.assertEqual(gallery.reason, "not wanted")
        self.assertEqual(gallery.title, "Gallery 5001")
        self.assertFalse(Archive.objects.exists())
        self.assertTrue(EventLog.objects.filter(action="ADD_DELETED_GALLERY", object_id=gallery.pk).exists())
        wanted.refresh_from_db()
        self.assertFalse(wanted.found)
        self.assertFalse(wanted.foundgallery_set.exists())

        # Even a crawl that replaces metadata and redownloads skips it, without a request to the provider.
        options = self.options(add_as_deleted=False)
        options.replace_metadata = True
        self.assertEqual(self.crawl([panda_metadata(5001)], options), [])
        self.assertTrue(Gallery.objects.get(pk=gallery.pk).is_deleted())

    def test_related_galleries_are_not_queued(self):
        related = {
            f"{name}_{key}": value
            for name, gid in (("current", 6002), ("first", 6000), ("parent", 6000))
            for key, value in (("gid", gid), ("key", "abcdef1234"))
        }
        self.assertEqual(self.crawl([panda_metadata(6001, **related)], self.options()), ["6001"])
        self.assertEqual(list(Gallery.objects.values_list("gid", flat=True)), ["6001"])
        self.assertTrue(Gallery.objects.get(gid="6001").is_deleted())

    def test_galleries_in_the_database_are_not_changed(self):
        with_archive = Gallery.objects.create(gid="7001", provider="panda", title="With archive", public=True)
        Archive.objects.create(gallery=with_archive, title="Archive", user=self.user)
        submitted = Gallery.objects.create(
            gid="7002", provider="panda", title="Submitted", origin=Gallery.OriginChoices.ORIGIN_SUBMITTED
        )

        requested = self.crawl([panda_metadata(x) for x in (7001, 7002, 7003)], self.options())

        self.assertEqual(requested, ["7003"])
        with_archive.refresh_from_db()
        submitted.refresh_from_db()
        self.assertTrue(with_archive.is_normal())
        self.assertTrue(with_archive.public)
        self.assertTrue(submitted.is_normal())
        self.assertTrue(Gallery.objects.get(gid="7003").is_deleted())

    def test_chaika_gallery_is_created_as_deleted(self):
        for gid, archives in (
            ("8001", []),
            ("8002", [{"link": "https://panda.chaika.moe/archive/1/download/", "source": "", "reason": ""}]),
        ):
            payload = {
                "gid": gid,
                "provider": "panda",
                "link": self.link(int(gid)),
                "title": f"Chaika {gid}",
                "tags": [],
                "posted": 1700000000,
                "thumbnail": "",
                "thumbnail_url": "",
                "archives": archives,
            }
            parser = ChaikaParser(self.options())
            with (
                patch.object(parser, "fetch_gallery_dicts_from_link", return_value=[payload]),
                patch.object(parser, "pass_gallery_data_to_downloaders") as mock_downloaders,
            ):
                parser.crawl_urls([f"https://panda.chaika.moe/gallery/{gid}/"])
            mock_downloaders.assert_not_called()
            self.assertTrue(Gallery.objects.get(gid=gid).is_deleted())

    def test_provider_without_info_downloader_adds_nothing(self):
        from core.base.types import GalleryData

        parser = ChaikaParser(self.options())
        with self.assertLogs("core.base.parsers", "ERROR"):
            parser.work_gallery_data(GalleryData(gid="9001", provider="chaika", link="https://example.com/9001"), {})
        self.assertFalse(Gallery.objects.exists())
