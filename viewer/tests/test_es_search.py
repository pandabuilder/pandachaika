"""Tests for the faceted Elasticsearch search (``/api/v1/?es-search=`` and ``es-facets=``,
viewer/services/es_search.py), the Explorer page, and the visibility of the title suggestion endpoints."""

import json
import unittest
import uuid
from datetime import datetime, timezone
from typing import Any
from unittest.mock import MagicMock, patch

import elasticsearch
from django.conf import settings as django_settings
from django.contrib.auth.models import User
from django.http import QueryDict
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from viewer.models import Archive, Gallery, Tag
from viewer.services import es_search
from viewer.services.elasticsearch_index import ElasticsearchIndexService
from viewer.views import elasticsearch as es_views

V1 = "/api/v1/"


def es_available() -> bool:
    client = getattr(django_settings, "ES_CLIENT", None)
    if not client:
        return False
    try:
        return bool(client.ping())
    except Exception:
        return False


def parse(index: es_search.SearchIndex, query: str, authenticated: bool = False) -> es_search.SearchRequest:
    return es_search.parse_search_request(index, QueryDict(query), authenticated)


def body_for(index: es_search.SearchIndex, query: str, authenticated: bool = False) -> dict[str, Any]:
    return es_search.build_search_body(parse(index, query, authenticated))


def aggs_for(index: es_search.SearchIndex, query: str, authenticated: bool = False) -> dict[str, Any]:
    return es_search.build_aggs_body(parse(index, query, authenticated))


def agg_filters(body: dict[str, Any]) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """Each aggregation of an aggregations body with the filter it runs under (match_all outside the groups)."""
    found: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for name, value in body["aggs"].items():
        if name.startswith("group_"):
            for inner, aggregation in value["aggs"].items():
                found[inner] = (value["filter"], aggregation)
        else:
            found[name] = ({"match_all": {}}, value)
    return found


def msearch_result(*responses: dict[str, Any]) -> dict[str, Any]:
    return {"responses": list(responses)}


class SearchRequestParsingTests(SimpleTestCase):
    def test_defaults_depend_on_authentication(self) -> None:
        anonymous = parse(es_search.ARCHIVE_INDEX, "")
        self.assertEqual(anonymous.sort, "public_date")
        self.assertEqual(anonymous.order, "desc")
        self.assertEqual((anonymous.page, anonymous.limit), (1, es_search.DEFAULT_LIMIT))
        self.assertEqual(parse(es_search.ARCHIVE_INDEX, "", authenticated=True).sort, "create_date")
        self.assertEqual(parse(es_search.GALLERY_INDEX, "").sort, "posted_date")

    def test_tags_split_on_commas_and_minus_excludes(self) -> None:
        request = parse(es_search.ARCHIVE_INDEX, "tag=artist:a,-language:english&tag=female:b&tag=artist:a&tag=-")
        self.assertEqual(request.tags, ["artist:a", "female:b"])
        self.assertEqual(request.exclude_tags, ["language:english"])

    def test_facet_values_are_repeated_parameters(self) -> None:
        request = parse(es_search.GALLERY_INDEX, "category=Manga&category=Doujinshi&provider=-panda&expunged=false")
        self.assertEqual(request.facets["category"], (["Manga", "Doujinshi"], []))
        self.assertEqual(request.facets["provider"], ([], ["panda"]))
        self.assertEqual(request.facets["expunged"], (["false"], []))

    def test_auth_only_parameters_are_ignored_for_anonymous_callers(self) -> None:
        request = parse(es_search.ARCHIVE_INDEX, "public=false&created_from=2020-01-01")
        self.assertNotIn("public", request.facets)
        self.assertNotIn("created", request.ranges)
        with self.assertRaises(es_search.SearchParamError):
            parse(es_search.ARCHIVE_INDEX, "sort=create_date")

        request = parse(es_search.ARCHIVE_INDEX, "public=false&created_from=2020-01-01&sort=create_date", True)
        self.assertEqual(request.facets["public"], (["false"], []))
        self.assertEqual(request.ranges["created"], ("2020-01-01", None))

    def test_fields_of_the_other_index_are_ignored(self) -> None:
        request = parse(es_search.ARCHIVE_INDEX, "provider=panda&rating_from=3")
        self.assertEqual(request.facets, {})
        self.assertEqual(request.ranges, {})

    def test_invalid_values_raise(self) -> None:
        for query, param in (
            ("sort=title", "sort"),
            ("order=up", "order"),
            ("page=abc", "page"),
            ("size_from=big", "size_from"),
            ("size_from=nan", "size_from"),
            ("posted_to=yesterday", "posted_to"),
            ("expunged=maybe", "expunged"),
            ("q=" + "x" * (es_search.MAX_QUERY_LENGTH + 1), "q"),
            ("tag=" + ",".join(f"t{i}" for i in range(es_search.MAX_TAGS + 1)), "tag"),
            ("facet_size=many", "facet_size"),
            ("facets=uploader,secret", "facets"),
            # Auth-only facets can't be asked for anonymously.
            ("facets=public", "facets"),
        ):
            with self.subTest(query=query[:40]):
                index = es_search.GALLERY_INDEX
                with self.assertRaises(es_search.SearchParamError) as ctx:
                    parse(index, query)
                self.assertEqual(ctx.exception.param, param)

    def test_numbers_are_clamped(self) -> None:
        request = parse(es_search.ARCHIVE_INDEX, "page=0&limit=1000&tag_facet_size=9999&facet_size=0")
        self.assertEqual(request.page, 1)
        self.assertEqual(request.limit, es_search.MAX_LIMIT)
        self.assertEqual(request.tag_facet_size, es_search.MAX_TAG_FACET_SIZE)
        self.assertEqual(request.facet_size, 1)

    def test_facets_limits_the_counted_facets(self) -> None:
        self.assertIsNone(parse(es_search.GALLERY_INDEX, "").only_facets)
        request = parse(es_search.GALLERY_INDEX, "facets=uploader,tags&facets=uploader")
        self.assertEqual(request.only_facets, ("uploader", "tags"))
        self.assertEqual(parse(es_search.GALLERY_INDEX, "facets=public", authenticated=True).only_facets, ("public",))


