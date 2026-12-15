"""Elasticsearch index of archive and page contents, built from the manga-extractor ItemProperties.

The index is separate from the archive and gallery indexes. It holds two kinds of documents:

* ``kind: "archive"`` (id ``a<archive pk>``): the archive summary metrics (total words, reading time, ...).
* ``kind: "page"`` (id ``p<image pk>``): one per extracted page, with its transcript, speech bubbles (boxes and
  text), page metrics, and a copy of the archive summary so pages can be filtered by archive metrics too.

ItemProperties stay the source of truth: an archive is (re)indexed from them after each contextual extraction, and
the whole index can be rebuilt from them with ``manage.py push_to_index -rc -pc``.
"""

import json
import logging
import re
import typing
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import transaction

if typing.TYPE_CHECKING:
    from django.db.models import Q

from core.base.types import DataDict

logger = logging.getLogger(__name__)

TAG = "manga-extractor"

# Archive summary fields: (stored property name, index field, type).
ARCHIVE_NUMBER_FIELDS: list[tuple[str, str]] = [
    ("total_pages", "integer"),
    ("spread_pages_count", "integer"),
    ("color_pages_count", "integer"),
    ("total_panels", "integer"),
    ("total_bubbles", "integer"),
    ("total_words", "integer"),
    ("total_characters", "integer"),
    ("average_bubbles_per_page", "float"),
    ("average_dialogue_density", "float"),
    ("estimated_reading_time_minutes", "float"),
]

# Page fields: (stored property name, index field, type).
PAGE_SCALAR_FIELDS: list[tuple[str, str, str]] = [
    ("is_spread", "is_spread", "boolean"),
    ("spread_confidence", "spread_confidence", "float"),
    ("color_type", "color_type", "keyword"),
    ("visual_density", "visual_density", "float"),
    ("panel_count", "panel_count", "integer"),
    ("panel_layout", "panel_layout", "keyword"),
    ("bubble_count", "bubble_count", "integer"),
    ("dialogue_density", "dialogue_density", "float"),
    ("word_count", "word_count", "integer"),
    ("char_count", "char_count", "integer"),
    ("width", "width", "integer"),
    ("height", "height", "integer"),
    ("japanese_metrics.kanji_count", "kanji_count", "integer"),
    ("japanese_metrics.hiragana_count", "hiragana_count", "integer"),
    ("japanese_metrics.katakana_count", "katakana_count", "integer"),
    ("japanese_metrics.kanji_ratio", "kanji_ratio", "float"),
    ("japanese_metrics.estimated_jlpt_level", "jlpt_label", "keyword"),
]

TEXT_FIELD_MAPPING: DataDict = {
    "type": "text",
    "analyzer": "content_text",
    "fields": {
        # Overlapping 2-3 character grams: finds words inside OCR text where spaces were lost ("SELFCONTROL"),
        # and Japanese words without needing a morphological analyzer.
        "ngram": {"type": "text", "analyzer": "content_ngram", "search_analyzer": "content_ngram"},
    },
}

CONTENT_MAPPING: DataDict = {
    "dynamic": False,
    "properties": {
        "kind": {"type": "keyword"},
        "archive_id": {"type": "integer"},
        "image_id": {"type": "integer"},
        "position": {"type": "integer"},
        "archive_public": {"type": "boolean"},
        "has_text": {"type": "boolean"},
        "transcript": TEXT_FIELD_MAPPING,
        "bubbles": {"type": "object", "enabled": False},
        "bubble_total": {"type": "integer"},
        "jlpt_levels": {"type": "integer"},
        "indexed_at": {"type": "date"},
        **{index_field: {"type": field_type} for _, index_field, field_type in PAGE_SCALAR_FIELDS},
        "archive": {
            "type": "object",
            "properties": {name: {"type": field_type} for name, field_type in ARCHIVE_NUMBER_FIELDS},
        },
    },
}

CONTENT_INDEX_SETTINGS: DataDict = {
    "index": {"max_ngram_diff": 1},
    "analysis": {
        "tokenizer": {
            "content_ngram_tokenizer": {
                "type": "ngram",
                "min_gram": 2,
                "max_gram": 3,
                "token_chars": ["letter", "digit"],
            }
        },
        "analyzer": {
            # Words for Latin text, overlapping bigrams (plus single characters) for Chinese/Japanese/Korean.
            "content_text": {
                "type": "custom",
                "tokenizer": "standard",
                "filter": ["cjk_width", "lowercase", "asciifolding", "content_cjk_bigram"],
            },
            "content_ngram": {
                "type": "custom",
                "tokenizer": "content_ngram_tokenizer",
                "filter": ["cjk_width", "lowercase", "asciifolding"],
            },
        },
        "filter": {
            "content_cjk_bigram": {"type": "cjk_bigram", "output_unigrams": True},
        },
    },
}

