import importlib
import io
import json
import os
import tempfile
import unittest
import uuid
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.apps import apps as django_apps
from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.contrib.contenttypes.models import ContentType
from django.core.files import File
from django.db import connection
from django.http import QueryDict
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from PIL import Image as PImage

from core.base.config_models import MangaExtractorSettings, MangaExtractorStorageConfig
from viewer.models import Archive, Image, ItemProperties
from viewer.services import ArchiveContextualExtractorService, ArchiveIngestionService
from viewer.services.archive_selection import filter_archives
from viewer.services.content_index import (
    ContentIndexService,
    parse_bubbles,
    parse_jlpt_levels,
)
from viewer.services.content_search import (
    ArchiveGroup,
    ContentQuery,
    ContentSearchResult,
    ContentSearchService,
    PageHit,
    find_spans,
    highlight,
    snippet_lines,
)
from viewer.tests.factories import ArchiveFactory

TAG = "manga-extractor"

BUBBLES = [
    {"x1": 100, "y1": 50, "x2": 300, "y2": 250, "confidence": 0.9, "label": "speech_bubble", "text": "YOU'VEGOT ZEROSELFCONTROL!!"},
    {"x1": 500, "y1": 600, "x2": 700, "y2": 800, "confidence": 0.8, "label": "speech_bubble", "text": "See you tomorrow"},
]


def store_props(obj, props: dict[str, str]) -> None:
    content_type = ContentType.objects.get_for_model(type(obj))
    for name, value in props.items():
        ItemProperties.objects.create(content_type=content_type, object_id=obj.pk, tag=TAG, name=name, value=value)


def make_extracted_archive(title: str = "Extracted archive", pages: int = 2, **archive_fields) -> Archive:
    archive = ArchiveFactory.create(title=title, **archive_fields)
    images = [Image.objects.create(archive=archive, position=n, archive_position=n) for n in range(1, pages + 1)]
    store_props(
        archive,
        {"total_pages": str(pages), "total_words": "120", "estimated_reading_time_minutes": "2.5", "color_pages_count": "1"},
    )
    store_props(
        images[0],
        {
            "color_type": "full_color",
            "is_spread": "false",
            "panel_count": "5",
            "word_count": "12",
            "dialogue_density": "0.11",
            "transcript": "YOU'VEGOT ZEROSELFCONTROL!!\nSee you tomorrow",
            "bubbles": json.dumps(BUBBLES),
            "width": "1000",
            "height": "1500",
            "japanese_metrics.estimated_jlpt_level": "Beginner (N5/N4)",
        },
    )
    if pages > 1:
        store_props(
            images[1],
            {
                "color_type": "monochrome",
                "is_spread": "true",
                "panel_count": "1",
                "word_count": "0",
                "bubble_transcripts": json.dumps([]),
            },
        )
    return archive


