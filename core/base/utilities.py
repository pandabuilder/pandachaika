import hashlib
import heapq
import html.entities
import logging
import os
import re
import shutil
import stat
import threading
import time
import typing
import zipfile
import zlib
import fnmatch
import contextlib
from datetime import timedelta, datetime, timezone
from difflib import SequenceMatcher
from collections.abc import Sequence, Iterator, Iterable
from itertools import tee, islice, chain
from tempfile import mkdtemp, mkstemp
from typing import Any

from core.base.cancellation import TaskCancelledError, interruptible_sleep
from core.base.errors import ProviderBannedError
from core.base.types import GalleryData, ArchiveGenericFile

import rarfile
import py7zr

import requests

if typing.TYPE_CHECKING:
    from core.base.types import ProviderSettings
    from core.base import setup

logger = logging.getLogger(__name__)

WAYBACK_API_URL = "https://web.archive.org/cdx/search/cdx"

ZIP_CONTAINER_REGEX = re.compile(r"(\.zip|\.cbz)$", re.IGNORECASE)
IMAGES_REGEX = re.compile(r"(\.jpeg|\.jpg|\.png|\.gif|\.webp)$", re.IGNORECASE)
ZIP_CONTAINER_EXTENSIONS = [".zip", ".cbz"]
# ASCII control characters (newlines, tabs, ...), with the whitespace around them. Torrent uploaders sometimes leave
# them in file names, which breaks FTP (line based) and most tools.
CONTROL_CHARACTERS_REGEX = re.compile(r"\s*[\x00-\x1f\x7f]+\s*")

REPLACE_CHARS = (
    ("\\", "＼"),
    ("/", "／"),
    (":", "："),
    ("*", "＊"),
    ("?", "？"),
    ('"', "＂"),
    ("<", "＜"),
    (">", "＞"),
    ("|", "｜"),
)


def discard_string_by_cutoff(base: str, compare: str, cutoff: float) -> bool:

    s: SequenceMatcher = SequenceMatcher()
    s.set_seq2(base)
    s.set_seq1(compare)
    if s.real_quick_ratio() >= cutoff and s.quick_ratio() >= cutoff and s.ratio() >= cutoff:
        return True
    return False


def remove_control_characters(name: str) -> str:
    """Replace control characters in a file name with a space, without leaving spaces at the ends or before the
    extension: "Title [Group]\\n.zip" becomes "Title [Group].zip". Names without control characters are unchanged."""
    if not CONTROL_CHARACTERS_REGEX.search(name):
        return name
    stem, extension = os.path.splitext(CONTROL_CHARACTERS_REGEX.sub(" ", name))
    return stem.strip() + extension.strip()


def plan_control_character_renames(paths: Iterable[str]) -> list[tuple[str, str]]:
    """Renames needed so no component of ``paths`` (relative, "/" separated) has control characters, as
    (current path, new name of its last component). Deepest paths come first, so each path is still valid when
    its rename is applied (its parent folders are renamed after it)."""
    to_rename: set[str] = set()
    for path in paths:
        parts = path.split("/")
        for depth in range(1, len(parts) + 1):
            if CONTROL_CHARACTERS_REGEX.search(parts[depth - 1]):
                to_rename.add("/".join(parts[:depth]))
    renames = []
    for path in sorted(to_rename, key=lambda x: (-x.count("/"), x)):
        new_name = remove_control_characters(path.rsplit("/", 1)[-1])
        if new_name:
            renames.append((path, new_name))
    return renames


def replace_illegal_name(filepath: str, max_bytes: int = 240) -> str:
    delete_chars = r'\/:*?"<>|'

    filepath = remove_control_characters(filepath)

    for c in delete_chars:
        filepath = filepath.replace(c, "")

    # Don't end with dot, might confuse some languages/OS.
    if filepath.endswith(".") and len(filepath) > 1:
        filepath = filepath[:-1]

    # Limit to 240 bytes to ensure room for extensions (.zip: 4B), temporary suffixes (.part: 5B),
    # and duplicate markers (-2: 2B). Ext4 filename limit is 255 bytes.
    try:
        formatted_path = filepath.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    except Exception:
        formatted_path = filepath[:max_bytes]

    if formatted_path.endswith(".") and len(formatted_path) > 1:
        formatted_path = formatted_path[:-1]

    return formatted_path


def replace_illegal_win32_with_unicode_full_width(filepath: str, max_bytes: int = 240) -> str:
    for c in REPLACE_CHARS:
        filepath = filepath.replace(c[0], c[1])

    # Don't end with dot, might confuse some languages/OS.
    if filepath.endswith(".") and len(filepath) > 1:
        filepath = filepath[:-1]

    # Limit byte length
    try:
        formatted_path = filepath.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    except Exception:
        formatted_path = filepath[:max_bytes]

    if formatted_path.endswith(".") and len(formatted_path) > 1:
        formatted_path = formatted_path[:-1]

    return formatted_path


def to_full_width(title: str) -> str:
    for c in REPLACE_CHARS:
        title = title.replace(c[0], c[1])
    return title


CRC32_HEX_REGEX = re.compile(r"^[0-9A-Fa-f]{1,8}$")


def normalize_crc32(value: str | None) -> str:
    """CRC32 in the stored format: 8 uppercase hex digits (as ``calc_crc32`` returns it).

    Older versions stored it with "%X", without leading zeros (33AC069 for 033AC069). Values that aren't a CRC32
    (e.g. empty) are returned unchanged.
    """
    if value is None:
        return ""
    stripped = value.strip()
    if CRC32_HEX_REGEX.match(stripped):
        return stripped.upper().zfill(8)
    return value


def calc_crc32(filename: str, use_pool: bool = False) -> str:
    if use_pool:
        try:
            from core.base.process_pool import calc_crc32_in_pool

            return calc_crc32_in_pool(filename)
        except Exception:
            pass
    prev = 0
    with open(filename, "rb") as file_to_check:
        while chunk := file_to_check.read(1048576):
            prev = zlib.crc32(chunk, prev)
    return "%08X" % (prev & 0xFFFFFFFF)


def sha1_from_file_object(fp: typing.IO | str, close_object: bool = False):

    if isinstance(fp, str):
        file_object: typing.IO | typing.BinaryIO = open(fp, "rb")
    else:
        file_object = fp

    block_size = 65536
    hasher = hashlib.sha1()
    buf = file_object.read(block_size)
    while len(buf) > 0:
        hasher.update(buf)
        buf = file_object.read(block_size)
    if close_object or isinstance(fp, str):
        file_object.close()
    return hasher.hexdigest()


def chunks[T](sequence: Sequence[T], n: int):
    """Yield successive n-sized chunks from l."""
    for i in range(0, len(sequence), n):
        yield sequence[i : i + n]


def zfill_repl(match_obj: typing.Match):
    return match_obj.group(0).zfill(4)