JLPT_LEVEL_RE = re.compile(r"N\s*([1-5])", re.IGNORECASE)


def _parse_bool(value: str) -> bool | None:
    lowered = value.strip().lower()
    if lowered in ("true", "1", "yes"):
        return True
    if lowered in ("false", "0", "no"):
        return False
    return None


def _parse_number(value: str, field_type: str) -> int | float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if field_type == "integer":
        return int(number)
    return number


def parse_value(value: str, field_type: str) -> typing.Any:
    """Typed value of a stored ItemProperties string, or None when it doesn't parse."""
    if value is None:
        return None
    if field_type == "boolean":
        return _parse_bool(value)
    if field_type in ("integer", "float"):
        return _parse_number(value, field_type)
    value = value.strip()
    return value or None


def parse_jlpt_levels(label: str | None) -> list[int]:
    """JLPT levels named in an estimated level label: "Beginner (N5/N4)" -> [5, 4]."""
    if not label:
        return []
    return sorted({int(level) for level in JLPT_LEVEL_RE.findall(label)}, reverse=True)


def parse_bubbles(value: str | None) -> list[DataDict]:
    """Speech bubble boxes with their text from a stored ``bubbles`` property; invalid entries are skipped."""
    if not value:
        return []
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    bubbles: list[DataDict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            box = [int(item["x1"]), int(item["y1"]), int(item["x2"]), int(item["y2"])]
        except (KeyError, TypeError, ValueError):
            continue
        text = item.get("text")
        bubbles.append({"box": box, "text": text if isinstance(text, str) else ""})
    return bubbles


def _bubble_texts(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, str)]


