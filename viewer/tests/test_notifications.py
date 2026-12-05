import datetime
import hashlib
import hmac
import json
import typing
from unittest import mock

import requests
from django.contrib.auth.models import Permission, User
from django.core import mail
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from core.base.setup import Settings
from viewer.models import (
    ArchiveManageEntry,
    DownloadEvent,
    Gallery,
    NotificationChannel,
    NotificationDelivery,
    WantedGallery,
)
from viewer.notifications import dispatch
from viewer.notifications.events import TEST, WANTED_GALLERY_FOUND
from viewer.signals import wanted_gallery_found
from viewer.tests.factories import ArchiveFactory, GalleryFactory, UserFactory

Status = NotificationDelivery.Status


def grant(user: User, codename: str) -> None:
    user.user_permissions.add(Permission.objects.get(codename=codename, content_type__app_label="viewer"))


def make_wanted(**kwargs) -> WantedGallery:
    kwargs.setdefault("title", "Wanted")
    return WantedGallery.objects.create(**kwargs)


def response(status_code: int, payload: dict | None = None) -> mock.Mock:
    resp = mock.Mock(spec=requests.Response)
    resp.status_code = status_code
    resp.text = json.dumps(payload or {})
    resp.json.return_value = payload or {}
    return resp


class NotificationTestMixin:
    def make_settings(self) -> Settings:
        crawler_settings = Settings(load_from_disk=False)
        crawler_settings.urls.main_webserver_url = "https://panda.example/"
        crawler_settings.notifications.enable = True
        return crawler_settings

    def make_user(self, username: str = "notified", wanted: bool = True) -> User:
        user = typing.cast(User, UserFactory(username=username))
        if wanted:
            grant(user, "wanted_gallery_found")
        # Clear the permission cache.
        return User.objects.get(pk=user.pk)

    def make_channel(self, user: User, kind: str = "pushover", **kwargs) -> NotificationChannel:
        config = kwargs.pop("config", None)
        if config is None:
            config = {"pushover": {"user_key": "ukey1234", "token": "apptoken"}, "webhook": {"url": "https://hooks.example/x"}}.get(kind, {})
        return NotificationChannel.objects.create(
            user=user,
            name=kwargs.pop("name", kind),
            kind=kind,
            config=config,
            event_types=kwargs.pop("event_types", [WANTED_GALLERY_FOUND]),
            **kwargs,
        )


class QueueTests(NotificationTestMixin, TestCase):
    def setUp(self):
        self.cs = self.make_settings()
        self.user = self.make_user()
        self.channel = self.make_channel(self.user)
        self.gallery = GalleryFactory()
        self.archive = ArchiveFactory(gallery=self.gallery, crc32="")
        self.wanted = make_wanted(notify_when_found=True)

    def test_queues_one_waiting_delivery_per_archive_and_merges_wanted_galleries(self):
        other_wanted = make_wanted(notify_when_found=True)
        dispatch.queue_wanted_gallery_found(self.gallery, self.archive, [self.wanted], self.cs)
        dispatch.queue_wanted_gallery_found(self.gallery, self.archive, [other_wanted], self.cs)

        delivery = NotificationDelivery.objects.get()
        self.assertEqual(delivery.status, Status.WAITING)
        self.assertEqual(delivery.archive, self.archive)
        self.assertEqual(delivery.event_type, WANTED_GALLERY_FOUND)
        self.assertEqual(delivery.context["wanted_gallery_ids"], [self.wanted.pk, other_wanted.pk])

    def test_without_archive_it_is_pending_right_away(self):
        dispatch.queue_wanted_gallery_found(self.gallery, None, [self.wanted], self.cs)
        self.assertEqual(NotificationDelivery.objects.get().status, Status.PENDING)

    def test_skips_wanted_galleries_without_notify_when_found(self):
        quiet = make_wanted(notify_when_found=False)
        dispatch.queue_wanted_gallery_found(self.gallery, self.archive, [quiet], self.cs)
        self.assertFalse(NotificationDelivery.objects.exists())

    def test_skips_channels_not_subscribed_disabled_or_without_permission(self):
        self.channel.delete()
        self.make_channel(self.user, event_types=[])
        self.make_channel(self.user, enabled=False)
        self.make_channel(self.make_user("no_perm", wanted=False))
        self.make_channel(self.user, kind="webhook")  # needs use_webhook_notifications
        dispatch.queue_wanted_gallery_found(self.gallery, self.archive, [self.wanted], self.cs)
        self.assertFalse(NotificationDelivery.objects.exists())

    def test_nothing_is_queued_when_notifications_are_disabled(self):
        self.cs.notifications.enable = False
        dispatch.queue_wanted_gallery_found(self.gallery, self.archive, [self.wanted], self.cs)
        self.assertFalse(NotificationDelivery.objects.exists())

    def test_wanted_gallery_found_signal_queues_it(self):
        wanted_gallery_found.send(
            sender=Gallery, gallery=self.gallery, archive=self.archive, wanted_gallery_list=[self.wanted]
        )
        self.assertEqual(NotificationDelivery.objects.get().channel, self.channel)