def zfill_to_four(namefile: str) -> str:
    """Legacy page sort key: the file name without extension, lowercased, with its numbers padded to four digits.
    It ignores folders, so pages from different folders sharing a name get interleaved. Archives ingested before
    the folder aware order (``natural_path_key``) were numbered with it."""
    filename = os.path.splitext(os.path.basename(namefile))[0]

    filename = re.sub(r"\d+", zfill_repl, filename)

    return filename.lower()


def natural_path_key(namefile: str) -> tuple[str, ...]:
    """Page sort key that orders folder by folder, then by file name, padding the numbers of every part to four
    digits. For a name without folders it orders exactly like ``zfill_to_four``."""
    parts = [part for part in namefile.replace("\\", "/").split("/") if part]
    if not parts:
        return ("",)
    keys = [re.sub(r"\d+", zfill_repl, folder).lower() for folder in parts[:-1]]
    keys.append(zfill_to_four(parts[-1]))
    return tuple(keys)


def accept_images_only(name: str) -> str | None:
    if IMAGES_REGEX.search(name) and "__MACOSX" not in name:
        return name
    else:
        return None


def discard_zipfile_extra_files(name: str) -> str | None:
    if "__MACOSX" not in name:
        return name
    else:
        return None


def accept_images_only_info(fileinfo: zipfile.ZipInfo) -> zipfile.ZipInfo | None:
    if IMAGES_REGEX.search(fileinfo.filename) and "__MACOSX" not in fileinfo.filename:
        return fileinfo
    else:
        return None


def discard_zipfile_extra_files_info(fileinfo: zipfile.ZipInfo) -> zipfile.ZipInfo | None:
    if "__MACOSX" not in fileinfo.filename:
        return fileinfo
    else:
        return None


# Allows 1 nested zip level, returns tuple: filename, containing zip(nested), extracted_name (adds nested zipfile)
def split_crawler_options(items: Iterable[str]) -> tuple[list[str], list[str]]:
    """Split user supplied links into (links, rejected). The web crawler parses its task args as a command line, so
    an item starting with "-" would be read as an option (``-f <path>`` reads a file on the server, for instance)
    instead of a link. Callers queue only the links, with their own options added separately."""
    links: list[str] = []
    rejected: list[str] = []
    for item in items:
        if item.lstrip().startswith("-"):
            rejected.append(item)
        else:
            links.append(item)
    return links, rejected


# (member name, containing nested zip or None, display name). The display name of a nested page adds the nested zip.
ZipImageEntry = tuple[str, str | None, str]


def zip_has_nested_containers(current_zip: zipfile.ZipFile) -> bool:
    """Whether the zip has entries named like zip containers (.zip, .cbz), outside __MACOSX."""
    return any(
        ZIP_CONTAINER_REGEX.search(name) and discard_zipfile_extra_files(name) for name in current_zip.namelist()
    )


def get_images_from_zip(current_zip: zipfile.ZipFile, legacy_order: bool = False) -> list[ZipImageEntry]:
    """The archive's pages in reading order, nested zips (1 level) expanded where they sort.

    Pages are ordered folder by folder (``natural_path_key``). ``legacy_order`` sorts by file name only, ignoring
    folders (``zfill_to_four``), as every archive ingested before the folder aware order was. Archives that still
    have nested zips always use the legacy order: their nested pages can't be stored on ``Image.zip_member``, so they
    are found by their position in this listing, which must not change.
    """
    if not legacy_order and zip_has_nested_containers(current_zip):
        legacy_order = True
    sort_key: typing.Callable[[str], typing.Any] = zfill_to_four if legacy_order else natural_path_key
    filtered_files = list(filter(discard_zipfile_extra_files, sorted(current_zip.namelist(), key=sort_key)))

    nested_files: list[ZipImageEntry] = []

    for current_file in filtered_files:
        if IMAGES_REGEX.search(current_file):
            nested_files.append((current_file, None, current_file))
        elif ZIP_CONTAINER_REGEX.search(current_file):
            try:
                with current_zip.open(current_file) as current_nested_zip_file:
                    try:
                        nested_zip = zipfile.ZipFile(current_nested_zip_file, "r")
                    except (zipfile.BadZipFile, NotImplementedError):
                        continue
                    nested_filtered_files = list(
                        filter(accept_images_only, sorted(nested_zip.namelist(), key=sort_key))
                    )
                    found_files = [
                        (x, current_file, "{}_{}".format(os.path.splitext(current_file)[0], x))
                        for x in nested_filtered_files
                    ]
                    nested_files.extend(found_files)
                    nested_zip.close()
            except (zipfile.BadZipFile, NotImplementedError):
                continue

    return nested_files


@contextlib.contextmanager
def open_zip_image(current_zip: zipfile.ZipFile, entry: ZipImageEntry) -> Iterator[typing.IO[bytes]]:
    """Open a page listed by ``get_images_from_zip``, inside its nested zip if it has one."""
    member, nested, _ = entry
    if nested is None:
        with current_zip.open(member) as image_file:
            yield image_file
    else:
        with current_zip.open(nested) as nested_file, zipfile.ZipFile(nested_file) as nested_zip:
            with nested_zip.open(member) as image_file:
                yield image_file


class ZipImageLocator:
    """Finds the zip entries of an archive's Image rows.

    A row stores its entry in ``zip_member``. Rows without one (archives ingested before it existed and not
    backfilled yet, and pages inside nested zips) are found by ``archive_position`` in the legacy listing order,
    the order those archives were numbered with. A ``zip_member`` that isn't in the zip finds nothing: the file
    was replaced, and a position would be a guess.
    """

    def __init__(self, current_zip: zipfile.ZipFile) -> None:
        self.zip = current_zip
        self._names: set[str] | None = None
        self._legacy_entries: list[ZipImageEntry] | None = None

    def legacy_entries(self) -> list[ZipImageEntry]:
        if self._legacy_entries is None:
            self._legacy_entries = get_images_from_zip(self.zip, legacy_order=True)
        return self._legacy_entries

    def entry_for(self, image: Any) -> ZipImageEntry | None:
        member = getattr(image, "zip_member", None)
        if member:
            if self._names is None:
                self._names = set(self.zip.namelist())
            return (member, None, member) if member in self._names else None
        position = getattr(image, "archive_position", None)
        entries = self.legacy_entries()
        if position and 1 <= position <= len(entries):
            return entries[position - 1]
        return None

    def entries_for(self, images: Iterable[Any]) -> list[tuple[Any, ZipImageEntry]]:
        """(image, entry) for every image that has an entry, in the given order."""
        located = []
        for image in images:
            entry = self.entry_for(image)
            if entry is not None:
                located.append((image, entry))
        return located


