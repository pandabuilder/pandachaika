"""collectstatic that keeps STATIC_ROOT in step with the static overrides folder.

``settings.STATIC_OVERRIDES_DIR`` is first in ``STATICFILES_DIRS``, so its files are the ones collected for
their paths. Django's collectstatic skips a file when the collected copy is newer than its source, which
would ignore an override older than the copy already in STATIC_ROOT (a favicon made months ago, dropped into
the folder today), and would keep serving a removed override (the bundled file is older than the copy).
Here override files are always copied, and the paths overridden on the previous run, listed in
``STATIC_ROOT/.static-overrides.json``, are copied again from their bundled file once the override is gone
(or deleted, for a file that only existed as an override).
"""

import json
import os
from typing import Any

from django.conf import settings
from django.contrib.staticfiles.management.commands.collectstatic import Command as CollectStaticCommand
from django.core.files.base import ContentFile
from django.core.files.storage import Storage

MANIFEST_NAME = ".static-overrides.json"


class Command(CollectStaticCommand):
    help = CollectStaticCommand.help + " Files in the static overrides folder replace the bundled ones."

    def collect(self) -> dict[str, Any]:
        overrides_dir = getattr(settings, "STATIC_OVERRIDES_DIR", "")
        self._overrides_dir = os.path.realpath(overrides_dir) if overrides_dir else ""
        # --clear empties STATIC_ROOT first, so every file is copied anyway.
        self._previous_overrides = set() if self.clear else self._read_manifest()
        self._current_overrides: set[str] = set()
        self._handled: set[str] = set()

        collected = super().collect()

        for prefixed_path in sorted(self._previous_overrides - self._handled):
            # Overrides without a bundled file of the same path.
            if self.storage.exists(prefixed_path):
                if self.dry_run:
                    self.log("Pretending to delete '%s'" % prefixed_path)
                else:
                    self.log("Deleting removed override '%s'" % prefixed_path, level=1)
                    self.storage.delete(prefixed_path)
                    collected["deleted"].append(prefixed_path)

        if not self.dry_run and self._current_overrides != self._previous_overrides:
            self._write_manifest()
        for path in sorted(self._current_overrides):
            self.log("Overridden '%s'" % path, level=1)
        return collected

    def _is_override(self, source_storage: Storage) -> bool:
        location = getattr(source_storage, "location", None)
        return bool(self._overrides_dir and location and os.path.realpath(location) == self._overrides_dir)

    def delete_file(self, path: str, prefixed_path: str, source_storage: Storage) -> bool:
        self._handled.add(prefixed_path)
        is_override = self._is_override(source_storage)
        if is_override:
            self._current_overrides.add(prefixed_path)
        if not is_override and prefixed_path not in self._previous_overrides:
            return super().delete_file(path, prefixed_path, source_storage)
        # An override, or the bundled file of a removed one: copy it whatever the modification times.
        if self.storage.exists(prefixed_path):
            if self.dry_run:
                self.log("Pretending to delete '%s'" % path)
            else:
                self.log("Deleting '%s'" % path)
                self.storage.delete(prefixed_path)
        return True

    def _read_manifest(self) -> set[str]:
        try:
            if not self.storage.exists(MANIFEST_NAME):
                return set()
            with self.storage.open(MANIFEST_NAME) as f:
                data = json.loads(f.read().decode("utf-8"))
        except (OSError, ValueError, NotImplementedError):
            return set()
        paths = data.get("paths") if isinstance(data, dict) else None
        return {p for p in paths if isinstance(p, str)} if isinstance(paths, list) else set()

    def _write_manifest(self) -> None:
        if self.storage.exists(MANIFEST_NAME):
            self.storage.delete(MANIFEST_NAME)
        if self._current_overrides:
            content = json.dumps({"paths": sorted(self._current_overrides)}, indent=2)
            self.storage.save(MANIFEST_NAME, ContentFile(content.encode("utf-8")))
