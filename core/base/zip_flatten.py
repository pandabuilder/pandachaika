"""Replace the nested zips of an archive (zip or cbz files inside it) with folders.

Readers and every tool that reads pages handle plain folders, while nested zips need special cases everywhere and
can't be read without unpacking them. ``flatten_nested_zips`` writes a copy of the archive where each nested zip
became a folder named after it, and ``flatten_zip_in_place`` does that for a file at ingest time, keeping the
original when the pages of the copy don't come out identical, in the same order.
"""

import contextlib
import hashlib
import logging
import os
import shutil
import tempfile
import typing
import zipfile
import zlib
from dataclasses import dataclass, field

from core.base.utilities import (
    IMAGES_REGEX,
    ZIP_CONTAINER_REGEX,
    discard_zipfile_extra_files,
    get_images_from_zip,
    open_zip_image,
)

logger = logging.getLogger(__name__)

# Nested zips larger than this are spooled to a temporary file instead of memory while they are copied.
SPOOL_MAX_MEMORY = 64 * 1024 * 1024
COPY_CHUNK_SIZE = 1024 * 1024


class FlattenError(Exception):
    """The archive can't be flattened: the reason is the message."""


@dataclass
class FlattenResult:
    # Nested zip -> folder that replaced it.
    folders: dict[str, str] = field(default_factory=dict)
    # Files named like a zip container that aren't valid zips, copied as they were.
    skipped: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.folders)


def nested_zip_names(current_zip: zipfile.ZipFile) -> list[str]:
    """Entries named like zip containers (.zip, .cbz), outside __MACOSX."""
    return [
        info.filename
        for info in current_zip.infolist()
        if not info.is_dir()
        and ZIP_CONTAINER_REGEX.search(info.filename)
        and discard_zipfile_extra_files(info.filename)
    ]


def _safe_member_name(name: str) -> str:
    """The entry name with forward slashes. Raises FlattenError for absolute names and names with '..'."""
    normalized = name.replace("\\", "/")
    parts = normalized.split("/")
    if normalized.startswith("/") or ".." in parts or (parts and parts[0].endswith(":")):
        raise FlattenError(f"Unsafe entry name: {name}")
    return normalized


def _folder_for(nested_name: str, taken: set[str]) -> str:
    """Folder that replaces a nested zip: its name without the extension, with a counter if that name is taken
    by another entry or folder."""
    base = os.path.splitext(_safe_member_name(nested_name))[0].rstrip("/ ") or "nested"
    folder = base
    count = 2
    while folder in taken:
        folder = f"{base} ({count})"
        count += 1
    return folder


def _taken_names(names: typing.Iterable[str]) -> set[str]:
    """Every entry name and every folder of the zip, without trailing slashes."""
    taken: set[str] = set()
    for name in names:
        parts = name.replace("\\", "/").rstrip("/").split("/")
        for index in range(1, len(parts) + 1):
            taken.add("/".join(parts[:index]))
    return taken


def _copied_info(info: zipfile.ZipInfo, arcname: str) -> zipfile.ZipInfo:
    """A ZipInfo for ``arcname`` keeping the entry's date, attributes and comment, so the output only depends on
    the input. Images are stored without compression: they are already compressed, and stored entries can be
    read at any offset."""
    new_info = zipfile.ZipInfo(arcname, date_time=info.date_time)
    new_info.external_attr = info.external_attr
    new_info.create_system = info.create_system
    new_info.comment = info.comment
    if info.is_dir():
        new_info.compress_type = zipfile.ZIP_STORED
    elif IMAGES_REGEX.search(arcname):
        new_info.compress_type = zipfile.ZIP_STORED
    else:
        new_info.compress_type = zipfile.ZIP_DEFLATED
    return new_info


def _copy_entry(source: zipfile.ZipFile, info: zipfile.ZipInfo, target: zipfile.ZipFile, arcname: str) -> None:
    new_info = _copied_info(info, arcname)
    if info.is_dir():
        target.writestr(new_info, b"")
        return
    with source.open(info) as src, target.open(new_info, "w", force_zip64=info.file_size >= zipfile.ZIP64_LIMIT) as dst:
        shutil.copyfileobj(src, dst, COPY_CHUNK_SIZE)


