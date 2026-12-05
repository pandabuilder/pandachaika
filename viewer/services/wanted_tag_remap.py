"""Bulk remapping of the wanted/unwanted tags of wanted galleries.

Older wanted galleries reference tags in formats that providers no longer emit (for example
``already_uploaded`` instead of ``other:already_uploaded``). Galleries and archives refresh their
tags when their metadata is updated, but wanted galleries keep whatever was set when they were
created, so their tag filters silently stop matching. This module lists the tags used by a set of
wanted galleries and replaces one tag with another across that set.
"""

from dataclasses import dataclass, field
from typing import Any

from django.db import transaction
from django.db.models import Count, QuerySet
import django.utils.timezone as django_tz

from viewer.models import Tag, WantedGallery

ARROW_SEPARATORS = ("->", "=>", "→")

REMAP_FIELDS = {
    "wanted": WantedGallery.wanted_tags.through,
    "unwanted": WantedGallery.unwanted_tags.through,
}


def normalize_tag_string(value: str) -> tuple[str, str]:
    """Turn ``scope:name`` (or ``name``) into a ``(scope, name)`` pair, like the tag autocomplete does."""
    cleaned = value.strip().replace(" ", "_")
    scope_name = cleaned.split(":", maxsplit=1)
    if len(scope_name) > 1:
        return scope_name[0], scope_name[1]
    return "", cleaned


def format_tag(scope: str, name: str) -> str:
    return f"{scope}:{name}" if scope else name


@dataclass
class TagMapping:
    source: tuple[str, str]
    # None removes the source tag without adding a replacement.
    target: tuple[str, str] | None

    @property
    def source_str(self) -> str:
        return format_tag(*self.source)

    @property
    def target_str(self) -> str:
        return format_tag(*self.target) if self.target else ""


def parse_tag_mappings(text: str) -> tuple[list[TagMapping], list[str]]:
    """Parse one ``old -> new`` mapping per line.

    An empty right-hand side (``old ->``) removes the tag. Blank lines and lines starting with ``#``
    are ignored. Returns the mappings and a list of error messages for unparseable lines.
    """
    mappings: list[TagMapping] = []
    errors: list[str] = []
    seen_sources: set[tuple[str, str]] = set()

    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        separator = next((sep for sep in ARROW_SEPARATORS if sep in line), None)
        if separator is None:
            errors.append(f"Line {line_number}: missing '->' in '{line}'")
            continue
        left, right = line.split(separator, maxsplit=1)
        if not left.strip():
            errors.append(f"Line {line_number}: missing source tag in '{line}'")
            continue
        source = normalize_tag_string(left)
        if not source[1]:
            errors.append(f"Line {line_number}: invalid source tag in '{line}'")
            continue
        target: tuple[str, str] | None = None
        if right.strip():
            target = normalize_tag_string(right)
            if not target[1]:
                errors.append(f"Line {line_number}: invalid target tag in '{line}'")
                continue
        if target == source:
            errors.append(f"Line {line_number}: '{format_tag(*source)}' maps to itself")
            continue
        if source in seen_sources:
            errors.append(f"Line {line_number}: '{format_tag(*source)}' is mapped more than once")
            continue
        seen_sources.add(source)
        mappings.append(TagMapping(source=source, target=target))

    return mappings, errors


