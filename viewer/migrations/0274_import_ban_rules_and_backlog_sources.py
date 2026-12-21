"""Import the global ban filters and the backlog sources from settings.yaml into the database.

- ``general.banned_tags`` (or the older ``discard_tags``), ``banned_uploaders`` and ``banned_search_queries`` become
  ``BanRule`` rows.
- ``backlog_search.urls`` becomes ``BacklogSource`` rows, in the same order (the default list when the key isn't
  set, as before).

The settings.yaml keys aren't read after this. Not run on the test databases: they start without rules.
"""

import logging

from django.conf import settings
from django.db import migrations

logger = logging.getLogger(__name__)


def _clean(values):
    seen: dict[str, None] = {}
    for value in values or []:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            seen.setdefault(text, None)
    return list(seen)


def import_from_settings(apps, schema_editor):
    # Django's test databases are named test_<name>. (settings.TESTING isn't used: it's also true when any
    # command line argument contains "test", such as an install path.)
    if str(schema_editor.connection.settings_dict.get("NAME") or "").startswith("test_"):
        return
    import_settings(apps, settings.CRAWLER_SETTINGS)


def import_settings(apps, crawler_settings):
    BanRule = apps.get_model("viewer", "BanRule")
    BacklogSource = apps.get_model("viewer", "BacklogSource")
    try:
        general = crawler_settings.general_model
        ban_lists = {
            "tag": _clean(general.banned_tags),
            "uploader": _clean(general.banned_uploaders),
            "search_query": _clean(general.banned_search_queries),
        }
        urls = list(crawler_settings.backlog_search.urls or [])
    except Exception:
        logger.exception("Could not read settings.yaml: the ban filters and backlog sources were not imported.")
        return

    created = 0
    for kind, values in ban_lists.items():
        existing = set(BanRule.objects.filter(kind=kind).values_list("value", flat=True))
        new_rules = [BanRule(kind=kind, value=v, notes="Imported from settings.yaml") for v in values if v not in existing]
        BanRule.objects.bulk_create(new_rules)
        created += len(new_rules)
    if created:
        logger.info("Imported %d global ban filters from settings.yaml.", created)

    sources = 0
    for position, item in enumerate(urls):
        name = (item["name"] if isinstance(item, dict) else getattr(item, "name", "")) or ""
        url = (item["url"] if isinstance(item, dict) else getattr(item, "url", "")) or ""
        name, url = str(name).strip()[:100], str(url).strip()
        if not name or not url:
            continue
        _, was_created = BacklogSource.objects.get_or_create(
            name=name, defaults={"url": url, "position": position, "notes": "Imported from settings.yaml"}
        )
        sources += int(was_created)
    if sources:
        logger.info("Imported %d backlog sources from settings.yaml.", sources)


class Migration(migrations.Migration):

    dependencies = [
        ("viewer", "0273_crawler_config_models"),
    ]

    operations = [
        migrations.RunPython(import_from_settings, migrations.RunPython.noop),
    ]