class SearchBodyTests(SimpleTestCase):
    def test_anonymous_visibility_filter_is_in_the_query_so_aggregations_respect_it(self) -> None:
        body = body_for(es_search.ARCHIVE_INDEX, "category=Manga")
        self.assertIn({"term": {"public": True}}, body["query"]["bool"]["filter"])
        self.assertEqual(aggs_for(es_search.ARCHIVE_INDEX, "category=Manga")["query"], body["query"])
        self.assertNotIn("public", json.dumps(body["post_filter"]))
        self.assertNotIn("public", body["_source"])
        self.assertNotIn("create_date", body["_source"])

        auth_body = body_for(es_search.ARCHIVE_INDEX, "", authenticated=True)
        self.assertNotIn("filter", auth_body["query"]["bool"])
        self.assertIn("public", auth_body["_source"])
        self.assertIn("create_date", auth_body["_source"])

    def test_text_query_uses_simple_query_string_on_fixed_fields(self) -> None:
        body = body_for(es_search.GALLERY_INDEX, "q=reason:secret OR title:x")
        text_query = body["query"]["bool"]["must"][0]["simple_query_string"]
        self.assertEqual(text_query["query"], "reason:secret OR title:x")
        self.assertEqual(text_query["fields"], list(es_search.TEXT_FIELDS))
        self.assertTrue(text_query["lenient"])

    def test_tags_filter_the_query_and_selections_go_to_post_filter(self) -> None:
        body = body_for(es_search.ARCHIVE_INDEX, "tag=artist:a&tag=-language:x&category=Manga&size_from=10")
        query_bool = body["query"]["bool"]
        self.assertIn({"term": {"tags.full": "artist:a"}}, query_bool["filter"])
        self.assertEqual(query_bool["must_not"], [{"terms": {"tags.full": ["language:x"]}}])
        post_filter = body["post_filter"]["bool"]["filter"]
        self.assertIn({"bool": {"filter": [{"terms": {"category": ["Manga"]}}]}}, post_filter)
        self.assertIn({"range": {"size": {"gte": 10}}}, post_filter)

    def test_the_hits_body_has_no_aggregations(self) -> None:
        body = body_for(es_search.ARCHIVE_INDEX, "category=Manga")
        self.assertNotIn("aggs", body)
        self.assertEqual(body["size"], es_search.DEFAULT_LIMIT)
        aggs_body = aggs_for(es_search.ARCHIVE_INDEX, "category=Manga")
        # Without hits, so Elasticsearch caches it; the selections are in the aggregations, not in a post_filter.
        self.assertEqual(aggs_body["size"], 0)
        self.assertNotIn("post_filter", aggs_body)
        self.assertNotIn("sort", aggs_body)

    def test_each_facet_aggregation_skips_its_own_selection(self) -> None:
        aggs = agg_filters(aggs_for(es_search.ARCHIVE_INDEX, "category=Manga&reason=-spam&size_to=100"))
        category_filter = json.dumps(aggs["facet_category"][0])
        self.assertNotIn("Manga", category_filter)
        self.assertIn("spam", category_filter)
        self.assertIn('"size"', category_filter)
        reason_filter = json.dumps(aggs["facet_reason"][0])
        self.assertIn("Manga", reason_filter)
        self.assertNotIn("spam", reason_filter)
        size_filter = json.dumps(aggs["range_size"][0])
        self.assertIn("Manga", size_filter)
        self.assertNotIn('"lte"', size_filter)
        # Tags and totals apply every selection.
        for key in ("facet_tags", "totals_size"):
            self.assertIn("Manga", json.dumps(aggs[key][0]))
            self.assertIn("spam", json.dumps(aggs[key][0]))
            self.assertIn('"lte"', json.dumps(aggs[key][0]))
        self.assertEqual(aggs["facet_reason"][1]["terms"]["exclude"], [""])
        self.assertNotIn("facet_public", aggs)
        self.assertNotIn("range_created", aggs)

    def test_aggregations_with_the_same_filter_share_it(self) -> None:
        body = aggs_for(es_search.GALLERY_INDEX, "")
        # Without selections, nothing to filter: every aggregation runs on the query alone.
        self.assertFalse([name for name in body["aggs"] if name.startswith("group_")])
        # The totals are the sums of the size and image count range bounds.
        self.assertNotIn("totals_size", body["aggs"])
        self.assertNotIn("totals_image_count", body["aggs"])
        self.assertEqual(body["aggs"]["range_size"], {"stats": {"field": "size"}})

        body = aggs_for(es_search.GALLERY_INDEX, "category=Manga&size_from=10")
        groups = {name: value for name, value in body["aggs"].items() if name.startswith("group_")}
        # Every selection (tags, totals, unselected facets and ranges), all but category's, all but size's.
        self.assertEqual(len(groups), 3)
        self.assertEqual(set(body["aggs"]), set(groups))
        aggs = agg_filters(body)
        self.assertEqual(aggs["facet_tags"][0], aggs["facet_provider"][0])
        self.assertEqual(aggs["facet_tags"][0], aggs["range_rating"][0])
        # The size bounds don't apply size_from, the size total does.
        self.assertIn("totals_size", aggs)
        self.assertNotIn("totals_image_count", aggs)

    def test_only_some_facets(self) -> None:
        aggs = agg_filters(aggs_for(es_search.GALLERY_INDEX, "facets=uploader&facet_size=50&category=Manga"))
        self.assertEqual(set(aggs), {"facet_uploader"})
        self.assertEqual(aggs["facet_uploader"][1]["terms"]["size"], 50)
        self.assertIn("Manga", json.dumps(aggs["facet_uploader"][0]))
        aggs = agg_filters(aggs_for(es_search.GALLERY_INDEX, "facets=tags&tag_facet_size=200"))
        self.assertEqual(set(aggs), {"facet_tags"})
        self.assertEqual(aggs["facet_tags"][1]["terms"]["size"], 200)

    def test_facet_sizes(self) -> None:
        aggs = agg_filters(aggs_for(es_search.GALLERY_INDEX, ""))
        self.assertEqual(aggs["facet_reason"][1]["terms"]["size"], es_search.DEFAULT_FACET_SIZE)
        self.assertEqual(aggs["facet_tags"][1]["terms"]["size"], es_search.DEFAULT_TAG_FACET_SIZE)
        self.assertEqual(aggs["facet_expunged"][1]["terms"]["size"], 2)
        aggs = agg_filters(aggs_for(es_search.GALLERY_INDEX, "facet_size=1&tag_facet_size=0"))
        self.assertEqual(aggs["facet_expunged"][1]["terms"]["size"], 2)
        self.assertNotIn("facet_tags", aggs)

    def test_boolean_facets_and_exclusions(self) -> None:
        body = body_for(es_search.GALLERY_INDEX, "expunged=false&public=-false", authenticated=True)
        post_filter = body["post_filter"]["bool"]["filter"]
        self.assertIn({"bool": {"filter": [{"terms": {"expunged": [False]}}]}}, post_filter)
        self.assertIn({"bool": {"must_not": [{"terms": {"public": [False]}}]}}, post_filter)

    def test_day_ranges_cover_the_whole_last_day(self) -> None:
        body = body_for(es_search.ARCHIVE_INDEX, "posted_from=2020-01-01&posted_to=2020-12-31")
        self.assertEqual(
            body["post_filter"], {"range": {"original_date": {"gte": "2020-01-01", "lte": "2020-12-31||/d"}}}
        )

    def test_sort_and_relevance_fallback(self) -> None:
        body = body_for(es_search.GALLERY_INDEX, "sort=size&order=asc")
        self.assertEqual(body["sort"], [{"size": {"order": "asc", "missing": "_last"}}])
        body = body_for(es_search.GALLERY_INDEX, "sort=relevance")
        self.assertEqual(body["sort"][0], {"_score": {"order": "desc"}})
        self.assertEqual(body["sort"][1], {"posted_date": {"order": "desc", "missing": "_last"}})
        body = body_for(es_search.GALLERY_INDEX, "sort=relevance&q=x")
        self.assertEqual(len(body["sort"]), 1)

    @override_settings(MAX_RESULT_WINDOW=100)
    def test_pages_stop_at_the_result_window(self) -> None:
        body = body_for(es_search.ARCHIVE_INDEX, "page=50&limit=24")
        self.assertEqual((body["from"], body["size"]), (76, 24))

    def test_tag_filter_becomes_an_escaped_case_insensitive_pattern(self) -> None:
        aggs = agg_filters(aggs_for(es_search.ARCHIVE_INDEX, "tag_filter=Big.Ta g("))
        include = aggs["facet_tags"][1]["terms"]["include"]
        self.assertEqual(include, ".*[bB][iI][gG]\\.[tT][aA] [gG]\\(.*")


