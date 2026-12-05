from dataclasses import dataclass
import hashlib
import importlib
import inspect
import os
import pkgutil
from typing import Any

import flatbencode

from core.base.config_models import TorrentSettings
from core.base.types import TorrentClient


@dataclass(frozen=True, slots=True)
class TorrentMetadata:
    info_hash: str
    name: str
    extension: str
    total_size: int


def parse_torrent_metadata(raw_bytes: bytes) -> TorrentMetadata:
    """Parse bencoded .torrent bytes into canonical info hash, name, extension, and total size.

    Raises ValueError (including flatbencode.DecodingError) or TypeError if the payload
    is not a valid bencoded torrent dictionary containing an ``info`` dict.
    """
    decoded = flatbencode.decode(raw_bytes)
    if not isinstance(decoded, dict) or not isinstance(decoded.get(b"info"), dict):
        raise ValueError("Invalid torrent metadata: missing 'info' dictionary")

    info_dict = decoded[b"info"]
    info_hash = hashlib.sha1(flatbencode.encode(info_dict)).hexdigest().lower()

    raw_name = info_dict.get(b"name", b"")
    torrent_name = raw_name.decode("utf-8", errors="replace") if isinstance(raw_name, bytes) else ""
    torrent_ext = ""
    total_size = 0

    files_list = info_dict.get(b"files")
    if isinstance(files_list, list):
        total_size = sum(int(f.get(b"length", 0)) for f in files_list if isinstance(f, dict))
        if len(files_list) == 1 and isinstance(files_list[0], dict):
            file_path_parts = files_list[0].get(b"path", [])
            if isinstance(file_path_parts, list) and file_path_parts and isinstance(file_path_parts[-1], bytes):
                single_filename = file_path_parts[-1].decode("utf-8", errors="replace")
                torrent_name, torrent_ext = os.path.splitext(single_filename)
            else:
                torrent_name, torrent_ext = os.path.splitext(torrent_name)
    elif b"length" in info_dict:
        total_size = int(info_dict.get(b"length", 0))
        torrent_name, torrent_ext = os.path.splitext(torrent_name)
    elif torrent_name:
        torrent_name, torrent_ext = os.path.splitext(torrent_name)

    return TorrentMetadata(
        info_hash=info_hash,
        name=torrent_name,
        extension=torrent_ext,
        total_size=total_size,
    )


def get_torrent_client(torrent_settings: TorrentSettings | dict[str, Any]) -> TorrentClient | None:
    client = None
    requested_client = str(torrent_settings.get("client", "")).strip().lower()
    if not requested_client:
        return None

    matched_module_name = None
    for module_name in modules_name:
        if module_name.lower() == requested_client:
            matched_module_name = module_name
            break

    if not matched_module_name:
        return None

    full_package_name = f"core.downloaders.torrent.{matched_module_name}"
    try:
        torrent_module = importlib.import_module(full_package_name)
    except ImportError:
        return None

    for _, obj in inspect.getmembers(torrent_module):
        if inspect.isclass(obj) and issubclass(obj, TorrentClient) and obj is not TorrentClient:
            client = obj(
                torrent_settings.get("address", "localhost"),
                torrent_settings.get("port", 8080),
                torrent_settings.get("user", ""),
                torrent_settings.get("pass", ""),
                secure=not torrent_settings.get("no_certificate_check", False),
            )
            break
    return client


modules_name = list()

for importer, package_name, is_pkg in pkgutil.iter_modules([os.path.dirname(__file__)]):
    modules_name.append(package_name)
