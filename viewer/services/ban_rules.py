"""The global ban filters (``BanRule``): what the crawlers check, and saving them from the ban filters page.

Every process reads the rules from the database, so a change applies to the web server and the workers alike. Each
process keeps them for ``CACHE_SECONDS`` (they're checked for every gallery a crawl reads); a save in this process
clears its copy at once.
"""

from __future__ import annotations

import dataclasses
import threading
import time
import typing
from collections.abc import Iterable

from django.db import transaction

from viewer.models import BanRule

if typing.TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser, User

CACHE_SECONDS = 10.0


@dataclasses.dataclass(frozen=True)
class BanRules:
    tags: frozenset[str] = frozenset()
    uploaders: frozenset[str] = frozenset()
    search_queries: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return not (self.tags or self.uploaders or self.search_queries)


@dataclasses.dataclass
class BanRulesChange:
    added: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    removed: dict[str, list[str]] = dataclasses.field(default_factory=dict)

    @property
    def added_count(self) -> int:
        return sum(len(v) for v in self.added.values())

    @property
    def removed_count(self) -> int:
        return sum(len(v) for v in self.removed.values())


_lock = threading.Lock()
_cached: BanRules | None = None
_cached_at = 0.0


def load_ban_rules() -> BanRules:
    """The rules in the database, without the cache."""
    tags: set[str] = set()
    uploaders: set[str] = set()
    queries: list[str] = []
    for kind, value in BanRule.objects.order_by("kind", "pk").values_list("kind", "value"):
        if kind == BanRule.Kind.TAG:
            tags.add(value)
        elif kind == BanRule.Kind.UPLOADER:
            uploaders.add(value)
        elif kind == BanRule.Kind.SEARCH_QUERY:
            queries.append(value)
    return BanRules(tags=frozenset(tags), uploaders=frozenset(uploaders), search_queries=tuple(queries))


def active_ban_rules() -> BanRules:
    """The rules, cached for ``CACHE_SECONDS`` in this process."""
    global _cached, _cached_at
    now = time.monotonic()
    with _lock:
        if _cached is not None and now - _cached_at < CACHE_SECONDS:
            return _cached
    rules = load_ban_rules()
    with _lock:
        _cached, _cached_at = rules, now
    return rules


def clear_cache() -> None:
    global _cached
    with _lock:
        _cached = None


def _clean(values: Iterable[str] | None) -> list[str]:
    seen: dict[str, None] = {}
    for value in values or []:
        cleaned = str(value).strip()
        if cleaned:
            seen.setdefault(cleaned, None)
    return list(seen)


def replace_ban_rules(
    *,
    tags: Iterable[str] | None,
    uploaders: Iterable[str] | None,
    search_queries: Iterable[str] | None,
    user: User | AnonymousUser | None = None,
) -> BanRulesChange:
    """Make the rules exactly these lists: the missing ones are created, the ones not listed are deleted.

    The rules that stay keep their notes and creation date.
    """
    wanted = {
        BanRule.Kind.TAG: _clean(tags),
        BanRule.Kind.UPLOADER: _clean(uploaders),
        BanRule.Kind.SEARCH_QUERY: _clean(search_queries),
    }
    owner = typing.cast("User", user) if user is not None and user.is_authenticated else None
    change = BanRulesChange()
    with transaction.atomic():
        existing: dict[str, dict[str, int]] = {kind: {} for kind in wanted}
        for pk, kind, value in BanRule.objects.select_for_update().values_list("pk", "kind", "value"):
            existing.setdefault(kind, {})[value] = pk
        for kind, values in wanted.items():
            current = existing.get(kind, {})
            to_add = [v for v in values if v not in current]
            to_remove = [v for v in current if v not in set(values)]
            if to_add:
                BanRule.objects.bulk_create([BanRule(kind=kind, value=v, user=owner) for v in to_add])
                change.added[kind] = to_add
            if to_remove:
                BanRule.objects.filter(pk__in=[current[v] for v in to_remove]).delete()
                change.removed[kind] = to_remove
    clear_cache()
    return change