class ContentParsingTests(SimpleTestCase):
    def test_jlpt_levels(self):
        self.assertEqual(parse_jlpt_levels("Beginner (N5/N4)"), [5, 4])
        self.assertEqual(parse_jlpt_levels("Intermediate (N3)"), [3])
        self.assertEqual(parse_jlpt_levels(None), [])
        self.assertEqual(parse_jlpt_levels("unknown"), [])

    def test_bubbles_keep_boxes_and_text_and_skip_invalid_entries(self):
        value = json.dumps(BUBBLES + [{"x1": "bad"}, "text", {"x1": 1, "y1": 2, "x2": 3, "y2": 4}])
        self.assertEqual(
            parse_bubbles(value),
            [
                {"box": [100, 50, 300, 250], "text": "YOU'VEGOT ZEROSELFCONTROL!!"},
                {"box": [500, 600, 700, 800], "text": "See you tomorrow"},
                {"box": [1, 2, 3, 4], "text": ""},
            ],
        )
        self.assertEqual(parse_bubbles('[{"x1": 1, "y1": '), [])  # Truncated by max_value_length.
        self.assertEqual(parse_bubbles(""), [])

    def test_matching_ignores_case_and_whitespace(self):
        text = "YOU'VEGOT ZEROSELFCONTROL!!"
        self.assertEqual(find_spans(text, ["self control"]), [(14, 25)])
        self.assertEqual(find_spans("GOT IT", ["gotit"]), [(0, 6)])
        self.assertEqual(find_spans("ちゃんと食べた", ["食べ"]), [(4, 6)])
        self.assertEqual(find_spans(text, []), [])

    def test_highlight_escapes_html(self):
        self.assertEqual(str(highlight("<b>early</b> & late", ["early"])), "&lt;b&gt;<mark>early</mark>&lt;/b&gt; &amp; late")

    def test_snippet_prefers_matching_lines(self):
        lines, truncated = snippet_lines("one\ntwo early\nthree\nfour", ["early"])
        self.assertEqual([str(line) for line in lines], ["two <mark>early</mark>"])
        self.assertTrue(truncated)
        lines, truncated = snippet_lines("one\ntwo", [])
        self.assertEqual([str(line) for line in lines], ["one", "two"])
        self.assertFalse(truncated)

    def test_query_cleaning(self):
        query = ContentQuery.from_params(
            QueryDict("q=hello&color=full_color&color=bogus&jlpt=3&jlpt=9&words_min=5&words_max=x&a_minutes_max=2.5&sort=nope&page=0")
        )
        self.assertEqual(query.colors, ["full_color"])
        self.assertEqual(query.jlpt, [3])
        self.assertEqual(query.ranges, {"words": (5, None), "a_minutes": (None, 2.5)})
        self.assertEqual(query.sort, "relevance")
        self.assertEqual(query.page, 1)
        self.assertTrue(query.has_page_criteria)
        # Relevance needs text: without it, newest first.
        self.assertEqual(ContentQuery.from_params(QueryDict("sort=relevance")).sort, "newest")
        self.assertFalse(ContentQuery.from_params(QueryDict("a_words_min=3")).has_page_criteria)

    def test_highlight_terms(self):
        self.assertEqual(ContentQuery.from_params(QueryDict("q=self control")).highlight_terms(), ["self control", "self", "control"])
        syntax = ContentQuery.from_params(QueryDict('q="next day" -tomorrow eat* (a|b)&match=syntax'))
        self.assertEqual(syntax.highlight_terms(), ["next day", "eat", "ab"])


