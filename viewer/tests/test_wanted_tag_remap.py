from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse

from viewer.models import EventLog, Tag, WantedGallery
from viewer.services.wanted_tag_remap import (
    TagMapping,
    parse_tag_mappings,
    remap_wanted_gallery_tags,
    wanted_tag_usage,
)


class ParseTagMappingsTests(TestCase):
    def test_parses_lines_and_separators(self):
        mappings, errors = parse_tag_mappings(
            "already_uploaded -> other:already_uploaded\n"
            "\n"
            "# comment\n"
            "forbidden content => other:forbidden_content\n"
            "old_tag ->\n"
        )
        self.assertEqual(errors, [])
        self.assertEqual(
            [(m.source, m.target) for m in mappings],
            [
                (("", "already_uploaded"), ("other", "already_uploaded")),
                (("", "forbidden_content"), ("other", "forbidden_content")),
                (("", "old_tag"), None),
            ],
        )

    def test_reports_invalid_lines(self):
        mappings, errors = parse_tag_mappings("no arrow here\n-> other:x\na -> a\nb -> c\nb -> d")
        self.assertEqual([m.source for m in mappings], [("", "b")])
        self.assertEqual(len(errors), 4)


class RemapServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.old = Tag.objects.create(scope="", name="already_uploaded")
        cls.new = Tag.objects.create(scope="other", name="already_uploaded")
        cls.unrelated = Tag.objects.create(scope="female", name="glasses")

        cls.wg1 = WantedGallery.objects.create(title="one")
        cls.wg1.wanted_tags.add(cls.old, cls.unrelated)
        cls.wg1.unwanted_tags.add(cls.old)
        cls.wg2 = WantedGallery.objects.create(title="two")
        cls.wg2.unwanted_tags.add(cls.old, cls.new)
        cls.wg3 = WantedGallery.objects.create(title="three")
        cls.wg3.unwanted_tags.add(cls.old)

    def mapping(self):
        return [TagMapping(source=("", "already_uploaded"), target=("other", "already_uploaded"))]

    def test_usage_counts_per_field(self):
        usage = {
            item["tag"]: item
            for item in wanted_tag_usage(WantedGallery.objects.filter(pk__in=[self.wg1.pk, self.wg2.pk]))
        }
        self.assertEqual(usage["already_uploaded"]["wanted"], 1)
        self.assertEqual(usage["already_uploaded"]["unwanted"], 2)
        self.assertEqual(usage["other:already_uploaded"]["unwanted"], 1)
        self.assertEqual(usage["female:glasses"]["wanted"], 1)

    def test_dry_run_changes_nothing(self):
        result = remap_wanted_gallery_tags(
            WantedGallery.objects.all(), self.mapping(), ["wanted", "unwanted"], dry_run=True
        )
        self.assertEqual(result.results[0].changed, {"wanted": 1, "unwanted": 3})
        self.assertEqual(result.wanted_gallery_ids, {self.wg1.pk, self.wg2.pk, self.wg3.pk})
        self.assertIn(self.old, self.wg1.wanted_tags.all())
        self.assertIn(self.old, self.wg3.unwanted_tags.all())

    def test_remaps_only_selected_fields_and_galleries(self):
        queryset = WantedGallery.objects.exclude(pk=self.wg3.pk)
        result = remap_wanted_gallery_tags(queryset, self.mapping(), ["unwanted"])
        self.assertEqual(result.results[0].changed, {"unwanted": 2})

        self.assertEqual(set(self.wg1.wanted_tags.all()), {self.old, self.unrelated})
        self.assertEqual(set(self.wg1.unwanted_tags.all()), {self.new})
        # Already had the target tag: just loses the source one.
        self.assertEqual(set(self.wg2.unwanted_tags.all()), {self.new})
        # Outside the queryset: untouched.
        self.assertEqual(set(self.wg3.unwanted_tags.all()), {self.old})

    def test_creates_missing_target_and_removes_with_empty_target(self):
        remap_wanted_gallery_tags(
            WantedGallery.objects.filter(pk=self.wg1.pk),
            [
                TagMapping(source=("female", "glasses"), target=("other", "brand_new")),
                TagMapping(source=("", "already_uploaded"), target=None),
            ],
            ["wanted", "unwanted"],
        )
        brand_new = Tag.objects.get(scope="other", name="brand_new")
        self.assertEqual(set(self.wg1.wanted_tags.all()), {brand_new})
        self.assertEqual(set(self.wg1.unwanted_tags.all()), set())

    def test_unknown_source_tag(self):
        result = remap_wanted_gallery_tags(
            WantedGallery.objects.all(), [TagMapping(source=("", "missing"), target=("other", "x"))], ["wanted"]
        )
        self.assertFalse(result.results[0].source_found)
        self.assertFalse(Tag.objects.filter(scope="other", name="x").exists())


class RemapViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user(username="staff", password="pw", is_staff=True)
        cls.user = User.objects.create_user(username="plain", password="pw")
        cls.old = Tag.objects.create(scope="", name="forbidden_content")
        cls.searching = WantedGallery.objects.create(title="searching", should_search=True)
        cls.searching.unwanted_tags.add(cls.old)
        cls.paused = WantedGallery.objects.create(title="paused", should_search=False)
        cls.paused.unwanted_tags.add(cls.old)

    def setUp(self):
        self.client = Client()
        self.client.login(username="staff", password="pw")
        self.url = reverse("viewer:wanted-galleries")

    def post(self, query, **data):
        payload = {"tag-mappings": "forbidden_content -> other:forbidden_content", "remap-unwanted": "1"}
        payload.update(data)
        return self.client.post(self.url + query, payload)

    def test_tag_usage_json_follows_filter(self):
        response = self.client.get(self.url, {"tag-usage": "1", "wanted-should-search": "1"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(
            data["tags"],
            [
                {
                    "id": self.old.pk,
                    "tag": "forbidden_content",
                    "scope": "",
                    "name": "forbidden_content",
                    "wanted": 0,
                    "unwanted": 1,
                }
            ],
        )

    def test_preview_then_apply_on_filtered_results(self):
        response = self.post("?wanted-should-search=1", preview_remap_tags="1")
        self.assertEqual(response.status_code, 302)
        self.assertIn("remap-tags=1", response["Location"])
        self.assertIn("wanted-should-search=1", response["Location"])
        self.assertIn(self.old, self.searching.unwanted_tags.all())

        # The typed mappings survive the redirect.
        page = self.client.get(response["Location"])
        self.assertContains(page, "forbidden_content -&gt; other:forbidden_content")
        self.assertContains(page, "would change 1 unwanted")

        self.post("?wanted-should-search=1", remap_tags="1")
        new = Tag.objects.get(scope="other", name="forbidden_content")
        self.assertEqual(set(self.searching.unwanted_tags.all()), {new})
        self.assertEqual(set(self.paused.unwanted_tags.all()), {self.old})
        self.assertTrue(EventLog.objects.filter(action="REMAP_WANTED_GALLERY_TAGS").exists())

    def test_requires_a_field(self):
        response = self.post("", **{"remap-unwanted": "", "remap_tags": "1"})
        page = self.client.get(response["Location"])
        self.assertContains(page, "Select wanted tags, unwanted tags or both")
        self.assertIn(self.old, self.searching.unwanted_tags.all())

    def test_non_staff_cannot_remap_or_list(self):
        client = Client()
        client.login(username="plain", password="pw")
        client.post(
            self.url, {"tag-mappings": "forbidden_content -> other:x", "remap-unwanted": "1", "remap_tags": "1"}
        )
        self.assertIn(self.old, self.searching.unwanted_tags.all())
        response = client.get(self.url, {"tag-usage": "1"})
        self.assertEqual(response["Content-Type"].split(";")[0], "text/html")

    def test_works_with_annotated_and_distinct_filters(self):
        query = "?wanted-no-found-galleries=1&with-possible-matches=&mention-source=&provider=&sort=title&asc_desc=asc"
        response = self.client.get(self.url + query + "&tag-usage=1")
        self.assertEqual(response.json()["count"], 2)
        self.assertEqual(response.json()["tags"][0]["unwanted"], 2)
        response = self.client.get(self.url, {"tag-usage": "1", "with-possible-matches": "1"})
        self.assertEqual(response.json(), {"count": 0, "tags": []})
        self.post("?wanted-no-found-galleries=1&mention-source=x", remap_tags="1")
        self.assertIn(self.old, self.searching.unwanted_tags.all())
        self.post("?wanted-no-found-galleries=1", remap_tags="1")
        self.assertNotIn(self.old, self.searching.unwanted_tags.all())
        self.assertNotIn(self.old, self.paused.unwanted_tags.all())