def filecount_in_zip(filepath: str) -> int:
    try:
        my_zip = zipfile.ZipFile(filepath, "r")
    except (zipfile.BadZipFile, NotImplementedError):
        return 0

    total_count = 0

    filtered_files = list(filter(discard_zipfile_extra_files, my_zip.namelist()))

    for current_file in filtered_files:
        if IMAGES_REGEX.search(current_file):
            total_count += 1
        elif ZIP_CONTAINER_REGEX.search(current_file):
            try:
                with my_zip.open(current_file) as current_nested_zip_file:
                    try:
                        nested_zip = zipfile.ZipFile(current_nested_zip_file, "r")
                    except (zipfile.BadZipFile, NotImplementedError):
                        continue
                    nested_files = list(filter(accept_images_only, nested_zip.namelist()))
                    total_count += len(nested_files)
                    nested_zip.close()
            except (zipfile.BadZipFile, NotImplementedError):
                continue

    my_zip.close()

    return total_count


def get_zip_filesize(filepath: str) -> int:
    try:
        my_zip = zipfile.ZipFile(filepath, "r")
    except (zipfile.BadZipFile, NotImplementedError):
        return -1

    total_size = 0

    filtered_files = list(filter(discard_zipfile_extra_files_info, sorted(my_zip.infolist(), key=lambda x: x.filename)))

    for current_file_info in filtered_files:
        if IMAGES_REGEX.search(current_file_info.filename):
            total_size += int(current_file_info.file_size)
        elif ZIP_CONTAINER_REGEX.search(current_file_info.filename):
            try:
                with my_zip.open(current_file_info.filename) as current_nested_zip_file:
                    try:
                        nested_zip = zipfile.ZipFile(current_nested_zip_file, "r")
                    except (zipfile.BadZipFile, NotImplementedError):
                        continue
                    nested_files = list(
                        filter(accept_images_only_info, sorted(nested_zip.infolist(), key=lambda x: x.filename))
                    )
                    total_size += sum([x.file_size for x in nested_files])
                    nested_zip.close()
            except (zipfile.BadZipFile, NotImplementedError):
                continue

    my_zip.close()

    return total_size


def _make_tree_accessible(root: str) -> None:
    """Ensure owner read/write (and execute on dirs) for everything under ``root``.

    Archives created on Windows or Unix can carry read-only/restrictive modes on
    folders or files (e.g. DOS read-only bit or 0o555/0o000), which would otherwise
    block reading extracted files or removing the temp directory on POSIX.
    """
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames:
            path = os.path.join(dirpath, name)
            try:
                mode = stat.S_IMODE(os.lstat(path).st_mode)
                if (mode & 0o700) != 0o700:
                    os.chmod(path, mode | 0o700)
            except OSError:
                pass
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
                if not stat.S_ISLNK(st.st_mode):
                    mode = stat.S_IMODE(st.st_mode)
                    if (mode & 0o600) != 0o600:
                        os.chmod(path, mode | 0o600)
            except OSError:
                pass


def _target_file_mode(filepath: str) -> int:
    try:
        return (stat.S_IMODE(os.stat(filepath).st_mode) | 0o600) & ~0o111
    except OSError:
        return 0o644


def convert_rar_to_zip(filepath: str, temp_path: str | None = None) -> int:
    try:
        my_rar = rarfile.RarFile(filepath, "r")
    except (rarfile.BadRarFile, rarfile.NotRarFile):
        return -1

    dest_dir = os.path.dirname(os.path.abspath(filepath))
    target_mode = _target_file_mode(filepath)
    fd, temp_zip_path = mkstemp(dir=dest_dir, prefix=".convert_", suffix=".zip")
    os.close(fd)

    try:
        with my_rar:
            infos = [
                info
                for info in sorted(my_rar.infolist(), key=lambda x: x.filename)
                if info.is_file() and discard_zipfile_extra_files(info.filename)
            ]
            # Stream entries straight into the new zip instead of extracting to disk:
            # rarfile.extract() applies stored directory/file permissions (such as Windows'
            # read-only folder attribute -> 0o555 on POSIX) immediately, which causes
            # EACCES when extracting files inside that folder or reading 0o000 files.
            with zipfile.ZipFile(temp_zip_path, "w") as new_zipfile:
                for info in infos:
                    arcname = os.path.basename(info.filename.replace("\\", "/"))
                    if not arcname:
                        continue
                    force_zip64 = info.file_size >= zipfile.ZIP64_LIMIT
                    with my_rar.open(info, "r") as src, new_zipfile.open(
                        arcname, "w", force_zip64=force_zip64
                    ) as dst:
                        shutil.copyfileobj(src, dst)

        try:
            os.chmod(temp_zip_path, target_mode)
        except OSError:
            pass
        os.replace(temp_zip_path, filepath)
        return 0
    except Exception:
        if os.path.exists(temp_zip_path):
            try:
                os.remove(temp_zip_path)
            except OSError:
                pass
        raise


def convert_7z_to_zip(filepath: str, temp_path: str | None = None) -> int:
    try:
        my_7z = py7zr.SevenZipFile(filepath, "r")
    except py7zr.Bad7zFile:
        return -1

    dest_dir = os.path.dirname(os.path.abspath(filepath))
    target_mode = _target_file_mode(filepath)
    dirpath = mkdtemp(dir=temp_path)
    fd, temp_zip_path = mkstemp(dir=dest_dir, prefix=".convert_", suffix=".zip")
    os.close(fd)

    try:
        with my_7z:
            filtered_files = [
                info.filename
                for info in sorted(my_7z.list(), key=lambda x: x.filename)
                if not info.is_directory and discard_zipfile_extra_files(info.filename)
            ]
            if filtered_files:
                my_7z.extract(targets=filtered_files, path=dirpath)
                _make_tree_accessible(dirpath)

        with zipfile.ZipFile(temp_zip_path, "w") as new_zipfile:
            for filename in filtered_files:
                normalized = filename.replace("\\", "/")
                arcname = os.path.basename(normalized)
                if not arcname:
                    continue
                extracted_path = os.path.join(dirpath, normalized)
                if os.path.isfile(extracted_path):
                    new_zipfile.write(extracted_path, arcname=arcname)

        try:
            os.chmod(temp_zip_path, target_mode)
        except OSError:
            pass
        os.replace(temp_zip_path, filepath)
        return 0
    except Exception:
        if os.path.exists(temp_zip_path):
            try:
                os.remove(temp_zip_path)
            except OSError:
                pass
        raise
    finally:
        _make_tree_accessible(dirpath)
        shutil.rmtree(dirpath, ignore_errors=True)


def check_and_convert_to_zip(filepath: str, temp_path: str | None = None) -> tuple[str, int]:
    try:
        zipfile.ZipFile(filepath, "r")
        return "zip", 0
    except zipfile.BadZipFile as e:
        if str(e) != "File is not a zip file":
            return "zip", 1
    try:
        rarfile.RarFile(filepath, "r")
        convert_rar_to_zip(filepath, temp_path)
        return "rar", 2
    except rarfile.NotRarFile:
        pass
    try:
        py7zr.SevenZipFile(filepath, "r")
        convert_7z_to_zip(filepath, temp_path)
        return "7z", 2
    except py7zr.exceptions.Bad7zFile as e:
        if str(e) != "not a 7z file":
            return "unknown", 1
    return "unknown", 1
    # zipfile.BadZipFile: File is not a zip file
    # rarfile.NotRarFile: Not a RAR file
    # py7zr.exceptions.Bad7zFile: not a 7z file