class ContentDocumentTests(TestCase):
    def test_documents_from_stored_properties(self):
        archive = make_extracted_archive(public=False)
        docs = ContentIndexService.build_documents([archive.pk])[archive.pk]
        self.assertEqual([doc["_id"] for doc in docs], [f"a{archive.pk}"] + [f"p{img.pk}" for img in archive.image_set.order_by("position")])

        archive_doc, first, second = docs
        summary = {"total_pages": 2, "total_words": 120, "estimated_reading_time_minutes": 2.5, "color_pages_count": 1}
        self.assertEqual(archive_doc["kind"], "archive")
        self.assertEqual(archive_doc["archive"], summary)
        self.assertTrue(archive_doc["has_text"])
        self.assertFalse(archive_doc["archive_public"])

        self.assertEqual(first["kind"], "page")
        self.assertEqual(first["position"], 1)
        self.assertEqual(first["archive"], summary)
        self.assertEqual(first["color_type"], "full_color")
        self.assertIs(first["is_spread"], False)
        self.assertEqual(first["panel_count"], 5)
        self.assertEqual(first["dialogue_density"], 0.11)
        self.assertEqual((first["width"], first["height"]), (1000, 1500))
        self.assertEqual(first["jlpt_levels"], [5, 4])
        self.assertEqual(first["bubble_total"], 2)
        self.assertEqual(first["bubbles"][1], {"box": [500, 600, 700, 800], "text": "See you tomorrow"})
        self.assertTrue(first["has_text"])

        self.assertIs(second["is_spread"], True)
        self.assertFalse(second["has_text"])
        self.assertNotIn("transcript", second)

    def test_transcript_falls_back_to_bubble_texts(self):
        archive = ArchiveFactory.create()
        image = Image.objects.create(archive=archive, position=1)
        store_props(image, {"bubble_transcripts": json.dumps(["First", "", "Second"])})
        docs = ContentIndexService.build_documents([archive.pk])[archive.pk]
        self.assertEqual(docs[-1]["transcript"], "First\nSecond")
        # Without an archive summary the archive document is still there, for the Archives view.
        self.assertEqual(docs[0]["archive"], {})

    def test_archive_without_contents_has_no_documents(self):
        archive = ArchiveFactory.create()
        Image.objects.create(archive=archive, position=1)
        self.assertEqual(ContentIndexService.build_documents([archive.pk]), {archive.pk: []})

    def test_archives_with_content_and_manager_filter(self):
        with_summary = make_extracted_archive("With summary")
        # Page results without the summary: extractions store the archive's "extracted_at" row anyway.
        only_pages = ArchiveFactory.create(title="Only pages")
        store_props(Image.objects.create(archive=only_pages, position=1), {"panel_count": "3"})
        store_props(only_pages, {ArchiveContextualExtractorService.MARKER_FIELD: "2026-12-05T00:00:00+00:00"})
        other_tag = ArchiveFactory.create(title="Other data")
        ItemProperties.objects.create(
            content_type=ContentType.objects.get_for_model(Archive), object_id=other_tag.pk, tag="hash-compare", name="x", value="1"
        )
        nothing = ArchiveFactory.create(title="Nothing")

        self.assertEqual(sorted(ContentIndexService.archives_with_content()), sorted([with_summary.pk, only_pages.pk]))
        self.assertEqual(
            sorted(filter_archives({"with-context-info": "1"}).values_list("pk", flat=True)), sorted([with_summary.pk, only_pages.pk])
        )
        self.assertEqual(
            sorted(filter_archives({"no-context-info": "1"}).values_list("pk", flat=True)), sorted([other_tag.pk, nothing.pk])
        )

    def test_marker_backfill_for_archives_with_only_page_results(self):
        migration = importlib.import_module("viewer.migrations.0248_backfill_contextual_info_marker")
        archive_ct = ContentType.objects.get_for_model(Archive)
        only_pages = ArchiveFactory.create(title="Only pages")
        for position in (1, 2):
            store_props(Image.objects.create(archive=only_pages, position=position), {"panel_count": "3"})
        with_summary = make_extracted_archive("With summary")
        self.assertNotIn(only_pages.pk, ContentIndexService.archives_with_content())

        for _ in range(2):
            migration.backfill_marker(django_apps, SimpleNamespace(connection=connection))

        self.assertEqual(sorted(ContentIndexService.archives_with_content()), sorted([only_pages.pk, with_summary.pk]))
        marker = ItemProperties.objects.get(content_type=archive_ct, object_id=only_pages.pk, tag=TAG)
        self.assertEqual((marker.name, marker.value), ("extracted_at", "unknown"))
        self.assertFalse(ItemProperties.objects.filter(object_id=with_summary.pk, content_type=archive_ct, name="extracted_at").exists())

    def test_saving_results_marks_the_archive_and_pruning_keeps_the_mark(self):
        archive = ArchiveFactory.create()
        image = Image.objects.create(archive=archive, position=1)
        archive_ct = ContentType.objects.get_for_model(Archive)
        storage = MangaExtractorStorageConfig()
        job = {"summary": {"total_pages": 1}, "results": [{"image_index": 0, "word_count": 3}]}

        ArchiveContextualExtractorService.save_extraction_results(archive, {0: image}, job, storage)
        names = set(ItemProperties.objects.filter(content_type=archive_ct, object_id=archive.pk).values_list("name", flat=True))
        self.assertEqual(names, {"total_pages", "extracted_at"})

        # Summary off: its fields are pruned, the mark stays because page results were stored.
        storage.store_archive_summary = False
        ArchiveContextualExtractorService.save_extraction_results(archive, {0: image}, job, storage)
        names = set(ItemProperties.objects.filter(content_type=archive_ct, object_id=archive.pk).values_list("name", flat=True))
        self.assertEqual(names, {"extracted_at"})

        # Nothing stored at all: nothing marks the archive.
        storage.store_image_results = False
        ArchiveContextualExtractorService.save_extraction_results(archive, {0: image}, job, storage)
        self.assertFalse(ItemProperties.objects.filter(content_type=archive_ct, object_id=archive.pk).exists())

    def test_manage_archives_has_the_context_info_flags(self):
        extracted = make_extracted_archive("Extracted one")
        ArchiveFactory.create(title="Not extracted")
        user = User.objects.create_user("manager", password="password")
        user.user_permissions.add(Permission.objects.get(codename="manage_archive", content_type__app_label="viewer"))
        self.client.force_login(user)
        with override_settings(COMPRESS_ENABLED=False, COMPRESS_OFFLINE=False):
            response = self.client.get(reverse("viewer:manage-archives"), {"with-context-info": "1"})
        self.assertEqual([a.pk for a in response.context["results"]], [extracted.pk])
        self.assertContains(response, 'name="with-context-info" value="1" autocomplete="off" checked')
        self.assertContains(response, 'name="no-context-info" value="1" autocomplete="off">')