@contextlib.contextmanager
def _open_nested(
    current_zip: zipfile.ZipFile, name: str, temp_dir: str | None
) -> typing.Iterator[zipfile.ZipFile | None]:
    """The nested zip, spooled to a seekable file first (reading a zip seeks back and forth, which restarts the
    decompression of a compressed member every time). None if it isn't a valid zip."""
    with tempfile.SpooledTemporaryFile(max_size=SPOOL_MAX_MEMORY, dir=temp_dir) as spool:
        with current_zip.open(name) as member:
            shutil.copyfileobj(member, spool, COPY_CHUNK_SIZE)
        spool.seek(0)
        try:
            nested_zip = zipfile.ZipFile(spool)
        except (zipfile.BadZipFile, NotImplementedError):
            yield None
            return
        with nested_zip:
            yield nested_zip


def flatten_nested_zips(source_path: str, target_path: str, temp_dir: str | None = None) -> FlattenResult:
    """Write the archive to ``target_path`` with each nested zip replaced by a folder named after it.

    Every other entry is copied with its name, date and attributes. Entries named like zip containers that aren't
    valid zips are copied as they are. Raises FlattenError, with nothing written to ``target_path``, when a nested
    zip has its own nested zips or unsafe entry names.
    """
    result = FlattenResult()
    try:
        with zipfile.ZipFile(source_path, "r") as source, zipfile.ZipFile(target_path, "w") as target:
            nested = set(nested_zip_names(source))
            taken = _taken_names(source.namelist())
            for info in source.infolist():
                if info.filename not in nested:
                    _copy_entry(source, info, target, info.filename)
                    continue
                with _open_nested(source, info.filename, temp_dir) as nested_zip:
                    if nested_zip is None:
                        result.skipped.append(info.filename)
                        _copy_entry(source, info, target, info.filename)
                        continue
                    if nested_zip_names(nested_zip):
                        raise FlattenError(f"{info.filename} has nested zips of its own")
                    folder = _folder_for(info.filename, taken)
                    taken.add(folder)
                    result.folders[info.filename] = folder
                    for nested_info in nested_zip.infolist():
                        inner_name = _safe_member_name(nested_info.filename)
                        if not inner_name.strip("/"):
                            continue
                        _copy_entry(nested_zip, nested_info, target, f"{folder}/{inner_name}")
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(target_path)
        raise
    return result


def page_digests(zip_path: str) -> list[str]:
    """SHA1 of every page of the zip, in reading order (``get_images_from_zip``)."""
    digests = []
    with zipfile.ZipFile(zip_path, "r") as current_zip:
        for entry in get_images_from_zip(current_zip):
            hasher = hashlib.sha1()
            with open_zip_image(current_zip, entry) as image_file:
                while chunk := image_file.read(COPY_CHUNK_SIZE):
                    hasher.update(chunk)
            digests.append(hasher.hexdigest())
    return digests


def check_same_pages(source_path: str, target_path: str) -> str:
    """Empty when both zips have the same pages in the same order, otherwise what differs."""
    before = page_digests(source_path)
    after = page_digests(target_path)
    if len(before) != len(after):
        return f"Page count changed from {len(before)} to {len(after)}"
    for position, (old, new) in enumerate(zip(before, after), start=1):
        if old != new:
            return f"Page {position} is a different image"
    return ""


def flatten_zip_in_place(zip_path: str, temp_dir: str | None = None) -> FlattenResult | None:
    """Flatten the zip's nested zips in place, keeping its permissions. Returns None when nothing was flattened:
    it had no valid nested zips, or the flattened copy failed or didn't have the same pages in the same order
    (logged). The replacement is atomic, so a crash leaves the original."""
    with zipfile.ZipFile(zip_path, "r") as current_zip:
        if not nested_zip_names(current_zip):
            return None

    fd, temp_path = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(zip_path)), prefix=".flatten_", suffix=".zip")
    os.close(fd)
    try:
        try:
            result = flatten_nested_zips(zip_path, temp_path, temp_dir=temp_dir)
        except (FlattenError, zipfile.BadZipFile, NotImplementedError, zlib.error, OSError, EOFError) as e:
            logger.warning("Not flattening the nested zips of %s: %s", zip_path, e)
            return None
        if not result.changed:
            return None
        difference = check_same_pages(zip_path, temp_path)
        if difference:
            logger.warning("Not flattening the nested zips of %s: %s", zip_path, difference)
            return None
        with contextlib.suppress(OSError):
            shutil.copymode(zip_path, temp_path)
        os.replace(temp_path, zip_path)
        return result
    finally:
        with contextlib.suppress(OSError):
            os.remove(temp_path)