def get_zip_fileinfo(
    filepath: str, get_extra_data: bool = False
) -> tuple[int, int, list[ArchiveGenericFile] | None]:
    try:
        my_zip = zipfile.ZipFile(filepath, "r")
    except (zipfile.BadZipFile, NotImplementedError):
        return -1, -1, None

    total_size = 0
    total_count = 0

    if get_extra_data:
        other_file_data: list[ArchiveGenericFile] | None = []
    else:
        other_file_data = None

    filtered_files = list(filter(discard_zipfile_extra_files_info, sorted(my_zip.infolist(), key=lambda x: x.filename)))

    for index, current_file_info in enumerate(filtered_files, start=1):
        if IMAGES_REGEX.search(current_file_info.filename):
            total_size += int(current_file_info.file_size)
            total_count += 1
        elif ZIP_CONTAINER_REGEX.search(current_file_info.filename):
            try:
                with my_zip.open(current_file_info.filename) as current_nested_zip_file:
                    try:
                        nested_zip = zipfile.ZipFile(current_nested_zip_file, "r")
                    except (zipfile.BadZipFile, NotImplementedError):
                        continue
                    nested_files = list(
                        filter(accept_images_only_info, sorted(nested_zip.infolist(), key=lambda x: x.filename))
                    )
                    total_count += len(nested_files)
                    total_size += sum([x.file_size for x in nested_files])
                    nested_zip.close()
            except (zipfile.BadZipFile, NotImplementedError):
                continue
        elif other_file_data is not None and not current_file_info.is_dir():
            file_generic_data = ArchiveGenericFile(
                file_name=current_file_info.filename, file_size=int(current_file_info.file_size), position=index
            )
            other_file_data.append(file_generic_data)

    my_zip.close()

    return total_size, total_count, other_file_data


def get_zip_fileinfo_for_gallery(filepath: str) -> tuple[int, int]:
    try:
        my_zip = zipfile.ZipFile(filepath, "r")
    except (zipfile.BadZipFile, NotImplementedError):
        return -1, -1

    total_size = 0
    total_count = 0

    filtered_files = list(filter(discard_zipfile_extra_files_info, sorted(my_zip.infolist(), key=lambda x: x.filename)))

    for index, current_file_info in enumerate(filtered_files, start=1):
        if IMAGES_REGEX.search(current_file_info.filename):
            total_size += int(current_file_info.file_size)
            total_count += 1
        elif ZIP_CONTAINER_REGEX.search(current_file_info.filename):
            try:
                with my_zip.open(current_file_info.filename) as current_nested_zip_file:
                    try:
                        nested_zip = zipfile.ZipFile(current_nested_zip_file, "r")
                    except (zipfile.BadZipFile, NotImplementedError):
                        continue
                    nested_files = list(
                        filter(accept_images_only_info, sorted(nested_zip.infolist(), key=lambda x: x.filename))
                    )
                    total_count += len(nested_files)
                    total_size += sum([x.file_size for x in nested_files])
                    nested_zip.close()
            except (zipfile.BadZipFile, NotImplementedError):
                continue

    my_zip.close()

    return total_size, total_count


def available_filename(root: str, filename: str, max_bytes: int = 245) -> str:
    file_head, file_tail = os.path.split(filename)
    name, ext = os.path.splitext(file_tail)

    max_suffix_bytes = 15

    ext_bytes = ext.encode("utf-8")
    if len(ext_bytes) > max_bytes - max_suffix_bytes:
        ext = ext_bytes[: max_bytes - max_suffix_bytes].decode("utf-8", errors="ignore")
        ext_bytes = ext.encode("utf-8")
        name = ""

    name_bytes = name.encode("utf-8")

    extra_text = 1
    while True:
        suffix = "" if extra_text == 1 else f"-{extra_text}"
        suffix_bytes = suffix.encode("utf-8")

        avail_bytes = max_bytes - len(ext_bytes) - len(suffix_bytes)

        if len(name_bytes) > avail_bytes:
            truncated_name = name_bytes[:avail_bytes].decode("utf-8", errors="ignore")
        else:
            truncated_name = name

        candidate_tail = truncated_name + suffix + ext
        candidate_full = os.path.join(root, file_head, candidate_tail)

        if not os.path.isfile(candidate_full) and not _is_filename_reserved_in_db(candidate_full):
            return os.path.join(file_head, candidate_tail)

        extra_text += 1


def _is_filename_reserved_in_db(candidate_full: str) -> bool:
    try:
        from viewer.models import DownloadEvent
        return DownloadEvent.objects.filter(
            status__in=DownloadEvent.ACTIVE_STATUSES,
            download_id=candidate_full,
        ).exists()
    except Exception:
        return False


def get_part_filepath(filepath: str, token: str | None = None) -> str:
    """Return the temporary .part filepath for a given filepath, ensuring the filename does not exceed 255 bytes.

    ``token`` makes the name unique per download attempt (``name.<token>.part``), so a stale thread from an aborted
    attempt can never write to, or delete, the file of the attempt that replaced it.
    """
    file_head, file_tail = os.path.split(filepath)
    ext = f".{token}.part" if token else ".part"
    max_bytes = 255
    part_bytes = ext.encode("utf-8")
    tail_bytes = file_tail.encode("utf-8")

    if len(tail_bytes) + len(part_bytes) > max_bytes:
        allowed = max_bytes - len(part_bytes)
        truncated_tail = tail_bytes[:allowed].decode("utf-8", errors="ignore")
        return os.path.join(file_head, f"{truncated_tail}{ext}")

    return f"{filepath}{ext}"


