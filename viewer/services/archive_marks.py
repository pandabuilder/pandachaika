"""Writing, rendering and updating archive marks (``ArchiveManageEntry``) and their references.

- Comments are markup (``viewer.services.mark_markup``), rendered to ``mark_comment_html`` when saved: showing a mark
  costs no queries.
- ``ArchiveMarkReference`` rows record what each comment points at. For comments written as text they're read from
  the comment; for generated marks (``viewer.services.mark_kinds``) they're the source and the comment is built from
  them.
- When an archive is binned, restored, deleted or loses its file, or a gallery or wanted gallery is deleted, the marks
  of other archives that point at it are rebuilt (generated marks drop the line) or rendered again.
"""

import logging
import typing
from collections.abc import Callable, Iterable
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.db.models import Prefetch

from viewer.services import mark_markup as markup
from viewer.services.mark_kinds import GENERATED_KINDS, INCLUDE_BINNED, GeneratedMarkKind, Line

if typing.TYPE_CHECKING:
    from django.http import HttpRequest

    from viewer.models import Archive, ArchiveManageEntry

logger = logging.getLogger(__name__)

_TARGET_FIELDS = {
    markup.ARCHIVE: "target_archive_id",
    markup.GALLERY: "target_gallery_id",
    markup.WANTED_GALLERY: "target_wanted_gallery_id",
}


