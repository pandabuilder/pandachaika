"""Archive and gallery detail pages (archive.html, gallery.html)."""

from typing import Any
from unittest.mock import patch

from bs4 import BeautifulSoup, Tag as Element
from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from viewer.models import Archive, ArchiveManageEntry, Gallery, Image
from workers.models import TaskQueue


# With its size, so that the model doesn't open the file to get it
COVER: dict[str, Any] = {"thumbnail": "cover.jpg", "thumbnail_width": 200, "thumbnail_height": 280}


# Labels of the tools that change with the state of the archive or gallery
STATES = {
    "Reduce": "Expand", "Unfavorite": "Favorite", "Set private": "Set public", "Open gallery": "Hide gallery",
    "Unrecycle": "Recycle",
}


def parse(response: Any) -> BeautifulSoup:
    return BeautifulSoup(response.content, "html.parser")


def select(soup: Element, selector: str) -> Element:
    element = soup.select_one(selector)
    assert element is not None, selector
    return element


def badges(response: Any) -> list[str]:
    return [badge.get_text(strip=True) for badge in parse(response).select(".dt-titles > .dt-badges > .badge")]


def label(button: Element) -> str:
    for hidden in button.select(".dt-count, .visually-hidden"):
        hidden.extract()
    text = button.get_text(" ", strip=True)
    return STATES.get(text, text)


def grid_cells(grid: Element) -> list[tuple[int, list[str] | None]]:
    """The columns and labels of each cell of a tools grid, with None as labels if it shows the status of a task.

    The size and position of the tools only depend on the columns of the cells, and on their order.
    """
    cells: list[tuple[int, list[str] | None]] = []
    for child in grid.find_all(recursive=False):
        # A form with display: contents, its button is the cell.
        cell = select(child, ".btn") if child.name == "form" else child
        classes: Any = cell.get("class") or []
        buttons = [cell] if "btn" in classes else cell.select(".btn")
        is_task = cell.select_one(".task-status") is not None
        cells.append(
            (2 if "dt-wide" in classes else 1, None if is_task else [label(button) for button in buttons])
        )
    return cells


def tools(response: Any) -> dict[str, Any]:
    """Everything that gives the tools of a page their place."""
    soup = parse(response)
    found: dict[str, Any] = {"download": [label(button) for button in soup.select(".dt-download > .btn")]}
    for group in soup.select(".dt-sidebar .dt-group"):
        name = select(group, ".dm-lbl").get_text(strip=True)
        found[name] = [grid_cells(grid) for grid in group.select(".dt-grid")]
        found[name] += [label(button) for button in group.select(".dt-toggles .btn, #view-mode-group .btn")]
    found["strip"] = [label(button) for button in soup.select(".dt-strip > .btn")]
    return found


@patch.object(Gallery, "schedule_thumbnail_fetch", lambda self, *a, **k: None)
class DetailPagesTestCase(TestCase):
    admin: User
    collaborator: User
    user: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = User.objects.create_superuser("detail_admin", password="x")
        cls.collaborator = User.objects.create_user("detail_collaborator", password="x")
        cls.collaborator.user_permissions.set(
            Permission.objects.filter(
                content_type__app_label="viewer",
                codename__in=(
                    "expand_archive", "mark_archive", "view_marks", "update_metadata", "publish_archive",
                    "recycle_archive", "mark_similar_archive", "publish_gallery", "mark_delete_gallery",
                    "download_gallery",
                ),
            )
        )
        cls.user = User.objects.create_user("detail_user", password="x")

    def get(self, name: str, pk: int, user: User | None) -> Any:
        self.client.logout()
        if user:
            self.client.force_login(user)
        response = self.client.get(reverse(name, args=[pk]))
        self.assertEqual(response.status_code, 200)
        return response

    def assert_same_tools(self, name: str, pks: list[int], user: User | None) -> dict[str, Any]:
        expected = tools(self.get(name, pks[0], user))
        self.assertEqual(bool(expected["strip"]), user is None)
        self.assertEqual("Info" in expected, user is not None)
        for pk in pks[1:]:
            found = tools(self.get(name, pk, user))
            with self.subTest(page=name, pk=pk, user=user and user.username):
                self.assertEqual(found.keys(), expected.keys())
                for group, value in expected.items():
                    for grid, expected_grid in zip(found[group], value, strict=True):
                        if not isinstance(expected_grid, list):
                            self.assertEqual(grid, expected_grid)
                            continue
                        self.assertEqual([columns for columns, _ in grid], [columns for columns, _ in expected_grid])
                        for (_, labels), (_, expected_labels) in zip(grid, expected_grid):
                            if labels is not None:
                                self.assertEqual(labels, expected_labels)
        return expected


