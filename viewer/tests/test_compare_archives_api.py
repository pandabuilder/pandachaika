"""Tests for ``GET /api/v1/?compare-archives``, used by the compare-archives(-lite) apps."""

from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.contrib.contenttypes.models import ContentType
from django.test import Client, TestCase

from viewer.models import Archive, Image, ItemProperties

V1 = "/api/v1/"


class CompareArchivesApiTests(TestCase):
    downloader: User
    reader: User
    public_archive: Archive
    zipped_archive: Archive
    private_archive: Archive

    @classmethod
    def setUpTestData(cls) -> None:
        cls.downloader = User.objects.create_user(username="cmp_downloader", password="password123")
        cls.downloader.user_permissions.add(Permission.objects.get(codename="download_gallery"))
        cls.reader = User.objects.create_user(username="cmp_reader", password="password123")

        # Images reordered in the viewer: position (shown order) and archive_position (order in the file) differ.
        cls.public_archive = Archive.objects.create(
            title="Public", user=cls.downloader, public=True, extracted=True, filecount=2
        )
        cls.zipped_archive = Archive.objects.create(
            title="Zipped", user=cls.downloader, public=True, extracted=False, filecount=2
        )
        cls.private_archive = Archive.objects.create(
            title="Private", user=cls.downloader, public=False, extracted=False, filecount=1
        )

        image_type = ContentType.objects.get_for_model(Image)
        for position, archive_position in ((1, 2), (2, 1)):
            image = Image.objects.create(
                archive=cls.public_archive,
                position=position,
                archive_position=archive_position,
                extracted=True,
                image="images/p.jpg",
                thumbnail="thumbs/p.jpg",
                # Set, so Django doesn't open the (missing) files to read them.
                image_width=10,
                image_height=10,
                thumbnail_width=5,
                thumbnail_height=5,
                image_name=f"{position}.jpg",
                sha1=f"{position}" * 40,
            )
            ItemProperties.objects.create(
                content_type=image_type, object_id=image.pk, tag="hash-compare", name="phash", value=f"{position}" * 16
            )
        for position, archive_position in ((1, 2), (2, 1)):
            Image.objects.create(
                archive=cls.zipped_archive, position=position, archive_position=archive_position, sha1=None
            )
        Image.objects.create(archive=cls.private_archive, position=1, archive_position=1, sha1="f" * 40)

    def client_for(self, user: User) -> Client:
        client = Client()
        client.force_login(user)
        return client

    def get(self, client: Client, pks: list[int], algos: list[str]):
        query = "&".join([f"pk={pk}" for pk in pks] + [f"algos={algo}" for algo in algos])
        return client.get(f"{V1}?compare-archives&{query}")

    def test_anonymous_gets_public_archives_and_stored_hashes_by_position(self):
        pks = [self.zipped_archive.pk, self.public_archive.pk, self.private_archive.pk]
        with patch.object(Archive, "hash_images_with_function") as live_hash:
            response = self.get(Client(), pks, ["sha1", "phash", "ahash"])
        self.assertEqual(response.status_code, 200)
        live_hash.assert_not_called()
        data = response.json()

        # Requested order, private archive left out.
        self.assertEqual([a["id"] for a in data["archives"]], [self.zipped_archive.pk, self.public_archive.pk])
        self.assertEqual(data["algorithms"], ["sha1", "phash"])
        public_id = str(self.public_archive.pk)
        self.assertEqual(data["hashes"]["sha1"], {public_id: {"1": "1" * 40, "2": "2" * 40}})
        self.assertEqual(data["hashes"]["phash"], {public_id: {"1": "1" * 16, "2": "2" * 16}})

        public = data["archives"][1]
        self.assertEqual([i["position"] for i in public["images"]], [1, 2])
        self.assertEqual(public["images"][0]["archive_position"], 2)
        self.assertEqual(public["images"][0]["filename"], "1.jpg")
        self.assertTrue(public["images"][0]["thumbnail"].endswith("thumbs/p.jpg"))
        self.assertTrue(public["images"][0]["full"].endswith("images/p.jpg"))
        # Not extracted: anonymous callers get no live image URLs.
        zipped = data["archives"][0]
        self.assertEqual([(i["thumbnail"], i["full"]) for i in zipped["images"]], [(None, None), (None, None)])

    def test_reader_sees_private_archives_and_live_image_urls_but_no_live_hashes(self):
        with patch.object(Archive, "hash_images_with_function") as live_hash:
            response = self.get(self.client_for(self.reader), [self.private_archive.pk], ["sha1", "ahash"])
        live_hash.assert_not_called()
        data = response.json()
        self.assertEqual(data["algorithms"], ["sha1"])
        self.assertEqual(data["hashes"], {"sha1": {str(self.private_archive.pk): {"1": "f" * 40}}})
        image = data["archives"][0]["images"][0]
        self.assertTrue(image["thumbnail"].endswith(f"/live-image-thumbnail/{self.private_archive.pk}/1/"))
        self.assertTrue(image["full"].endswith(f"/live-image-thumbnail/{self.private_archive.pk}/1/?full=1"))

    def test_downloader_hashes_archives_without_stored_hashes_keyed_by_position(self):
        # Live hashing reads the file, so it answers by archive_position.
        with patch.object(Archive, "hash_images_with_function", return_value={1: "aa", 2: "bb"}) as live_hash:
            response = self.get(self.client_for(self.downloader), [self.zipped_archive.pk], ["sha1", "ahash"])
        self.assertEqual(live_hash.call_count, 2)
        data = response.json()
        self.assertEqual(data["algorithms"], ["sha1", "ahash"])
        zipped_id = str(self.zipped_archive.pk)
        self.assertEqual(data["hashes"]["sha1"], {zipped_id: {"2": "aa", "1": "bb"}})
        self.assertEqual(data["hashes"]["ahash"], {zipped_id: {"2": "aa", "1": "bb"}})

    def test_without_algorithms_only_archive_data_is_returned(self):
        response = self.get(Client(), [self.public_archive.pk], [])
        data = response.json()
        self.assertEqual(data["hashes"], {})
        self.assertEqual(len(data["archives"][0]["images"]), 2)

    def test_query_count_does_not_grow_with_images(self):
        pks = [self.public_archive.pk, self.zipped_archive.pk]
        # Archives (with their gallery), their tags, the images and the stored hashes.
        with self.assertNumQueries(4):
            self.get(Client(), pks, ["sha1", "phash"])

    def test_invalid_requests(self):
        self.assertEqual(Client().get(f"{V1}?compare-archives&pk=abc").status_code, 400)
        response = self.get(Client(), list(range(1, 30)), ["sha1"])
        self.assertEqual(response.status_code, 400)