class ContentIndexService:
    """Builds and keeps the content index in sync with the stored manga-extractor data."""

    BULK_CHUNK_SIZE = 500

    @classmethod
    def is_enabled(cls) -> bool:
        return bool(getattr(settings, "ES_CONTENT_ENABLED", False) and getattr(settings, "ES_CLIENT", None))

    @classmethod
    def index_name(cls) -> str:
        return typing.cast(str, getattr(settings, "ES_CONTENT_INDEX_NAME", "viewer_content"))

    @classmethod
    def get_client(cls) -> typing.Any:
        return getattr(settings, "ES_CLIENT", None)

    # Index management

    @classmethod
    def recreate_index(cls, *, client: typing.Any = None) -> None:
        es_client = client or cls.get_client()
        index = cls.index_name()
        if es_client.indices.exists(index=index):
            es_client.indices.delete(index=index)
        cls.create_index(client=es_client)

    @classmethod
    def create_index(cls, *, client: typing.Any = None) -> bool:
        """Create the index with its mapping unless it exists. Returns whether it was created."""
        es_client = client or cls.get_client()
        index = cls.index_name()
        if es_client.indices.exists(index=index):
            return False
        index_settings = json.loads(json.dumps(CONTENT_INDEX_SETTINGS))
        index_settings["index"]["max_result_window"] = settings.MAX_RESULT_WINDOW
        replicas = getattr(settings, "ES_NUMBER_OF_REPLICAS", None)
        if replicas is not None:
            index_settings["index"]["number_of_replicas"] = replicas
        es_client.indices.create(index=index, settings=index_settings, mappings=CONTENT_MAPPING)
        return True

    # Documents

    @classmethod
    def build_documents(cls, archive_pks: Iterable[int]) -> dict[int, list[DataDict]]:
        """Index documents (with ``_id``) for each archive, from its stored manga-extractor properties.

        Archives without any stored property get an empty list, so their documents can be removed.
        """
        from viewer.models import Archive, Image, ItemProperties

        pks = list(dict.fromkeys(archive_pks))
        docs: dict[int, list[DataDict]] = {pk: [] for pk in pks}
        if not pks:
            return docs

        archive_ct = ContentType.objects.get_for_model(Archive)
        image_ct = ContentType.objects.get_for_model(Image)
        public_by_pk = dict(Archive.objects.filter(pk__in=pks).values_list("pk", "public"))

        summary_by_archive: dict[int, dict[str, str]] = {}
        for object_id, name, value in ItemProperties.objects.filter(
            content_type=archive_ct, object_id__in=pks, tag=TAG
        ).values_list("object_id", "name", "value"):
            summary_by_archive.setdefault(object_id, {})[name] = value

        images_by_archive: dict[int, list[tuple[int, int]]] = {}
        image_pks: list[int] = []
        for image_pk, archive_id, position in Image.objects.filter(archive_id__in=pks).values_list(
            "pk", "archive_id", "position"
        ):
            images_by_archive.setdefault(archive_id, []).append((image_pk, position))
            image_pks.append(image_pk)
        props_by_image: dict[int, dict[str, str]] = {}
        for start in range(0, len(image_pks), 5000):
            for object_id, name, value in ItemProperties.objects.filter(
                content_type=image_ct, object_id__in=image_pks[start : start + 5000], tag=TAG
            ).values_list("object_id", "name", "value"):
                props_by_image.setdefault(object_id, {})[name] = value

        indexed_at = datetime.now(timezone.utc).isoformat()
        for archive_pk in pks:
            if archive_pk not in public_by_pk:
                continue
            summary_props = summary_by_archive.get(archive_pk, {})
            archive_summary = {
                name: parse_value(summary_props[name], field_type)
                for name, field_type in ARCHIVE_NUMBER_FIELDS
                if name in summary_props
            }
            archive_summary = {k: v for k, v in archive_summary.items() if v is not None}
            page_docs = [
                cls._page_document(image_pk, position, props, archive_pk, archive_summary)
                for image_pk, position in images_by_archive.get(archive_pk, [])
                if (props := props_by_image.get(image_pk))
            ]
            for doc in page_docs:
                doc["archive_public"] = bool(public_by_pk[archive_pk])
                doc["indexed_at"] = indexed_at
            if summary_props or page_docs:
                docs[archive_pk].append(
                    {
                        "_id": f"a{archive_pk}",
                        "kind": "archive",
                        "archive_id": archive_pk,
                        "archive_public": bool(public_by_pk[archive_pk]),
                        "has_text": any(doc.get("has_text") for doc in page_docs),
                        "archive": archive_summary,
                        "indexed_at": indexed_at,
                    }
                )
            docs[archive_pk].extend(sorted(page_docs, key=lambda d: d["position"]))
        return docs

    @classmethod
    def _page_document(
        cls,
        image_pk: int,
        position: int,
        props: dict[str, str],
        archive_pk: int,
        archive_summary: DataDict,
    ) -> DataDict:
        doc: DataDict = {
            "_id": f"p{image_pk}",
            "kind": "page",
            "archive_id": archive_pk,
            "image_id": image_pk,
            "position": position,
            "archive": archive_summary,
        }
        for prop_name, index_field, field_type in PAGE_SCALAR_FIELDS:
            if prop_name in props:
                parsed = parse_value(props[prop_name], field_type)
                if parsed is not None:
                    doc[index_field] = parsed
        doc["jlpt_levels"] = parse_jlpt_levels(doc.get("jlpt_label"))

        bubbles = parse_bubbles(props.get("bubbles"))
        if bubbles:
            doc["bubbles"] = bubbles
            doc["bubble_total"] = len(bubbles)
        transcript = (props.get("transcript") or "").strip()
        if not transcript:
            # Older extractions may only have the per-bubble texts.
            transcript = "\n".join(t for t in _bubble_texts(props.get("bubble_transcripts")) if t.strip())
        if not transcript and bubbles:
            transcript = "\n".join(b["text"] for b in bubbles if b["text"].strip())
        if transcript:
            doc["transcript"] = transcript
        doc["has_text"] = bool(transcript)
        return doc

    # Indexing

    @classmethod
    def _bulk_actions(cls, docs: Iterable[DataDict]) -> Iterator[DataDict]:
        index = cls.index_name()
        for doc in docs:
            source = dict(doc)
            doc_id = source.pop("_id")
            yield {"_op_type": "index", "_index": index, "_id": doc_id, "_source": source}

    @classmethod
    def index_archives(
        cls,
        archive_pks: Iterable[int],
        *,
        client: typing.Any = None,
        refresh: bool | str | None = None,
    ) -> int:
        """(Re)index the given archives and drop their documents that no longer exist (pages removed from the
        archive, properties deleted). Returns the number of documents indexed."""
        es_client = client or cls.get_client()
        if not es_client:
            return 0
        from elasticsearch.helpers import bulk

        cls.create_index(client=es_client)
        docs_by_archive = cls.build_documents(archive_pks)
        all_docs = [doc for docs in docs_by_archive.values() for doc in docs]
        indexed = 0
        if all_docs:
            indexed, errors = bulk(
                es_client,
                cls._bulk_actions(all_docs),
                chunk_size=cls.BULK_CHUNK_SIZE,
                raise_on_error=False,
                stats_only=True,
            )
            if errors:
                logger.warning("Content index: %s document(s) failed to index", errors)

        if docs_by_archive:
            # Drop the documents of these archives that weren't just indexed.
            keep_ids = [doc["_id"] for doc in all_docs]
            query: DataDict = {"bool": {"filter": [{"terms": {"archive_id": list(docs_by_archive)}}]}}
            if keep_ids:
                query["bool"]["must_not"] = [{"ids": {"values": keep_ids}}]
            es_client.delete_by_query(
                index=cls.index_name(), query=query, conflicts="proceed", refresh=bool(refresh)
            )
        if refresh and all_docs:
            es_client.indices.refresh(index=cls.index_name())
        return indexed

    @classmethod
    def index_archive(cls, archive_pk: int, *, refresh: bool | str | None = None) -> int:
        """Reindex one archive when the content index is enabled. Errors are logged, never raised: the index can
        always be rebuilt, and indexing must not fail the extraction that triggered it."""
        if not cls.is_enabled():
            return 0
        try:
            return cls.index_archives([archive_pk], refresh=refresh)
        except Exception as e:
            logger.error("Could not update the content index for archive %s: %s", archive_pk, e)
            return 0

    @classmethod
    def delete_archive(cls, archive_pk: int, *, client: typing.Any = None, refresh: bool = False) -> None:
        es_client = client or cls.get_client()
        if not es_client:
            return
        if not es_client.indices.exists(index=cls.index_name()):
            return
        es_client.delete_by_query(
            index=cls.index_name(),
            query={"term": {"archive_id": archive_pk}},
            conflicts="proceed",
            refresh=refresh,
        )

    @classmethod
    def schedule_delete_archive(cls, archive_pk: int | None) -> None:
        """Remove an archive's documents once the current transaction commits."""
        if archive_pk is None or not cls.is_enabled():
            return

        def _delete() -> None:
            try:
                cls.delete_archive(archive_pk)
            except Exception as e:
                logger.error("Could not remove archive %s from the content index: %s", archive_pk, e)

        transaction.on_commit(_delete)

    @classmethod
    def archives_with_content(cls) -> list[int]:
        """Primary keys of the archives that have stored manga-extractor data (archive or page level)."""
        from viewer.models import Archive

        return list(Archive.objects.filter(has_contextual_info()).values_list("pk", flat=True))

    @classmethod
    def index_all(
        cls,
        *,
        batch_size: int = 50,
        client: typing.Any = None,
        progress: typing.Callable[[int, int], None] | None = None,
    ) -> int:
        """Index every archive with stored manga-extractor data. Returns the number of documents indexed."""
        es_client = client or cls.get_client()
        archive_pks = sorted(cls.archives_with_content(), reverse=True)
        total = 0
        for start in range(0, len(archive_pks), batch_size):
            batch = archive_pks[start : start + batch_size]
            total += cls.index_archives(batch, client=es_client)
            if progress:
                progress(min(start + batch_size, len(archive_pks)), len(archive_pks))
        return total


def has_contextual_info() -> "Q":
    """Filter for archives with stored manga-extractor data.

    Checks only the archive-level rows: every extraction that stores something also stores the archive's
    ``extracted_at`` row (``ArchiveContextualExtractor.MARKER_FIELD``), even without the archive summary. Looking for
    page rows instead means joining every manga-extractor page property (about 20 per extracted page) with the images,
    which gets slower with each extracted page; the archive-level check is one index probe per archive.
    """
    from django.db.models import Exists, OuterRef, Q

    from viewer.models import Archive, ItemProperties

    archive_ct = ContentType.objects.get_for_model(Archive)
    return Q(Exists(ItemProperties.objects.filter(content_type=archive_ct, object_id=OuterRef("pk"), tag=TAG)))