class ArchiveDetailPageTests(DetailPagesTestCase):
    def create_archive(self, **kwargs: Any) -> Archive:
        values: dict[str, Any] = {
            "title": "Archive", "zipped": "some/file.zip", "crc32": "ABCD1234", "filecount": 10, "filesize": 1000,
            "user": self.admin, "public": True, "public_date": timezone.now(),
        }
        values.update(kwargs)
        return Archive.objects.create(**values)

    def setUp(self) -> None:
        gallery = Gallery.objects.create(
            gid="1", provider="panda", title="Gallery", public=True, filecount=12, filesize=1000
        )
        hidden = Gallery.objects.create(gid="2", provider="panda", title="Hidden", public=True, hidden=True)
        self.plain = self.create_archive()
        self.expanded = self.create_archive(
            title="Expanded " * 40, title_jpn="タイトル", gallery=gallery, extracted=True, **COVER
        )
        Image.objects.bulk_create(
            Image(archive=self.expanded, position=i, archive_position=i, extracted=True) for i in (1, 2)
        )
        ArchiveManageEntry.objects.create(archive=self.expanded, mark_reason="reason", mark_priority=None)
        self.recycled = self.create_archive(gallery=hidden, binned=True, file_deleted=True, public=False)
        self.downloading = self.create_archive(crc32="", public=False, filecount=0, filesize=0)
        self.busy = self.create_archive(gallery=gallery, public=False)
        for task_type in (
            "extract_worker", "contextual_extractor_worker", "fileinfo_worker",
            "calculate_sha1_worker", "mark_similar_worker", "convert_archive_worker",
        ):
            TaskQueue.objects.create(task_type=task_type, args=[self.busy.pk], user=self.admin)

        # Off by default
        enabled = patch("viewer.views.archive.crawler_settings.manga_extractor.enable", True)
        enabled.start()
        self.addCleanup(enabled.stop)

    def test_tools_do_not_depend_on_the_archive(self):
        pks = [a.pk for a in (self.plain, self.expanded, self.recycled, self.downloading, self.busy)]
        admin_tools = self.assert_same_tools("viewer:archive", pks, self.admin)
        self.assertEqual(admin_tools["download"], ["Download", ""])
        self.assertIn((2, ["Expand", "Expand resized"]), admin_tools["Archive"][0])
        self.assertIn((2, ["Extract context", ""]), admin_tools["Tools"][0])
        self.assertIn((1, ["Recycle"]), admin_tools["Status"][0])
        self.assertEqual(
            admin_tools["Show"],
            ["Inline cover", "File path", "Regular viewer", "Cover", "Thumbnails", "Full", "Single"],
        )
        self.assert_same_tools("viewer:archive", pks, self.collaborator)
        self.assert_same_tools("viewer:archive", pks, self.user)

        anonymous_tools = self.assert_same_tools("viewer:archive", [self.plain.pk, self.expanded.pk], None)
        self.assertEqual(
            anonymous_tools,
            {
                "download": ["Download", ""],
                "strip": ["JSON", "SHA1", "Image data", "Hover for cover", "Inline cover"],
            },
        )

    def test_tools_that_do_not_apply_are_disabled(self):
        def disabled(archive: Archive) -> set[str]:
            soup = parse(self.get("viewer:archive", archive.pk, self.admin))
            buttons = soup.select(".dt-download button[disabled][title], .dt-tools button[disabled][title]")
            return {b.get_text(" ", strip=True) for b in buttons if not b.find_parent(class_="task-status")}

        view_modes = {"Cover", "Thumbnails", "Full", "Single"}
        self.assertEqual(disabled(self.expanded), {"Expand resized"})
        self.assertEqual(
            disabled(self.plain), {"View online", "Recall API", "Hide gallery", "Hover for cover"} | view_modes
        )
        self.assertEqual(
            disabled(self.downloading),
            {
                "View online", "Expand", "Expand resized", "Download", "Recall API", "Hide gallery", "JSON", "SHA1",
                "Image data", "Hover for cover",
            } | view_modes,
        )

    def test_active_tasks_replace_their_buttons_and_the_tray_is_last(self):
        card = select(parse(self.get("viewer:archive", self.busy.pk, self.admin)), ".dt-tools")
        self.assertEqual(len(card.select(".dt-cell > .task-status")), 5)
        self.assertIsNone(card.select_one("#btn-extract-archive"))
        tray = card.find_all(recursive=False)[-1]
        self.assertEqual(tray.get("id"), "tools-task-tray")
        self.assertEqual(len(tray.select(".task-status")), 1)

        # Hidden with :empty
        soup = parse(self.get("viewer:archive", self.plain.pk, self.admin))
        self.assertEqual(select(soup, "#tools-task-tray").decode_contents(), "")

    def test_view_options(self):
        for archive, has_cover, has_viewer in ((self.expanded, True, True), (self.plain, False, False)):
            soup = parse(self.get("viewer:archive", archive.pk, self.admin))
            for toggle in ("inline-cover", "filepath", "regular-viewer"):
                self.assertIsNotNone(soup.select_one(f"#btn-toggle-{toggle}"))
            self.assertIsNotNone(soup.select_one("#archive-filepath-row"))
            self.assertIsNotNone(soup.select_one("#view-mode-group"))
            self.assertEqual(soup.select_one(".dt-layout > #inline-cover-container") is not None, has_cover)
            self.assertEqual(soup.select_one("#regular-viewer-container") is not None, has_viewer)

        # The path is only for staff, the viewer only for logged in users.
        response = self.get("viewer:archive", self.expanded.pk, self.user)
        self.assertNotContains(response, "archive-filepath-row")
        self.assertNotContains(response, "some/file.zip")
        self.assertContains(response, "btn-toggle-regular-viewer")
        response = self.get("viewer:archive", self.expanded.pk, None)
        self.assertContains(response, "btn-toggle-inline-cover")
        self.assertNotContains(response, "btn-toggle-regular-viewer")
        self.assertNotContains(response, 'id="regular-viewer-container"')

    def test_messages_are_in_the_content(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("viewer:archive", args=[self.plain.pk]),
            {"change-archive": "Submit", "title": "Changed", "zipped": "some/file.zip"},
            follow=True,
        )
        self.assertContains(response, "Archive successfully modified")
        soup = parse(response)
        self.assertIsNotNone(soup.select_one(".dt-body > .dt-content > .dm-messages"))
        self.assertEqual(len(soup.select(".dm-messages")), 1)

    def test_information(self):
        for user in (self.user, None):
            response = self.get("viewer:archive", self.expanded.pk, user)
            soup = parse(response)
            # The information goes before the tools, and without stat tiles.
            page = select(soup, ".dt-page")
            order = [str((child.get("class") or [""])[-1]) for child in page.select(".dt-content, .dt-sidebar, .dt-strip")]
            self.assertEqual(order, ["dt-content", "dt-sidebar" if user else "dt-strip"])
            self.assertEqual(soup.select(".dm-stat"), [])
            names = [name.get_text(strip=True) for name in soup.select(".dt-main .dm-kv-key")]
            self.assertIn("Images", names)
            self.assertIn("Total image size", names)
            self.assertEqual("Visibility" in names, user is not None)
            self.assertEqual("Available in backup" in names, user is None)
            # Only what's different from the gallery
            self.assertEqual(
                [diff.get_text(" ", strip=True) for diff in soup.select(".dt-kv-diff")], ["gallery: 12"]
            )
        self.assertNotContains(self.get("viewer:archive", self.plain.pk, None), "dt-kv-diff")

    def test_badges(self):
        expunged = Gallery.objects.create(
            gid="3", provider="panda", title="Expunged", public=True, expunged=True, category="Doujinshi"
        )
        archive = self.create_archive(gallery=expunged)
        recycled = self.create_archive(gallery=expunged, public=False, binned=True)
        for pk, user, expected in (
            (self.plain.pk, None, []),
            (self.plain.pk, self.user, ["Public"]),
            (archive.pk, None, ["Doujinshi", "Expunged"]),
            (archive.pk, self.user, ["Doujinshi", "Public", "Expunged"]),
            (recycled.pk, self.user, ["Doujinshi", "Private", "Recycled", "Expunged"]),
        ):
            with self.subTest(pk=pk, user=user):
                self.assertEqual(badges(self.get("viewer:archive", pk, user)), expected)

    def test_delete_archive_modal_chaika_style(self):
        self.client.force_login(self.admin)

        # Inline modal response for archive with file & gallery
        url = reverse("viewer:archive-delete", args=[self.expanded.pk]) + "?inline=1"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        soup = parse(response)
        self.assertIsNotNone(soup.select_one(".modal-header"))
        self.assertIsNotNone(soup.select_one(".modal-body"))
        self.assertIsNotNone(soup.select_one(".modal-footer"))
        self.assertIsNotNone(soup.select_one(".da-summary"))
        self.assertIsNotNone(soup.select_one("#select-delete-zip"))
        self.assertIsNotNone(soup.select_one("#select-delete-all"))
        self.assertIsNotNone(soup.select_one("#checkbox-delete-archive"))
        self.assertIsNotNone(soup.select_one("#checkbox-delete-file"))
        self.assertIsNotNone(soup.select_one("#checkbox-delete-zipped"))
        self.assertIsNotNone(soup.select_one("#checkbox-mark-gallery-deleted"))
        self.assertIsNotNone(soup.select_one("#checkbox-mark-gallery-denied"))
        self.assertIsNotNone(soup.select_one("#checkbox-delete-gallery"))
        self.assertIsNotNone(soup.select_one("button[name='delete_confirm'].btn-danger"))
        self.assertIsNone(soup.select_one(".list-group"))

        # Archive without zipped file or gallery disables zip preset and hides gallery options
        no_file = self.create_archive(zipped="", gallery=None)
        response_no_file = self.client.get(reverse("viewer:archive-delete", args=[no_file.pk]) + "?inline=1")
        self.assertEqual(response_no_file.status_code, 200)
        soup_no_file = parse(response_no_file)
        zip_preset = select(soup_no_file, "#select-delete-zip")
        self.assertTrue(zip_preset.has_attr("disabled"))
        self.assertIsNone(soup_no_file.select_one("#checkbox-delete-file"))
        self.assertIsNone(soup_no_file.select_one("#checkbox-delete-zipped"))
        self.assertIsNone(soup_no_file.select_one("#checkbox-delete-gallery"))

        # Standalone page wraps the form in Chaika Deep Navy card chrome without modal-header
        standalone = self.client.get(reverse("viewer:archive-delete", args=[self.expanded.pk]))
        self.assertEqual(standalone.status_code, 200)
        standalone_soup = parse(standalone)
        self.assertIsNone(standalone_soup.select_one(".modal-header"))
        self.assertIsNotNone(standalone_soup.select_one(".dm-page-header"))
        self.assertIsNotNone(standalone_soup.select_one(".dm-card"))
        self.assertIsNotNone(standalone_soup.select_one("#da-delete-form"))

        # Detail page popup modal has dm-modal class
        detail_soup = parse(self.get("viewer:archive", self.expanded.pk, self.admin))
        self.assertIsNotNone(detail_soup.select_one("#popup.dm-modal"))