class ReleaseWaitingTests(NotificationTestMixin, TestCase):
    def setUp(self):
        self.cs = self.make_settings()
        self.channel = self.make_channel(self.make_user())
        self.archive = ArchiveFactory(crc32="")
        self.delivery = dispatch.queue_wanted_gallery_found(
            self.archive.gallery, self.archive, [make_wanted()], self.cs
        )[0]

    def run_release(self, now=None) -> dispatch.DispatchResult:
        result = dispatch.DispatchResult()
        dispatch.release_waiting(self.cs, now or timezone.now(), result)
        self.delivery.refresh_from_db()
        return result

    def test_waits_while_the_download_is_in_progress(self):
        self.archive.crc32 = "ABCD1234"
        self.archive.save()
        DownloadEvent.objects.create(name="dl", method="torrent", agent="test", download_id="1", archive=self.archive)
        self.run_release()
        self.assertEqual(self.delivery.status, Status.WAITING)

    def test_waits_until_the_archive_has_its_file(self):
        self.run_release()
        self.assertEqual(self.delivery.status, Status.WAITING)

    def test_released_once_the_download_finished(self):
        event = DownloadEvent.objects.create(name="dl", method="torrent", agent="test", download_id="1", archive=self.archive)
        event.finish_download()
        event.save()
        self.archive.crc32 = "ABCD1234"
        self.archive.save()
        result = self.run_release()
        self.assertEqual(result.released, 1)
        self.assertEqual(self.delivery.status, Status.PENDING)

    def test_cancelled_when_the_download_failed(self):
        event = DownloadEvent.objects.create(name="dl", method="torrent", agent="test", download_id="1", archive=self.archive)
        event.set_as_failed("boom")
        event.save()
        self.archive.refresh_from_db()
        self.run_release()
        self.assertEqual(self.delivery.status, Status.CANCELLED)

    def test_cancelled_when_the_archive_is_deleted(self):
        self.archive.delete()
        self.run_release()
        self.assertEqual(self.delivery.status, Status.CANCELLED)

    def test_cancelled_after_waiting_too_long(self):
        self.run_release(now=timezone.now() + datetime.timedelta(hours=self.cs.notifications.wait_for_archive_hours + 1))
        self.assertEqual(self.delivery.status, Status.CANCELLED)


