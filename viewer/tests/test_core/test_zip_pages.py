import io
import os
import zipfile
from types import SimpleNamespace

from django.test import SimpleTestCase

from core.base.utilities import (
    ZipImageLocator,
    get_images_from_zip,
    natural_path_key,
    open_zip_image,
    zfill_to_four,
)
from core.base.zip_flatten import (
    FlattenError,
    check_same_pages,
    flatten_nested_zips,
    flatten_zip_in_place,
    page_digests,
)
from viewer.tests.support import image_bytes, temp_dir, zip_bytes


def png(color: int) -> bytes:
    return image_bytes((4, 4), (color, color, color), "PNG")


def open_zip(data: bytes) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(data))


class PageOrderTests(SimpleTestCase):
    def test_flat_names_sort_like_the_legacy_key(self) -> None:
        names = ["10.jpg", "2.jpg", "Cover.png", "a1.jpg", "a01b.jpg", "page_9.webp"]
        self.assertEqual(sorted(names, key=zfill_to_four), sorted(names, key=natural_path_key))

    def test_folders_are_ordered_one_after_the_other(self) -> None:
        data = zip_bytes({f"{folder}/{page:03d}.jpg": png(page) for folder in ("ch2", "ch10") for page in (1, 2)})
        with open_zip(data) as current_zip:
            self.assertEqual(
                [entry[0] for entry in get_images_from_zip(current_zip)],
                ["ch2/001.jpg", "ch2/002.jpg", "ch10/001.jpg", "ch10/002.jpg"],
            )
            self.assertEqual(
                [entry[0] for entry in get_images_from_zip(current_zip, legacy_order=True)],
                ["ch2/001.jpg", "ch10/001.jpg", "ch2/002.jpg", "ch10/002.jpg"],
            )

    def test_archives_with_nested_zips_keep_the_legacy_order(self) -> None:
        nested = zip_bytes({"1.jpg": png(1)})
        data = zip_bytes({"a/1.jpg": png(2), "b/1.jpg": png(3), "a/2.jpg": png(4), "x.zip": nested})
        with open_zip(data) as current_zip:
            entries = get_images_from_zip(current_zip)
        self.assertEqual(entries, get_images_from_zip(open_zip(data), legacy_order=True))
        self.assertEqual([entry[0] for entry in entries], ["a/1.jpg", "b/1.jpg", "a/2.jpg", "1.jpg"])
        self.assertEqual(entries[3][1], "x.zip")


class ZipImageLocatorTests(SimpleTestCase):
    def setUp(self) -> None:
        self.data = zip_bytes({"b/1.jpg": png(1), "a/1.jpg": png(2), "a/2.jpg": png(3)})

    def test_stored_member_wins_over_the_position(self) -> None:
        with open_zip(self.data) as current_zip:
            locator = ZipImageLocator(current_zip)
            image = SimpleNamespace(zip_member="a/2.jpg", archive_position=1)
            self.assertEqual(locator.entry_for(image), ("a/2.jpg", None, "a/2.jpg"))

    def test_rows_without_a_member_use_the_legacy_position(self) -> None:
        with open_zip(self.data) as current_zip:
            locator = ZipImageLocator(current_zip)
            legacy = [entry[0] for entry in get_images_from_zip(current_zip, legacy_order=True)]
            for position, name in enumerate(legacy, start=1):
                entry = locator.entry_for(SimpleNamespace(zip_member=None, archive_position=position))
                self.assertEqual(entry and entry[0], name)
            self.assertIsNone(locator.entry_for(SimpleNamespace(zip_member=None, archive_position=4)))

    def test_member_missing_from_the_zip_finds_nothing(self) -> None:
        with open_zip(self.data) as current_zip:
            image = SimpleNamespace(zip_member="gone.jpg", archive_position=1)
            self.assertIsNone(ZipImageLocator(current_zip).entry_for(image))

    def test_open_zip_image_reads_nested_pages(self) -> None:
        data = zip_bytes({"x.zip": zip_bytes({"1.png": png(7)})})
        with open_zip(data) as current_zip:
            entry = get_images_from_zip(current_zip)[0]
            with open_zip_image(current_zip, entry) as image_file:
                self.assertEqual(image_file.read(), png(7))