def ensure_archive_filename_within_limits(archive: Any, root: str, max_bytes: int = 245) -> str:
    """Ensure that archive.zipped.name fits within filesystem filename limits.

    If the basename exceeds max_bytes, truncate it safely (preserving any [gid] suffix if present),
    update archive.zipped in DB, and return the safe absolute path.
    """
    if not archive or not getattr(archive, "zipped", None):
        return ""

    current_name = archive.zipped.name if hasattr(archive.zipped, "name") else str(archive.zipped)
    current_basename = os.path.basename(current_name)
    current_bytes = len(current_basename.encode("utf-8"))

    if current_bytes <= max_bytes:
        dest_path = current_name if os.path.isabs(current_name) else os.path.join(root, current_name)
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        return dest_path

    m = re.search(r"^(.*?)(?:\s*\[(\d+)\])?(\.[^.]+)$", current_basename)
    if m:
        base_title, gid_match, ext = m.group(1), m.group(2), m.group(3)
        gid_suffix = f" [{gid_match}]" if gid_match else ""
        max_base = max(10, max_bytes - len(ext.encode("utf-8")) - len(gid_suffix.encode("utf-8")) - 5)
        truncated_base = replace_illegal_name(base_title, max_bytes=max_base)
        candidate_tail = f"{truncated_base}{gid_suffix}{ext}"
    else:
        candidate_tail = current_basename

    file_dir = os.path.dirname(current_name)
    if os.path.isabs(file_dir) and file_dir.startswith(root):
        file_dir = os.path.relpath(file_dir, root)
    if file_dir == ".":
        file_dir = ""

    safe_rel_path = available_filename(root, os.path.join(file_dir, candidate_tail), max_bytes=max_bytes)
    archive.zipped = safe_rel_path
    if hasattr(archive, "save"):
        try:
            archive.save(update_fields=["zipped"])
        except Exception as e:
            logger.warning("Failed to update archive %s zipped path in DB: %s", getattr(archive, "pk", None), e)

    dest_path = os.path.join(root, safe_rel_path)
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    return dest_path


def find_hath_directory(dir_names: Iterable[str], gid: str | int) -> str | None:
    """Find the download folder for a given gallery gid.

    First priority: folder ending with [gid] (e.g. 'Title [3802429]').
    Alternative fallback: entire folder name is the gallery gid (e.g. '3802429').
    """
    gid_str = str(gid).strip()
    dir_list = list(dir_names)

    # 1. First priority: folder ending with [gid]
    for name in dir_list:
        m = re.search(r".*?\[(\d+)]$", name)
        if m and m.group(1) == gid_str:
            return name

    # 2. Alternative: entire folder name is gid
    for name in dir_list:
        if name.strip() == gid_str:
            return name

    return None


def get_base_filename_string_from_gallery_data(gallery_data: GalleryData) -> str:
    if gallery_data.title:
        return gallery_data.title
    elif gallery_data.title_jpn:
        return gallery_data.title_jpn
    elif gallery_data.link:
        return gallery_data.link
    else:
        return ""


def translate_tag(tag: str) -> str:
    tag = tag.lower()
    tag = tag.replace(" ", "_")
    tag = tag.replace("characters:", "character:")
    tag = tag.replace("artists:", "artist:")
    tag = tag.replace("groups:", "group:")
    tag = tag.replace("parodies:", "parody:")
    tag = tag.replace("languages:", "language:")
    return tag


def translate_tag_list(tags: list[str]) -> list[str]:
    for i in range(len(tags)):
        tags[i] = tags[i].lower()
        tags[i] = tags[i].replace(" ", "_")
        tags[i] = tags[i].replace("characters:", "character:")
        tags[i] = tags[i].replace("artists:", "artist:")
        tags[i] = tags[i].replace("groups:", "group:")
        tags[i] = tags[i].replace("parodies:", "parody:")
        tags[i] = tags[i].replace("languages:", "language:")

    return tags


def clean_title(title: str) -> str:
    # Remove parenthesis
    adjusted_title = re.sub(r"\s+\(.+?\)$", r"", re.sub(r"\[.+?\]\s*", r"", title)).replace("_", "")
    # Remove non words, non whitespace
    # adjusted_title = re.sub(r'[^\w\s]', r' ', adjusted_title)
    return adjusted_title


def format_title_to_wanted_search(title: str) -> str:
    words_and_ws = re.sub(r"\W", " ", title)
    words_and_ws_once = re.sub(r"\s+", " ", words_and_ws)
    return words_and_ws_once


def file_matches_any_filter(title: str, filters: list[str]) -> bool:
    for filename_filter in filters:
        if fnmatch.fnmatch(title, filename_filter):
            return True
    return False


def artist_from_title(title: str) -> str:
    m = re.match(r"\[(.+?)\]\s*", title)
    if m:
        artist = m.group(1)
    else:
        artist = ""
    return artist


def str_to_int(number: str | float | int | None) -> str | float | int:
    return number or 0


def timestamp_or_zero(posted: datetime | None) -> float:
    if posted:
        return posted.timestamp()
    else:
        return 0.0


def timestamp_or_null(posted: datetime | None) -> int | None:
    if posted:
        return int(posted.timestamp())
    else:
        return None


def compare_search_title_with_strings(original_title: str, titles: list[str]) -> bool:
    if not original_title:
        return False
    pattern = ".*?{}.*?".format(re.sub(r"\\\s+", ".+", re.escape(original_title.lower())))
    re_object = re.compile(pattern)
    for title in titles:
        # # This search is too simple:
        # if to_full_width(original_title.lower()) in to_full_width(title.lower()):
        #     return True
        match = re_object.match(title.lower())
        if match:
            return True
    return False


def get_scored_matches(word: str, possibilities: list[str], n: int = 3, cutoff: float = 0.6) -> list[tuple[float, str]]:
    if not n > 0:
        raise ValueError("n must be > 0: %r" % (n,))
    if not (0.0 <= cutoff <= 1.0):
        raise ValueError("cutoff must be in [0.0, 1.0]: %r" % (cutoff,))
    result = []
    s: SequenceMatcher = SequenceMatcher()
    s.set_seq2(word)
    for x in possibilities:
        if not x:
            continue
        s.set_seq1(x)
        if s.real_quick_ratio() >= cutoff and s.quick_ratio() >= cutoff and s.ratio() >= cutoff:
            result.append((s.ratio(), x))

    # Move the best scorers to head of list
    result = heapq.nlargest(n, result)
    # Strip scores for the best n matches
    return result


def get_title_from_path(path: str) -> str:
    return re.sub("[_]", " ", os.path.splitext(os.path.basename(path))[0])


needed_keys = [
    "gid",
    "token",
    "title",
    "title_jpn",
    "category",
    "uploader",
    "posted",
    "filecount",
    "filesize",
    "expunged",
    "disowned",
    "rating",
    "fjord",
    "hidden",
    "dl_type",
    "comment",
    "thumbnail_url",
    "public",
    "provider",
    "gallery_container_gid",
    "magazine_gid",
    "status",
    "origin",
    "reason",
    "parent_gallery_gid",
    "first_gallery_gid",
    "provider_metadata",
]


def get_dict_allowed_fields(gallery_data: GalleryData) -> dict[str, Any]:

    gallery_dict = {}

    for key in needed_keys:
        if hasattr(gallery_data, key) and getattr(gallery_data, key) is not None:
            gallery_dict[key] = getattr(gallery_data, key)

    return gallery_dict


def previous_and_next[T](
    some_iterable: Sequence[T | None],
) -> Iterator[tuple[T | None, T | None, T | None]]:
    prevs, items, nexts = tee(some_iterable, 3)
    prevs = chain([None], prevs)
    nexts = chain(islice(nexts, 1, None), [None])
    return zip(prevs, items, nexts)