class SearchResponseFormatTests(SimpleTestCase):
    def test_hits_facets_ranges_and_selected_values_without_matches(self) -> None:
        request = parse(es_search.ARCHIVE_INDEX, "category=Manga&category=Gone&tag=artist:a&size_from=5")
        body = es_search.build_search_body(request)
        raw = {
            "took": 3,
            "hits": {
                "total": {"value": 30, "relation": "eq"},
                "hits": [{"_id": "7", "_source": {"title": "T", "public": False, "size": 10}}],
            },
        }
        aggs_raw = {
            "aggregations": {
                "group_0": {
                    "doc_count": 30,
                    "facet_category": {"buckets": [{"key": "Manga", "doc_count": 4}], "sum_other_doc_count": 0},
                    "range_size": {"min": 1.0, "max": 99.0, "sum": 500.0},
                },
                "group_1": {
                    "doc_count": 12,
                    "facet_source_type": {"buckets": [], "sum_other_doc_count": 0},
                    "facet_reason": {"buckets": [], "sum_other_doc_count": 0},
                    "facet_tags": {"buckets": [{"key": "artist:a", "doc_count": 30}], "sum_other_doc_count": 8},
                    "range_image_count": {"min": None, "max": None, "sum": 56.0},
                    "range_posted": {"min": 0, "min_as_string": "2001-01-01T00:00:00.000Z", "max": 1},
                    "range_published": {},
                    "totals_size": {"value": 1234.0},
                },
            },
        }
        response = es_search.format_search_response(request, body, raw, aggs_raw)
        self.assertEqual(response["total"], 30)
        self.assertEqual(response["num_pages"], 2)
        self.assertEqual(response["hits"][0]["id"], 7)
        self.assertEqual(response["hits"][0]["url"], reverse("viewer:archive", args=[7]))
        self.assertNotIn("public", response["hits"][0])
        self.assertEqual(
            response["facets"]["category"],
            [
                {"value": "Manga", "count": 4, "selected": True, "excluded": False},
                {"value": "Gone", "count": 0, "selected": True, "excluded": False},
            ],
        )
        self.assertTrue(response["facets"]["tags"][0]["selected"])
        self.assertEqual(response["ranges"]["size"], {"min": 1, "max": 99, "from": 5, "to": None})
        self.assertEqual(response["ranges"]["posted"]["min"], "2001-01-01T00:00:00.000Z")
        # size_from is selected: the size total is its own sum, the image count total comes from the bounds.
        self.assertEqual(response["totals"], {"size": 1234, "image_count": 56})
        self.assertEqual(response["facets_more"], {"category": False, "source_type": False, "reason": False, "tags": True})

    def test_only_some_facets_answer_without_ranges_and_totals(self) -> None:
        request = parse(es_search.GALLERY_INDEX, "facets=uploader")
        raw = {"aggregations": {"facet_uploader": {"buckets": [{"key": "u", "doc_count": 2}], "sum_other_doc_count": 5}}}
        response = es_search.format_aggregations(request, raw)
        self.assertEqual(response, {
            "facets": {"uploader": [{"value": "u", "count": 2, "selected": False, "excluded": False}]},
            "facets_more": {"uploader": True},
        })

    def test_page_past_the_end_answers_with_the_last_page(self) -> None:
        client = MagicMock()
        client.msearch.return_value = msearch_result(
            {"took": 1, "hits": {"total": {"value": 30}, "hits": []}}, {"took": 1, "aggregations": {}}
        )
        client.search.return_value = {"took": 1, "hits": {"total": {"value": 30}, "hits": [{"_id": "1", "_source": {}}]}}
        response = es_search.execute_search(client, parse(es_search.ARCHIVE_INDEX, "page=9&limit=24"))
        self.assertEqual(response["page"], 2)
        self.assertEqual(len(response["hits"]), 1)
        self.assertIn("facets", response)
        second_call = client.search.call_args.kwargs
        self.assertEqual(second_call["from_"], 24)
        self.assertNotIn("aggs", second_call)

    def test_hits_and_aggregations_go_in_one_msearch(self) -> None:
        client = MagicMock()
        client.msearch.return_value = msearch_result(
            {"took": 4, "hits": {"total": {"value": 1}, "hits": [{"_id": "1", "_source": {}}]}},
            {"took": 900, "aggregations": {"facet_category": {"buckets": [{"key": "Manga", "doc_count": 1}]}}},
        )
        response = es_search.execute_search(client, parse(es_search.ARCHIVE_INDEX, ""))
        client.search.assert_not_called()
        searches = client.msearch.call_args.kwargs["searches"]
        self.assertEqual(len(searches), 4)
        self.assertEqual(searches[0], {})
        self.assertEqual(searches[2], {"request_cache": True})
        self.assertEqual(searches[3]["size"], 0)
        self.assertEqual(response["took"], 4)
        self.assertEqual(response["facets"]["category"][0]["value"], "Manga")

    def test_aggregations_can_be_skipped(self) -> None:
        client = MagicMock()
        client.search.return_value = {"took": 1, "hits": {"total": {"value": 0}, "hits": []}}
        response = es_search.execute_search(client, parse(es_search.ARCHIVE_INDEX, "aggs=0"))
        client.msearch.assert_not_called()
        self.assertNotIn("aggs", client.search.call_args.kwargs)
        self.assertNotIn("facets", response)

    def test_facets_alone_are_a_cached_request_without_hits(self) -> None:
        client = MagicMock()
        client.search.return_value = {"took": 7, "aggregations": {}}
        response = es_search.execute_facets(client, parse(es_search.ARCHIVE_INDEX, "page=3"))
        kwargs = client.search.call_args.kwargs
        self.assertEqual(kwargs["size"], 0)
        self.assertTrue(kwargs["request_cache"])
        self.assertNotIn("from_", kwargs)
        self.assertEqual(response["took"], 7)
        self.assertNotIn("hits", response)
        self.assertEqual(set(response["ranges"]), {"size", "image_count", "posted", "published"})


