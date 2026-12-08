import io
import os
import zipfile
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from PIL import Image as PImage

from viewer.models import Archive, Gallery, Image
from viewer.services.archive_extraction import ArchiveExtractionService
from viewer.tests.support import TempMediaMixin, image_bytes, zip_bytes


@override_settings(COMPRESS_OFFLINE=False, COMPRESS_ENABLED=False)
class ImageDownloadTests(TempMediaMixin, TestCase):
    user: User
    admin_user: User
    auth_client: Client
    anon_client: Client

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="testuser", password="password123")
        cls.admin_user = User.objects.create_superuser(username="adminuser", password="password123")

    def setUp(self):
        super().setUp()
        self.auth_client = Client()
        self.auth_client.force_login(self.user)
        self.anon_client = Client()

    def _create_archive_with_zip(
        self,
        images_info: list[tuple[str, tuple[int, int], str]] | None = None,
        public: bool = True,
    ) -> tuple[Archive, list[bytes]]:
        """An Archive backed by a real zip with the given image file names, sizes and formats.

        Returns the archive and each image's bytes.
        """
        if images_info is None:
            images_info = [("ext_01.jpg", (80, 80), "JPEG"), ("ext_02.png", (100, 60), "PNG")]

        raw_bytes_list = [image_bytes(size, (120, 100, 80), fmt) for _, size, fmt in images_info]
        data = zip_bytes({fname: raw for (fname, _, _), raw in zip(images_info, raw_bytes_list)})

        archive = Archive.objects.create(title="Test Image Download Archive", user=self.user, public=public)
        archive.zipped.save("test_download.zip", ContentFile(data), save=True)

        archive.create_missing_images()
        archive.calculate_sha1_and_data_for_images()
        return archive, raw_bytes_list

    def test_unauthenticated_user_redirected_to_login(self):
        archive, raw_bytes = self._create_archive_with_zip()
        image = archive.image_set.first()
        url = reverse("viewer:image-download", args=[image.pk])
        response = self.anon_client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response.headers.get("Location", ""))

    def test_image_download_unextracted_streams_from_zip(self):
        archive, raw_bytes = self._create_archive_with_zip()
        image = archive.image_set.first()
        self.assertFalse(image.extracted)
        self.assertFalse(image.is_extracted_and_not_resized())

        url = reverse("viewer:image-download", args=[image.pk])
        response = self.auth_client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.streaming)
        self.assertIn('attachment; filename="ext_01.jpg"', response.headers.get("Content-Disposition", ""))
        content = b"".join(response.streaming_content)
        self.assertEqual(content, raw_bytes[0])

    def test_image_download_does_not_test_the_whole_zip(self):
        archive, raw_bytes = self._create_archive_with_zip()
        image = archive.image_set.first()
        with patch("zipfile.ZipFile.testzip", side_effect=AssertionError("testzip called")):
            response = self.auth_client.get(reverse("viewer:image-download", args=[image.pk]))
            self.assertEqual(b"".join(response.streaming_content), raw_bytes[0])

    def test_image_download_corrupt_member_ends_the_stream(self):
        archive, raw_bytes = self._create_archive_with_zip()
        image = archive.image_set.first()
        with patch("zipfile.ZipExtFile.read", side_effect=zipfile.BadZipFile("Bad CRC-32")):
            response = self.auth_client.get(reverse("viewer:image-download", args=[image.pk]))
            self.assertEqual(response.status_code, 200)
            with self.assertLogs("viewer.services.archive_extraction", level="ERROR"):
                self.assertEqual(b"".join(response.streaming_content), b"")

    def test_image_download_extracted_not_resized_serves_from_filesystem(self):
        archive, raw_bytes = self._create_archive_with_zip()
        # Extract without resizing
        res = ArchiveExtractionService.extract(archive, resized=False)
        self.assertTrue(res)

        image = archive.image_set.first()
        self.assertTrue(image.extracted)
        self.assertTrue(image.is_extracted_and_not_resized())

        url = reverse("viewer:image-download", args=[image.pk])
        response = self.auth_client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment; filename="ext_01.jpg"', response.headers.get("Content-Disposition", ""))
        content = b"".join(response.streaming_content)
        self.assertEqual(content, raw_bytes[0])

    def test_image_download_extracted_resized_streams_original_from_zip(self):
        # Create an archive with an image larger than horizontal max width (default 1500)
        archive, raw_bytes = self._create_archive_with_zip(
            images_info=[("large_01.jpg", (1800, 1200), "JPEG")]
        )
        # Extract with resizing
        res = ArchiveExtractionService.extract(archive, resized=True)
        self.assertTrue(res)

        image = archive.image_set.first()
        self.assertTrue(image.extracted)
        # Extracted image was downscaled to 1500 max width, so it is resized
        self.assertFalse(image.is_extracted_and_not_resized())

        url = reverse("viewer:image-download", args=[image.pk])
        response = self.auth_client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.streaming)
        self.assertIn('attachment; filename="large_01.jpg"', response.headers.get("Content-Disposition", ""))
        content = b"".join(response.streaming_content)
        # The downloaded content MUST be the original 1800x1200 image from the zip, NOT the resized version!
        self.assertEqual(content, raw_bytes[0])
        with PImage.open(io.BytesIO(content)) as im:
            self.assertEqual(im.size, (1800, 1200))

    def test_archive_image_download_by_position(self):
        archive, raw_bytes = self._create_archive_with_zip()
        url = reverse("viewer:archive-image-download", args=[archive.pk, 2])
        response = self.auth_client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment; filename="ext_02.png"', response.headers.get("Content-Disposition", ""))
        content = b"".join(response.streaming_content)
        self.assertEqual(content, raw_bytes[1])

        img_url = reverse("viewer:archive-img-download", args=[archive.pk, 2])
        img_response = self.auth_client.get(img_url)
        self.assertEqual(img_response.status_code, 200)
        img_content = b"".join(img_response.streaming_content)
        self.assertEqual(img_content, raw_bytes[1])

    def test_image_download_x_accel_redirect_when_behind_proxy(self):
        archive, raw_bytes = self._create_archive_with_zip()
        ArchiveExtractionService.extract(archive, resized=False)
        image = archive.image_set.first()
        self.assertTrue(image.is_extracted_and_not_resized())

        url = reverse("viewer:image-download", args=[image.pk])
        with patch.object(settings.CRAWLER_SETTINGS.urls, "behind_proxy", False):
            spoofed = self.auth_client.get(url, HTTP_X_FORWARDED_HOST="evil.example.com")
            self.assertEqual(spoofed.status_code, 200)
            self.assertNotIn("X-Accel-Redirect", spoofed.headers)
            self.assertEqual(b"".join(spoofed.streaming_content), raw_bytes[0])

        with patch.object(settings.CRAWLER_SETTINGS.urls, "behind_proxy", True):
            response = self.auth_client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn("X-Accel-Redirect", response.headers)
            self.assertEqual(response.headers["X-Accel-Redirect"], f"/image/{image.image.name}")

    def test_image_data_list_page_hides_extracted_badge_for_anonymous(self):
        archive, _ = self._create_archive_with_zip()
        archive.image_set.update(extracted=True)
        url = reverse("viewer:image-data-list", args=[archive.pk])

        self.assertContains(self.auth_client.get(url), 'title="Extracted to disk"')
        self.assertNotContains(self.anon_client.get(url), "Extracted to disk")

    def test_image_data_list_page_logged_in_shows_download_option(self):
        archive, raw_bytes = self._create_archive_with_zip()
        url = reverse("viewer:image-data-list", args=[archive.pk])
        image = archive.image_set.first()
        download_url = reverse("viewer:image-download", args=[image.pk])
        view_url = reverse("viewer:image-view", args=[image.pk])

        # Authenticated user should see the download button and view link in the File Name column
        auth_response = self.auth_client.get(url)
        self.assertEqual(auth_response.status_code, 200)
        self.assertContains(auth_response, 'title="Download original image"')
        self.assertContains(auth_response, download_url)
        self.assertContains(auth_response, view_url)

        # Anonymous user should NOT see the download button, download link, or view link
        anon_response = self.anon_client.get(url)
        self.assertEqual(anon_response.status_code, 200)
        self.assertNotContains(anon_response, "Download original image")
        self.assertNotContains(anon_response, download_url)
        self.assertNotContains(anon_response, view_url)

        # Authenticated user sees inline preview toggle, live-thumb URL, Load all tool, and zip warning
        live_thumb_url = reverse("viewer:archive-live-image", args=[archive.pk, image.position])
        self.assertContains(auth_response, "id-inline-toolbar")
        self.assertContains(auth_response, "data-id-preview-toggle")
        self.assertContains(auth_response, live_thumb_url)
        self.assertContains(auth_response, "Load all on page")
        self.assertContains(auth_response, "dynamically from the")

        # Anonymous user should NOT see inline preview tools or live-thumb URLs
        self.assertNotContains(anon_response, "id-inline-toolbar")
        self.assertNotContains(anon_response, "data-id-preview-toggle")
        self.assertNotContains(anon_response, live_thumb_url)

        # Staff user should also render cleanly including the Edit Archive link
        staff_user = User.objects.create_superuser(username="img_staff_test", password="password")
        staff_client = Client()
        staff_client.force_login(staff_user)
        staff_response = staff_client.get(url)
        self.assertEqual(staff_response.status_code, 200)
        self.assertContains(staff_response, reverse("viewer:archive-edit", args=[archive.pk, "edit"]))

    def test_image_view_unauthenticated_user_redirected_to_login(self):
        archive, raw_bytes = self._create_archive_with_zip()
        image = archive.image_set.first()
        url = reverse("viewer:image-view", args=[image.pk])
        response = self.anon_client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response.headers.get("Location", ""))

    def test_image_view_unextracted_streams_inline(self):
        archive, raw_bytes = self._create_archive_with_zip()
        image = archive.image_set.first()
        self.assertFalse(image.extracted)
        self.assertFalse(image.is_extracted_and_not_resized())

        url = reverse("viewer:image-view", args=[image.pk])
        response = self.auth_client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.streaming)
        self.assertIn('inline; filename="ext_01.jpg"', response.headers.get("Content-Disposition", ""))
        content = b"".join(response.streaming_content)
        self.assertEqual(content, raw_bytes[0])

    def test_image_view_extracted_not_resized_serves_inline(self):
        archive, raw_bytes = self._create_archive_with_zip()
        res = ArchiveExtractionService.extract(archive, resized=False)
        self.assertTrue(res)

        image = archive.image_set.first()
        self.assertTrue(image.extracted)
        self.assertTrue(image.is_extracted_and_not_resized())

        url = reverse("viewer:image-view", args=[image.pk])
        response = self.auth_client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('inline; filename="ext_01.jpg"', response.headers.get("Content-Disposition", ""))
        content = b"".join(response.streaming_content)
        self.assertEqual(content, raw_bytes[0])

    def test_archive_image_view_by_position(self):
        archive, raw_bytes = self._create_archive_with_zip()
        url = reverse("viewer:archive-image-view", args=[archive.pk, 2])
        response = self.auth_client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('inline; filename="ext_02.png"', response.headers.get("Content-Disposition", ""))
        content = b"".join(response.streaming_content)
        self.assertEqual(content, raw_bytes[1])

        img_url = reverse("viewer:archive-img-view", args=[archive.pk, 2])
        img_response = self.auth_client.get(img_url)
        self.assertEqual(img_response.status_code, 200)
        img_content = b"".join(img_response.streaming_content)
        self.assertEqual(img_content, raw_bytes[1])

    def test_image_download_nonexistent_and_deleted(self):
        url = reverse("viewer:image-download", args=[999999])
        response = self.auth_client.get(url)
        self.assertEqual(response.status_code, 404)

        archive, raw_bytes = self._create_archive_with_zip()
        archive.binned = True
        archive.save()
        image = archive.image_set.first()
        url = reverse("viewer:image-download", args=[image.pk])
        response = self.auth_client.get(url)
        self.assertEqual(response.status_code, 404)