class ArchiveMarkService:
    # Rendering.

    @staticmethod
    def render_version() -> int:
        return markup.MARK_RENDER_VERSION

    @staticmethod
    def load_states(ids: markup.ReferencedIds) -> markup.TargetStates:
        from viewer.models import Archive, Gallery, WantedGallery

        return markup.load_states(ids, Archive, Gallery, WantedGallery)

    @classmethod
    def render(cls, mark: "ArchiveManageEntry") -> None:
        """Set mark_comment_html (not saved)."""
        states = cls.load_states(markup.referenced_ids(mark.mark_comment))
        mark.mark_comment_html = markup.render_html(mark.mark_comment, states)
        mark.render_version = markup.MARK_RENDER_VERSION
        # Reused by sync_text_references, right after.
        mark._render_states = states  # type: ignore[attr-defined]

    @classmethod
    def render_many(cls, marks: Iterable["ArchiveManageEntry"]) -> None:
        """Set mark_comment_html on each mark (not saved), with one query per referenced object type."""
        marks = list(marks)
        ids = markup.ReferencedIds.empty()
        for mark in marks:
            ids.update(markup.referenced_ids(mark.mark_comment))
        states = cls.load_states(ids)
        for mark in marks:
            mark.mark_comment_html = markup.render_html(mark.mark_comment, states)
            mark.render_version = markup.MARK_RENDER_VERSION

    @classmethod
    def html(cls, mark: "ArchiveManageEntry") -> str:
        """The comment's HTML: the stored one, or rendered now if it's from an older renderer."""
        if mark.render_version == markup.MARK_RENDER_VERSION:
            return mark.mark_comment_html
        states = cls.load_states(markup.referenced_ids(mark.mark_comment))
        return markup.render_html(mark.mark_comment, states)

    @staticmethod
    def plain(comment: str, absolute_url: Callable[[str], str] | None = None) -> str:
        return markup.render_plain(comment, absolute_url)

    @classmethod
    def rebuild(cls, marks: Iterable["ArchiveManageEntry"], batch_size: int = 500) -> int:
        """Render the marks again and store the HTML. For marks of an older renderer, or all of them."""
        from viewer.models import ArchiveManageEntry

        count = 0
        batch: list[ArchiveManageEntry] = []
        for mark in marks:
            batch.append(mark)
            if len(batch) >= batch_size:
                count += cls._store_rendered(batch)
                batch = []
        if batch:
            count += cls._store_rendered(batch)
        return count

    @classmethod
    def _store_rendered(cls, marks: list["ArchiveManageEntry"]) -> int:
        from viewer.models import ArchiveManageEntry

        cls.render_many(marks)
        ArchiveManageEntry.objects.bulk_update(marks, ["mark_comment_html", "render_version"])
        return len(marks)

    # References of comments written as text.

    @classmethod
    def sync_text_references(cls, mark: "ArchiveManageEntry", created: bool = False) -> None:
        """Make the mark's references the objects its comment points at (that exist)."""
        from viewer.models import ArchiveMarkReference

        ids = markup.referenced_ids(mark.mark_comment)
        ids.archives.discard(mark.archive_id)
        states: markup.TargetStates = getattr(mark, "_render_states", None) or cls.load_states(ids)
        wanted = (
            {(markup.ARCHIVE, pk) for pk in ids.archives if pk in states.archives}
            | {(markup.GALLERY, pk) for pk in ids.galleries if pk in states.galleries}
            | {(markup.WANTED_GALLERY, pk) for pk in ids.wanted_galleries if pk in states.wanted_galleries}
        )
        if created and not wanted:
            return

        existing: dict[tuple[str, int], int] = {}
        if not created:
            for ref_pk, archive_id, gallery_id, wanted_gallery_id in ArchiveMarkReference.objects.filter(
                mark=mark
            ).values_list("pk", "target_archive_id", "target_gallery_id", "target_wanted_gallery_id"):
                if archive_id:
                    existing[(markup.ARCHIVE, archive_id)] = ref_pk
                elif gallery_id:
                    existing[(markup.GALLERY, gallery_id)] = ref_pk
                else:
                    existing[(markup.WANTED_GALLERY, wanted_gallery_id)] = ref_pk

        removed = [ref_pk for key, ref_pk in existing.items() if key not in wanted]
        if removed:
            ArchiveMarkReference.objects.filter(pk__in=removed).delete()
        added = sorted(wanted - set(existing))
        if added:
            ArchiveMarkReference.objects.bulk_create(
                [
                    ArchiveMarkReference(mark=mark, position=position, **{_TARGET_FIELDS[type_]: pk})
                    for position, (type_, pk) in enumerate(added)
                ]
            )

    # System marks.

    @staticmethod
    def system_marks(archive: "Archive", reason: str) -> typing.Any:
        from viewer.models import ArchiveManageEntry

        return ArchiveManageEntry.objects.filter(archive=archive, mark_reason=reason, mark_user__isnull=True)

    @classmethod
    def set_system_mark(
        cls,
        archive: "Archive",
        reason: str,
        comment: str,
        priority: float,
        check: bool = True,
        extra: str = "",
    ) -> "ArchiveManageEntry":
        """Create or update the archive's system mark with that reason, with a comment written as text."""
        from viewer.models import ArchiveManageEntry

        mark = cls.system_marks(archive, reason).first() or ArchiveManageEntry(archive=archive, mark_reason=reason)
        mark.mark_comment = comment
        mark.mark_priority = priority
        mark.mark_check = check
        if extra:
            mark.mark_extra = extra[:200]
        mark.origin = ArchiveManageEntry.ORIGIN_SYSTEM
        mark.generated = False
        mark.save()
        return mark

    @classmethod
    def add_system_mark(
        cls,
        archive: "Archive",
        reason: str,
        comment: str,
        priority: float,
        check: bool = True,
    ) -> "ArchiveManageEntry":
        """A new system mark, for reasons an archive can have several of."""
        from viewer.models import ArchiveManageEntry

        mark = ArchiveManageEntry(
            archive=archive,
            mark_reason=reason,
            mark_comment=comment,
            mark_priority=priority,
            mark_check=check,
            origin=ArchiveManageEntry.ORIGIN_SYSTEM,
        )
        mark.save()
        return mark

    @classmethod
    def clear_system_mark(cls, archive: "Archive", reason: str) -> None:
        """Delete the archive's system marks with that reason. Marks set by a user are never deleted."""
        cls.system_marks(archive, reason).delete()

    # Generated marks.

    @staticmethod
    def reciprocal_enabled() -> bool:
        return bool(getattr(settings.CRAWLER_SETTINGS, "reciprocal_similarity_marks", False))

    @classmethod
    def set_generated_mark(
        cls,
        archive: "Archive",
        reason: str,
        lines: list[Line],
        include_binned: bool = False,
    ) -> "ArchiveManageEntry | None":
        """Set the archive's generated mark for reason to these lines, or delete it if there are none.

        include_binned: the lines were found including binned archives, so binning one of them keeps its line.
        With reciprocal similarity marks enabled, the marks of the archives in the lines get a line for this archive,
        and those of archives no longer in the lines lose it.
        """
        kind = GENERATED_KINDS[reason]
        if include_binned:
            for line in lines:
                line.data[INCLUDE_BINNED] = True
        lines = kind.sort(lines)

        reciprocal = kind.reciprocal and cls.reciprocal_enabled()
        existing = cls.system_marks(archive, reason).order_by("pk")
        mark = existing.first()
        previous_targets: set[int] = set()
        if reciprocal and mark is not None and mark.generated:
            previous_targets = set(
                mark.references.filter(target_archive__isnull=False).values_list("target_archive_id", flat=True)
            )

        result = None
        with transaction.atomic():
            if not lines:
                existing.delete()
            else:
                result = cls._write_generated(archive.pk, archive.filecount, kind, lines, mark)

        if reciprocal:
            cls._sync_reciprocal(archive, kind, lines, previous_targets)
        return result

    @staticmethod
    def _lines(mark: "ArchiveManageEntry") -> list[Line]:
        return [Line(ref.target_id, dict(ref.data)) for ref in mark.references.all()]

    @classmethod
    def _write_generated(
        cls,
        archive_id: int,
        filecount: typing.Any,
        kind: GeneratedMarkKind,
        lines: list[Line],
        mark: "ArchiveManageEntry | None" = None,
    ) -> "ArchiveManageEntry":
        from viewer.models import ArchiveManageEntry, ArchiveMarkReference

        if mark is None:
            mark = ArchiveManageEntry(archive_id=archive_id, mark_reason=kind.reason)
        else:
            ArchiveMarkReference.objects.filter(mark=mark).delete()
        mark.generated = True
        mark.mark_comment = kind.format(archive_id, lines)
        mark.mark_priority = kind.priority(filecount, lines)
        mark.mark_check = True
        mark.origin = ArchiveManageEntry.ORIGIN_SYSTEM
        mark.save()
        field = _TARGET_FIELDS[kind.target_type]
        ArchiveMarkReference.objects.bulk_create(
            [
                ArchiveMarkReference(mark=mark, position=position, data=line.data, **{field: line.target_id})
                for position, line in enumerate(lines)
            ]
        )
        return mark

    @classmethod
    def _sync_reciprocal(
        cls, archive: "Archive", kind: GeneratedMarkKind, lines: list[Line], previous_targets: set[int]
    ) -> None:
        from viewer.models import Archive

        targets = {x.target_id for x in lines} - {archive.pk}
        # Binned archives don't get new marks; their lines are only kept if they were found with binned ones.
        binned = set(Archive.objects.filter(pk__in=targets, binned=True).values_list("pk", flat=True))
        for line in lines:
            if line.target_id in targets and line.target_id not in binned:
                cls._upsert_line(line.target_id, kind, kind.mirror(line, archive.pk, archive.filecount))
        for target_id in previous_targets - targets:
            cls._remove_line(target_id, kind, archive.pk)

    @classmethod
    def _generated_mark_of(cls, archive_id: int, kind: GeneratedMarkKind) -> "ArchiveManageEntry | None":
        from viewer.models import ArchiveManageEntry

        return (
            ArchiveManageEntry.objects.filter(archive_id=archive_id, mark_reason=kind.reason, mark_user__isnull=True)
            .prefetch_related("references")
            .order_by("pk")
            .first()
        )

    @classmethod
    def _upsert_line(cls, archive_id: int, kind: GeneratedMarkKind, line: Line) -> None:
        from viewer.models import Archive

        filecount = Archive.objects.filter(pk=archive_id).values_list("filecount", flat=True).first()
        mark = cls._generated_mark_of(archive_id, kind)
        if mark is not None and not mark.generated:
            return
        lines = cls._lines(mark) if mark else []
        for index, current in enumerate(lines):
            if current.target_id == line.target_id:
                merged = {**current.data, **line.data}
                if merged == current.data:
                    return
                lines[index] = Line(line.target_id, merged)
                break
        else:
            lines.append(line)
        with transaction.atomic():
            cls._write_generated(archive_id, filecount, kind, kind.sort(lines), mark)

    @classmethod
    def _remove_line(cls, archive_id: int, kind: GeneratedMarkKind, target_id: int) -> None:
        from viewer.models import Archive

        mark = cls._generated_mark_of(archive_id, kind)
        if mark is None or not mark.generated:
            return
        lines = cls._lines(mark)
        remaining = [x for x in lines if x.target_id != target_id]
        if len(remaining) == len(lines):
            return
        with transaction.atomic():
            if remaining:
                filecount = Archive.objects.filter(pk=archive_id).values_list("filecount", flat=True).first()
                cls._write_generated(archive_id, filecount, kind, remaining, mark)
            else:
                mark.delete()

    # Keeping marks up to date when what they point at changes.

    @classmethod
    def schedule_archive_refresh(cls, archive_id: int) -> None:
        """After the transaction, update the other archives' marks pointing at this archive (binned, restored or
        file deleted)."""
        transaction.on_commit(lambda: cls.refresh_after_archive_change(archive_id))

    @classmethod
    def refresh_after_archive_change(cls, archive_id: int) -> None:
        from viewer.models import Archive, ArchiveMarkReference

        binned = Archive.objects.filter(pk=archive_id).values_list("binned", flat=True).first()
        if binned is None:
            return
        references = list(
            ArchiveMarkReference.objects.filter(target_archive_id=archive_id)
            .exclude(mark__archive_id=archive_id)
            .values_list("pk", "mark_id", "mark__generated", "data")
        )
        if not references:
            return
        if binned:
            # Generated lines only keep a binned archive if they were found including binned archives.
            dropped = [pk for pk, _, generated, data in references if generated and not (data or {}).get(INCLUDE_BINNED)]
            if dropped:
                ArchiveMarkReference.objects.filter(pk__in=dropped).delete()
        cls.refresh_marks({mark_id for _, mark_id, _, _ in references})

    @staticmethod
    def marks_referencing(
        archive_id: int | None = None, gallery_id: int | None = None, wanted_gallery_id: int | None = None
    ) -> list[int]:
        """The marks pointing at the object, other than the archive's own."""
        from viewer.models import ArchiveMarkReference

        if archive_id is not None:
            references = ArchiveMarkReference.objects.filter(target_archive_id=archive_id).exclude(
                mark__archive_id=archive_id
            )
        elif gallery_id is not None:
            references = ArchiveMarkReference.objects.filter(target_gallery_id=gallery_id)
        else:
            references = ArchiveMarkReference.objects.filter(target_wanted_gallery_id=wanted_gallery_id)
        return list(references.values_list("mark_id", flat=True).distinct())

    @classmethod
    def schedule_refresh_marks(cls, mark_ids: Iterable[int]) -> None:
        mark_ids = set(mark_ids)
        if mark_ids:
            transaction.on_commit(lambda: cls.refresh_marks(mark_ids))

    @classmethod
    def refresh_marks(cls, mark_ids: Iterable[int]) -> None:
        """Rebuild generated marks from their references (deleting those with none left) and render the others."""
        from viewer.models import Archive, ArchiveManageEntry, ArchiveMarkReference

        marks = list(
            ArchiveManageEntry.objects.filter(pk__in=set(mark_ids)).prefetch_related(
                Prefetch("references", queryset=ArchiveMarkReference.objects.order_by("position"))
            )
        )
        if not marks:
            return
        filecounts = dict(
            Archive.objects.filter(pk__in={x.archive_id for x in marks if x.generated}).values_list("pk", "filecount")
        )
        emptied = []
        changed = []
        for mark in marks:
            kind = GENERATED_KINDS.get(mark.mark_reason) if mark.generated else None
            if kind is not None:
                lines = cls._lines(mark)
                if not lines:
                    emptied.append(mark.pk)
                    continue
                mark.mark_comment = kind.format(mark.archive_id, lines)
                mark.mark_priority = kind.priority(filecounts.get(mark.archive_id), lines)
            changed.append(mark)
        if emptied:
            ArchiveManageEntry.objects.filter(pk__in=emptied).delete()
        if changed:
            cls.render_many(changed)
            ArchiveManageEntry.objects.bulk_update(
                changed, ["mark_comment", "mark_priority", "mark_comment_html", "render_version"]
            )

    # Comments written by users.

    @staticmethod
    def site_hosts(request: "HttpRequest | None" = None) -> set[str]:
        """The hosts this site is reached at, to turn pasted URLs of its archives into references."""
        hosts = set()
        main_url = settings.CRAWLER_SETTINGS.urls.main_webserver_url
        if main_url:
            hosts.add(urlsplit(main_url).netloc)
        if request is not None:
            try:
                hosts.add(request.get_host())
            except Exception:  # DisallowedHost: nothing to add.
                pass
        return {x for x in hosts if x}

    @staticmethod
    def convert_site_urls(comment: str, hosts: Iterable[str]) -> str:
        return markup.convert_site_urls(comment, hosts)
