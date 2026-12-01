"""Functions that the tests run in the process pool. Its processes don't set up Django, so don't import models here."""

import os


def double_or_fail(value: int) -> int:
    if value < 0:
        raise ValueError("negative")
    return value * 2


def double_or_kill_process(arguments: tuple[int, int, str]) -> int:
    """Double the value. For the value 1, kill the process instead, unless it's the one that started the task."""
    value, parent_pid, marker_path = arguments
    if value == 1 and os.getpid() != parent_pid:
        with open(marker_path, "w"):
            pass
        os._exit(1)
    return value * 2
