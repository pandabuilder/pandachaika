"""Helpers shared by the viewer and workers tests: users, temporary folders and media, zips, worker tasks, responses."""

import io
import shutil
import tempfile
import typing
import unittest
import zipfile
from collections.abc import Callable, Mapping
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.test import override_settings
from PIL import Image

if typing.TYPE_CHECKING:
    from core.base.setup import Settings
    from workers.models import TaskQueue
    from workers.runner import WorkerRunner

TEST_PASSWORD = "password"


# ---------------------------------------------------------------------------- users


def make_user(
    username: str, *perms: str, staff: bool = False, superuser: bool = False, password: str = TEST_PASSWORD
) -> User:
    """A user with the given permissions, as codenames (``"change_archive"``) or ``"app_label.codename"``.

    The user is read again from the database, so the permissions aren't hidden by a stale permission cache.
    """
    if superuser:
        user = User.objects.create_superuser(username=username, password=password, email="")
    else:
        user = User.objects.create_user(username=username, password=password, is_staff=staff)
    for perm in perms:
        app_label, _, codename = perm.rpartition(".")
        permissions = Permission.objects.filter(codename=codename)
        if app_label:
            permissions = permissions.filter(content_type__app_label=app_label)
        user.user_permissions.add(permissions.get())
    return User.objects.get(pk=user.pk)


# ---------------------------------------------------------------------------- temporary folders and media

CleanupAdder = Callable[..., typing.Any]


def temp_dir(test: unittest.TestCase, prefix: str = "panda-test-") -> str:
    """A new temporary folder, removed when the test ends."""
    path = tempfile.mkdtemp(prefix=prefix)
    test.addCleanup(shutil.rmtree, path, ignore_errors=True)
    return path


def enter_temp_media_root(add_cleanup: CleanupAdder, prefix: str = "panda-test-media-") -> str:
    """Point ``MEDIA_ROOT`` (Django's and the crawler settings') to a new empty folder.

    ``add_cleanup`` (``TestCase.addCleanup``, ``addClassCleanup`` or ``ExitStack.callback``) gets what puts
    everything back and removes the folder.
    """
    crawler_settings = settings.CRAWLER_SETTINGS
    path = tempfile.mkdtemp(prefix=prefix)
    add_cleanup(shutil.rmtree, path, ignore_errors=True)
    override = override_settings(MEDIA_ROOT=path)
    override.enable()
    add_cleanup(override.disable)
    add_cleanup(setattr, crawler_settings, "MEDIA_ROOT", crawler_settings.MEDIA_ROOT)
    crawler_settings.MEDIA_ROOT = path
    return path


class TempMediaMixin:
    """Each test gets an empty ``MEDIA_ROOT``, in ``self.media_root``."""

    media_root: str

    def setUp(self) -> None:
        super().setUp()  # type: ignore[misc]
        self.media_root = enter_temp_media_root(typing.cast(unittest.TestCase, self).addCleanup)


class ClassTempMediaMixin:
    """The test class gets an empty ``MEDIA_ROOT``, in ``cls.media_root``, already set for ``setUpTestData``."""

    media_root: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.media_root = enter_temp_media_root(typing.cast(type[unittest.TestCase], cls).addClassCleanup)
        super().setUpClass()  # type: ignore[misc]


# ---------------------------------------------------------------------------- files


def image_bytes(size: tuple[int, int] = (8, 8), color: typing.Any = (120, 100, 80), image_format: str = "JPEG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format=image_format)
    return buffer.getvalue()


def zip_bytes(members: Mapping[str, bytes], compression: int = zipfile.ZIP_STORED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buffer.getvalue()


# ---------------------------------------------------------------------------- worker tasks


def make_runner(crawler_settings: "Settings | None" = None) -> "WorkerRunner":
    from core.base.setup import Settings
    from workers.runner import WorkerRunner

    return WorkerRunner(crawler_settings or Settings(load_from_disk=False), enable_schedulers=False)


def run_task(task: "TaskQueue", runner: "WorkerRunner | None" = None) -> "TaskQueue":
    """Run a queued task right away, like a worker that claimed it, and return it reloaded."""
    from workers.models import TaskQueue

    task.status = TaskQueue.Status.PROCESSING
    task.save(update_fields=["status"])
    (runner or make_runner()).execute_job(task)
    task.refresh_from_db()
    return task


def run_pending_tasks(runner: "WorkerRunner | None" = None) -> None:
    """Run every pending task, oldest first."""
    from workers.models import TaskQueue

    runner = runner or make_runner()
    for task in TaskQueue.objects.filter(status=TaskQueue.Status.PENDING).order_by("pk"):
        run_task(task, runner)


def mute_db_log_handler(test: unittest.TestCase) -> None:
    """Stop ``BatchedDatabaseLogHandler`` writing for the rest of the test.

    ``BatchedDatabaseLogHandler`` is already disabled by default under ``settings.TESTING``;
    patching ``emit`` ensures tests remain isolated even if a handler is explicitly enabled.
    """
    patcher = patch("core.base.db_log_handler.BatchedDatabaseLogHandler.emit")
    patcher.start()
    test.addCleanup(patcher.stop)


# ---------------------------------------------------------------------------- HTTP


def fake_response(
    text: str = "",
    *,
    content: bytes | None = None,
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
    json_data: typing.Any = None,
) -> MagicMock:
    """A ``requests.Response`` stand-in. ``content`` (bytes) wins over ``text`` when both are given."""
    response = MagicMock()
    response.status_code = status_code
    if content is None:
        content = text.encode()
    else:
        text = content.decode("utf-8", "ignore")
    response.text = text
    response.content = content
    response.iter_content.return_value = [content]
    response.headers = dict(headers or {})
    response.json.return_value = [] if json_data is None else json_data
    return response
