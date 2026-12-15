"""collectstatic with a static overrides folder (core.static_overrides)."""

import json
import os
from pathlib import Path

import pytest
from django.core.management import call_command

from core.static_overrides.management.commands.collectstatic import MANIFEST_NAME


def _write(path: Path, content: bytes, mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


@pytest.fixture
def dirs(settings, tmp_path: Path) -> dict[str, Path]:
    bundled = tmp_path / "bundled"
    overrides = tmp_path / "overrides"
    static_root = tmp_path / "static_root"
    bundled.mkdir()
    overrides.mkdir()
    settings.STATICFILES_FINDERS = ["django.contrib.staticfiles.finders.FileSystemFinder"]
    settings.STATICFILES_DIRS = (str(overrides), str(bundled))
    settings.STATIC_OVERRIDES_DIR = str(overrides)
    settings.STATIC_ROOT = str(static_root)
    return {"bundled": bundled, "overrides": overrides, "static_root": static_root}


def _collect(**options) -> None:
    call_command("collectstatic", interactive=False, verbosity=0, **options)


def _manifest(static_root: Path) -> list[str] | None:
    path = static_root / MANIFEST_NAME
    if not path.exists():
        return None
    return json.loads(path.read_text())["paths"]


def test_override_replaces_bundled_file(dirs) -> None:
    _write(dirs["bundled"] / "favicon.ico", b"bundled")
    _write(dirs["bundled"] / "css" / "site.css", b"body{}")
    _write(dirs["overrides"] / "favicon.ico", b"custom")

    _collect()

    assert (dirs["static_root"] / "favicon.ico").read_bytes() == b"custom"
    assert (dirs["static_root"] / "css" / "site.css").read_bytes() == b"body{}"
    assert _manifest(dirs["static_root"]) == ["favicon.ico"]


def test_override_older_than_collected_copy_is_still_copied(dirs) -> None:
    _write(dirs["bundled"] / "favicon.ico", b"bundled")
    _collect()
    assert (dirs["static_root"] / "favicon.ico").read_bytes() == b"bundled"

    # A favicon made long ago, older than the copy already in STATIC_ROOT.
    _write(dirs["overrides"] / "favicon.ico", b"custom", mtime=1_000_000_000)
    _collect()

    assert (dirs["static_root"] / "favicon.ico").read_bytes() == b"custom"


def test_removed_override_restores_bundled_file(dirs) -> None:
    _write(dirs["bundled"] / "favicon.ico", b"bundled", mtime=1_000_000_000)
    _write(dirs["overrides"] / "favicon.ico", b"custom")
    _collect()
    assert (dirs["static_root"] / "favicon.ico").read_bytes() == b"custom"

    (dirs["overrides"] / "favicon.ico").unlink()
    _collect()

    assert (dirs["static_root"] / "favicon.ico").read_bytes() == b"bundled"
    assert _manifest(dirs["static_root"]) is None


def test_removed_override_without_bundled_file_is_deleted(dirs) -> None:
    _write(dirs["bundled"] / "favicon.ico", b"bundled")
    _write(dirs["overrides"] / "extra" / "logo.png", b"logo")
    _collect()
    assert (dirs["static_root"] / "extra" / "logo.png").read_bytes() == b"logo"

    (dirs["overrides"] / "extra" / "logo.png").unlink()
    _collect()

    assert not (dirs["static_root"] / "extra" / "logo.png").exists()
    assert (dirs["static_root"] / "favicon.ico").read_bytes() == b"bundled"


def test_unchanged_bundled_files_are_still_skipped(dirs) -> None:
    _write(dirs["bundled"] / "favicon.ico", b"bundled")
    _collect()
    collected = dirs["static_root"] / "favicon.ico"
    os.utime(collected, (2_000_000_000, 2_000_000_000))
    collected.write_bytes(b"left alone")
    os.utime(collected, (2_000_000_000, 2_000_000_000))

    _collect()

    # Newer than its source, so Django's usual mtime check skips it.
    assert collected.read_bytes() == b"left alone"


def test_dry_run_changes_nothing(dirs) -> None:
    _write(dirs["bundled"] / "favicon.ico", b"bundled")
    _collect()
    _write(dirs["overrides"] / "favicon.ico", b"custom", mtime=1_000_000_000)

    _collect(dry_run=True)

    assert (dirs["static_root"] / "favicon.ico").read_bytes() == b"bundled"
    assert _manifest(dirs["static_root"]) is None


def test_without_overrides_dir_behaves_like_django(dirs, settings) -> None:
    settings.STATIC_OVERRIDES_DIR = ""
    settings.STATICFILES_DIRS = (str(dirs["bundled"]),)
    _write(dirs["bundled"] / "favicon.ico", b"bundled")

    _collect()

    assert (dirs["static_root"] / "favicon.ico").read_bytes() == b"bundled"
    assert _manifest(dirs["static_root"]) is None