def wanted_tag_usage(wanted_galleries: QuerySet[WantedGallery]) -> list[dict[str, Any]]:
    """Tags used as wanted or unwanted tags by ``wanted_galleries``, with per-field counts."""
    wanted_ids = wanted_galleries.order_by().values("pk")
    counts: dict[int, dict[str, int]] = {}
    for field_name, through in REMAP_FIELDS.items():
        rows = (
            through.objects.filter(wantedgallery_id__in=wanted_ids)
            .values("tag_id")
            .annotate(n=Count("wantedgallery_id"))
            .order_by()
        )
        for row in rows:
            counts.setdefault(row["tag_id"], {"wanted": 0, "unwanted": 0})[field_name] = row["n"]

    tags = sorted(
        Tag.objects.filter(pk__in=counts.keys()).only("pk", "scope", "name"),
        key=lambda tag: (-sum(counts[tag.pk].values()), str(tag)),
    )
    usage: list[dict[str, Any]] = [
        {
            "id": tag.pk,
            "tag": str(tag),
            "scope": tag.scope,
            "name": tag.name,
            "wanted": counts[tag.pk]["wanted"],
            "unwanted": counts[tag.pk]["unwanted"],
        }
        for tag in tags
    ]
    return usage


@dataclass
class MappingResult:
    mapping: TagMapping
    source_found: bool = True
    # Field name -> number of wanted galleries that had the source tag in that field.
    changed: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.changed.values())


@dataclass
class RemapResult:
    results: list[MappingResult] = field(default_factory=list)
    wanted_gallery_ids: set[int] = field(default_factory=set)
    dry_run: bool = False


def remap_wanted_gallery_tags(
    wanted_galleries: QuerySet[WantedGallery],
    mappings: list[TagMapping],
    fields: list[str],
    dry_run: bool = False,
) -> RemapResult:
    """Replace each mapping's source tag with its target in ``fields`` of ``wanted_galleries``.

    Mappings are applied in order. A wanted gallery that already has the target tag simply loses
    the source tag. Target tags that don't exist yet are created (except on a dry run).
    """
    unknown_fields = set(fields) - set(REMAP_FIELDS)
    if unknown_fields:
        raise ValueError(f"Unknown fields: {', '.join(sorted(unknown_fields))}")

    remap_result = RemapResult(dry_run=dry_run)
    wanted_ids = list(wanted_galleries.order_by().values_list("pk", flat=True).distinct())

    with transaction.atomic():
        for mapping in mappings:
            result = MappingResult(mapping=mapping)
            remap_result.results.append(result)

            source_tag = Tag.objects.filter(scope=mapping.source[0], name=mapping.source[1]).first()
            if source_tag is None:
                result.source_found = False
                continue

            target_tag: Tag | None = None
            if mapping.target is not None and not dry_run:
                target_tag = Tag.objects.get_or_create(
                    scope=mapping.target[0], name=mapping.target[1], defaults={"source": "user"}
                )[0]

            for field_name in fields:
                through = REMAP_FIELDS[field_name]
                source_rows = through.objects.filter(tag_id=source_tag.pk, wantedgallery_id__in=wanted_ids)
                affected_ids = list(source_rows.values_list("wantedgallery_id", flat=True))
                result.changed[field_name] = len(affected_ids)
                if not affected_ids:
                    continue
                remap_result.wanted_gallery_ids.update(affected_ids)
                if dry_run:
                    continue
                if target_tag is not None:
                    through.objects.bulk_create(
                        [through(wantedgallery_id=pk, tag_id=target_tag.pk) for pk in affected_ids],
                        ignore_conflicts=True,
                    )
                source_rows.delete()

        if remap_result.wanted_gallery_ids and not dry_run:
            # Direct through-table writes skip auto_now, so bump it to reflect the edit.
            WantedGallery.objects.filter(pk__in=remap_result.wanted_gallery_ids).update(last_modified=django_tz.now())

    return remap_result


def describe_mapping_result(result: MappingResult, dry_run: bool) -> str:
    mapping = result.mapping
    arrow = f"{mapping.source_str} → {mapping.target_str}" if mapping.target else f"{mapping.source_str} → (removed)"
    if not result.source_found:
        return f"{arrow}: tag '{mapping.source_str}' does not exist"
    parts = [f"{count} {field_name}" for field_name, count in result.changed.items()]
    verb = "would change" if dry_run else "changed"
    return f"{arrow}: {verb} {', '.join(parts)}"
