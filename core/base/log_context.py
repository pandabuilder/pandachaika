from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
import uuid


class _UnsetType:
    pass


_UNSET = _UnsetType()

_default_source: str = ""

_source_var: ContextVar[str | None] = ContextVar("panda_log_source", default=None)
_task_id_var: ContextVar[int | None] = ContextVar("panda_log_task_id", default=None)
_batch_id_var: ContextVar[str] = ContextVar("panda_log_batch_id", default="")
_scheduler_name_var: ContextVar[str] = ContextVar("panda_log_scheduler_name", default="")
_request_id_var: ContextVar[str] = ContextVar("panda_log_request_id", default="")


@dataclass(frozen=True, slots=True)
class LogContextSnapshot:
    source: str
    task_id: int | None
    batch_id: str
    scheduler_name: str
    request_id: str


def set_default_log_source(source: str) -> None:
    """Set the fallback process-level log source ('web', 'worker', 'cli', etc.)."""
    global _default_source
    _default_source = (source or "")[:16]


def get_default_log_source() -> str:
    return _default_source


def generate_request_id() -> str:
    """Generate a compact 12-character hex correlation ID for an HTTP request."""
    return uuid.uuid4().hex[:12]


def get_log_context() -> LogContextSnapshot:
    """Read the active logging context for the current thread or asyncio task."""
    source = _source_var.get()
    return LogContextSnapshot(
        source=(source if source is not None else _default_source),
        task_id=_task_id_var.get(),
        batch_id=_batch_id_var.get(),
        scheduler_name=_scheduler_name_var.get(),
        request_id=_request_id_var.get(),
    )


@contextmanager
def log_context(
    *,
    source: str | None | _UnsetType = _UNSET,
    task_id: int | None | _UnsetType = _UNSET,
    batch_id: str | _UnsetType = _UNSET,
    scheduler_name: str | _UnsetType = _UNSET,
    request_id: str | _UnsetType = _UNSET,
) -> Iterator[None]:
    """Temporarily bind structured metadata onto logs emitted in this thread or async task."""
    tokens: list[tuple[ContextVar[Any], Any]] = []
    if not isinstance(source, _UnsetType):
        tokens.append((_source_var, _source_var.set(None if source is None else str(source)[:16])))
    if not isinstance(task_id, _UnsetType):
        tokens.append((_task_id_var, _task_id_var.set(None if task_id is None else int(task_id))))
    if not isinstance(batch_id, _UnsetType):
        tokens.append((_batch_id_var, _batch_id_var.set(str(batch_id or "")[:64])))
    if not isinstance(scheduler_name, _UnsetType):
        tokens.append((_scheduler_name_var, _scheduler_name_var.set(str(scheduler_name or "")[:64])))
    if not isinstance(request_id, _UnsetType):
        tokens.append((_request_id_var, _request_id_var.set(str(request_id or "")[:32])))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