def unescape(text: str | None) -> str | None:
    if text is None:
        return None
    else:

        def fixup(m: typing.Match):
            in_text = m.group(0)
            if in_text[:2] == "&#":
                # character reference
                try:
                    if in_text[:3] == "&#x":
                        return chr(int(in_text[3:-1], 16))
                    else:
                        return chr(int(in_text[2:-1]))
                except ValueError:
                    pass
            else:
                # named entity
                try:
                    in_text = chr(html.entities.name2codepoint[in_text[1:-1]])
                except KeyError:
                    pass
            return in_text  # leave as is

        return re.sub(r"&#?\w+;", fixup, text)



class SchedulerStatusInfo(typing.NamedTuple):
    name: str
    is_running: bool
    last_run: datetime | None
    cycle_timer: str
    next_run: datetime | None
    worker_pid: int | None = None


def get_schedulers_status(
    schedulers: typing.Sequence[Any],
) -> list[SchedulerStatusInfo]:
    info_list = []

    for scheduler in schedulers:
        if scheduler:
            name: str = str(getattr(scheduler, "thread_name", None) or getattr(scheduler, "name", "") or "")

            if callable(getattr(scheduler, "is_running", None)):
                is_running = scheduler.is_running()
            elif hasattr(scheduler, "is_active"):
                is_running = scheduler.is_active
            else:
                is_running = bool(getattr(scheduler, "is_running", False))
                if hasattr(scheduler, "last_heartbeat") and scheduler.last_heartbeat:
                    try:
                        import django.utils.timezone as django_tz
                        cutoff = django_tz.now() - timedelta(seconds=30)
                        is_running = bool(is_running and scheduler.last_heartbeat >= cutoff)
                    except Exception:
                        pass
            last_run = getattr(scheduler, "current_last_run", getattr(scheduler, "last_run", None))

            if hasattr(scheduler, "cycle_timer"):
                timer = scheduler.cycle_timer
            elif hasattr(scheduler, "timer"):
                timer = scheduler.timer
            else:
                timer = 0.0

            if getattr(scheduler, "next_run", None):
                next_run = scheduler.next_run
            elif last_run and timer:
                next_run = last_run + timedelta(seconds=timer)
            elif is_running:
                import django.utils.timezone as django_tz
                next_run = django_tz.now()
            else:
                next_run = None

            timer_sec_str = str(int(timer)) if timer == int(timer) else str(timer)
            cycle_timer_str = f"{timer_sec_str}, {timer / 60}"
            worker_pid = getattr(scheduler, "worker_pid", None)

            info_list.append(
                SchedulerStatusInfo(
                    name=name,
                    is_running=is_running,
                    last_run=last_run,
                    cycle_timer=cycle_timer_str,
                    next_run=next_run,
                    worker_pid=worker_pid,
                )
            )

    return info_list


def get_schedulers_status_from_db(
    schedulers: typing.Sequence[Any] | None = None,
) -> list[SchedulerStatusInfo]:
    if schedulers is None:
        try:
            from django.conf import settings
            schedulers = settings.CRAWLER_SETTINGS.workers.get_active_initialized_workers_from_db()
        except Exception:
            schedulers = []
    return get_schedulers_status(schedulers)


def thread_exists(thread_name: str) -> bool:
    thread_list = threading.enumerate()
    for thread in thread_list:
        if thread_name == thread.name:
            return True

    return False


def thread_exists_in_db(thread_name: str) -> bool:
    try:
        from workers.client import get_task_type_aliases
        from workers.models import TaskQueue

        if TaskQueue.objects.filter(
            status__in=[TaskQueue.Status.PENDING, TaskQueue.Status.PROCESSING],
            task_type__in=get_task_type_aliases(thread_name),
        ).exists():
            return True
    except Exception:
        pass

    return False


task_exists = thread_exists_in_db


def module_exists(module_name: str) -> bool:
    try:
        __import__(module_name)
    except ImportError:
        return False
    else:
        return True


class StandardFormatter(logging.Formatter):
    def formatException(self, ei: 'logging._SysExcInfoType') -> str:
        result = super(StandardFormatter, self).formatException(ei)
        return result

    def format(self, record: logging.LogRecord) -> str:
        s = super(StandardFormatter, self).format(record)
        s += "[0m"
        return s


def request_with_retries(
    url: str, request_dict: dict[str, Any], post: bool = False, retries: int = 3
) -> requests.models.Response | None:
    for retry_count in range(retries):
        try:
            if post:
                r = requests.post(url, **request_dict)
            else:
                r = requests.get(url, **request_dict)

            if r.status_code in (500, 502, 503, 504):
                if retry_count < retries - 1:
                    logger.warning(
                        "Request returned HTTP {}, attempt {} of {}: retrying {}".format(
                            r.status_code, retry_count + 1, retries, url
                        )
                    )
                    time.sleep(2 ** retry_count)
                    continue

            return r

        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
        ) as e:
            if retry_count < retries - 1:
                logger.warning("Request failed, attempt: {} of {}: {}".format(retry_count + 1, retries, str(e)))
                time.sleep(2 ** retry_count)
                continue
            else:
                logger.error(
                    "Request failed, attempt: {} of {}: Unreachable URL: {}".format(retry_count + 1, retries, url)
                )
                return None
    return None


REQUESTER_BY_PROVIDER: dict[
    str, typing.Callable[..., requests.models.Response | None]
] = {}
# Longest ban or cooldown a running task waits out. Longer ones raise ProviderBannedError, so the task is put back
# in the queue instead of occupying a worker (and its task type) for hours.
MAX_INLINE_BAN_WAIT = 900.0

PROVIDER_RATE_LIMIT_CONFIG: dict[str, tuple[int, float]] = {}
PROVIDER_COOLDOWN_UNTIL: dict[str, float] = {}
_PROVIDER_MEMORY_RATE_LIMIT_LOCK = threading.Lock()
PROVIDER_MEMORY_CALL_TIMESTAMPS: dict[str, list[float]] = {}

# The Panda ban page is a single short sentence or two, without any page around it. Anything longer is a regular
# page (a gallery with comments, a search result) that only quotes a ban message, and must not pause the provider.
PANDA_BAN_PAGE_MAX_CHARS = 2048


def is_panda_rate_limit_key(provider_name: str) -> bool:
    """Whether a request_by_provider() key belongs to Panda ("panda", "panda_web", ...), the only provider whose
    responses are checked for ban pages."""
    return provider_name == "panda" or provider_name.startswith("panda_")


