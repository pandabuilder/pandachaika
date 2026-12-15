import hashlib
import io

from PIL import Image as PILImage
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from viewer.models import Archive, Image
from viewer.services import CompareObjectsService

User = get_user_model()


def _make_png_bytes(color: tuple[int, int, int] = (20, 90, 180)) -> bytes:
    buf = io.BytesIO()
    img = PILImage.new("RGB", (32, 32), color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


class ImageSearchViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user = User.objects.create_user(username="img_searcher", password="testpassword")

        cls.png_bytes = _make_png_bytes()
        cls.sha1_hex = hashlib.sha1(cls.png_bytes).hexdigest()
        cls.phash_hex = str(CompareObjectsService.hash_thumbnail(io.BytesIO(cls.png_bytes)))

        cls.pub_archive = Archive.objects.create(
            title="Public Matched Archive", zipped="pub.zip", public=True, user=cls.user
        )
        cls.priv_archive = Archive.objects.create(
            title="Private Matched Archive", zipped="priv.zip", public=False, user=cls.user
        )

        cls.pub_img = Image.objects.create(
            archive=cls.pub_archive,
            position=1,
            archive_position=1,
            image_name="page_001.png",
            sha1=cls.sha1_hex,
            phash=cls.phash_hex,
        )
        cls.priv_img = Image.objects.create(
            archive=cls.priv_archive,
            position=2,
            archive_position=2,
            image_name="secret_002.png",
            sha1=cls.sha1_hex,
            phash=cls.phash_hex,
        )

    def setUp(self):
        self.client = Client()

    def test_get_page_renders_chaika_deep_navy(self):
        resp = self.client.get(reverse("viewer:image-search"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "dm-pages.css")
        self.assertContains(resp, "Image Search")
        self.assertContains(resp, "Search by Hash")

    def test_upload_search_htmx_respects_public_visibility(self):
        uploaded = SimpleUploadedFile("sample.png", self.png_bytes, content_type="image/png")
        resp = self.client.post(
            reverse("viewer:image-search"),
            {"image": uploaded},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "viewer/include/image_search_results.html")
        self.assertContains(resp, "Public Matched Archive")
        self.assertContains(resp, "page_001.png")
        self.assertNotContains(resp, "Private Matched Archive")
        self.assertContains(resp, self.phash_hex)

        # Authenticated user sees both public and private matches
        self.client.force_login(self.user)
        uploaded2 = SimpleUploadedFile("sample.png", self.png_bytes, content_type="image/png")
        resp_auth = self.client.post(
            reverse("viewer:image-search"),
            {"image": uploaded2},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp_auth.status_code, 200)
        self.assertContains(resp_auth, "Public Matched Archive")
        self.assertContains(resp_auth, "Private Matched Archive")
        self.assertContains(resp_auth, "PHASH")
        self.assertContains(resp_auth, "SHA1")

    def test_direct_hash_lookup_sha1_and_phash(self):
        # SHA1 via HTMX POST
        resp_sha1 = self.client.post(
            reverse("viewer:image-search"),
            {"hash_query": self.sha1_hex},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp_sha1.status_code, 200)
        self.assertContains(resp_sha1, "Public Matched Archive")
        self.assertContains(resp_sha1, "SHA1")

        # pHash via GET query param
        resp_phash = self.client.get(reverse("viewer:image-search"), {"phash": self.phash_hex})
        self.assertEqual(resp_phash.status_code, 200)
        self.assertContains(resp_phash, "Public Matched Archive")
        self.assertContains(resp_phash, "PHASH")

        # Invalid hash shows clear error
        resp_bad = self.client.post(
            reverse("viewer:image-search"),
            {"hash_query": "not-a-valid-hash"},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp_bad.status_code, 200)
        self.assertContains(resp_bad, "Enter a valid 16-character hex pHash or 40-character hex SHA1.")

    def test_fuzzy_phash_search_uses_bit_distance(self):
        # 8000000000000000 has top bit set (tests signed int64 two's-complement XOR in PostgreSQL)
        base_hash = "8000000000000000"
        near_hash = "8000000000000007"  # 3 bits different
        far_hash = "800000000000ffff"   # 16 bits different

        near_archive = Archive.objects.create(
            title="Near Fuzzy Archive", zipped="near.zip", public=True, user=self.user
        )
        far_archive = Archive.objects.create(
            title="Far Fuzzy Archive", zipped="far.zip", public=True, user=self.user
        )
        Image.objects.create(
            archive=near_archive, position=1, archive_position=1, image_name="near.png", phash=near_hash
        )
        Image.objects.create(
            archive=far_archive, position=1, archive_position=1, image_name="far.png", phash=far_hash
        )

        # Exact search (default max_distance=0) should not match near_hash or far_hash
        resp_exact = self.client.get(reverse("viewer:image-search"), {"phash": base_hash})
        self.assertEqual(resp_exact.status_code, 200)
        self.assertNotContains(resp_exact, "Near Fuzzy Archive")
        self.assertNotContains(resp_exact, "Far Fuzzy Archive")

        # Fuzzy search with max_distance=4 should match near_hash (d=3) but not far_hash (d=16)
        resp_fuzzy = self.client.get(
            reverse("viewer:image-search"), {"phash": base_hash, "max_distance": "4"}
        )
        self.assertEqual(resp_fuzzy.status_code, 200)
        self.assertContains(resp_fuzzy, "Near Fuzzy Archive")
        self.assertContains(resp_fuzzy, "d=3")
        self.assertNotContains(resp_fuzzy, "Far Fuzzy Archive")