@override_settings(COMPRESS_ENABLED=False, COMPRESS_OFFLINE=False)
class ContentSearchViewTests(TestCase):
    def test_anonymous_users_are_sent_to_login(self):
        response = self.client.get(reverse("viewer:content-search"), {"q": "hello"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(reverse("viewer:login")))

    @override_settings(ES_CONTENT_ENABLED=False)
    def test_disabled_index_explains_how_to_enable_it(self):
        self.client.force_login(User.objects.create_user("reader", password="password"))
        response = self.client.get(reverse("viewer:content-search"), {"q": "hello"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "elasticsearch.enable_content")
        self.assertNotIn("result", response.context)

    @override_settings(ES_CONTENT_ENABLED=False)
    def test_image_data_list_rows_have_anchors_and_bubble_counts(self):
        archive = make_extracted_archive()
        self.client.force_login(User.objects.create_user("reader", password="password"))
        response = self.client.get(reverse("viewer:image-data-list", args=[archive.pk]))
        self.assertContains(response, 'id="img-1"')
        self.assertContains(response, "2 positions")
        self.assertNotContains(response, "Search this archive")


@override_settings(COMPRESS_ENABLED=False, COMPRESS_OFFLINE=False)
class ExtractionIndexingTests(TestCase):
    @patch("viewer.services.content_index.ContentIndexService.index_archive")
    @patch("viewer.services.archive_contextual_extractor.requests.get")
    @patch("viewer.services.archive_contextual_extractor.requests.post")
    def test_extraction_stores_bubbles_and_reindexes_the_archive(self, mock_post, mock_get, mock_index):
        user = User.objects.create_user("ctx", password="password")
        temp_zip = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        with zipfile.ZipFile(temp_zip.name, "w") as zf:
            buf = io.BytesIO()
            PImage.new("RGB", (100, 150)).save(buf, format="JPEG")
            zf.writestr("page_001.jpg", buf.getvalue())
        archive = Archive.objects.create(title="Bubbles", user=user, public=True)
        with open(temp_zip.name, "rb") as f:
            archive.zipped.save("bubbles_test.zip", File(f), save=False)
        ArchiveIngestionService.ingest(archive)
        try:
            mock_post.return_value = MagicMock(json=MagicMock(return_value={"job_id": "j", "status": "processing"}))
            page = {"image_index": 0, "width": 100, "height": 150, "bubbles": BUBBLES, "transcript": "x", "panels": [{"x1": 0}]}
            mock_get.return_value = MagicMock(
                json=MagicMock(return_value={"job_id": "j", "status": "completed", "summary": {}, "results": [page]})
            )
            me_cfg = MangaExtractorSettings()
            me_cfg.enable = True
            me_cfg.poll_interval = 0.01

            self.assertTrue(ArchiveContextualExtractorService.extract_for_archive(archive, settings_override=me_cfg))
            image = archive.image_set.get()
            props = dict(
                ItemProperties.objects.filter(
                    content_type=ContentType.objects.get_for_model(Image), object_id=image.pk, tag=TAG
                ).values_list("name", "value")
            )
            self.assertEqual(json.loads(props["bubbles"]), BUBBLES)
            self.assertEqual((props["width"], props["height"]), ("100", "150"))
            self.assertNotIn("panels", props)
            # No summary fields came back, but the archive is still marked as extracted.
            marker = ItemProperties.objects.get(content_type=ContentType.objects.get_for_model(Archive), object_id=archive.pk)
            self.assertEqual(marker.name, "extracted_at")
            mock_index.assert_called_once_with(archive.pk)
        finally:
            for path in (archive.zipped.path, temp_zip.name):
                if os.path.exists(path):
                    os.remove(path)

    @override_settings(ES_CONTENT_ENABLED=True, ES_CLIENT=MagicMock())
    def test_index_errors_never_raise(self):
        with patch.object(ContentIndexService, "index_archives", side_effect=RuntimeError("down")):
            with self.assertLogs("viewer.services.content_index", level="ERROR"):
                self.assertEqual(ContentIndexService.index_archive(1), 0)


@override_settings(COMPRESS_ENABLED=False, COMPRESS_OFFLINE=False)
class ContentSearchThumbnailTests(TestCase):
    def test_live_thumbnails_are_only_requested_on_demand(self):
        archive = make_extracted_archive()
        stored, live = archive.image_set.order_by("position")
        Image.objects.filter(pk=stored.pk).update(extracted=True, thumbnail="images/thumbs/stored.jpg")
        hits = [
            PageHit(archive.pk, image.pk, image.position, None, {"width": 1000, "height": 1500})
            for image in (stored, live)
        ]
        live_urls = [reverse("viewer:archive-live-image", args=[archive.pk, n]) for n in (1, 2)]
        self.client.force_login(User.objects.create_user("reader", password="password"))

        for params, result_fields in (
            ({"q": "x"}, {"groups": [ArchiveGroup(archive.pk, {}, 2, hits)]}),
            ({"q": "x", "archive": archive.pk}, {"page_hits": hits}),
        ):
            with (
                self.subTest(params=params),
                patch.object(ContentIndexService, "is_enabled", return_value=True),
                patch.object(
                    ContentSearchService,
                    "search",
                    side_effect=lambda query, fields=result_fields: ContentSearchResult(
                        query=query, total_pages=2, **fields
                    ),
                ),
            ):
                response = self.client.get(reverse("viewer:content-search"), params)
                self.assertContains(response, 'images/thumbs/stored.jpg" alt="Page 1"')
                self.assertNotContains(response, live_urls[0])
                self.assertNotContains(response, f'src="{live_urls[1]}"')
                self.assertContains(response, f'data-cs-load-thumb="{live_urls[1]}"', count=1)
                self.assertContains(response, "aspect-ratio: 1000 / 1500;", count=1)


def es_content_available() -> bool:
    if not getattr(settings, "ES_CONTENT_ENABLED", False):
        return False
    client = getattr(settings, "ES_CLIENT", None)
    if not client:
        return False
    try:
        return bool(client.ping())
    except Exception:
        return False


@unittest.skipUnless(es_content_available(), "Elasticsearch content index is not available")
@override_settings(COMPRESS_ENABLED=False, COMPRESS_OFFLINE=False)
class ContentSearchElasticsearchTests(TestCase):
    def setUp(self):
        self.index_name = f"test_content_{uuid.uuid4().hex[:10]}"
        self.settings_override = override_settings(ES_CONTENT_INDEX_NAME=self.index_name)
        self.settings_override.enable()
        self.client_es = ContentIndexService.get_client()
        ContentIndexService.recreate_index()
        self.archive = make_extracted_archive("Searchable archive", public=False)
        self.other = make_extracted_archive("Other archive")
        ContentIndexService.index_archives([self.archive.pk, self.other.pk], refresh=True)

    def tearDown(self):
        self.client_es.indices.delete(index=self.index_name, ignore_unavailable=True)
        self.settings_override.disable()

    def search(self, qs: str):
        return ContentSearchService.search(ContentQuery.from_params(QueryDict(qs)))

    def test_text_search_finds_words_inside_ocr_joined_text(self):
        result = self.search("q=self+control")
        self.assertEqual(result.total_pages, 2)
        self.assertEqual(result.total_archives, 2)
        hit = result.groups[0].hits[0]
        self.assertEqual(hit.position, 1)
        self.assertEqual(hit.matched_bubbles, 1)
        self.assertEqual([b["matched"] for b in hit.bubbles], [True, False])
        self.assertEqual(hit.bubbles[0]["left"], 10.0)
        self.assertEqual(hit.bubbles[0]["top"], round(100 * 50 / 1500, 3))
        self.assertIn("<mark>SELFCONTROL</mark>", str(hit.snippet[0]))
        self.assertEqual(self.search("q=nothing+like+this").total_pages, 0)

    def test_partial_words_need_each_word_in_one_piece(self):
        # Every 2-3 letter piece of "sister" is on this page, but spread over other words.
        scattered = Image.objects.create(archive=self.other, position=3, archive_position=3)
        store_props(scattered, {"transcript": "THIS IS SISKO. LISTEN, MASTER!"})
        joined = Image.objects.create(archive=self.other, position=4, archive_position=4)
        store_props(joined, {"transcript": "I'M YOUR LITTLESISTER"})
        ContentIndexService.index_archives([self.other.pk], refresh=True)

        def positions(qs: str) -> set[int]:
            return {hit.position for group in self.search(qs).groups for hit in group.hits}

        self.assertEqual(positions("q=sister"), {4})
        self.assertEqual(positions("q=little+sister"), {4})
        # "I'm" has no two letters in a row: only the other words have to be pieces of the page.
        self.assertEqual(positions("q=I%27m+sister"), {4})
        self.assertEqual(positions("q=sister+tomorrow"), set())

    def test_syntax_mode(self):
        self.assertEqual(self.search('q="see+you+tomorrow"&match=syntax').total_pages, 2)
        self.assertEqual(self.search("q=see+-tomorrow&match=syntax").total_pages, 0)

    def test_filters_facets_and_archive_scope(self):
        result = self.search("is_spread=&spread=1")
        self.assertEqual(result.total_pages, 2)
        self.assertEqual({hit.position for group in result.groups for hit in group.hits}, {2})
        self.assertEqual(self.search("text=0").total_pages, 2)
        self.assertEqual(self.search("panels_min=2&color=full_color&jlpt=4").total_pages, 2)
        self.assertEqual(self.search("panels_min=6").total_pages, 0)
        self.assertEqual(dict(self.search("q=tomorrow").facets["color_type"]), {"full_color": 2})

        scoped = self.search(f"archive={self.archive.pk}")
        self.assertEqual(scoped.total_pages, 2)
        self.assertEqual([hit.position for hit in scoped.page_hits], [1, 2])
        self.assertEqual(scoped.groups[0].summary["total_words"], 120)

    def test_archives_view_uses_archive_summaries(self):
        result = self.search("view=archives&a_minutes_min=2&sort=oldest")
        self.assertEqual([group.archive_id for group in result.groups], [self.archive.pk, self.other.pk])
        self.assertIsNone(result.groups[0].match_count)
        self.assertEqual(self.search("view=archives&a_words_min=500").total_archives, 0)
        with_text = self.search("view=archives&q=tomorrow")
        self.assertEqual([group.match_count for group in with_text.groups], [1, 1])

    def test_reindex_drops_removed_pages_and_delete_removes_the_archive(self):
        self.archive.image_set.get(position=2).delete()
        ContentIndexService.index_archives([self.archive.pk], refresh=True)
        self.assertEqual(self.search(f"archive={self.archive.pk}").total_pages, 1)

        ContentIndexService.delete_archive(self.archive.pk, refresh=True)
        self.assertEqual(self.search(f"archive={self.archive.pk}").total_pages, 0)
        self.assertEqual(ContentSearchService.index_stats(), {"archives": 1, "pages": 2, "pages_with_text": 1})

    def test_view_renders_page_hits(self):
        self.client.force_login(User.objects.create_user("reader", password="password"))
        response = self.client.get(reverse("viewer:content-search"), {"q": "tomorrow"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Searchable archive")
        self.assertContains(response, "<mark>tomorrow</mark>")
        self.assertContains(response, reverse("viewer:archive-img-view", args=[self.archive.pk, 1]))
        self.assertContains(response, reverse("viewer:image-data-list", args=[self.archive.pk]) + "?page=1#img-1")
        self.assertContains(response, "cs-box is-match")

        landing = self.client.get(reverse("viewer:content-search"))
        self.assertContains(landing, "2 pages with text")
