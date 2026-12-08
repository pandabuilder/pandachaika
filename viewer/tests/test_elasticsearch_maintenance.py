import unittest
from unittest.mock import MagicMock, patch

from django.conf import settings as django_settings
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from viewer.models import Archive, Gallery
from viewer.services import elasticsearch_maintenance as es_maintenance
from viewer.services.elasticsearch_index import ElasticsearchIndexService
from viewer.tests.factories import GalleryFactory
from viewer.tests.support import make_runner, make_user
from workers.models import TaskQueue


def es_available() -> bool:
    client = getattr(django_settings, "ES_CLIENT", None)
    if not client:
        return False
    try:
        return bool(client.ping())
    except Exception:
        return False


def fake_cluster_client(*, gallery_docs: int = 2, gallery_properties: dict | None = None) -> MagicMock:
    """A client whose answers look like a healthy single-node cluster holding the gallery index only."""
    gallery_index = getattr(Gallery._meta, "es_index_name")
    if gallery_properties is None:
        gallery_properties = dict(ElasticsearchIndexService.get_mapping(Gallery)["properties"])
    es = MagicMock()
    es.info.return_value = {"cluster_name": "test-cluster", "version": {"number": "8.19.25", "lucene_version": "9.12"}}
    es.cluster.health.return_value = {
        "status": "green",
        "number_of_nodes": 1,
        "number_of_data_nodes": 1,
        "active_primary_shards": 1,
        "active_shards": 1,
        "relocating_shards": 0,
        "initializing_shards": 0,
        "unassigned_shards": 0,
        "number_of_pending_tasks": 0,
        "active_shards_percent_as_number": 100.0,
    }
    es.cluster.get_settings.return_value = {
        "defaults": {"cluster": {"routing": {"allocation": {"disk": {"watermark": {"low": "85%", "high": "90%", "flood_stage": "95%"}}}}}}
    }
    es.cat.nodes.return_value = [
        {
            "name": "node-1",
            "ip": "127.0.0.1",
            "node.role": "cdfhilmrstw",
            "master": "*",
            "version": "8.19.25",
            "heap.percent": "42",
            "heap.max": "536870912",
            "ram.percent": "60",
            "cpu": "3",
            "load_1m": "0.10",
            "load_5m": "0.20",
            "load_15m": "0.30",
            "disk.used_percent": "91.5",
            "disk.used": "915",
            "disk.total": "1000",
            "uptime": "1h",
        }
    ]
    es.cat.indices.return_value = [
        {
            "health": "green",
            "status": "open",
            "index": gallery_index,
            "pri": "1",
            "rep": "0",
            "docs.count": str(gallery_docs),
            "docs.deleted": "0",
            "store.size": "2048",
            "pri.store.size": "2048",
            "creation.date.string": "2026-12-01T00:00:00.000Z",
        },
        {"health": "green", "status": "open", "index": "someone_elses_index", "docs.count": "5"},
    ]
    es.indices.get_mapping.return_value = {gallery_index: {"mappings": {"properties": gallery_properties}}}
    es.indices.get_settings.return_value = {gallery_index: {"settings": {}}}
    es.indices.stats.return_value = {
        "indices": {
            gallery_index: {
                "primaries": {"indexing": {"index_total": 7}},
                "total": {"search": {"query_total": 4, "query_time_in_millis": 10}},
            }
        }
    }
    client = MagicMock()
    client.options.return_value = es
    return client


