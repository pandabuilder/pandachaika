"""Permission checks on collaborator views whose decorators were misplaced when collaborators.py was split."""

from django.test import Client, TestCase
from django.urls import reverse

from viewer.tests.support import make_user


class CollaboratorViewPermissionTests(TestCase):
    def _client_with_perms(self, *codenames: str) -> Client:
        client = Client()
        client.force_login(make_user("user_" + "_".join(codenames or ("none",)), *codenames))
        return client

    def assertRedirectsToLogin(self, response) -> None:
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("viewer:login"), response["Location"])

    def test_match_archives_requires_match_archive(self):
        url = reverse("viewer:match-archives")
        post_data = {"sel-1": "1", "clear_possible_matches": "1"}
        self.assertRedirectsToLogin(Client().get(url))
        self.assertRedirectsToLogin(Client().post(url, post_data))
        self.assertRedirectsToLogin(self._client_with_perms().post(url, post_data))
        self.assertEqual(self._client_with_perms("match_archive").get(url).status_code, 200)

    def test_archives_by_field_requires_manage_archive(self):
        url = reverse("viewer:archives-by-field")
        self.assertRedirectsToLogin(Client().get(url))
        self.assertRedirectsToLogin(self._client_with_perms().get(url))
        self.assertEqual(self._client_with_perms("manage_archive").get(url).status_code, 200)

    def test_upload_archive_only_requires_upload_permission(self):
        url = reverse("viewer:upload-archive")
        self.assertRedirectsToLogin(Client().get(url))
        self.assertEqual(self._client_with_perms("upload_with_metadata_archive").get(url).status_code, 200)

    def test_galleries_by_field_only_requires_manage_gallery(self):
        url = reverse("viewer:galleries-by-field")
        self.assertRedirectsToLogin(Client().get(url))
        self.assertEqual(self._client_with_perms("manage_gallery").get(url).status_code, 200)

    def test_unified_archive_update_batches_changes_and_logs_event(self):
        from viewer.models import Archive, ArchiveChange, EventLog, Gallery

        owner = make_user("archive_owner", "match_archive")
        gallery = Gallery.objects.create(gid="g-batch-1", provider="panda", title="Matched Gallery")
        archive = Archive.objects.create(title="Unmatched Archive", zipped="batch.zip", user=owner)
        collab_client = Client()
        collab_client.force_login(owner)

        url = reverse("viewer:col-archive-update-tool-id", args=(archive.pk, "select-as-match", gallery.pk))
        resp = collab_client.post(url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["gallery"], gallery.pk)
        # @batched_changes() should coalesce gallery/title changes into a single ArchiveChange row
        self.assertEqual(ArchiveChange.objects.filter(archive=archive).count(), 1)
        self.assertTrue(EventLog.objects.filter(action="MATCH_ARCHIVE", object_id=archive.pk).exists())

        # Plain user without match_archive is forbidden on both routes
        plain_client = self._client_with_perms()
        self.assertEqual(
            plain_client.post(
                reverse("viewer:archive-update-tool-id", args=(archive.pk, "select-as-match", gallery.pk)),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            ).status_code,
            403,
        )

    def test_unified_match_archives_gates_staff_and_delete_actions(self):
        from viewer.models import Archive
        from workers.models import TaskQueue

        owner = make_user("match_owner", "match_archive")
        archive = Archive.objects.create(title="Unmatched", zipped="u1.zip", user=owner)
        collab_client = Client()
        collab_client.force_login(owner)

        # Accessible on both canonical and legacy routes
        self.assertEqual(collab_client.get(reverse("viewer:match-archives")).status_code, 200)
        self.assertEqual(collab_client.get(reverse("viewer:archives-not-matched")).status_code, 200)

        # Delete & web-match POSTs do not enqueue tasks for collaborator lacking those permissions
        collab_client.post(
            reverse("viewer:match-archives"),
            {f"sel-{archive.pk}": str(archive.pk), "delete_archives": "1"},
        )
        collab_client.post(
            reverse("viewer:match-archives"),
            {f"sel-{archive.pk}": str(archive.pk), "create_possible_matches_web": ""},
        )
        self.assertEqual(TaskQueue.objects.filter(task_type__in=["delete_archive_worker", "web_match_worker"]).count(), 0)