def parse_panda_ban_duration(text: str) -> float | None:
    """Parse temporary rate-limit ban duration in seconds from Panda/E-Hentai response text.

    Example messages:
    - 'This IP address has been temporarily banned due to an excessive request rate. ... The ban expires in 4 minutes and 51 seconds'
    - 'Your IP address has been temporarily banned for excessive pageloads. ... The ban expires in 1 days'

    Only a body that is the ban message itself counts: it must mention both the ban and its expiry, and be short.
    """
    if not text or not isinstance(text, str):
        return None
    if len(text.strip()) > PANDA_BAN_PAGE_MAX_CHARS:
        return None
    lowered = text.lower()
    if "temporarily banned" not in lowered or "the ban expires in" not in lowered:
        return None
    match = re.search(r"The ban expires in\s+([^.\n]+)", text, re.IGNORECASE)
    if not match:
        return None
    raw_time_str = re.sub(r"<[^>]+>", " ", match.group(1))

    days = re.search(r"(\d+)\s*days?", raw_time_str, re.IGNORECASE)
    hours = re.search(r"(\d+)\s*hours?", raw_time_str, re.IGNORECASE)
    minutes = re.search(r"(\d+)\s*minutes?", raw_time_str, re.IGNORECASE)
    seconds = re.search(r"(\d+)\s*seconds?", raw_time_str, re.IGNORECASE)

    total_seconds = 0.0
    found = False
    if days:
        total_seconds += int(days.group(1)) * 86400
        found = True
    if hours:
        total_seconds += int(hours.group(1)) * 3600
        found = True
    if minutes:
        total_seconds += int(minutes.group(1)) * 60
        found = True
    if seconds:
        total_seconds += int(seconds.group(1))
        found = True

    return total_seconds if found else None


def set_provider_cooldown(
    provider_name: str,
    cooldown_seconds: float,
    url: str = "",
) -> float:
    """Set dynamic cooldown/ban timestamp for provider across database and in-memory rate limiters.

    When no ban of the provider was known yet (not one more request hitting the same ban), sends the
    ``provider_banned`` signal (notifications).
    """
    now = time.time()
    cooldown_until = now + max(0.0, float(cooldown_seconds))

    targets = [provider_name]
    if "panda" in provider_name:
        targets = list(set([provider_name, "panda", "panda_web"]))

    known_ban = max(PROVIDER_COOLDOWN_UNTIL.get(target, 0.0) for target in targets) > now
    for target in targets:
        PROVIDER_COOLDOWN_UNTIL[target] = max(PROVIDER_COOLDOWN_UNTIL.get(target, 0.0), cooldown_until)

    try:
        from django.db import transaction
        from workers.models import ProviderRateLimit

        with transaction.atomic():
            for target in targets:
                ProviderRateLimit.objects.get_or_create(name=target)
                rl_obj = ProviderRateLimit.objects.select_for_update().get(name=target)
                if hasattr(rl_obj, "cooldown_until"):
                    current = getattr(rl_obj, "cooldown_until", 0.0) or 0.0
                    # Another worker process already found this ban.
                    known_ban = known_ban or current > now
                    rl_obj.cooldown_until = max(current, cooldown_until)
                    rl_obj.save(update_fields=["cooldown_until", "updated_at"])
    except Exception as e:
        logger.debug("Could not persist provider cooldown to database: {}".format(e))

    if not known_ban:
        try:
            from viewer.signals import provider_banned

            provider_banned.send(sender=None, provider=provider_name, seconds=cooldown_seconds, url=url)
        except Exception:
            logger.warning("Could not send the provider banned signal for %s", provider_name, exc_info=True)

    return cooldown_until


def acquire_provider_memory_rate_limit_slot(
    provider_name: str,
    provider_calls: int,
    provider_limit: float,
    url: str = "",
) -> None:
    """In-memory sliding-window rate limiter used when the PostgreSQL rate limiter is unavailable."""
    period = float(provider_limit)
    if period <= 0:
        return

    clamped_calls = max(1, int(provider_calls))

    while True:
        wait_time = 0.0
        with _PROVIDER_MEMORY_RATE_LIMIT_LOCK:
            now = time.time()
            mem_cooldown = PROVIDER_COOLDOWN_UNTIL.get(provider_name, 0.0)
            if mem_cooldown > now:
                wait_time = max(0.01, mem_cooldown - now)
                if wait_time > MAX_INLINE_BAN_WAIT:
                    raise ProviderBannedError(provider_name, wait_time, url)
            else:
                raw_ts = PROVIDER_MEMORY_CALL_TIMESTAMPS.get(provider_name, [])
                valid_ts = [ts for ts in raw_ts if 0.0 <= (now - ts) < period]
                if len(valid_ts) < clamped_calls:
                    valid_ts.append(now)
                    PROVIDER_MEMORY_CALL_TIMESTAMPS[provider_name] = valid_ts
                    return
                oldest = min(valid_ts)
                wait_time = min(period, max(0.01, period - (now - oldest)))
                PROVIDER_MEMORY_CALL_TIMESTAMPS[provider_name] = valid_ts

        logger.info("Request limited for URL: {}, sleeping for {:.2f} seconds".format(url, wait_time))
        interruptible_sleep(wait_time)


def acquire_provider_rate_limit_slot(
    provider_name: str,
    provider_calls: int,
    provider_limit: float,
    url: str = "",
) -> bool:
    """Acquire a rate-limit slot for provider_name using PostgreSQL ProviderRateLimit with select_for_update.
    Returns True if handled by the database rate limiter, or False if DB is unavailable.
    """
    period = float(provider_limit)
    if period <= 0:
        return True

    clamped_calls = max(1, int(provider_calls))

    try:
        from django.db import transaction
        from workers.models import ProviderRateLimit

        while True:
            wait_time = 0.0
            with transaction.atomic():
                ProviderRateLimit.objects.get_or_create(
                    name=provider_name,
                    defaults={
                        "calls": clamped_calls,
                        "period": period,
                        "call_timestamps": [],
                    },
                )
                rl_obj = ProviderRateLimit.objects.select_for_update().get(name=provider_name)
                now = time.time()
                cooldown_until = getattr(rl_obj, "cooldown_until", 0.0) or 0.0
                mem_cooldown = PROVIDER_COOLDOWN_UNTIL.get(provider_name, 0.0)
                effective_cooldown = max(cooldown_until, mem_cooldown)

                if effective_cooldown > now:
                    wait_time = max(0.01, effective_cooldown - now)
                    if wait_time > MAX_INLINE_BAN_WAIT:
                        raise ProviderBannedError(provider_name, wait_time, url)
                else:
                    raw_ts = rl_obj.call_timestamps if isinstance(rl_obj.call_timestamps, list) else []
                    valid_ts = [float(ts) for ts in raw_ts if 0.0 <= (now - float(ts)) < period]
                    if len(valid_ts) < clamped_calls:
                        valid_ts.append(now)
                        rl_obj.call_timestamps = valid_ts
                        rl_obj.calls = clamped_calls
                        rl_obj.period = period
                        update_fields = ["call_timestamps", "calls", "period", "updated_at"]
                        if hasattr(rl_obj, "cooldown_until") and rl_obj.cooldown_until != 0.0:
                            rl_obj.cooldown_until = 0.0
                            update_fields.append("cooldown_until")
                        rl_obj.save(update_fields=update_fields)
                        return True
                    else:
                        oldest = min(valid_ts)
                        wait_time = min(period, max(0.01, period - (now - oldest)))
                        if len(valid_ts) != len(raw_ts):
                            rl_obj.call_timestamps = valid_ts
                            rl_obj.save(update_fields=["call_timestamps", "updated_at"])

            logger.info("Request limited for URL: {}, sleeping for {:.2f} seconds".format(url, wait_time))
            interruptible_sleep(wait_time)
    except (ProviderBannedError, TaskCancelledError):
        raise
    except Exception:
        return False


