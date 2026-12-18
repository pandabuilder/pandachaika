import io
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, Permission, User
from django.core.files.base import ContentFile
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse
from PIL import Image as PImage

from core.base.process_pool import shutdown_process_pool
from viewer.models import (
    Archive,
    ArchiveGroup,
    ArchiveGroupEntry,
    ArchiveManageEntry,
    Gallery,
    UserArchivePrefs,
    UserLongLivedToken,
    WantedGallery,
)
from viewer.services import cold_storage
from viewer.tests.support import ClassTempMediaMixin, image_bytes, make_user, zip_bytes
from viewer.views.elasticsearch import ESArchiveJSONView
from workers.models import TaskQueue

V1 = "/api/v1/"


def _auth(secret: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}", **extra}


class MobileApiParityTests(ClassTempMediaMixin, TestCase):
    owner: User
    staff: User
    read_secret: str
    write_secret: str
    staff_secret: str

    @classmethod
    def setUpTestData(cls) -> None:
        cls.owner = make_user("mobile_owner")
        cls.staff = make_user("mobile_staff", staff=True)
        _, cls.read_secret = UserLongLivedToken.create_for_user(
            cls.owner, "read-token", scopes=[UserLongLivedToken.SCOPE_READ]
        )
        _, cls.write_secret = UserLongLivedToken.create_for_user(
            cls.owner, "rw-token", scopes=[UserLongLivedToken.SCOPE_READ, UserLongLivedToken.SCOPE_WRITE]
        )
        _, cls.staff_secret = UserLongLivedToken.create_for_user(cls.staff, "staff-token")

    def setUp(self) -> None:
        super().setUp()
        original = settings.CRAWLER_SETTINGS.viewer_read_from_zip
        self.addCleanup(setattr, settings.CRAWLER_SETTINGS, "viewer_read_from_zip", original)
        settings.CRAWLER_SETTINGS.viewer_read_from_zip = True
        self.addCleanup(shutdown_process_pool)

    def _make_archive_with_zip(
        self,
        title: str = "Mobile Archive",
        *,
        public: bool = False,
        pages: dict[str, bytes] | None = None,
        gallery: Gallery | None = None,
        source_type: str = "web",
        reason: str = "mobile",
    ) -> Archive:
        if pages is None:
            pages = {
                "001.png": image_bytes((600, 400), (10, 20, 30), "PNG"),
                "002.png": image_bytes((200, 300), (40, 50, 60), "PNG"),
            }
        archive = Archive.objects.create(
            title=title,
            title_jpn=f"{title} JPN",
            public=public,
            user=self.owner,
            gallery=gallery,
            source_type=source_type,
            reason=reason,
        )
        archive.zipped.save(f"{title.lower().replace(' ', '_')}.zip", ContentFile(zip_bytes(pages)), save=False)
        archive.save()
        archive.ingest()
        archive.refresh_from_db()
        return archive

    # ------------------------------------------------------------------
    # BE-1: Non-extracted metadata, thumbnails & ?max_width= downscaling
    # ------------------------------------------------------------------
    def test_image_view_max_width_downscales_and_caches(self) -> None:
        archive = self._make_archive_with_zip("Resize Test")
        wide_page = archive.image_set.get(position=1)
        narrow_page = archive.image_set.get(position=2)
        wide_url = reverse("viewer:image-view", args=(wide_page.pk,))
        narrow_url = reverse("viewer:image-view", args=(narrow_page.pk,))

        # Invalid max_width -> 400
        bad = Client().get(wide_url, {"max_width": "abc"}, headers=_auth(self.read_secret))
        self.assertEqual(bad.status_code, 400)
        bad_zero = Client().get(wide_url, {"max_width": "0"}, headers=_auth(self.read_secret))
        self.assertEqual(bad_zero.status_code, 400)

        # Downscale 600x400 to max_width=300 -> 300x200 JPEG with width-scoped ETag
        res = Client().get(wide_url, {"max_width": "300"}, headers=_auth(self.read_secret))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res["Content-Type"], "image/jpeg")
        self.assertEqual(res["Cache-Control"], "private, max-age=86400")
        etag_300 = res["ETag"]
        self.assertIn("-w300", etag_300)
        with PImage.open(io.BytesIO(res.content)) as im:
            self.assertEqual(im.size, (300, 200))

        # 304 Not Modified when ETag matches
        not_mod = Client().get(
            wide_url,
            {"max_width": "300"},
            headers=_auth(self.read_secret, **{"If-None-Match": etag_300}),
        )
        self.assertEqual(not_mod.status_code, 304)
        self.assertEqual(not_mod["ETag"], etag_300)

        # Narrow image (200px) with max_width=300 is NOT re-encoded (remains PNG)
        passthrough = Client().get(narrow_url, {"max_width": "300"}, headers=_auth(self.read_secret))
        self.assertEqual(passthrough.status_code, 200)
        self.assertEqual(passthrough["Content-Type"], "image/png")
        with PImage.open(io.BytesIO(passthrough.content)) as im:
            self.assertEqual(im.size, (200, 300))

    def test_image_live_thumb_etag_and_bearer_token(self) -> None:
        archive = self._make_archive_with_zip("Live Thumb Test")
        url = reverse("viewer:archive-live-image", args=(archive.pk, 1))

        # Anonymous gets 404
        self.assertEqual(Client().get(url).status_code, 404)

        res = Client().get(url, headers=_auth(self.read_secret))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res["Content-Type"], "image/jpeg")
        self.assertEqual(res["Cache-Control"], "private, max-age=86400")
        etag = res["ETag"]
        self.assertIn("-thumb", etag)

        not_mod = Client().get(url, headers=_auth(self.read_secret, **{"If-None-Match": etag}))
        self.assertEqual(not_mod.status_code, 304)

    def test_extracted_page_info_includes_id_original_and_thumbnail_url(self) -> None:
        archive = self._make_archive_with_zip("Extracted Page Info")
        archive.extract()
        archive.refresh_from_db()

        res = Client().get(V1, {"archive-images": str(archive.pk), "i": "1"}, headers=_auth(self.read_secret))
        self.assertEqual(res.status_code, 200)
        pages = res.json()
        self.assertEqual(len(pages), 1)
        page = archive.image_set.get(position=1)
        self.assertEqual(pages[0]["id"], page.pk)
        self.assertTrue(pages[0]["extracted"])
        self.assertTrue(pages[0]["original_url"].endswith(reverse("viewer:image-view", args=(page.pk,))))
        self.assertTrue(pages[0]["thumbnail_url"].endswith(page.thumbnail.url))

    # ------------------------------------------------------------------
    # BE-2: Bearer token auth parity across media, ES JSON & autocompletes
    # ------------------------------------------------------------------
    def test_private_thumbs_and_ext_download_accept_bearer_token(self) -> None:
        gallery = Gallery.objects.create(gid="priv-g-1", provider="panda", title="Priv Gal", public=False)
        gallery.thumbnail.save("priv_gal.jpg", ContentFile(image_bytes((50, 50), (1, 2, 3), "JPEG")), save=True)
        archive = self._make_archive_with_zip("Priv Media", public=False, gallery=gallery)

        arch_thumb_url = reverse("viewer:archive-thumb", args=(archive.pk,))
        gal_thumb_url = reverse("viewer:gallery-thumb", args=(gallery.pk,))
        ext_dl_url = reverse("viewer:archive-ext-download", args=(archive.pk,))

        # Anonymous -> 404
        self.assertEqual(Client().get(arch_thumb_url).status_code, 404)
        self.assertEqual(Client().get(gal_thumb_url).status_code, 404)
        self.assertEqual(Client().get(ext_dl_url).status_code, 404)

        # Bearer read token -> allowed (302 redirect in non-proxy test mode)
        self.assertEqual(Client().get(arch_thumb_url, headers=_auth(self.read_secret)).status_code, 302)
        self.assertEqual(Client().get(gal_thumb_url, headers=_auth(self.read_secret)).status_code, 302)
        self.assertEqual(Client().get(ext_dl_url, headers=_auth(self.read_secret)).status_code, 302)

    def test_es_json_view_recognizes_bearer_token(self) -> None:
        rf = RequestFactory()
        anon_req = rf.get("/es-archive-json/")
        anon_req.user = AnonymousUser()
        self.assertFalse(ESArchiveJSONView._is_authenticated(anon_req))

        token_req = rf.get("/es-archive-json/", headers=_auth(self.read_secret))
        token_req.user = AnonymousUser()
        self.assertTrue(ESArchiveJSONView._is_authenticated(token_req))

        # convert_hit_to_template keeps create_date for Bearer token and strips it for anonymous
        class FakeHit:
            meta = SimpleNamespace(id="1")

            def to_dict(self) -> dict[str, object]:
                return {"title": "A", "create_date": "2026-01-01"}

        self.assertNotIn("create_date", ESArchiveJSONView.convert_hit_to_template(FakeHit(), anon_req))
        self.assertIn("create_date", ESArchiveJSONView.convert_hit_to_template(FakeHit(), token_req))

    def test_autocompletes_accept_bearer_token(self) -> None:
        Archive.objects.create(title="SecretTokenArchive", source_type="secret_src", public=False, user=self.owner)
        WantedGallery.objects.create(title="SecretWanted", search_title="SecretWanted")
        ArchiveGroup.objects.create(title="SecretGroup", public=False)
        mark_archive = Archive.objects.create(title="MarkedArch", public=False, user=self.owner)
        ArchiveManageEntry.objects.create(
            archive=mark_archive,
            mark_reason="secret_mark_reason",
            status=ArchiveManageEntry.StatusChoices.NORMAL,
        )

        # Anonymous cannot see private archive, source, wanted gallery, group, or mark reason
        self.assertEqual(Client().get("/archive-autocomplete/", {"q": "SecretToken"}).json()["results"], [])
        self.assertEqual(Client().get("/source-json-autocomplete/", {"q": "secret_src"}).json()["results"], [])
        self.assertEqual(Client().get("/wanted-gallery-autocomplete/", {"q": "SecretWanted"}).json()["results"], [])
        self.assertEqual(Client().get("/archive-group-autocomplete/", {"q": "SecretGroup"}).json()["results"], [])
        self.assertEqual(
            Client().get("/archive-manager-reason-json-autocomplete/", {"q": "secret_mark"}).json()["results"], []
        )

        # Bearer read token sees private records (and staff token sees mark reasons)
        arch_res = Client().get("/archive-autocomplete/", {"q": "SecretToken"}, headers=_auth(self.read_secret))
        self.assertEqual(len(arch_res.json()["results"]), 1)
        src_res = Client().get("/source-json-autocomplete/", {"q": "secret_src"}, headers=_auth(self.read_secret))
        self.assertEqual([r["id"] for r in src_res.json()["results"]], ["secret_src"])
        wanted_res = Client().get(
            "/wanted-gallery-autocomplete/", {"q": "SecretWanted"}, headers=_auth(self.read_secret)
        )
        self.assertEqual(len(wanted_res.json()["results"]), 1)
        grp_res = Client().get(
            "/archive-group-autocomplete/", {"q": "SecretGroup"}, headers=_auth(self.read_secret)
        )
        self.assertEqual(len(grp_res.json()["results"]), 1)
        mark_res = Client().get(
            "/archive-manager-reason-json-autocomplete/", {"q": "secret_mark"}, headers=_auth(self.staff_secret)
        )
        self.assertEqual([r["id"] for r in mark_res.json()["results"]], ["secret_mark_reason"])

    # ------------------------------------------------------------------
    # BE-3: Enriched archive browse/reader metadata & archive-favorite API
    # ------------------------------------------------------------------
    def test_archive_favorite_and_enriched_browse_and_reader(self) -> None:
        gallery = Gallery.objects.create(
            gid="fav-g-1", provider="panda", title="Fav Gal", category="Manga", rating="4.5", public=False
        )
        archive = self._make_archive_with_zip(
            "Favorite Candidate", public=False, gallery=gallery, source_type="web", reason="saved"
        )

        # Anonymous -> 401
        self.assertEqual(Client().post(f"{V1}?archive-favorite={archive.pk}").status_code, 401)
        # Read-only token -> 403 insufficient_scope
        self.assertEqual(
            Client().post(f"{V1}?archive-favorite={archive.pk}", headers=_auth(self.read_secret)).status_code, 403
        )
        # Invalid favorite_group -> 400
        bad = Client().post(
            f"{V1}?archive-favorite={archive.pk}",
            data='{"favorite_group": -1}',
            content_type="application/json",
            headers=_auth(self.write_secret),
        )
        self.assertEqual(bad.status_code, 400)

        # Favorite with default group 1 via POST
        fav_res = Client().post(
            f"{V1}?archive-favorite={archive.pk}",
            data="{}",
            content_type="application/json",
            headers=_auth(self.write_secret),
        )
        self.assertEqual(fav_res.status_code, 200)
        self.assertEqual(fav_res.json(), {"id": archive.pk, "favorite_group": 1, "favorite": True})

        # Browse and archive-reader reflect favorite_group and enriched metadata
        browse = Client().get(
            V1, {"archives-browse": "", "title": "Favorite Candidate"}, headers=_auth(self.read_secret)
        )
        self.assertEqual(browse.status_code, 200)
        item = browse.json()["objects"][0]
        self.assertEqual(item["title_jpn"], "Favorite Candidate JPN")
        self.assertEqual(item["category"], "Manga")
        self.assertEqual(item["source_type"], "web")
        self.assertEqual(item["reason"], "saved")
        self.assertEqual(item["gallery"], gallery.pk)
        self.assertEqual(item["favorite_group"], 1)
        self.assertFalse(item["cold_stored"])
        self.assertFalse(item["binned"])
        self.assertFalse(item["file_deleted"])

        reader = Client().get(V1, {"archive-reader": str(archive.pk)}, headers=_auth(self.read_secret)).json()
        self.assertEqual(reader["favorite_group"], 1)
        self.assertEqual(reader["gallery"], gallery.pk)
        self.assertEqual(reader["source_type"], "web")
        self.assertEqual(reader["reason"], "saved")
        self.assertFalse(reader["cold_stored"])
        self.assertFalse(reader["binned"])
        self.assertFalse(reader["file_deleted"])
        self.assertFalse(reader["public"])
        self.assertIsNotNone(reader["create_date"])

        # Unfavorite via PUT with favorite_group=0
        unfav = Client().put(
            f"{V1}?archive-favorite={archive.pk}",
            data='{"favorite_group": 0}',
            content_type="application/json",
            headers=_auth(self.write_secret),
        )
        self.assertEqual(unfav.status_code, 200)
        self.assertEqual(unfav.json(), {"id": archive.pk, "favorite_group": 0, "favorite": False})
        self.assertEqual(UserArchivePrefs.objects.get(user=self.owner, archive=archive).favorite_group, 0)

    def test_archives_browse_only_favorites_with_bearer_token(self) -> None:
        fav_archive = self._make_archive_with_zip("Fav Filter Hit", public=False)
        other_archive = self._make_archive_with_zip("Fav Filter Miss", public=False)
        UserArchivePrefs.objects.create(user=self.owner, archive=fav_archive, favorite_group=1)

        fav_only = Client().get(
            V1,
            {"archives-browse": "", "only_favorites": "1", "title": "Fav Filter"},
            headers=_auth(self.read_secret),
        )
        self.assertEqual(fav_only.status_code, 200)
        self.assertEqual([o["id"] for o in fav_only.json()["objects"]], [fav_archive.pk])

        all_res = Client().get(
            V1,
            {"archives-browse": "", "only_favorites": "0", "title": "Fav Filter"},
            headers=_auth(self.read_secret),
        )
        self.assertEqual(all_res.status_code, 200)
        self.assertEqual({o["id"] for o in all_res.json()["objects"]}, {fav_archive.pk, other_archive.pk})

    # ------------------------------------------------------------------
    # BE-4: Paginated archive-groups, ?me capabilities & cold-storage-restore
    # ------------------------------------------------------------------
    def test_archive_groups_paginated_listing_and_filters(self) -> None:
        pub_archive = self._make_archive_with_zip("Group Cover", public=True)
        priv_archive = self._make_archive_with_zip("Priv Group Cover", public=False)

        pub_group = ArchiveGroup.objects.create(title="Alpha Series", position=1, public=True)
        ArchiveGroupEntry.objects.create(archive_group=pub_group, archive=pub_archive, position=1)

        priv_group = ArchiveGroup.objects.create(title="Beta Private", position=2, public=False)
        ArchiveGroupEntry.objects.create(archive_group=priv_group, archive=priv_archive, position=1)

        dyn_group = ArchiveGroup.objects.create(
            title="Dynamic All",
            position=3,
            public=True,
            group_type=ArchiveGroup.GroupType.DYNAMIC,
            filter_params={"title": "Group Cover"},
        )

        # Anonymous sees only public groups
        anon = Client().get(V1, {"archive-groups": ""})
        self.assertEqual(anon.status_code, 200)
        anon_ids = [g["id"] for g in anon.json()["objects"]]
        self.assertEqual(anon_ids, [pub_group.pk, dyn_group.pk])
        self.assertEqual(anon.json()["objects"][0]["entry_count"], 1)
        self.assertIsNotNone(anon.json()["objects"][0]["image"])
        self.assertEqual(anon.json()["objects"][1]["group_type"], "dynamic")
        self.assertEqual(anon.json()["objects"][1]["entry_count"], 1)

        # Authenticated sees all groups, and filtering by archive dispatches to archive-groups (not archive!)
        by_archive = Client().get(
            V1, {"archive-groups": "", "archive": str(priv_archive.pk)}, headers=_auth(self.read_secret)
        )
        self.assertEqual(by_archive.status_code, 200)
        self.assertEqual([g["id"] for g in by_archive.json()["objects"]], [priv_group.pk])

        # Filter by title and group_type
        by_type = Client().get(
            V1, {"archive-groups": "", "group_type": "dynamic"}, headers=_auth(self.read_secret)
        )
        self.assertEqual([g["id"] for g in by_type.json()["objects"]], [dyn_group.pk])
        self.assertEqual(
            Client().get(V1, {"archive-groups": "", "group_type": "bogus"}).status_code,
            400,
        )

    def test_me_includes_permissions_and_features(self) -> None:
        expand_perm = Permission.objects.get(codename="expand_archive")
        self.owner.user_permissions.add(expand_perm)
        self.addCleanup(self.owner.user_permissions.remove, expand_perm)

        owner_me = Client().get(V1, {"me": ""}, headers=_auth(self.read_secret)).json()
        self.assertTrue(owner_me["permissions"]["expand_archive"])
        self.assertFalse(owner_me["permissions"]["delete_archive"])
        self.assertFalse(owner_me["permissions"]["cold_storage"])
        self.assertIn("elasticsearch_enabled", owner_me["features"])
        self.assertIn("cold_storage_enabled", owner_me["features"])
        self.assertTrue(owner_me["features"]["viewer_read_from_zip"])
        self.assertIn("reading_history_enabled", owner_me["features"])

        staff_me = Client().get(V1, {"me": ""}, headers=_auth(self.staff_secret)).json()
        self.assertTrue(staff_me["permissions"]["delete_archive"])
        self.assertTrue(staff_me["permissions"]["use_remote_api"])

    def test_cold_storage_restore_command(self) -> None:
        archive = Archive.objects.create(title="Cold Arch", zipped="galleries/cold/test.zip", user=self.owner)

        # Non-staff -> 403
        res_non_staff = Client().post(
            f"{V1}?cold-storage-restore={archive.pk}", headers=_auth(self.write_secret)
        )
        self.assertEqual(res_non_staff.status_code, 403)

        # Disabled cold storage -> 400
        with patch.object(cold_storage, "is_available", return_value=False):
            res_disabled = Client().post(
                f"{V1}?cold-storage-restore={archive.pk}", headers=_auth(self.staff_secret)
            )
            self.assertEqual(res_disabled.status_code, 400)

        # Enabled cold storage: non-offloaded archive -> warning
        local_archive = Archive.objects.create(title="Local Arch", zipped="galleries/local.zip", user=self.owner)
        with (
            patch.object(cold_storage, "is_available", return_value=True),
            patch.object(settings.CRAWLER_SETTINGS.cold_storage, "enable", True),
        ):
            res_warn = Client().post(
                f"{V1}?cold-storage-restore={local_archive.pk}", headers=_auth(self.staff_secret)
            )
            self.assertEqual(res_warn.status_code, 200)
            self.assertEqual(res_warn.json()["result"], "warning")
            self.assertIsNone(res_warn.json()["task_id"])

            # Offloaded archive -> queues cold_storage_restore_worker task
            res_queued = Client().post(
                f"{V1}?cold-storage-restore={archive.pk}",
                data='{"reason": "mobile reader"}',
                content_type="application/json",
                headers=_auth(self.staff_secret),
            )
            self.assertEqual(res_queued.status_code, 200)
            body = res_queued.json()
            self.assertEqual(body["result"], "queued")
            self.assertEqual(body["status_url"], f"{V1}?task={body['task_id']}")
            task = TaskQueue.objects.get(pk=body["task_id"])
            self.assertEqual(task.task_type, cold_storage.RESTORE_TASK)
            self.assertEqual(task.args, [archive.pk])

            # Second request while active deduplicates and returns the same task_id
            res_dup = Client().post(
                f"{V1}?cold-storage-restore={archive.pk}", headers=_auth(self.staff_secret)
            )
            self.assertEqual(res_dup.status_code, 200)
            self.assertEqual(res_dup.json()["task_id"], body["task_id"])