class SendTests(NotificationTestMixin, TestCase):
    def setUp(self):
        self.cs = self.make_settings()
        self.user = self.make_user()
        self.gallery = GalleryFactory(title="Some gallery")
        self.archive = ArchiveFactory(gallery=self.gallery, title="Some archive", crc32="ABCD1234", filesize=2048, filecount=10)
        ArchiveManageEntry.objects.create(archive=self.archive, mark_reason="wrong_file", mark_priority=4.3)
        self.wanted = make_wanted(title="Wanted one", reason="collection")

    def queue(self, channel: NotificationChannel) -> NotificationDelivery:
        delivery = dispatch.queue_wanted_gallery_found(self.gallery, self.archive, [self.wanted], self.cs)[0]
        NotificationDelivery.objects.filter(pk=delivery.pk).update(status=Status.PENDING)
        return delivery

    def process(self) -> dispatch.DispatchResult:
        return dispatch.process_notifications(self.cs)

    @mock.patch("viewer.notifications.channels.requests.post")
    def test_pushover_sends_the_archive_message(self, post):
        post.return_value = response(200, {"status": 1})
        channel = self.make_channel(self.user, config={"user_key": "ukey1234", "token": "apptoken", "device": "phone"})
        delivery = self.queue(channel)

        result = self.process()

        self.assertEqual(result.sent, 1)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, Status.SENT)
        self.assertEqual(delivery.title, "Wanted gallery found")
        data = post.call_args.kwargs["data"]
        self.assertEqual(post.call_args.kwargs["timeout"], self.cs.notifications.request_timeout)
        self.assertEqual(data["user"], "ukey1234")
        self.assertEqual(data["token"], "apptoken")
        self.assertEqual(data["device"], "phone")
        self.assertEqual(data["url"], "https://panda.example/archive/{}/".format(self.archive.pk))
        self.assertIn("Title: Some archive", data["message"])
        self.assertIn("CRC32 ABCD1234", data["message"])
        self.assertIn("(Wanted one, collection)", data["message"])
        self.assertIn("Marks: wrong_file", data["message"])
        channel.refresh_from_db()
        self.assertIsNotNone(channel.last_sent_at)

    @mock.patch("viewer.notifications.channels.requests.post")
    def test_pushover_uses_the_server_token(self, post):
        post.return_value = response(200, {"status": 1})
        self.cs.notifications.pushover_app_token = "servertoken"
        self.queue(self.make_channel(self.user, config={"user_key": "ukey1234"}))
        self.process()
        self.assertEqual(post.call_args.kwargs["data"]["token"], "servertoken")

    @mock.patch("viewer.notifications.channels.requests.post")
    def test_client_errors_fail_without_retry(self, post):
        post.return_value = response(400, {"status": 0, "errors": ["user identifier is invalid"]})
        channel = self.make_channel(self.user)
        delivery = self.queue(channel)

        result = self.process()

        self.assertEqual(result.failed, 1)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, Status.FAILED)
        self.assertIn("user identifier is invalid", delivery.last_error)
        channel.refresh_from_db()
        self.assertIn("user identifier is invalid", channel.last_error)

    @mock.patch("viewer.notifications.channels.requests.post")
    def test_outages_are_retried_with_backoff_then_fail(self, post):
        post.side_effect = requests.ConnectionError("no route")
        self.cs.notifications.max_attempts = 2
        delivery = self.queue(self.make_channel(self.user))

        self.assertEqual(self.process().retried, 1)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, Status.PENDING)
        self.assertEqual(delivery.attempts, 1)
        self.assertGreater(delivery.next_attempt_at, timezone.now())
        # Not due yet.
        self.assertEqual(self.process().retried, 0)

        NotificationDelivery.objects.filter(pk=delivery.pk).update(next_attempt_at=timezone.now())
        post.side_effect = None
        post.return_value = response(503)
        self.assertEqual(self.process().failed, 1)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, Status.FAILED)
        self.assertEqual(delivery.attempts, 2)

    @mock.patch("viewer.notifications.channels.requests.post")
    def test_cancelled_when_the_user_lost_the_permission(self, post):
        delivery = self.queue(self.make_channel(self.user))
        self.user.user_permissions.clear()
        self.process()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, Status.CANCELLED)
        post.assert_not_called()

    @mock.patch("viewer.notifications.channels.requests.post")
    def test_signed_json_webhook(self, post):
        post.return_value = response(204)
        grant(self.user, "use_webhook_notifications")
        self.user = User.objects.get(pk=self.user.pk)
        channel = self.make_channel(self.user, kind="webhook", config={"url": "https://hooks.example/x", "secret": "s3cret"})
        delivery = self.queue(channel)

        self.assertEqual(self.process().sent, 1)

        body = post.call_args.kwargs["data"]
        headers = post.call_args.kwargs["headers"]
        expected = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-Panda-Signature"], "sha256={}".format(expected))
        self.assertEqual(headers["X-Panda-Event"], WANTED_GALLERY_FOUND)
        payload = json.loads(body)
        self.assertEqual(payload["delivery_id"], delivery.pk)
        self.assertEqual(payload["data"]["archive"]["crc32"], "ABCD1234")
        self.assertEqual(payload["data"]["archive"]["marks"][0]["reason"], "wrong_file")
        self.assertEqual(payload["data"]["gallery"]["id"], self.gallery.pk)
        self.assertEqual(payload["data"]["wanted_galleries"][0]["reason"], "collection")
        self.assertNotIn("verify", post.call_args.kwargs)

    @mock.patch("viewer.notifications.channels.requests.post")
    def test_webhook_can_skip_certificate_verification(self, post):
        post.return_value = response(200)
        grant(self.user, "use_webhook_notifications")
        self.user = User.objects.get(pk=self.user.pk)
        channel = self.make_channel(
            self.user, kind="webhook", config={"url": "https://homeassistant.lan:8123/api/webhook/x", "skip_tls_verify": True}
        )
        self.queue(channel)

        self.assertEqual(self.process().sent, 1)
        self.assertIs(post.call_args.kwargs["verify"], False)

    def test_email_channel(self):
        self.cs.mail_logging.enable = True
        self.cs.mail_logging.from_ = "panda@example.com"
        self.queue(self.make_channel(self.user, kind="email"))

        self.assertEqual(self.process().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.user.email])
        self.assertEqual(mail.outbox[0].subject, "Wanted gallery found")
        self.assertIn("Some archive", mail.outbox[0].body)

    def test_email_channel_fails_without_mail_settings(self):
        self.cs.mail_logging.enable = False
        delivery = self.queue(self.make_channel(self.user, kind="email"))
        self.assertEqual(self.process().failed, 1)
        delivery.refresh_from_db()
        self.assertIn("mail_logging", delivery.last_error)

    @mock.patch("viewer.notifications.channels.requests.post")
    def test_a_delivery_claimed_by_another_process_is_skipped(self, post):
        delivery = self.queue(self.make_channel(self.user))
        self.assertTrue(dispatch.claim(delivery.pk, timezone.now()))
        self.process()
        post.assert_not_called()

    def test_prunes_old_finished_deliveries(self):
        delivery = self.queue(self.make_channel(self.user))
        old = timezone.now() - datetime.timedelta(days=self.cs.notifications.history_days + 1)
        NotificationDelivery.objects.filter(pk=delivery.pk).update(status=Status.SENT, create_date=old)
        self.assertEqual(self.process().pruned, 1)
        self.assertFalse(NotificationDelivery.objects.exists())