class XAccelRedirectQuotingTests(TempMediaMixin, TestCase):
    def _create_media_jpeg(self, rel_name: str) -> str:
        path = os.path.join(self.media_root, rel_name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        PImage.new("RGB", (4, 4)).save(path, "JPEG")
        return rel_name

    def test_thumbnail_x_accel_path_is_percent_encoded(self):
        name = self._create_media_jpeg("images/thumbs/archive_xaccel/my cover é#1.jpg")
        user = User.objects.create_user(username="xaccel", password="pw")
        archive = Archive.objects.create(title="thumb", public=True, user=user)
        Archive.objects.filter(pk=archive.pk).update(thumbnail=name)

        url = reverse("viewer:archive-thumb", args=[archive.pk])
        with patch.object(settings.CRAWLER_SETTINGS.urls, "behind_proxy", False):
            spoofed = self.client.get(url, HTTP_X_FORWARDED_HOST="evil.example.com")
            self.assertEqual(spoofed.status_code, 302)
            self.assertNotIn("X-Accel-Redirect", spoofed.headers)

        with patch.object(settings.CRAWLER_SETTINGS.urls, "behind_proxy", True):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.headers["X-Accel-Redirect"], "/image/images/thumbs/archive_xaccel/my%20cover%20%C3%A9%231.jpg"
            )

    def test_archive_download_gates_x_accel_on_behind_proxy(self):
        user = User.objects.create_user(username="xaccel_dl", password="pw")
        archive = Archive.objects.create(title="[Group] Title & Co #1", public=True, user=user)
        Archive.objects.filter(pk=archive.pk).update(zipped="galleries/hath_dls/my file #1.zip")

        url = reverse("viewer:archive-download", args=[archive.pk])
        with patch.object(settings.CRAWLER_SETTINGS.urls, "behind_proxy", False):
            spoofed = self.client.get(url, HTTP_X_FORWARDED_HOST="evil.example.com")
            self.assertEqual(spoofed.status_code, 302)
            self.assertNotIn("X-Accel-Redirect", spoofed.headers)

        with patch.object(settings.CRAWLER_SETTINGS.urls, "behind_proxy", True):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["X-Accel-Redirect"], "/download/galleries/hath_dls/my%20file%20%231.zip")
            self.assertEqual(
                response.headers["Content-Disposition"],
                "attachment; filename*=UTF-8''%5BGroup%5D%20Title%20%26%20Co%20%231.zip",
            )

    def test_gallery_thumb_and_image_url_gate_x_accel_on_behind_proxy(self):
        user = User.objects.create_user(username="xaccel_g", password="pw")
        gallery_thumb_name = self._create_media_jpeg("images/thumbs/gallery_xaccel/cover #2.jpg")
        gallery = Gallery.objects.create(gid="900001", provider="panda", title="G", public=True)
        Gallery.objects.filter(pk=gallery.pk).update(thumbnail=gallery_thumb_name)

        image_name = self._create_media_jpeg("images/image_xaccel/page 01#a.jpg")
        archive = Archive.objects.create(title="ImgArch", public=True, user=user)
        image = Image.objects.create(archive=archive, position=1, extracted=True, image=image_name)

        gallery_url = reverse("viewer:gallery-thumb", args=[gallery.pk])
        image_view_url = reverse("viewer:image-url", args=[image.pk])

        with patch.object(settings.CRAWLER_SETTINGS.urls, "behind_proxy", False):
            g_spoofed = self.client.get(gallery_url, HTTP_X_FORWARDED_HOST="evil.example.com")
            self.assertEqual(g_spoofed.status_code, 302)
            self.assertNotIn("X-Accel-Redirect", g_spoofed.headers)

            i_spoofed = self.client.get(image_view_url, HTTP_X_FORWARDED_HOST="evil.example.com")
            self.assertEqual(i_spoofed.status_code, 302)
            self.assertNotIn("X-Accel-Redirect", i_spoofed.headers)

        with patch.object(settings.CRAWLER_SETTINGS.urls, "behind_proxy", True):
            g_resp = self.client.get(gallery_url)
            self.assertEqual(g_resp.status_code, 200)
            self.assertEqual(
                g_resp.headers["X-Accel-Redirect"], "/image/images/thumbs/gallery_xaccel/cover%20%232.jpg"
            )

            i_resp = self.client.get(image_view_url)
            self.assertEqual(i_resp.status_code, 200)
            self.assertEqual(i_resp.headers["X-Accel-Redirect"], "/image/images/image_xaccel/page%2001%23a.jpg")

    def test_archive_ext_download_quotes_filename_without_double_encoding(self):
        user = User.objects.create_user(username="xaccel_ext", password="pw")
        archive = Archive.objects.create(title="[Group] Title & Co #1", public=True, user=user)
        Archive.objects.filter(pk=archive.pk).update(zipped="galleries/hath_dls/raw file.zip&evil=1#frag")
        archive.refresh_from_db()

        self.assertEqual(
            archive.pretty_name,
            "%5BGroup%5D%20Title%20%26%20Co%20%231.zip%26evil%3D1%23frag",
        )

        url = reverse("viewer:archive-ext-download", args=[archive.pk])
        with patch.object(settings.CRAWLER_SETTINGS.urls, "external_media_server", "https://media.example.com"):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(
                resp["Location"],
                "https://media.example.com/galleries/hath_dls/raw%20file.zip%26evil%3D1%23frag"
                "?filename=%5BGroup%5D%20Title%20%26%20Co%20%231.zip%26evil%3D1%23frag",
            )

            orig_resp = self.client.get(url + "?original")
            self.assertEqual(orig_resp.status_code, 302)
            self.assertEqual(
                orig_resp["Location"],
                "https://media.example.com/galleries/hath_dls/raw%20file.zip%26evil%3D1%23frag"
                "?filename=raw%20file.zip%26evil%3D1%23frag",
            )
