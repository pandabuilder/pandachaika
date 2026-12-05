# The backfill for Gallery.parent_gallery_gid runs in its own migration: it sets parent_gallery links, a deferred
# foreign key, and Postgres can't create an index on the table in the same transaction while those checks are pending.
# It only fills the galleries whose parent isn't linked: the others don't need the gid to find their parent, and
# skipping them keeps the update small on large databases. Running it again is harmless.

import json

from django.db import migrations


def backfill_parent_gallery_gid(apps, schema_editor):
    """Copy the provider's parent gallery gid out of the stored metadata, and link the parent gallery when it is here."""
    Gallery = apps.get_model("viewer", "Gallery")

    to_update = []
    candidates = (
        Gallery.objects.filter(
            provider_metadata__contains='"parent_gid"', parent_gallery__isnull=True, parent_gallery_gid__isnull=True
        )
        .only("pk", "gid", "provider", "provider_metadata", "parent_gallery_id")
        .iterator(chunk_size=2000)
    )
    for gallery in candidates:
        try:
            metadata = json.loads(gallery.provider_metadata)
        except ValueError:
            continue
        if not isinstance(metadata, dict) or metadata.get("parent_gid") in (None, ""):
            continue
        parent_gid = str(metadata["parent_gid"])
        if parent_gid == gallery.gid:
            continue
        gallery.parent_gallery_gid = parent_gid
        to_update.append(gallery)

    parent_ids = {
        (provider, gid): pk
        for pk, gid, provider in Gallery.objects.filter(
            gid__in={g.parent_gallery_gid for g in to_update}
        ).values_list("pk", "gid", "provider")
    }
    for gallery in to_update:
        gallery.parent_gallery_id = parent_ids.get((gallery.provider, gallery.parent_gallery_gid))

    Gallery.objects.bulk_update(to_update, ["parent_gallery_gid", "parent_gallery"], batch_size=1000)


class Migration(migrations.Migration):

    dependencies = [
        ("viewer", "0246_gallery_parent_gallery_gid"),
    ]

    operations = [
        migrations.RunPython(backfill_parent_gallery_gid, migrations.RunPython.noop),
    ]