class NotificationViewsTests(NotificationTestMixin, TestCase):
    def setUp(self):
        self.user = self.make_user()
        self.user.set_password("password123")
        self.user.save()
        self.client = Client()
        self.client.login(username=self.user.username, password="password123")

    def test_page_lists_channels_and_kinds(self):
        self.make_channel(self.user, name="My phone")
        response = self.client.get(reverse("viewer:notification-settings"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "My phone")
        self.assertContains(response, reverse("viewer:notification-channel-new", args=["pushover"]))
        self.assertNotContains(response, reverse("viewer:notification-channel-new", args=["webhook"]))

    def test_requires_login(self):
        response = Client().get(reverse("viewer:notification-settings"))
        self.assertEqual(response.status_code, 302)

    def test_create_and_edit_pushover_channel_keeps_the_token(self):
        url = reverse("viewer:notification-channel-new", args=["pushover"])
        response = self.client.post(
            url,
            {
                "name": "Phone",
                "enabled": "on",
                "event_types": [WANTED_GALLERY_FOUND],
                "pushover_user_key": "ukey",
                "pushover_token": "tok",
                "pushover_priority": "0",
            },
        )
        self.assertRedirects(response, reverse("viewer:notification-settings"), fetch_redirect_response=False)
        channel = NotificationChannel.objects.get()
        self.assertEqual(channel.user, self.user)
        self.assertEqual(channel.config["token"], "tok")
        self.assertEqual(channel.event_types, [WANTED_GALLERY_FOUND])

        edit_url = reverse("viewer:notification-channel-edit", args=[channel.pk])
        page = self.client.get(edit_url)
        self.assertNotContains(page, 'value="tok"')
        self.client.post(
            edit_url,
            {"name": "Phone 2", "enabled": "on", "event_types": [WANTED_GALLERY_FOUND], "pushover_user_key": "ukey2", "pushover_priority": "1"},
        )
        channel.refresh_from_db()
        self.assertEqual(channel.name, "Phone 2")
        self.assertEqual(channel.config, {"user_key": "ukey2", "token": "tok", "priority": 1})

    def test_pushover_needs_a_token_when_the_server_has_none(self):
        response = self.client.post(
            reverse("viewer:notification-channel-new", args=["pushover"]),
            {"name": "Phone", "enabled": "on", "pushover_user_key": "ukey", "pushover_priority": "0"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(NotificationChannel.objects.exists())

    def test_webhook_needs_the_permission(self):
        response = self.client.get(reverse("viewer:notification-channel-new", args=["webhook"]))
        self.assertEqual(response.status_code, 403)

    def test_webhook_certificate_verification_setting(self):
        grant(self.user, "use_webhook_notifications")
        url = reverse("viewer:notification-channel-new", args=["webhook"])
        data = {"name": "HA", "enabled": "on", "event_types": [WANTED_GALLERY_FOUND], "webhook_url": "https://ha.lan/hook"}
        self.client.post(url, {**data, "webhook_skip_tls_verify": "on"})
        channel = NotificationChannel.objects.get()
        self.assertEqual(channel.config, {"url": "https://ha.lan/hook", "skip_tls_verify": True})

        edit_url = reverse("viewer:notification-channel-edit", args=[channel.pk])
        self.assertContains(self.client.get(edit_url), 'id="id_webhook_skip_tls_verify" checked')
        self.client.post(edit_url, data)
        channel.refresh_from_db()
        self.assertEqual(channel.config, {"url": "https://ha.lan/hook"})

    def test_events_the_user_cant_receive_are_not_saved(self):
        user = self.make_user("no_perm_user", wanted=False)
        user.set_password("password123")
        user.save()
        client = Client()
        client.login(username=user.username, password="password123")
        client.post(
            reverse("viewer:notification-channel-new", args=["email"]),
            {"name": "Mail", "enabled": "on", "event_types": [WANTED_GALLERY_FOUND]},
        )
        self.assertFalse(NotificationChannel.objects.filter(event_types__contains=[WANTED_GALLERY_FOUND]).exists())

    def test_actions(self):
        channel = self.make_channel(self.user)
        test_url = reverse("viewer:notification-channel-action", args=[channel.pk, "test"])
        self.client.post(test_url)
        delivery = NotificationDelivery.objects.get()
        self.assertEqual((delivery.event_type, delivery.status), (TEST, Status.PENDING))

        self.client.post(reverse("viewer:notification-channel-action", args=[channel.pk, "toggle"]))
        channel.refresh_from_db()
        self.assertFalse(channel.enabled)

        self.client.post(reverse("viewer:notification-channel-action", args=[channel.pk, "delete"]))
        self.assertFalse(NotificationChannel.objects.exists())

    def test_other_users_channels_are_not_reachable(self):
        channel = self.make_channel(self.make_user("someone_else"))
        self.assertEqual(self.client.get(reverse("viewer:notification-channel-edit", args=[channel.pk])).status_code, 404)
        response = self.client.post(reverse("viewer:notification-channel-action", args=[channel.pk, "delete"]))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(NotificationChannel.objects.filter(pk=channel.pk).exists())

    @mock.patch("viewer.notifications.channels.requests.post")
    def test_test_notification_is_sent_by_the_dispatcher(self, post):
        post.return_value = response(200, {"status": 1})
        channel = self.make_channel(self.user)
        self.client.post(reverse("viewer:notification-channel-action", args=[channel.pk, "test"]))
        dispatch.process_notifications(self.make_settings())
        self.assertEqual(NotificationDelivery.objects.get().status, Status.SENT)
        self.assertEqual(post.call_args.kwargs["data"]["title"], "Test notification")