class GalleryDetailPageTests(DetailPagesTestCase):
    def test_tools_do_not_depend_on_the_gallery(self):
        plain = Gallery.objects.create(gid="1", provider="panda", title="Plain", public=True)
        deleted = Gallery.objects.create(
            gid="2", provider="panda", title="Deleted " * 40, title_jpn="タイトル", public=True, hidden=True,
            status=Gallery.StatusChoices.DELETED, **COVER,
        )
        private = Gallery.objects.create(
            gid="3", provider="panda", title="Private", public=False, status=Gallery.StatusChoices.DENIED
        )
        busy = Gallery.objects.create(gid="4", provider="panda", title="Busy", public=False)
        for task_type, arg in (
            ("gallery_updater", busy.get_link()), ("web_crawler", busy.get_link()), ("gallery_thumbnail_worker", busy.pk),
        ):
            TaskQueue.objects.create(task_type=task_type, args=[arg], user=self.admin)

        pks = [plain.pk, deleted.pk, private.pk, busy.pk]
        for user in (self.admin, self.collaborator, self.user):
            self.assert_same_tools("viewer:gallery", pks, user)
        self.assert_same_tools("viewer:gallery", pks[:2], None)

        for pk, status in ((plain.pk, "Normal"), (deleted.pk, "Deleted"), (private.pk, "Denied")):
            card = select(parse(self.get("viewer:gallery", pk, self.admin)), ".dt-tools")
            self.assertEqual([b.get_text(strip=True) for b in card.select(".dt-current")], [status])

    def test_badges(self):
        plain = Gallery.objects.create(gid="1", provider="panda", title="Plain", public=False)
        deleted = Gallery.objects.create(
            gid="2", provider="panda", title="Deleted", public=True, expunged=True, category="Manga",
            status=Gallery.StatusChoices.DELETED,
        )
        self.assertEqual(badges(self.get("viewer:gallery", plain.pk, self.user)), ["Private"])
        self.assertEqual(
            badges(self.get("viewer:gallery", deleted.pk, self.user)), ["Manga", "Public", "Deleted", "Expunged"]
        )
        self.assertEqual(badges(self.get("viewer:gallery", deleted.pk, None)), ["Manga", "Expunged"])

    def test_only_staff_can_force_a_downloader(self):
        gallery = Gallery.objects.create(gid="1", provider="panda", title="Plain", public=True)
        with patch("viewer.views.head.gallery.crawler_settings.downloaders", {"panda_archive": 1}):
            response = self.get("viewer:gallery", gallery.pk, self.admin)
            self.assertContains(response, 'name="downloader" value="panda_archive"')
            response = self.get("viewer:gallery", gallery.pk, self.collaborator)
            self.assertContains(response, reverse("viewer:gallery-tool", args=[gallery.pk, "download"]))
            self.assertNotContains(response, 'name="downloader"')
