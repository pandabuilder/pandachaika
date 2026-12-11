import importlib
from unittest import mock

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from viewer.forms import ArchiveManageEditForm
from viewer.models import (
    Archive,
    ArchiveManageEntry,
    ArchiveMarkReference,
    ArchiveRecycleEntry,
    EventLog,
    Gallery,
    WantedGallery,
)
from viewer.services import mark_markup as markup
from viewer.services.archive_marks import ArchiveMarkService
from viewer.services.mark_kinds import GENERATED_KINDS, INCLUDE_BINNED, Line

convert_migration = importlib.import_module("viewer.migrations.0254_convert_archive_marks")


def all_states(archive_ids=(), gallery_ids=(), wanted_gallery_ids=(), **archive_states) -> markup.TargetStates:
    states = markup.TargetStates.empty()
    states.archives = {pk: markup.ArchiveState(**archive_states) for pk in archive_ids}
    states.galleries = set(gallery_ids)
    states.wanted_galleries = set(wanted_gallery_ids)
    return states


class MarkMarkupTest(SimpleTestCase):
    def test_parse_tokens_and_labels(self) -> None:
        segments = markup.parse("See [[archive:12]] and [[wanted-gallery:3|[Artist] Title]]: [[compare:1,2?algos=phash]]")
        tokens = [x for x in segments if isinstance(x, markup.Token)]
        self.assertEqual([x.type for x in tokens], ["archive", "wanted-gallery", "compare"])
        self.assertEqual(tokens[1].label, "[Artist] Title")
        self.assertEqual(tokens[2].ids, (1, 2))
        self.assertEqual(tokens[2].algos, "phash")
        self.assertEqual(segments[0], "See ")

    def test_label_ending_with_bracket(self) -> None:
        text = markup.wanted_gallery_ref(3, "Title [Artist]")
        self.assertEqual(text, "[[wanted-gallery:3|Title [Artist]]]")
        self.assertEqual(markup.tokens(text)[0].label, "Title [Artist]")

    def test_safe_label_cant_break_the_token(self) -> None:
        text = markup.archive_ref(1, "a]] [[archive:2]]\nb")
        tokens = markup.tokens(text)
        self.assertEqual(len(tokens), 1)
        self.assertEqual(tokens[0].ids, (1,))

    def test_malformed_tokens_stay_text(self) -> None:
        for text in ("[[archive:abc]]", "[[compare:1]]", "[[image:javascript:alert(1)|x]]", "[[link://evil|x]]"):
            self.assertEqual(markup.parse(text), [text], text)

    def test_html_escapes_text_and_labels(self) -> None:
        html = markup.render_html(
            '<script>alert(1)</script> [[archive:1|<b>x</b>]] [[image:https://h/i.png?a="b|<img>]]',
            all_states(archive_ids=[1]),
        )
        self.assertNotIn("<script>", html)
        self.assertNotIn("<b>", html)
        self.assertNotIn("<img>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn('data-image-url="https://h/i.png?a=&quot;b"', html)

    def test_html_shows_target_states(self) -> None:
        text = "[[archive:1]] [[archive:2]] [[archive:3]] [[compare:1,3]] [[gallery:4]]"
        states = all_states(gallery_ids=[])
        states.archives = {1: markup.ArchiveState(), 2: markup.ArchiveState(binned=True, file_deleted=True)}
        html = markup.render_html(text, states)
        self.assertIn('<a href="/archive/1/" class="mark-ref mark-ref-archive">1</a>', html)
        self.assertIn(">binned</span>", html)
        self.assertIn(">file deleted</span>", html)
        self.assertIn('<span class="mark-ref mark-ref-missing">3</span>', html)
        self.assertIn('<span class="mark-ref mark-ref-missing">compare</span>', html)
        self.assertIn('<span class="mark-ref mark-ref-missing">4</span>', html)

    def test_html_links_urls_and_keeps_lines(self) -> None:
        html = markup.render_html("one https://example.com/x\ntwo\n\nthree", markup.TargetStates.empty())
        self.assertIn('<a href="https://example.com/x" rel="noopener noreferrer nofollow">', html)
        self.assertIn("<br>", html)
        self.assertEqual(html.count("<p>"), 2)

    def test_plain(self) -> None:
        text = "See [[archive:12]], [[wanted-gallery:3|Wanted]] and [[compare:1,2]]"
        self.assertEqual(
            markup.render_plain(text, lambda url: "https://site" + url),
            "See Archive 12 <https://site/archive/12/>, Wanted <https://site/wanted-gallery/3/> and "
            "compare <https://site/compare-archives-viewer/?archives=1&archives=2>",
        )

    def test_convert_legacy(self) -> None:
        cases = {
            # images_sha1_similarity, from production.
            "(special-link):(56232)(/archive/56232/): 2 matches, other has 179, "
            "(special-link):(compare)(/compare-archives-viewer/?archives=56619&archives=56232)": (
                "[[archive:56232]]: 2 matches, other has 179, [[compare:56619,56232]]"
            ),
            "(special-link):(56232)(/archive/56232/): 4 matches, other has 179, "
            "(special-link):(compare)(/compare-archives-viewer/?archives=56619&archives=56232&algos=phash)": (
                "[[archive:56232]]: 4 matches, other has 179, [[compare:56619,56232?algos=phash]]"
            ),
            "special-link:/archive/52008/": "[[archive:52008]]",
            "The refreshed Gallery metadata invalidates the previously accepted WantedGallery: "
            "(special-link):(Irodori artist English: yamamoto_tomomitsu)(/wanted-gallery/3873/)": (
                "The refreshed Gallery metadata invalidates the previously accepted WantedGallery: "
                "[[wanted-gallery:3873|Irodori artist English: yamamoto_tomomitsu]]"
            ),
            "Hamming distance to Gallery (thumbnail to thumbnail) (special-link):(54488)(/gallery/54488/): "
            "is greater than 0 (max is 16): 2": (
                "Hamming distance to Gallery (thumbnail to thumbnail) [[gallery:54488]]: "
                "is greater than 0 (max is 16): 2"
            ),
            "Image: (popover-img):(irodori logo 18+)(https://host/media/a.png) found 3 "
            "(popover-img):(features)(https://host/media/r.jpg)": (
                "Image: [[image:https://host/media/a.png|irodori logo 18+]] found 3 "
                "[[image:https://host/media/r.jpg|features]]"
            ),
            "(special-link):(docs)(https://example.com/page)": "[[link:https://example.com/page|docs]]",
            "WantedGallery: (special-link):(COMIC LO English (exact with date))(/wanted-gallery/2165/)": (
                "WantedGallery: [[wanted-gallery:2165|COMIC LO English (exact with date)]]"
            ),
            "File: x.cbz has: 123 images": "File: x.cbz has: 123 images",
        }
        for legacy, expected in cases.items():
            self.assertEqual(markup.convert_legacy(legacy), expected)
            # Already converted text is left alone.
            self.assertEqual(markup.convert_legacy(expected), expected)

    def test_convert_site_urls(self) -> None:
        text = (
            "Same as https://panda.local/archive/12/. Not https://panda.chaika.moe/archive/5/, "
            "keep [[link:https://panda.local/archive/7/|this]] and https://panda.local/gallery/3/"
        )
        self.assertEqual(
            markup.convert_site_urls(text, {"panda.local"}),
            "Same as [[archive:12]]. Not https://panda.chaika.moe/archive/5/, "
            "keep [[link:https://panda.local/archive/7/|this]] and [[gallery:3]]",
        )
        self.assertEqual(markup.convert_site_urls(text, set()), text)


class MarkKindsTest(SimpleTestCase):
    def test_lines_round_trip(self) -> None:
        cases = {
            "same_title": [Line(5), Line(9)],
            "images_sha1_similarity": [Line(5, {"matches": 7, "other_count": 20}), Line(9, {"matches": 2, "other_count": None})],
            "images_phash_similarity": [Line(5, {"matches": 3, "other_count": 10})],
            "phash_tags_similarity": [Line(9, {"description": "Translation of chapter in magazine"})],
            "gallery_phash_similarity": [Line(4, {"hamming": 2, "hash_length": 16})],
        }
        for reason, lines in cases.items():
            kind = GENERATED_KINDS[reason]
            text = kind.format(1, lines)
            parsed = kind.parse(1, text)
            self.assertEqual([(x.target_id, x.data) for x in parsed or []], [(x.target_id, x.data) for x in lines], reason)

    def test_parse_older_gallery_phash_lines(self) -> None:
        kind = GENERATED_KINDS["gallery_phash_similarity"]
        for text in (
            "Hamming distance to Gallery [[gallery:34427]]: is high: 16",
            "Hamming distance to Gallery (thumbnail to thumbnail) [[gallery:34427]]: is high: 16",
        ):
            lines = kind.parse(1, text)
            self.assertEqual([(x.target_id, x.data["hamming"]) for x in lines or []], [(34427, 16)], text)

    def test_parse_rejects_other_text(self) -> None:
        self.assertIsNone(GENERATED_KINDS["same_title"].parse(1, "[[archive:5]]\nsomething else"))
        # The compare link must be for the line's archive.
        self.assertIsNone(
            GENERATED_KINDS["images_sha1_similarity"].parse(1, "[[archive:5]]: 1 matches, other has 2, [[compare:1,6]]")
        )

    def test_priority(self) -> None:
        kind = GENERATED_KINDS["images_sha1_similarity"]
        self.assertAlmostEqual(kind.priority(10, [Line(5, {"matches": 5}), Line(6, {"matches": 2})]), 0.5 * 4.0)
        self.assertEqual(kind.priority(None, [Line(5, {"matches": 5})]), 0.0)
        self.assertAlmostEqual(
            GENERATED_KINDS["gallery_phash_similarity"].priority(0, [Line(4, {"hamming": 4, "hash_length": 16})]), 0.5
        )


class MarkTestMixin:
    user: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = User.objects.create_user(username="marker", password="pw")

    def archive(self, title: str = "A", **kwargs) -> Archive:
        return Archive.objects.create(title=title, user=self.user, **kwargs)

    def mark(self, archive: Archive, reason: str) -> ArchiveManageEntry | None:
        return ArchiveManageEntry.objects.filter(archive=archive, mark_reason=reason).first()


class TextMarkTest(MarkTestMixin, TestCase):
    def test_save_renders_and_syncs_references(self) -> None:
        archive = self.archive()
        other = self.archive("B")
        gallery = Gallery.objects.create(gid="1", provider="panda", title="G")
        mark = ArchiveManageEntry.objects.create(
            archive=archive,
            mark_reason="manual",
            mark_user=self.user,
            mark_comment="Same as [[archive:{}]], see [[gallery:{}]] and [[archive:999999]] (self: [[compare:{},{}]])".format(
                other.pk, gallery.pk, archive.pk, other.pk
            ),
        )
        self.assertEqual(mark.render_version, markup.MARK_RENDER_VERSION)
        self.assertIn('href="/archive/{}/"'.format(other.pk), mark.mark_comment_html)
        self.assertIn(">deleted</span>", mark.mark_comment_html)
        self.assertEqual(
            {str(x) for x in mark.references.all()}, {"archive:{}".format(other.pk), "gallery:{}".format(gallery.pk)}
        )

        mark = ArchiveManageEntry.objects.get(pk=mark.pk)
        mark.mark_comment = "Only [[gallery:{}]]".format(gallery.pk)
        mark.save()
        self.assertEqual([str(x) for x in mark.references.all()], ["gallery:{}".format(gallery.pk)])

    def test_save_without_comment_change_doesnt_render(self) -> None:
        mark = ArchiveManageEntry.objects.create(archive=self.archive(), mark_reason="x", mark_comment="text")
        mark = ArchiveManageEntry.objects.get(pk=mark.pk)
        mark.mark_priority = 3.0
        with CaptureQueriesContext(connection) as queries:
            mark.save()
        self.assertEqual(len(queries), 1)

    def test_update_or_create_stores_the_html(self) -> None:
        archive = self.archive()
        other = self.archive("B")
        ArchiveManageEntry.objects.create(archive=archive, mark_reason="x", mark_comment="old")
        mark, _ = ArchiveManageEntry.objects.update_or_create(
            archive=archive, mark_reason="x", defaults={"mark_comment": "[[archive:{}]]".format(other.pk)}
        )
        mark.refresh_from_db()
        self.assertIn('href="/archive/{}/"'.format(other.pk), mark.mark_comment_html)
        self.assertTrue(mark.references.filter(target_archive=other).exists())

    def test_outdated_render_is_rendered_on_view(self) -> None:
        other = self.archive("B")
        mark = ArchiveManageEntry.objects.create(
            archive=self.archive(), mark_reason="x", mark_comment="[[archive:{}]]".format(other.pk)
        )
        ArchiveManageEntry.objects.filter(pk=mark.pk).update(mark_comment_html="stale", render_version=0)
        mark.refresh_from_db()
        self.assertIn('href="/archive/{}/"'.format(other.pk), ArchiveMarkService.html(mark))

        ArchiveMarkService.rebuild(ArchiveManageEntry.objects.filter(pk=mark.pk))
        mark.refresh_from_db()
        self.assertEqual(mark.render_version, markup.MARK_RENDER_VERSION)
        self.assertIn('href="/archive/{}/"'.format(other.pk), mark.mark_comment_html)

    def test_form_turns_site_urls_into_references(self) -> None:
        form = ArchiveManageEditForm(
            data={"mark_priority": "1", "mark_reason": "x", "mark_comment": "dupe of http://panda.local/archive/7/"},
            site_hosts={"panda.local"},
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["mark_comment"], "dupe of [[archive:7]]")


class GeneratedMarkTest(MarkTestMixin, TestCase):
    def sha1_lines(self, *archives: Archive, matches: int = 2) -> list[Line]:
        return [Line(x.pk, {"matches": matches, "other_count": x.filecount}) for x in archives]

    def test_generated_mark_has_a_reference_per_line(self) -> None:
        archive = self.archive(filecount=10)
        b = self.archive("B", filecount=8)
        c = self.archive("C", filecount=4)
        ArchiveMarkService.set_generated_mark(
            archive, "images_sha1_similarity", [Line(b.pk, {"matches": 2, "other_count": 8}), Line(c.pk, {"matches": 5, "other_count": 4})]
        )
        mark = self.mark(archive, "images_sha1_similarity")
        assert mark is not None
        self.assertTrue(mark.generated)
        self.assertEqual(
            mark.mark_comment.split("\n"),
            [
                "[[archive:{}]]: 5 matches, other has 4, [[compare:{},{}]]".format(c.pk, archive.pk, c.pk),
                "[[archive:{}]]: 2 matches, other has 8, [[compare:{},{}]]".format(b.pk, archive.pk, b.pk),
            ],
        )
        self.assertAlmostEqual(mark.mark_priority or 0, 0.5 * 4.0)
        self.assertEqual([(x.target_archive_id, x.data["matches"]) for x in mark.references.all()], [(c.pk, 5), (b.pk, 2)])

        ArchiveMarkService.set_generated_mark(archive, "images_sha1_similarity", [])
        self.assertIsNone(self.mark(archive, "images_sha1_similarity"))
        self.assertFalse(ArchiveMarkReference.objects.exists())

    def test_binning_an_archive_drops_its_lines(self) -> None:
        archive = self.archive(filecount=10)
        b = self.archive("B")
        c = self.archive("C")
        ArchiveMarkService.set_generated_mark(archive, "images_sha1_similarity", self.sha1_lines(b, c))
        text_mark = ArchiveManageEntry.objects.create(
            archive=archive, mark_reason="note", mark_user=self.user, mark_comment="see [[archive:{}]]".format(b.pk)
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(b.move_to_recycle_bin(reason="dupe", user=self.user))

        mark = self.mark(archive, "images_sha1_similarity")
        assert mark is not None
        self.assertEqual([x.target_archive_id for x in mark.references.all()], [c.pk])
        self.assertNotIn("archive:{}]]".format(b.pk), mark.mark_comment)
        # Marks written as text keep the archive, shown as binned.
        text_mark.refresh_from_db()
        self.assertIn(">binned</span>", text_mark.mark_comment_html)

        with self.captureOnCommitCallbacks(execute=True):
            c.move_to_recycle_bin()
        self.assertIsNone(self.mark(archive, "images_sha1_similarity"))

        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(b.restore_from_recycle_bin(user=self.user))
        text_mark.refresh_from_db()
        self.assertNotIn(">binned</span>", text_mark.mark_comment_html)

    def test_lines_found_with_binned_archives_stay_when_binned(self) -> None:
        archive = self.archive()
        b = self.archive("B")
        ArchiveMarkService.set_generated_mark(archive, "same_title", [Line(b.pk)], include_binned=True)
        self.assertTrue(ArchiveMarkReference.objects.get().data[INCLUDE_BINNED])

        with self.captureOnCommitCallbacks(execute=True):
            b.move_to_recycle_bin()

        mark = self.mark(archive, "same_title")
        assert mark is not None
        self.assertEqual(mark.mark_comment, "[[archive:{}]]".format(b.pk))
        self.assertIn(">binned</span>", mark.mark_comment_html)

    def test_similarity_check_with_recycled_archives_keeps_binned_lines(self) -> None:
        archive = self.archive("Same")
        binned = self.archive("Same", binned=True)
        other = self.archive("Same")

        archive.create_marks_for_similar_archives(use_recycled_archives=True)
        with self.captureOnCommitCallbacks(execute=True):
            other.move_to_recycle_bin()

        mark = self.mark(archive, "same_title")
        assert mark is not None
        self.assertEqual(
            set(mark.references.values_list("target_archive_id", flat=True)), {binned.pk, other.pk}
        )

    def test_deleting_an_archive_drops_its_lines_and_renders_text_marks(self) -> None:
        archive = self.archive(filecount=10)
        b = self.archive("B")
        c = self.archive("C")
        ArchiveMarkService.set_generated_mark(archive, "images_sha1_similarity", self.sha1_lines(b, c))
        text_mark = ArchiveManageEntry.objects.create(
            archive=archive, mark_reason="note", mark_comment="see [[archive:{}]]".format(b.pk)
        )

        with self.captureOnCommitCallbacks(execute=True):
            b.delete()

        mark = self.mark(archive, "images_sha1_similarity")
        assert mark is not None
        self.assertEqual(mark.mark_comment.count("\n"), 0)
        self.assertIn("[[archive:{}]]".format(c.pk), mark.mark_comment)
        text_mark.refresh_from_db()
        self.assertIn(">deleted</span>", text_mark.mark_comment_html)
        self.assertFalse(text_mark.references.exists())

    def test_deleting_the_gallery_deletes_the_gallery_phash_mark(self) -> None:
        gallery = Gallery.objects.create(gid="1", provider="panda", title="G")
        archive = self.archive(gallery=gallery)
        ArchiveMarkService.set_generated_mark(
            archive, "gallery_phash_similarity", [Line(gallery.pk, {"hamming": 3, "hash_length": 16})]
        )
        with self.captureOnCommitCallbacks(execute=True):
            gallery.delete()
        self.assertIsNone(self.mark(archive, "gallery_phash_similarity"))

    def test_deleting_a_wanted_gallery_renders_the_invalidated_mark(self) -> None:
        archive = self.archive()
        wanted = WantedGallery.objects.create(title="Wanted", search_title="w")
        ArchiveMarkService.add_system_mark(
            archive, "invalidated_wanted", "Invalidates {}".format(markup.wanted_gallery_ref(wanted.pk, wanted.title)), 5.0
        )
        with self.captureOnCommitCallbacks(execute=True):
            wanted.delete()
        mark = self.mark(archive, "invalidated_wanted")
        assert mark is not None
        self.assertIn(">deleted</span>", mark.mark_comment_html)

    def test_file_deleted_is_shown(self) -> None:
        archive = self.archive()
        other = self.archive("B")
        ArchiveMarkService.set_generated_mark(archive, "same_title", [Line(other.pk)])
        with self.captureOnCommitCallbacks(execute=True):
            other.delete_all_files()
        mark = self.mark(archive, "same_title")
        assert mark is not None
        self.assertIn(">file deleted</span>", mark.mark_comment_html)


class ReciprocalMarksTest(MarkTestMixin, TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(ArchiveMarkService, "reciprocal_enabled", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_other_archives_get_and_lose_a_line(self) -> None:
        a = self.archive(filecount=10)
        b = self.archive("B", filecount=4)
        c = self.archive("C", filecount=8)
        ArchiveMarkService.set_generated_mark(b, "images_sha1_similarity", [Line(c.pk, {"matches": 1, "other_count": 8})])

        ArchiveMarkService.set_generated_mark(
            a, "images_sha1_similarity", [Line(b.pk, {"matches": 4, "other_count": 4}), Line(c.pk, {"matches": 2, "other_count": 8})]
        )

        b_mark = self.mark(b, "images_sha1_similarity")
        assert b_mark is not None
        self.assertEqual(
            [(x.target_archive_id, x.data) for x in b_mark.references.all()],
            [(a.pk, {"matches": 4, "other_count": 10}), (c.pk, {"matches": 1, "other_count": 8})],
        )
        # All of b's pages are in a.
        self.assertAlmostEqual(b_mark.mark_priority or 0, 4.0)
        # c got a line for b when b's mark was set, then one for a (more matches, first).
        c_mark = self.mark(c, "images_sha1_similarity")
        assert c_mark is not None
        self.assertEqual([x.target_archive_id for x in c_mark.references.all()], [a.pk, b.pk])

        ArchiveMarkService.set_generated_mark(a, "images_sha1_similarity", [Line(c.pk, {"matches": 2, "other_count": 8})])

        b_mark = self.mark(b, "images_sha1_similarity")
        assert b_mark is not None
        self.assertEqual([x.target_archive_id for x in b_mark.references.all()], [c.pk])

        ArchiveMarkService.set_generated_mark(a, "images_sha1_similarity", [])
        c_mark = self.mark(c, "images_sha1_similarity")
        assert c_mark is not None
        self.assertEqual([x.target_archive_id for x in c_mark.references.all()], [b.pk])

    def test_binned_archives_and_one_sided_kinds_get_no_mark(self) -> None:
        a = self.archive()
        binned = self.archive("B", binned=True)
        other = self.archive("C")
        ArchiveMarkService.set_generated_mark(a, "same_title", [Line(binned.pk), Line(other.pk)], include_binned=True)
        ArchiveMarkService.set_generated_mark(a, "phash_tags_similarity", [Line(other.pk, {"description": "Translation of manga"})])

        self.assertIsNone(self.mark(binned, "same_title"))
        other_mark = self.mark(other, "same_title")
        assert other_mark is not None
        self.assertEqual(other_mark.mark_comment, "[[archive:{}]]".format(a.pk))
        self.assertIsNone(self.mark(other, "phash_tags_similarity"))

    def test_disabled_by_default(self) -> None:
        mock.patch.stopall()
        self.assertFalse(getattr(settings.CRAWLER_SETTINGS, "reciprocal_similarity_marks"))
        a = self.archive()
        b = self.archive("B")
        ArchiveMarkService.set_generated_mark(a, "same_title", [Line(b.pk)])
        self.assertIsNone(self.mark(b, "same_title"))


class RecycleBinTest(MarkTestMixin, TestCase):
    def test_move_and_restore_log_the_user_actions(self) -> None:
        archive = self.archive(public=True)
        self.assertTrue(archive.move_to_recycle_bin(reason="dupe", user=self.user))
        self.assertFalse(archive.move_to_recycle_bin(reason="again", user=self.user))
        archive.refresh_from_db()
        self.assertTrue(archive.binned)
        self.assertFalse(archive.public)
        entry = ArchiveRecycleEntry.objects.get(archive=archive)
        self.assertEqual((entry.reason, entry.user, entry.origin), ("dupe", self.user, ArchiveRecycleEntry.ORIGIN_USER))
        self.assertEqual(
            set(EventLog.objects.filter(user=self.user).values_list("action", flat=True)),
            {"MOVE_TO_RECYCLE_BIN", "UNPUBLISH_ARCHIVE"},
        )

        self.assertTrue(archive.restore_from_recycle_bin(reason="not a dupe", user=self.user))
        archive.refresh_from_db()
        self.assertFalse(archive.binned)
        self.assertFalse(ArchiveRecycleEntry.objects.filter(archive=archive).exists())
        self.assertTrue(EventLog.objects.filter(user=self.user, action="RESTORE_FROM_RECYCLE_BIN").exists())

    def test_system_recycle_has_no_user(self) -> None:
        archive = self.archive()
        archive.move_to_recycle_bin(reason="Failed")
        entry = ArchiveRecycleEntry.objects.get(archive=archive)
        self.assertEqual((entry.user, entry.origin), (None, ArchiveRecycleEntry.ORIGIN_SYSTEM))


class ArchivePageMarksTest(MarkTestMixin, TestCase):
    def setUp(self) -> None:
        self.viewer = User.objects.create_user(username="viewer", password="pw")
        self.viewer.user_permissions.add(Permission.objects.get(codename="view_marks"))
        self.client.force_login(self.viewer)

    def page_queries(self, archive: Archive) -> int:
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("viewer:archive", args=(archive.pk,)))
        self.assertEqual(response.status_code, 200)
        return len(queries)

    def test_marks_cost_no_queries_per_reference(self) -> None:
        archive = self.archive()
        others = [self.archive("O{}".format(x)) for x in range(10)]
        ArchiveMarkService.set_generated_mark(archive, "same_title", [Line(others[0].pk)])
        # The first request fills caches (content types, permissions).
        self.page_queries(archive)
        few = self.page_queries(archive)

        ArchiveMarkService.set_generated_mark(archive, "same_title", [Line(x.pk) for x in others])
        many = self.page_queries(archive)

        self.assertEqual(few, many)
        response = self.client.get(reverse("viewer:archive", args=(archive.pk,)))
        self.assertContains(response, 'href="/archive/{}/"'.format(others[-1].pk))


class ConvertMarksMigrationTest(MarkTestMixin, TestCase):
    def test_converts_legacy_marks(self) -> None:
        archive = self.archive(filecount=10)
        b = self.archive("B", filecount=8)
        c = self.archive("C", filecount=4)
        gone = 999999
        sha1 = ArchiveManageEntry.objects.create(archive=archive, mark_reason="images_sha1_similarity", mark_priority=3.0)
        same_title = ArchiveManageEntry.objects.create(archive=archive, mark_reason="same_title", mark_priority=0.5)
        only_gone = ArchiveManageEntry.objects.create(archive=b, mark_reason="same_crc32", mark_priority=4.2)
        user_mark = ArchiveManageEntry.objects.create(archive=archive, mark_reason="manual", mark_user=self.user)
        legacy = {
            sha1.pk: "\n".join(
                "(special-link):({0})(/archive/{0}/): {1} matches, other has 8, "
                "(special-link):(compare)(/compare-archives-viewer/?archives={2}&archives={0})".format(pk, matches, archive.pk)
                for pk, matches in ((b.pk, 6), (gone, 9), (c.pk, 2))
            ),
            same_title.pk: "special-link:/archive/{}/\nspecial-link:/archive/{}/".format(c.pk, gone),
            only_gone.pk: "special-link:/archive/{}/".format(gone),
            user_mark.pk: "Compare with (special-link):(this one)(/archive/{}/)".format(b.pk),
        }
        for pk, comment in legacy.items():
            ArchiveManageEntry.objects.filter(pk=pk).update(mark_comment=comment, mark_comment_html="", render_version=0)
        ArchiveMarkReference.objects.all().delete()

        convert_migration.convert_marks(apps, None)
        convert_migration.convert_marks(apps, None)

        sha1.refresh_from_db()
        self.assertTrue(sha1.generated)
        self.assertEqual(
            sha1.mark_comment.split("\n"),
            [
                "[[archive:{}]]: 6 matches, other has 8, [[compare:{},{}]]".format(b.pk, archive.pk, b.pk),
                "[[archive:{}]]: 2 matches, other has 8, [[compare:{},{}]]".format(c.pk, archive.pk, c.pk),
            ],
        )
        # A line was dropped: the priority is the remaining lines'.
        self.assertAlmostEqual(sha1.mark_priority or 0, 0.6 * 4.0)
        self.assertEqual(
            [(x.target_archive_id, x.data) for x in sha1.references.all()],
            [(b.pk, {"matches": 6, "other_count": 8}), (c.pk, {"matches": 2, "other_count": 8})],
        )
        self.assertEqual(sha1.render_version, markup.MARK_RENDER_VERSION)
        self.assertIn('href="/archive/{}/"'.format(b.pk), sha1.mark_comment_html)

        same_title.refresh_from_db()
        self.assertEqual(same_title.mark_comment, "[[archive:{}]]".format(c.pk))
        self.assertFalse(ArchiveManageEntry.objects.filter(pk=only_gone.pk).exists())

        user_mark.refresh_from_db()
        self.assertFalse(user_mark.generated)
        self.assertEqual(user_mark.mark_comment, "Compare with [[archive:{}|this one]]".format(b.pk))
        self.assertEqual([x.target_archive_id for x in user_mark.references.all()], [b.pk])

    def test_restore_legacy_markup(self) -> None:
        archive = self.archive()
        b = self.archive("B")
        mark = ArchiveManageEntry.objects.create(
            archive=archive, mark_reason="manual", mark_comment="see [[archive:{}]] [[compare:{},{}]]".format(b.pk, archive.pk, b.pk)
        )
        convert_migration.restore_legacy_markup(apps, None)
        mark.refresh_from_db()
        self.assertEqual(
            mark.mark_comment,
            "see (special-link):({0})(/archive/{0}/) (special-link):(compare)"
            "(/compare-archives-viewer/?archives={1}&archives={0})".format(b.pk, archive.pk),
        )
        self.assertEqual(markup.convert_legacy(mark.mark_comment), "see [[archive:{}]] [[compare:{},{}]]".format(b.pk, archive.pk, b.pk))