class ElasticsearchMaintenanceHelpersTests(SimpleTestCase):
    def test_operations_are_validated_and_sorted_in_running_order(self) -> None:
        self.assertEqual(
            es_maintenance.normalize_operations(["push_archive", "recreate_archive", "recreate_match"]),
            ["recreate_match", "recreate_archive", "push_archive"],
        )
        with self.assertRaises(ValueError):
            es_maintenance.normalize_operations(["drop_everything"])
        with self.assertRaises(ValueError):
            es_maintenance.normalize_operations([])

    def test_presets(self) -> None:
        self.assertEqual(es_maintenance.operations_for_preset("rebuild_gallery"), ["recreate_gallery", "push_gallery"])
        self.assertEqual(es_maintenance.operations_for_preset("rebuild_all"), list(es_maintenance.OPERATION_ORDER))
        self.assertEqual(es_maintenance.operations_for_preset("recreate_match"), ["recreate_match"])
        with self.assertRaises(ValueError):
            es_maintenance.operations_for_preset("push_match")

    def test_bulk_size_parsing(self) -> None:
        self.assertEqual(es_maintenance.parse_bulk_size("200"), 200)
        self.assertEqual(es_maintenance.parse_bulk_size(""), es_maintenance.DEFAULT_BULK_SIZE)
        self.assertEqual(es_maintenance.parse_bulk_size("-3"), es_maintenance.DEFAULT_BULK_SIZE)
        self.assertEqual(es_maintenance.parse_bulk_size(10**9), es_maintenance.MAX_BULK_SIZE)

    def test_describe_operations(self) -> None:
        self.assertEqual(es_maintenance.describe_operations(es_maintenance.OPERATION_ORDER), "Rebuild all indices")
        self.assertEqual(
            es_maintenance.describe_operations(["recreate_archive", "push_archive", "push_gallery"]),
            "Rebuild archives, push galleries",
        )

    def test_sanitize_url_drops_credentials(self) -> None:
        self.assertEqual(
            es_maintenance.sanitize_url("https://elastic:secret@es.local:9200/prefix/"), "https://es.local:9200/prefix/"
        )

    def test_compare_mapping(self) -> None:
        expected = {"title": {"type": "text"}, "size": {"type": "long"}, "tags": {"properties": {}}}
        self.assertTrue(es_maintenance.compare_mapping(expected, dict(expected))["ok"])
        result = es_maintenance.compare_mapping(expected, {"title": {"type": "keyword"}, "tags": {"properties": {}}})
        self.assertEqual(result["missing"], ["size"])
        self.assertEqual(result["changed"], ["title"])
        self.assertFalse(result["ok"])

    def test_watermark_parsing(self) -> None:
        self.assertEqual(es_maintenance._parse_watermark("85%"), 85.0)
        self.assertAlmostEqual(es_maintenance._parse_watermark("0.9") or 0, 90.0)
        self.assertIsNone(es_maintenance._parse_watermark("500mb"))


class ElasticsearchMaintenanceOverviewTests(TestCase):
    def test_overview_without_a_client(self) -> None:
        with override_settings(ES_CLIENT=None):
            overview = es_maintenance.get_overview()
        self.assertFalse(overview["configured"])
        self.assertFalse(overview["reachable"])
        self.assertEqual([row["key"] for row in overview["indices"]], ["archive", "gallery", "content", "match"])

    def test_overview_of_an_unreachable_cluster(self) -> None:
        client = MagicMock()
        client.options.return_value.info.side_effect = ConnectionError("refused")
        with override_settings(ES_CLIENT=client):
            overview = es_maintenance.get_overview()
        self.assertTrue(overview["configured"])
        self.assertFalse(overview["reachable"])
        self.assertIn("refused", overview["error"])
        self.assertTrue(all(row["exists"] is None for row in overview["indices"]))

    def test_overview_reports_drift_mapping_disk_and_missing_indices(self) -> None:
        GalleryFactory.create_batch(3)
        properties = dict(ElasticsearchIndexService.get_mapping(Gallery)["properties"])
        properties.pop("title")
        with override_settings(ES_CLIENT=fake_cluster_client(gallery_docs=2, gallery_properties=properties), ES_ENABLED=True):
            overview = es_maintenance.get_overview()

        self.assertTrue(overview["reachable"])
        self.assertEqual(overview["version"], "8.19.25")
        self.assertEqual(overview["health"]["status"], "green")
        rows = {row["key"]: row for row in overview["indices"]}
        gallery = rows["gallery"]
        self.assertTrue(gallery["exists"])
        self.assertEqual(gallery["docs"], 2)
        self.assertEqual(gallery["source_count"], 3)
        self.assertEqual(gallery["drift"], -1)
        self.assertEqual(gallery["mapping"]["missing"], ["title"])
        self.assertEqual(gallery["query_total"], 4)
        self.assertEqual(gallery["query_avg_ms"], 2.5)
        self.assertFalse(rows["archive"]["exists"])
        self.assertEqual(overview["nodes"][0]["disk_level"], "high")
        self.assertEqual(overview["totals"]["docs"], 2)

        presets = {warning.get("preset") for warning in overview["warnings"]}
        self.assertIn("push_gallery", presets)  # missing rows
        self.assertIn("rebuild_gallery", presets)  # outdated mapping
        self.assertIn("rebuild_archive", presets)  # missing index
        self.assertTrue(any("disk watermark" in warning["text"] for warning in overview["warnings"]))