class HistogramTests(SimpleTestCase):
    def parse(self, query: str, authenticated: bool = False) -> es_search.HistogramRequest:
        return es_search.parse_histogram_request(es_search.ARCHIVE_INDEX, QueryDict(query), authenticated)

    def test_parameters(self) -> None:
        request = self.parse("")
        self.assertEqual((request.field.name, request.interval, request.stack_field), ("posted", "year", ""))
        request = self.parse("field=published&interval=month&stack=tags&stack_filter=art&stack_size=99")
        self.assertEqual(request.field.field, "public_date")
        self.assertTrue(request.stack_multi_valued)
        self.assertEqual((request.stack_field, request.stack_size), ("tags.full", es_search.MAX_STACK_SIZE))
        self.assertEqual(self.parse("stack=public", authenticated=True).stack_field, "public")
        for query, param in (
            ("field=size", "field"),
            ("field=created", "field"),  # anonymous
            ("interval=hour", "interval"),
            ("stack=title", "stack"),
            ("stack=public", "stack"),  # anonymous
        ):
            with self.subTest(query=query):
                with self.assertRaises(es_search.SearchParamError) as ctx:
                    self.parse(query)
                self.assertEqual(ctx.exception.param, param)

    def test_every_selection_and_the_visibility_filter_limit_the_counts(self) -> None:
        request = self.parse("category=Manga&posted_from=2020-01-01&tag=a:b&stack=reason&stack_filter=wan")
        body = es_search.build_histogram_overview_body(request)
        query = json.dumps(body["query"])
        for expected in ('"public": true', "Manga", "2020-01-01", "a:b"):
            self.assertIn(expected, query)
        self.assertNotIn("post_filter", body)
        self.assertEqual(body["aggs"]["stacks"]["terms"]["include"], ".*[wW][aA][nN].*")
        self.assertEqual(body["aggs"]["stacks"]["terms"]["exclude"], [""])
        histogram = es_search.build_histogram_body(request, ["wanted"])["aggs"]["histogram"]
        self.assertEqual(histogram["date_histogram"]["calendar_interval"], "year")
        self.assertEqual(histogram["aggs"]["stacks"]["terms"]["include"], ["wanted"])

    def test_bucket_estimates(self) -> None:
        start, end = datetime(2019, 12, 31, tzinfo=timezone.utc), datetime(2021, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(es_search.estimate_buckets("year", start, end), 3)
        self.assertEqual(es_search.estimate_buckets("month", start, end), 14)
        self.assertEqual(es_search.estimate_buckets("day", start, end), 368)

    def test_response_and_too_many_bars(self) -> None:
        client = MagicMock()
        overview = {
            "hits": {"total": {"value": 5}},
            "aggregations": {
                "bounds": {"count": 5, "min": 1577836800000, "max": 1609459200000},
                "stacks": {"buckets": [{"key": "Manga", "doc_count": 3}, {"key": "Artbook", "doc_count": 1}]},
            },
        }
        histogram = {
            "aggregations": {
                "histogram": {
                    "buckets": [
                        {"key_as_string": "2020-01-01", "doc_count": 4, "stacks": {"buckets": [{"key": "Manga", "doc_count": 3}]}},
                        {"key_as_string": "2021-01-01", "doc_count": 1, "stacks": {"buckets": []}},
                    ]
                }
            }
        }
        client.search.side_effect = [overview, histogram]
        result = es_search.execute_histogram(client, self.parse("stack=category"))
        self.assertEqual(result["stacks"], [{"value": "Manga", "count": 3}, {"value": "Artbook", "count": 1}])
        self.assertEqual(
            result["buckets"],
            [{"key": "2020-01-01", "count": 4, "stacks": [3, 0], "other": 1}, {"key": "2021-01-01", "count": 1, "stacks": [0, 0], "other": 1}],
        )

        wide = {"hits": {"total": {"value": 5}}, "aggregations": {"bounds": {"count": 5, "min": 946684800000, "max": 1609459200000}}}
        client.search.side_effect = [wide]
        with self.assertRaises(es_search.SearchParamError) as ctx:
            es_search.execute_histogram(client, self.parse("interval=day"))
        self.assertEqual(ctx.exception.param, "interval")

        client.search.side_effect = [{"hits": {"total": {"value": 0}}, "aggregations": {"bounds": {"count": 0}}}]
        self.assertEqual(es_search.execute_histogram(client, self.parse(""))["buckets"], [])


class EsSearchCommandTests(TestCase):
    user: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = User.objects.create_user(username="es_search_user", password="password123")

    def test_unknown_index_and_bad_parameters_are_400(self) -> None:
        with override_settings(ES_ENABLED=True, ES_CLIENT=MagicMock()):
            response = self.client.get(V1, {"es-search": "wanted"})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["error"]["code"], "invalid_parameter")
            response = self.client.get(V1, {"es-search": "archive", "sort": "create_date"})
            self.assertEqual(response.status_code, 400)
            self.assertIn("sort", response.json()["error"]["message"])

    def test_disabled_search_is_503(self) -> None:
        with override_settings(ES_ENABLED=False):
            response = self.client.get(V1, {"es-search": "archive"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "search_unavailable")

    def test_elasticsearch_errors_are_reported_in_the_envelope(self) -> None:
        client = MagicMock()
        client.search.side_effect = elasticsearch.ConnectionError("down")
        client.msearch.side_effect = elasticsearch.ConnectionError("down")
        with override_settings(ES_ENABLED=True, ES_CLIENT=client):
            for params in ({"es-search": "gallery"}, {"es-search": "gallery", "aggs": "0"}, {"es-facets": "gallery"}):
                response = self.client.get(V1, params)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["error"]["code"], "search_unavailable")
            # An error in one of the msearch answers is raised like the error of a search.
            client.msearch.side_effect = None
            client.msearch.return_value = msearch_result(
                {"took": 1, "hits": {"total": {"value": 0}, "hits": []}},
                {"error": {"type": "search_phase_execution_exception"}, "status": 400},
            )
            response = self.client.get(V1, {"es-search": "gallery"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "bad_request")

    def test_a_missing_index_is_a_404_and_not_a_server_error(self) -> None:
        # An instance that only uses galleries never creates the archive index: the admins must not get an error
        # mail each time someone opens the Explorer on archives.
        client = MagicMock()
        client.search.side_effect = elasticsearch.NotFoundError(
            "index_not_found_exception", meta=MagicMock(status=404), body={}
        )
        missing = {"error": {"type": "index_not_found_exception"}, "status": 404}
        client.msearch.return_value = msearch_result(missing, missing)
        with override_settings(ES_ENABLED=True, ES_CLIENT=client), self.assertLogs("django.request") as logs:
            response = self.client.get(V1, {"es-search": "archive"})
            facets = self.client.get(V1, {"es-facets": "archive"})
            histogram = self.client.get(V1, {"es-histogram": "archive", "field": "posted"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "index_not_found")
        self.assertIn("archive", response.json()["error"]["message"])
        self.assertEqual(facets.status_code, 404)
        self.assertEqual(histogram.status_code, 404)
        self.assertEqual({r.levelname for r in logs.records}, {"WARNING"})

    def test_the_caller_decides_the_visibility_filter(self) -> None:
        client = MagicMock()
        client.search.return_value = {"took": 1, "hits": {"total": {"value": 0}, "hits": []}}
        with override_settings(ES_ENABLED=True, ES_CLIENT=client):
            response = self.client.get(V1, {"es-search": "archive", "public": "false", "aggs": "0"})
            self.assertEqual(response.status_code, 200)
            anonymous_query = client.search.call_args.kwargs["query"]
            self.client.force_login(self.user)
            response = self.client.get(V1, {"es-search": "archive", "public": "false", "aggs": "0"})
            self.assertEqual(response.status_code, 200)
            auth_kwargs = client.search.call_args.kwargs
        self.assertIn({"term": {"public": True}}, anonymous_query["bool"]["filter"])
        self.assertNotIn("filter", auth_kwargs["query"]["bool"])
        self.assertEqual(auth_kwargs["post_filter"], {"bool": {"filter": [{"terms": {"public": [False]}}]}})
        body = response.json()
        self.assertTrue(body["authenticated"])
        self.assertIn("public", [f["name"] for f in body["schema"]["facets"]])

    def test_explorer_page_offers_the_existing_indexes(self) -> None:
        client = MagicMock()
        client.indices.exists.side_effect = lambda index: index == django_settings.ES_GALLERY_INDEX_NAME
        with override_settings(ES_ENABLED=True), patch.object(es_views, "es_client", client):
            response = self.client.get(reverse("viewer:explorer"))
            self.assertContains(response, 'data-indexes="gallery"')
            # When Elasticsearch can't tell, the app offers both and the search reports the problem.
            client.indices.exists.side_effect = elasticsearch.ConnectionError("down")
            response = self.client.get(reverse("viewer:explorer"))
            self.assertContains(response, 'data-indexes="archive gallery"')

    def test_explorer_page(self) -> None:
        with override_settings(ES_ENABLED=False):
            response = self.client.get(reverse("viewer:explorer"))
        self.assertContains(response, "Elasticsearch is disabled")
        # The chaika-apps bundles read the instance root from it, to call their own instance's API when it runs
        # under a URL prefix (viewer_main_url).
        self.assertContains(response, f'<meta name="panda-backup-root" content="{reverse("viewer:main-page")}">', html=False)

    def test_constellation_page(self) -> None:
        client = MagicMock()
        client.indices.exists.side_effect = lambda index: index == django_settings.ES_GALLERY_INDEX_NAME
        with override_settings(ES_ENABLED=True), patch.object(es_views, "es_client", client):
            response = self.client.get(reverse("viewer:constellation"))
        self.assertContains(response, 'data-indexes="gallery"')
        self.assertContains(response, "/static/constellation/", html=False)
        with override_settings(ES_ENABLED=False):
            response = self.client.get(reverse("viewer:constellation"))
        self.assertContains(response, "Elasticsearch is disabled")


@unittest.skipUnless(es_available(), "Elasticsearch is not available")
class EsSearchLiveTests(TestCase):
    """Against a real cluster: non-public documents in the index stay hidden from anonymous callers."""

    archive_index: str
    gallery_index: str

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        suffix = uuid.uuid4().hex[:8]
        cls.archive_index = f"test_es_search_archive_{suffix}"
        cls.gallery_index = f"test_es_search_gallery_{suffix}"

    @classmethod
    def tearDownClass(cls) -> None:
        client = django_settings.ES_CLIENT
        assert client is not None
        for name in (cls.archive_index, cls.gallery_index):
            client.indices.delete(index=name, ignore_unavailable=True)
        super().tearDownClass()

    def setUp(self) -> None:
        self.client_es = django_settings.ES_CLIENT
        self.user = User.objects.create_user(username="es_live_user", password="password123")
        artist = Tag.objects.create(scope="artist", name="hidden-artist")
        shared = Tag.objects.create(scope="language", name="english")
        other = Tag.objects.create(scope="artist", name="known-artist")

        def make(title: str, public: bool, tags: list[Tag], size: int, category: str, posted: datetime) -> Archive:
            gallery = Gallery.objects.create(
                title=title, gid=title, provider="panda", category=category, posted=posted, public=public
            )
            gallery.tags.set(tags)
            archive = Archive.objects.create(
                title=title, gallery=gallery, user=self.user, filesize=size, filecount=size // 10, public=public
            )
            if public:
                archive.public_date = posted
                archive.save()
            archive.tags.set(tags)
            return archive

        self.public_a = make("Sunny Beach Story", True, [shared, other], 100, "Manga", datetime(2020, 5, 1, tzinfo=timezone.utc))
        self.public_b = make("Rainy Day Story", True, [shared], 300, "Doujinshi", datetime(2021, 5, 1, tzinfo=timezone.utc))
        self.private = make("Secret Hidden Story", False, [shared, artist], 999, "Artbook", datetime(2022, 5, 1, tzinfo=timezone.utc))

        for model, name, objects in (
            (Archive, self.archive_index, Archive.objects.all()),
            (Gallery, self.gallery_index, Gallery.objects.all()),
        ):
            ElasticsearchIndexService.recreate_index(name, ElasticsearchIndexService.get_mapping(model), client=self.client_es)
            actions = []
            for obj in objects.prefetch_related("tags"):
                action = ElasticsearchIndexService.to_bulk_action(obj)
                action["_index"] = name
                actions.append(action)
            ElasticsearchIndexService.bulk_actions(actions, client=self.client_es, refresh=True)

        overrides = override_settings(
            ES_ENABLED=True, ES_INDEX_NAME=self.archive_index, ES_GALLERY_INDEX_NAME=self.gallery_index
        )
        overrides.enable()
        self.addCleanup(overrides.disable)
        index_patch = patch.object(es_views, "es_index_name", self.archive_index)
        index_patch.start()
        self.addCleanup(index_patch.stop)

    def search(self, client: Client, **params: Any) -> dict[str, Any]:
        response = client.get(V1, {"es-search": "archive", **params})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def facets(self, client: Client, **params: Any) -> dict[str, Any]:
        response = client.get(V1, {"es-facets": "archive", **params})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_anonymous_callers_never_see_non_public_documents(self) -> None:
        anonymous = Client()
        result = self.search(anonymous, limit=50)
        self.assertEqual({h["id"] for h in result["hits"]}, {self.public_a.pk, self.public_b.pk})
        self.assertEqual(result["total"], 2)
        # Not in the counts, the tags or the range bounds either.
        tag_values = {t["value"] for t in result["facets"]["tags"]}
        self.assertNotIn("artist:hidden-artist", tag_values)
        self.assertIn("artist:known-artist", tag_values)
        self.assertNotIn("Artbook", {v["value"] for v in result["facets"]["category"]})
        self.assertEqual(result["ranges"]["size"]["max"], 300)
        # Asking for it doesn't help.
        self.assertEqual(self.search(anonymous, q="Secret")["total"], 0)
        self.assertEqual(self.search(anonymous, tag="artist:hidden-artist")["total"], 0)
        self.assertEqual(self.search(anonymous, public="false")["total"], 2)

        result = self.search(Client(), **{"es-search": "gallery"})
        self.assertEqual(result["total"], 2)

    def test_authenticated_callers_see_everything_and_can_filter_on_public(self) -> None:
        client = Client()
        client.force_login(self.user)
        result = self.search(client)
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["sort"], "create_date")
        result = self.search(client, sort="size")
        self.assertEqual(result["hits"][0]["id"], self.private.pk)
        self.assertFalse(result["hits"][0]["public"])
        self.assertEqual(self.search(client, public="false")["total"], 1)
        public_facet = {v["value"]: v["count"] for v in self.search(client, public="false")["facets"]["public"]}
        self.assertEqual(public_facet, {"true": 2, "false": 1})

    def test_facets_text_ranges_and_sorting(self) -> None:
        anonymous = Client()
        result = self.search(anonymous, category="Manga")
        self.assertEqual([h["id"] for h in result["hits"]], [self.public_a.pk])
        # The category facet still lists the other category, the totals follow the selection.
        self.assertEqual({v["value"]: v["count"] for v in result["facets"]["category"]}, {"Manga": 1, "Doujinshi": 1})
        self.assertEqual(result["totals"]["size"], 100)
        self.assertEqual(self.search(anonymous, category="-Manga")["hits"][0]["id"], self.public_b.pk)
        self.assertEqual(self.search(anonymous, q="sunny")["hits"][0]["id"], self.public_a.pk)
        self.assertEqual(self.search(anonymous, q="story", sort="size", order="asc")["hits"][0]["id"], self.public_a.pk)
        self.assertEqual(self.search(anonymous, size_from=200)["total"], 1)
        self.assertEqual(self.search(anonymous, posted_to="2020-05-01")["total"], 1)
        self.assertEqual(self.search(anonymous, tag="-artist:known-artist")["total"], 1)
        tags = self.search(anonymous, tag_filter="KNOWN")["facets"]["tags"]
        self.assertEqual([t["value"] for t in tags], ["artist:known-artist"])
        # Query syntax that would target another field is just text.
        self.assertEqual(self.search(anonymous, q="public:false")["total"], 0)

    def test_facets_alone_match_the_facets_of_the_search(self) -> None:
        anonymous = Client()
        for params in ({}, {"category": "Manga"}, {"size_from": "200"}, {"category": "Manga", "size_from": "50"}):
            with self.subTest(params=params):
                search = self.search(anonymous, **params)
                facets = self.facets(anonymous, **params)
                for key in ("facets", "facets_more", "ranges", "totals", "schema"):
                    self.assertEqual(facets[key], search[key], key)
                self.assertNotIn("hits", facets)
        self.assertEqual(self.facets(anonymous)["totals"], {"size": 400, "image_count": 40})
        # One value per facet, then more of one facet only.
        first = self.facets(anonymous, facet_size=1, tag_facet_size=1)
        self.assertEqual(len(first["facets"]["category"]), 1)
        self.assertTrue(first["facets_more"]["category"])
        self.assertEqual(len(first["facets"]["tags"]), 1)
        self.assertTrue(first["facets_more"]["tags"])
        more = self.facets(anonymous, facets="category", facet_size=20)
        self.assertEqual(set(more["facets"]), {"category"})
        self.assertEqual(len(more["facets"]["category"]), 2)
        self.assertFalse(more["facets_more"]["category"])
        self.assertNotIn("ranges", more)

    def test_title_suggestions_hide_non_public_archives_from_anonymous_users(self) -> None:
        anonymous = Client()
        found = anonymous.get(reverse("viewer:es-suggest-view"), {"q": "Story"}).json()
        self.assertEqual({a["id"] for a in found}, {str(self.public_a.pk), str(self.public_b.pk)})
        found = anonymous.get(reverse("viewer:es-title-pk-suggest"), {"q": str(self.private.pk)}).json()
        self.assertEqual(found, [])
        found = anonymous.get(reverse("viewer:es-archive-simple"), {"q": str(self.private.pk)}).json()
        self.assertEqual(found, {})
        found = anonymous.get(reverse("viewer:es-archives-simple"), {"q": [self.private.pk, self.public_a.pk]}).json()
        self.assertEqual([a["id"] for a in found], [str(self.public_a.pk)])
        phrases = anonymous.get(reverse("viewer:es-title-text-suggest-view"), {"q": "Secrat Hidden"}).json()
        self.assertEqual(phrases["suggestions"], [])
        completions = anonymous.get(reverse("viewer:es-autocomplete-view"), {"q": "Sec"}).json()
        self.assertEqual(completions, [])

        client = Client()
        client.force_login(self.user)
        found = client.get(reverse("viewer:es-title-pk-suggest"), {"q": str(self.private.pk)}).json()
        self.assertEqual(found[0]["id"], str(self.private.pk))
        completions = client.get(reverse("viewer:es-autocomplete-view"), {"q": "Sec"}).json()
        self.assertEqual([c["id"] for c in completions], [str(self.private.pk)])

    def test_histogram(self) -> None:
        def histogram(client: Client, **params: Any) -> dict[str, Any]:
            response = client.get(V1, {"es-histogram": "archive", **params})
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()

        result = histogram(Client(), stack="category")
        self.assertEqual(result["total"], 2)
        self.assertEqual([b["key"][:4] for b in result["buckets"]], ["2020", "2021"])
        self.assertEqual({s["value"] for s in result["stacks"]}, {"Manga", "Doujinshi"})
        self.assertEqual(sum(b["other"] for b in result["buckets"]), 0)

        client = Client()
        client.force_login(self.user)
        result = histogram(client, stack="tags", interval="month", stack_size=1)
        self.assertEqual(len(result["buckets"]), 25)  # 2020-05 to 2022-05, empty months included
        self.assertEqual(result["stacks"], [{"value": "language:english", "count": 3}])
        self.assertNotIn("other", result["buckets"][0])
        self.assertEqual(histogram(client, category="Artbook")["total"], 1)
        response = client.get(V1, {"es-histogram": "archive", "interval": "day", "posted_from": "1990-01-01"})
        self.assertEqual(response.status_code, 200)  # the bounds come from the matching items, not the filter
