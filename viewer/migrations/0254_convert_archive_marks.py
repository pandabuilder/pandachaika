"""Convert the archive marks to the reference markup (viewer.services.mark_markup).

- The old ``(special-link):(label)(url)``, ``special-link:/archive/N/`` and ``(popover-img):(label)(url)`` markup
  becomes tokens.
- System marks of the similarity checks become generated marks (viewer.services.mark_kinds): one reference per line,
  with its numbers. Lines whose archive or gallery no longer exists are dropped, and the mark too if none is left.
- The other marks get a reference for each object their comment points at, that still exists.
- Every comment is rendered to mark_comment_html.

Only data: the schema is in 0253. Running it again changes nothing. Going back turns the tokens into the old markup.
"""

import typing

from django.db import migrations

BATCH_SIZE = 500
ORIGIN_SYSTEM = 1


def convert_marks(apps, schema_editor):
    from viewer.services import mark_markup as markup
    from viewer.services.mark_kinds import GENERATED_KINDS, GeneratedMarkKind, Line

    mark_model = apps.get_model("viewer", "ArchiveManageEntry")
    reference_model = apps.get_model("viewer", "ArchiveMarkReference")
    archive_model = apps.get_model("viewer", "Archive")
    gallery_model = apps.get_model("viewer", "Gallery")
    wanted_gallery_model = apps.get_model("viewer", "WantedGallery")
    target_fields = {
        markup.ARCHIVE: "target_archive_id",
        markup.GALLERY: "target_gallery_id",
        markup.WANTED_GALLERY: "target_wanted_gallery_id",
    }

    last_pk = 0
    while True:
        marks = list(mark_model.objects.filter(pk__gt=last_pk).order_by("pk")[:BATCH_SIZE])
        if not marks:
            break
        last_pk = marks[-1].pk

        ids = markup.ReferencedIds.empty()
        for mark in marks:
            mark.mark_comment = markup.convert_legacy(mark.mark_comment)
            ids.update(markup.referenced_ids(mark.mark_comment))
        states = markup.load_states(ids, archive_model, gallery_model, wanted_gallery_model)

        emptied = []
        kept = []
        references: list[typing.Any] = []
        recalculate: list[tuple[typing.Any, GeneratedMarkKind, list[Line]]] = []
        for mark in marks:
            kind = GENERATED_KINDS.get(mark.mark_reason)
            lines = None
            if kind is not None and mark.mark_user_id is None and mark.origin == ORIGIN_SYSTEM:
                lines = kind.parse(mark.archive_id, mark.mark_comment)

            if kind is not None and lines is not None:
                existing_lines = [x for x in lines if states.exists(kind.target_type, x.target_id)]
                if not existing_lines:
                    emptied.append(mark.pk)
                    continue
                if len(existing_lines) != len(lines):
                    recalculate.append((mark, kind, existing_lines))
                mark.generated = True
                mark.mark_comment = kind.format(mark.archive_id, existing_lines)
                references.extend(
                    reference_model(
                        mark_id=mark.pk, position=position, data=line.data, **{target_fields[kind.target_type]: line.target_id}
                    )
                    for position, line in enumerate(existing_lines)
                )
            else:
                mark.generated = False
                mark_ids = markup.referenced_ids(mark.mark_comment)
                mark_ids.archives.discard(mark.archive_id)
                targets = sorted(
                    [(markup.ARCHIVE, pk) for pk in mark_ids.archives if pk in states.archives]
                    + [(markup.GALLERY, pk) for pk in mark_ids.galleries if pk in states.galleries]
                    + [(markup.WANTED_GALLERY, pk) for pk in mark_ids.wanted_galleries if pk in states.wanted_galleries]
                )
                references.extend(
                    reference_model(mark_id=mark.pk, position=position, **{target_fields[type_]: pk})
                    for position, (type_, pk) in enumerate(targets)
                )

            mark.mark_comment_html = markup.render_html(mark.mark_comment, states)
            mark.render_version = markup.MARK_RENDER_VERSION
            kept.append(mark)

        if recalculate:
            filecounts = dict(
                archive_model.objects.filter(pk__in={x[0].archive_id for x in recalculate}).values_list(
                    "pk", "filecount"
                )
            )
            for mark, kind, lines in recalculate:
                mark.mark_priority = kind.priority(filecounts.get(mark.archive_id), lines)

        reference_model.objects.filter(mark_id__in=[x.pk for x in marks]).delete()
        if emptied:
            mark_model.objects.filter(pk__in=emptied).delete()
        mark_model.objects.bulk_update(
            kept, ["mark_comment", "mark_comment_html", "render_version", "generated", "mark_priority"]
        )
        reference_model.objects.bulk_create(references)


def to_legacy_markup(text):
    from viewer.services import mark_markup as markup

    parts = []
    for segment in markup.parse(text):
        if isinstance(segment, str):
            parts.append(segment)
        elif segment.type == markup.IMAGE:
            parts.append("(popover-img):({})({})".format(segment.display_label, segment.url))
        else:
            parts.append("(special-link):({})({})".format(segment.display_label, markup.token_url(segment)))
    return "".join(parts)


def restore_legacy_markup(apps, schema_editor):
    mark_model = apps.get_model("viewer", "ArchiveManageEntry")
    reference_model = apps.get_model("viewer", "ArchiveMarkReference")

    reference_model.objects.all().delete()
    last_pk = 0
    while True:
        marks = list(mark_model.objects.filter(pk__gt=last_pk).order_by("pk")[:BATCH_SIZE])
        if not marks:
            break
        last_pk = marks[-1].pk
        for mark in marks:
            mark.mark_comment = to_legacy_markup(mark.mark_comment)
            mark.mark_comment_html = ""
            mark.render_version = 0
            mark.generated = False
        mark_model.objects.bulk_update(marks, ["mark_comment", "mark_comment_html", "render_version", "generated"])


class Migration(migrations.Migration):

    dependencies = [
        ("viewer", "0253_archive_mark_references"),
    ]

    operations = [
        migrations.RunPython(convert_marks, restore_legacy_markup),
    ]