class FlattenTests(SimpleTestCase):
    def setUp(self) -> None:
        self.dir = temp_dir(self)

    def write(self, name: str, members: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> str:
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(zip_bytes(members, compression))
        return path

    def test_nested_zips_become_folders_with_the_same_pages(self) -> None:
        source = self.write(
            "source.zip",
            {
                "cover.jpg": png(1),
                "info.txt": b"notes",
                "ch1.zip": zip_bytes({"001.png": png(2), "002.png": png(3), "readme.txt": b"x"}),
                "ch2.cbz": zip_bytes({"001.png": png(4)}),
            },
        )
        target = os.path.join(self.dir, "target.zip")

        result = flatten_nested_zips(source, target)

        self.assertEqual(result.folders, {"ch1.zip": "ch1", "ch2.cbz": "ch2"})
        with zipfile.ZipFile(target) as flattened:
            self.assertEqual(
                sorted(flattened.namelist()),
                ["ch1/001.png", "ch1/002.png", "ch1/readme.txt", "ch2/001.png", "cover.jpg", "info.txt"],
            )
            self.assertEqual(flattened.getinfo("ch1/001.png").compress_type, zipfile.ZIP_STORED)
            self.assertEqual(flattened.getinfo("info.txt").compress_type, zipfile.ZIP_DEFLATED)
            self.assertEqual(flattened.read("ch2/001.png"), png(4))
        self.assertEqual(check_same_pages(source, target), "")
        self.assertEqual(len(page_digests(target)), 4)

    def test_output_only_depends_on_the_input(self) -> None:
        source = self.write("source.zip", {"a.zip": zip_bytes({"1.png": png(1)}), "b.png": png(2)})
        first, second = os.path.join(self.dir, "1.zip"), os.path.join(self.dir, "2.zip")
        flatten_nested_zips(source, first)
        flatten_nested_zips(source, second)
        with open(first, "rb") as f1, open(second, "rb") as f2:
            self.assertEqual(f1.read(), f2.read())

    def test_folder_name_taken_gets_a_counter(self) -> None:
        source = self.write("source.zip", {"ch1/cover.png": png(1), "ch1.zip": zip_bytes({"1.png": png(2)})})
        target = os.path.join(self.dir, "target.zip")
        self.assertEqual(flatten_nested_zips(source, target).folders, {"ch1.zip": "ch1 (2)"})

    def test_invalid_nested_zips_are_copied(self) -> None:
        source = self.write("source.zip", {"broken.zip": b"not a zip", "1.png": png(1)})
        target = os.path.join(self.dir, "target.zip")
        result = flatten_nested_zips(source, target)
        self.assertFalse(result.changed)
        self.assertEqual(result.skipped, ["broken.zip"])

    def test_refuses_two_levels_and_unsafe_names(self) -> None:
        target = os.path.join(self.dir, "target.zip")
        deep = self.write("deep.zip", {"a.zip": zip_bytes({"b.zip": zip_bytes({"1.png": png(1)})})})
        with self.assertRaises(FlattenError):
            flatten_nested_zips(deep, target)
        self.assertFalse(os.path.exists(target))
        unsafe = self.write("unsafe.zip", {"a.zip": zip_bytes({"../1.png": png(1)})})
        with self.assertRaises(FlattenError):
            flatten_nested_zips(unsafe, target)

    def test_in_place_replaces_the_file_when_the_pages_match(self) -> None:
        path = self.write("archive.zip", {"cover.png": png(1), "ch1.zip": zip_bytes({"1.png": png(2)})})
        before = page_digests(path)
        os.chmod(path, 0o640)

        result = flatten_zip_in_place(path)

        self.assertIsNotNone(result)
        self.assertEqual(page_digests(path), before)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)
        with zipfile.ZipFile(path) as flattened:
            self.assertIn("ch1/1.png", flattened.namelist())
        self.assertEqual([name for name in os.listdir(self.dir) if name.startswith(".flatten_")], [])

    def test_in_place_keeps_the_file_when_the_order_would_change(self) -> None:
        # The legacy order ties "ch1.zip" and "ch1.png" (both "ch0001") and keeps the zip's order, the folder
        # aware order puts the file before the folder.
        path = self.write("archive.zip", {"ch1.zip": zip_bytes({"x.png": png(1)}), "ch1.png": png(2)})
        with open(path, "rb") as f:
            original = f.read()
        with self.assertLogs("core.base.zip_flatten", "WARNING") as logs:
            self.assertIsNone(flatten_zip_in_place(path))
        self.assertIn("Page 1 is a different image", logs.output[0])
        with open(path, "rb") as f:
            self.assertEqual(f.read(), original)

    def test_in_place_ignores_archives_without_nested_zips(self) -> None:
        path = self.write("archive.zip", {"1.png": png(1)})
        self.assertIsNone(flatten_zip_in_place(path))