class ElasticsearchMaintenanceOperationsTests(TestCase):
    def test_push_model_sends_every_row_in_keyset_pages(self) -> None:
        galleries = GalleryFactory.create_batch(5)
        sent: list[list[str]] = []

        def fake_bulk(**kwargs):
            actions = list(kwargs["actions"])
            sent.append([action["_id"] for action in actions])
            self.assertTrue(all(action["_op_type"] == "index" for action in actions))
            return len(actions), 0

        progress: list[tuple[int, int]] = []
        with override_settings(ES_ONLY_INDEX_PUBLIC=False), patch("elasticsearch.helpers.bulk", side_effect=fake_bulk):
            rows, indexed, errors = es_maintenance.push_model(
                Gallery, client=MagicMock(), bulk_size=2, progress=lambda done, total: progress.append((done, total))
            )

        self.assertEqual((rows, indexed, errors), (5, 5, 0))
        self.assertEqual([len(ids) for ids in sent], [2, 2, 1])
        self.assertEqual(sorted(pk for ids in sent for pk in ids), sorted(g.pk for g in galleries))
        # Newest first
        self.assertEqual(sent[0][0], max(g.pk for g in galleries))
        self.assertEqual(progress[0], (0, 5))
        self.assertEqual(progress[-1], (5, 5))

    def test_run_operations_recreates_before_pushing(self) -> None:
        calls: list[str] = []

        def fake_recreate(key: str, client: object) -> None:
            calls.append("recreate_" + key)

        def fake_push(key: str, **kwargs: object) -> dict[str, int]:
            calls.append("push_" + key)
            return {"rows": 1, "indexed": 1, "errors": 0}

        with (
            patch.object(es_maintenance, "recreate", side_effect=fake_recreate),
            patch.object(es_maintenance, "push", side_effect=fake_push),
        ):
            result = es_maintenance.run_operations(["push_archive", "recreate_archive"], client=MagicMock())
        self.assertEqual(calls, ["recreate_archive", "push_archive"])
        self.assertEqual([step["operation"] for step in result["steps"]], ["recreate_archive", "push_archive"])
        self.assertEqual(result["steps"][1]["indexed"], 1)

    def test_worker_runs_the_task_and_saves_progress(self) -> None:
        GalleryFactory.create_batch(3)
        task = TaskQueue.objects.create(
            task_type=es_maintenance.TASK_TYPE,
            options={"es_operations": ["push_gallery"], "es_bulk_size": 2},
        )
        runner = make_runner()
        claimed = runner.claim_next_job()
        assert claimed is not None
        self.assertEqual(claimed.pk, task.pk)
        seen_progress: list[dict] = []

        def fake_bulk(**kwargs):
            seen_progress.append(TaskQueue.objects.get(pk=task.pk).result or {})
            actions = list(kwargs["actions"])
            return len(actions), 0

        with (
            override_settings(ES_ONLY_INDEX_PUBLIC=False),
            patch.object(es_maintenance, "get_client", return_value=MagicMock()),
            patch("elasticsearch.helpers.bulk", side_effect=fake_bulk),
        ):
            runner.execute_job(claimed)

        task.refresh_from_db()
        self.assertEqual(task.status, TaskQueue.Status.COMPLETED, task.error_message)
        assert task.result is not None
        self.assertEqual(task.result["operations"], ["push_gallery"])
        self.assertEqual(task.result["steps"][0]["rows"], 3)
        self.assertEqual(task.result["steps"][0]["indexed"], 3)
        # While running, the task showed which operation it was on.
        self.assertEqual(seen_progress[0]["current"]["operation"], "push_gallery")

    def test_push_to_index_command_uses_the_same_operations(self) -> None:
        from django.core.management import call_command

        with (
            patch("elasticsearch.Elasticsearch", return_value=MagicMock()),
            patch.object(es_maintenance, "run_operations", return_value={"steps": []}) as run,
        ):
            call_command("push-to-index", "-rg", "-pg", "-rm", "-bs", "50")
        self.assertEqual(run.call_args.args[0], ["recreate_match", "recreate_gallery", "push_gallery"])
        self.assertEqual(run.call_args.kwargs["bulk_size"], 50)