# Ban pages are small. Don't decode big bodies (images, archives) as text just to look for one.
BAN_PAGE_MAX_BYTES = 256 * 1024


def _may_contain_ban_page(response: Any) -> bool:
    """Whether a (non streaming) response is worth searching for a provider ban message."""
    headers = getattr(response, "headers", None)
    if headers is not None:
        content_type = headers.get("Content-Type")
        if isinstance(content_type, str) and content_type:
            lowered = content_type.lower()
            if not any(kind in lowered for kind in ("text/", "json", "html", "xml")):
                return False
        content_length = headers.get("Content-Length")
        if isinstance(content_length, str) and content_length.isdigit() and int(content_length) > BAN_PAGE_MAX_BYTES:
            return False
    return isinstance(getattr(response, "text", None), str)


def request_by_provider(provider_name: str, provider_calls: int, provider_limit: float):
    PROVIDER_RATE_LIMIT_CONFIG[provider_name] = (int(provider_calls), float(provider_limit))
    if provider_name not in REQUESTER_BY_PROVIDER:
        check_ban_pages = is_panda_rate_limit_key(provider_name)

        def call_requests():
            def inner_function(*args, **kwargs):
                calls, limit = PROVIDER_RATE_LIMIT_CONFIG.get(
                    provider_name, (int(provider_calls), float(provider_limit))
                )
                url = str(args[0]) if args else str(kwargs.get("url", ""))

                max_ban_retries = 1
                for attempt in range(max_ban_retries + 1):
                    # Check in-memory cooldown before proceeding (especially if fallback is used)
                    now = time.time()
                    mem_cooldown = PROVIDER_COOLDOWN_UNTIL.get(provider_name, 0.0)
                    if mem_cooldown > now:
                        wait_time = max(0.01, mem_cooldown - now)
                        if wait_time > MAX_INLINE_BAN_WAIT:
                            raise ProviderBannedError(provider_name, wait_time, url)
                        logger.info("Request limited for URL: {}, sleeping for {:.2f} seconds".format(url, wait_time))
                        interruptible_sleep(wait_time)

                    if not acquire_provider_rate_limit_slot(provider_name, calls, limit, url=url):
                        acquire_provider_memory_rate_limit_slot(provider_name, calls, limit, url=url)
                    response = request_with_retries(*args, **kwargs)

                    req_dict = args[1] if len(args) > 1 and isinstance(args[1], dict) else kwargs
                    is_stream = bool(
                        req_dict.get("stream")
                        or (isinstance(kwargs.get("request_dict"), dict) and kwargs["request_dict"].get("stream"))
                    )

                    if (
                        check_ban_pages
                        and not is_stream
                        and response is not None
                        and _may_contain_ban_page(response)
                    ):
                        ban_duration = parse_panda_ban_duration(response.text)
                        if ban_duration is not None:
                            cooldown_wait = ban_duration + 5.0
                            logger.warning(
                                "Temporary IP rate limit ban detected from {} (URL: {}). "
                                "The ban expires in {:.1f}s. Adjusting dynamic rate limit/cooldown to {} seconds.".format(
                                    provider_name, url, ban_duration, cooldown_wait
                                )
                            )
                            set_provider_cooldown(provider_name, cooldown_wait, url=url)
                            if attempt < max_ban_retries and ban_duration <= MAX_INLINE_BAN_WAIT:
                                logger.info(
                                    "Sleeping for {:.2f} seconds before retrying request for URL: {}".format(
                                        cooldown_wait, url
                                    )
                                )
                                interruptible_sleep(cooldown_wait)
                                continue
                            # Don't hand the ban page to the caller as if it was the content it asked for.
                            raise ProviderBannedError(provider_name, cooldown_wait, url)

                    return response

            return inner_function

        REQUESTER_BY_PROVIDER[provider_name] = call_requests()

    return REQUESTER_BY_PROVIDER[provider_name]


def provider_web_request(provider_name: str, wait_timer: float):
    """Requester for a provider's website, rate limited in the shared "<provider>_web" bucket.

    Parsers, matchers, wanted generators and downloaders of the same provider use this bucket, so their
    requests to the same site are paced together."""
    return request_by_provider("{}_web".format(provider_name), 1, float(wait_timer))


def get_filename_from_cd(cd: str | None = None):
    """
    Get filename from content-disposition
    """
    if not cd:
        return None
    fname = re.findall("filename=(.+)", cd)
    if len(fname) == 0:
        return None
    return fname[0]


def clamp(n, minn, maxn):
    return max(min(maxn, n), minn)


def remove_archive_extensions(filename: str):
    for extension in ZIP_CONTAINER_EXTENSIONS:
        filename = filename.replace(extension, "")
    return filename


def get_oldest_entry_from_wayback(url: str) -> datetime | None:
    request_url = WAYBACK_API_URL + "?url={}&output=json&fl=timestamp&limit=1&filter=statuscode:200".format(url)
    r = request_with_retries(request_url, {})
    if r is None:
        return None
    if r.status_code == 200:
        json_response = r.json()
        if len(json_response) >= 2:
            if len(json_response[1]) >= 1:
                return datetime.strptime(json_response[1][0], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    return None


def hamming_distance(phash1, phash2):
    return sum(c1 != c2 for c1, c2 in zip(phash1, phash2))


def construct_request_dict(
    settings: "setup.Settings", own_settings: "ProviderSettings", no_cookies: bool = False
) -> dict[str, Any]:
    request_dict = {
        "headers": settings.requests_headers,
        "timeout": own_settings.timeout_timer,
    }

    if not no_cookies:
        request_dict["cookies"] = own_settings.cookies

    proxies = getattr(own_settings, "proxies", None) or getattr(settings, "proxies", None)
    if not proxies:
        proxy = getattr(own_settings, "proxy", "") or getattr(settings, "proxy", "")
        if proxy:
            proxies = {"http": proxy, "https": proxy}
    if proxies:
        request_dict["proxies"] = proxies

    if own_settings.headers:
        request_dict["headers"] = settings.requests_headers | own_settings.headers

    ssl_verify = getattr(own_settings, "ssl_verify", True)
    if ssl_verify is not True:
        request_dict["verify"] = ssl_verify

    return request_dict