@override_settings(COMPRESS_OFFLINE=False, COMPRESS_ENABLED=False)
class ElasticsearchMaintenanceViewTests(TestCase):
    staff: User
    regular: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.staff = make_user("es_staff", staff=True)
        cls.regular = make_user("es_regular")

    def setUp(self) -> None:
        self.url = reverse("viewer:elasticsearch-maintenance")
        self.run_url = reverse("viewer:elasticsearch-maintenance-run")

    def test_anonymous_and_regular_users_are_kept_out(self) -> None:
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.client.force_login(self.regular)
        response = self.client.get(self.url, follow=True)
        self.assertNotContains(response, "Rebuild all")
        self.client.post(self.run_url, {"preset": "push_gallery"})
        self.assertFalse(TaskQueue.objects.filter(task_type=es_maintenance.TASK_TYPE).exists())

    def test_page_without_elasticsearch(self) -> None:
        self.client.force_login(self.staff)
        with override_settings(ES_CLIENT=None):
            response = self.client.get(self.url)
            self.assertContains(response, "Elasticsearch isn't enabled in this process")
            self.client.post(self.run_url, {"preset": "push_gallery"})
        self.assertFalse(TaskQueue.objects.filter(task_type=es_maintenance.TASK_TYPE).exists())

    def test_page_with_a_cluster(self) -> None:
        self.client.force_login(self.staff)
        with override_settings(ES_CLIENT=fake_cluster_client(), ES_ENABLED=True):
            response = self.client.get(self.url)
        self.assertContains(response, "Elasticsearch Maintenance")
        self.assertContains(response, "8.19.25")
        self.assertContains(response, getattr(Gallery._meta, "es_index_name"))
        self.assertContains(response, 'value="rebuild_gallery"')
        self.assertContains(response, "node-1")
        self.assertNotContains(response, "someone_elses_index")
        self.assertContains(response, reverse("viewer:elasticsearch-maintenance"))

    def test_run_queues_one_task_with_the_operations(self) -> None:
        self.client.force_login(self.staff)
        with override_settings(ES_CLIENT=MagicMock()):
            response = self.client.post(self.run_url, {"preset": "rebuild_archive", "bulk_size": "250"})
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        task = TaskQueue.objects.get(task_type=es_maintenance.TASK_TYPE)
        self.assertEqual(task.options["es_operations"], ["recreate_archive", "push_archive"])
        self.assertEqual(task.options["es_bulk_size"], 250)
        self.assertEqual(task.user, self.staff)
        self.assertEqual(task.reason, "Rebuild archives")

    def test_htmx_run_answers_with_the_task_status_and_the_page_shows_it(self) -> None:
        self.client.force_login(self.staff)
        with override_settings(ES_CLIENT=fake_cluster_client(), ES_ENABLED=True):
            response = self.client.post(self.run_url, {"preset": "push_gallery"}, HTTP_HX_REQUEST="true")
            self.assertContains(response, "task-status")
            self.assertContains(response, "Pushing to index")
            task = TaskQueue.objects.get(task_type=es_maintenance.TASK_TYPE)

            page = self.client.get(self.url)
            self.assertContains(page, 'data-task-id="{}"'.format(task.pk))

            fragment = self.client.get(self.url, {"fragment": "tasks"})
        self.assertContains(fragment, "#{}".format(task.pk))
        self.assertContains(fragment, "Push galleries")
        self.assertContains(fragment, "fragment=tasks")  # keeps polling while the task is queued

    def test_unknown_operation_is_refused(self) -> None:
        self.client.force_login(self.staff)
        with override_settings(ES_CLIENT=MagicMock()):
            self.client.post(self.run_url, {"operations": ["drop_everything"]})
            self.client.get(self.run_url)
        self.assertFalse(TaskQueue.objects.filter(task_type=es_maintenance.TASK_TYPE).exists())


@unittest.skipUnless(es_available(), "Elasticsearch is not available")
class ElasticsearchMaintenanceLiveTests(TestCase):
    """Against a real cluster: rebuild the gallery index and read it back in the overview."""

    def test_rebuild_and_overview(self) -> None:
        GalleryFactory.create_batch(3)
        es_client = django_settings.ES_CLIENT
        assert es_client is not None
        with override_settings(ES_ONLY_INDEX_PUBLIC=False):
            result = es_maintenance.run_operations(["recreate_gallery", "push_gallery"], client=es_client, bulk_size=2)
            self.assertEqual(result["steps"][1]["indexed"], 3)
            es_client.indices.refresh(index=getattr(Gallery._meta, "es_index_name"))
            overview = es_maintenance.get_overview()

        self.assertTrue(overview["reachable"])
        self.assertIn(overview["health"]["status"], ("green", "yellow"))
        self.assertTrue(overview["nodes"])
        gallery = {row["key"]: row for row in overview["indices"]}["gallery"]
        self.assertTrue(gallery["exists"])
        self.assertEqual(gallery["docs"], 3)
        self.assertEqual(gallery["drift"], 0)
        self.assertTrue(gallery["mapping"]["ok"], gallery["mapping"])
        self.assertFalse(overview["errors"], overview["errors"])
        # The archive model stays untouched by a gallery rebuild.
        self.assertEqual(Archive.objects.count(), 0)
