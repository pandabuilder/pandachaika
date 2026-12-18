import datetime
import hashlib
import hmac
import json
import smtplib
import socket
import typing
from unittest import mock

import requests
from django.contrib.auth.models import Permission, User
from django.core import mail
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core.base.setup import Settings
from viewer.models import (
    Archive,
    ArchiveManageEntry,
    DownloadEvent,
    Gallery,
    NotificationChannel,
    NotificationDelivery,
    WantedGallery,
)
from viewer.notifications import dispatch
from viewer.notifications.events import TEST, WANTED_GALLERY_FOUND
from viewer.notifications.webhook_guard import BlockedAddressError, WebhookGuard
from viewer.signals import wanted_gallery_found
from viewer.views import notifications as notifications_views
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
    @staticmethod
    def make_settings() -> Settings:
        crawler_settings = Settings(load_from_disk=False)
        crawler_settings.urls.main_webserver_url = "https://panda.example/"
        crawler_settings.notifications.enable = True
        return crawler_settings

    @staticmethod
    def make_user(username: str = "notified", wanted: bool = True) -> User:
        user = typing.cast(User, UserFactory(username=username))
        if wanted:
            grant(user, "wanted_gallery_found")
        # Clear the permission cache.
        return User.objects.get(pk=user.pk)

    @staticmethod
    def make_channel(user: User, kind: str = "pushover", **kwargs) -> NotificationChannel:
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
    user: User
    channel: NotificationChannel
    gallery: Gallery
    archive: Archive
    wanted: WantedGallery

    @classmethod
    def setUpTestData(cls):
        cls.user = cls.make_user()
        cls.channel = cls.make_channel(cls.user)
        cls.gallery = GalleryFactory()
        cls.archive = ArchiveFactory(gallery=cls.gallery, crc32="")
        cls.wanted = make_wanted(notify_when_found=True)

    def setUp(self):
        self.cs = self.make_settings()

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
    channel: NotificationChannel
    archive: Archive
    delivery: NotificationDelivery

    @classmethod
    def setUpTestData(cls):
        cls.channel = cls.make_channel(cls.make_user())
        cls.archive = ArchiveFactory(crc32="")
        cls.delivery = dispatch.queue_wanted_gallery_found(
            cls.archive.gallery, cls.archive, [make_wanted()], cls.make_settings()
        )[0]

    def setUp(self):
        self.cs = self.make_settings()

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


class SendMixin(NotificationTestMixin):
    user: User
    gallery: Gallery
    archive: Archive
    wanted: WantedGallery

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()  # type: ignore[misc]
        cls.user = cls.make_user()
        cls.gallery = GalleryFactory(title="Some gallery")
        cls.archive = ArchiveFactory(gallery=cls.gallery, title="Some archive", crc32="ABCD1234", filesize=2048, filecount=10)
        ArchiveManageEntry.objects.create(archive=cls.archive, mark_reason="wrong_file", mark_priority=4.3)
        cls.wanted = make_wanted(title="Wanted one", reason="collection")

    def setUp(self):
        super().setUp()  # type: ignore[misc]
        self.cs = self.make_settings()

    def queue(self, channel: NotificationChannel) -> NotificationDelivery:
        delivery = dispatch.queue_wanted_gallery_found(self.gallery, self.archive, [self.wanted], self.cs)[0]
        NotificationDelivery.objects.filter(pk=delivery.pk).update(status=Status.PENDING)
        return delivery

    def process(self) -> dispatch.DispatchResult:
        return dispatch.process_notifications(self.cs)


class SendTests(SendMixin, TestCase):
    @mock.patch("viewer.notifications.channels.requests.post")
    def test_pushover_sends_the_archive_message(self, post):
        post.return_value = response(200, {"status": 1})
        channel = self.make_channel(self.user, config={"user_key": "ukey1234", "token": "apptoken", "device": "phone"})
        delivery = self.queue(channel)

        result = self.process()

        self.assertEqual(result.sent, 1)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, Status.SENT)
        self.assertEqual(delivery.title, "Wanted found: Some archive")
        data = post.call_args.kwargs["data"]
        # The site it's sent from: the host of main_webserver_url, without a site_name.
        self.assertEqual(data["title"], "[panda.example] Wanted found: Some archive")
        self.assertEqual(post.call_args.kwargs["timeout"], self.cs.notifications.request_timeout)
        self.assertEqual(data["user"], "ukey1234")
        self.assertEqual(data["token"], "apptoken")
        self.assertEqual(data["device"], "phone")
        self.assertEqual(data["url"], "https://panda.example/archive/{}/".format(self.archive.pk))
        lines = data["message"].splitlines()
        # Why it was found first, then what it is, then where to see it.
        self.assertEqual(lines[0], "Wanted: Wanted one (collection)")
        self.assertIn("10 pages · 2.0\xa0KB", lines[1])
        self.assertIn("Marks: wrong_file", lines)
        self.assertIn("Gallery: https://panda.example/gallery/{}/".format(self.gallery.pk), lines)
        self.assertTrue(lines[-1].startswith("Tags: ") or lines[-1].startswith("Source: "), lines)
        # The archive is the link of the message, not repeated in it.
        self.assertNotIn("/archive/", data["message"])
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
        self.assertEqual(payload["site"], {"name": "panda.example", "url": "https://panda.example/"})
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
        self.assertEqual(mail.outbox[0].subject, "[panda.example] Wanted found: Some archive")
        self.assertIn("Wanted: Wanted one (collection)", mail.outbox[0].body)
        self.assertIn("Open archive: https://panda.example/archive/{}/".format(self.archive.pk), mail.outbox[0].body)
        self.assertIn("Sent by panda.example (https://panda.example/).", mail.outbox[0].body)

    def test_site_name_setting(self):
        self.cs.mail_logging.enable = True
        self.cs.urls.site_name = "Panda backup"
        self.queue(self.make_channel(self.user, kind="email"))

        self.assertEqual(self.process().sent, 1)
        self.assertEqual(mail.outbox[0].subject, "[Panda backup] Wanted found: Some archive")

    def test_no_site_without_name_or_url(self):
        self.cs.mail_logging.enable = True
        self.cs.urls.main_webserver_url = ""
        self.queue(self.make_channel(self.user, kind="email"))

        self.assertEqual(self.process().sent, 1)
        self.assertEqual(mail.outbox[0].subject, "Wanted found: Some archive")
        self.assertNotIn("Sent by", mail.outbox[0].body)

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
    user: User

    @classmethod
    def setUpTestData(cls):
        cls.user = cls.make_user()

    def setUp(self):
        self.client.force_login(self.user)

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
        client = Client()
        client.force_login(user)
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
        self.assertEqual(post.call_args.kwargs["data"]["title"], "[panda.example] Test notification")


def addrinfo(*addresses: str) -> list[tuple]:
    return [(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443)) for address in addresses]


class WebhookGuardTests(SimpleTestCase):
    def test_inactive_guard_checks_nothing(self):
        guard = WebhookGuard(False)
        with mock.patch("socket.getaddrinfo") as getaddrinfo:
            guard.check_url("http://127.0.0.1/hook")
        getaddrinfo.assert_not_called()

    def test_blocks_non_public_addresses(self):
        guard = WebhookGuard(True)
        for address in (
            "127.0.0.1",
            "10.1.2.3",
            "172.16.0.1",
            "192.168.1.10",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "224.0.0.1",
            "::1",
            "fc00::1",
            "fe80::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
        ):
            with self.subTest(address=address), self.assertRaises(BlockedAddressError):
                host = "[{}]".format(address) if ":" in address else address
                guard.check_url("http://{}/hook".format(host))

    def test_allows_public_addresses(self):
        guard = WebhookGuard(True)
        guard.check_url("https://1.1.1.1/hook")
        guard.check_url("https://[2606:4700:4700::1111]/hook")

    @mock.patch("socket.getaddrinfo")
    def test_host_names_are_resolved_and_every_address_is_checked(self, getaddrinfo):
        guard = WebhookGuard(True)
        getaddrinfo.return_value = addrinfo("93.184.216.34")
        guard.check_url("https://hooks.example/x")
        getaddrinfo.return_value = addrinfo("93.184.216.34", "10.0.0.5")
        with self.assertRaisesMessage(BlockedAddressError, "hooks.example resolves to 10.0.0.5"):
            guard.check_url("https://hooks.example/x")

    @mock.patch("socket.getaddrinfo", return_value=addrinfo("192.168.1.10"))
    def test_allowed_hosts(self, getaddrinfo):
        guard = WebhookGuard(True, ["HomeAssistant.lan", "*.home.lan", "10.0.0.0/8", "fd00::1"])
        guard.check_url("https://homeassistant.lan:8123/api/webhook/x")
        guard.check_url("https://ntfy.home.lan/x")
        guard.check_url("http://10.20.30.40/x")
        guard.check_url("http://[fd00::1]/x")
        getaddrinfo.assert_not_called()
        with self.assertRaises(BlockedAddressError):
            guard.check_url("https://home.lan/x")
        with self.assertRaises(BlockedAddressError):
            guard.check_url("https://other.lan/x")
        # An allowed network also covers names that resolve into it.
        getaddrinfo.return_value = addrinfo("10.0.0.5")
        guard.check_url("https://nas.lan/x")

    def test_invalid_allowed_networks_are_rejected_by_the_settings(self):
        crawler_settings = Settings(load_from_disk=False)
        with self.assertRaises(ValueError):
            crawler_settings.notifications.webhook_allowed_hosts = ["10.0.0.0/33"]
        crawler_settings.notifications.webhook_allowed_hosts = [" ha.lan ", "", "192.168.1.0/24"]
        self.assertEqual(crawler_settings.notifications.webhook_allowed_hosts, ["ha.lan", "192.168.1.0/24"])

    def test_session_checks_the_address_it_connects_to(self):
        # What a rebound name would lead to: the connection itself is checked, not only the earlier lookup.
        with socket.create_server(("127.0.0.1", 0)) as server:
            url = "http://127.0.0.1:{}/hook".format(server.getsockname()[1])
            with WebhookGuard(True).session() as session, self.assertRaises(BlockedAddressError):
                session.post(url, timeout=2)
            with WebhookGuard(True, ["127.0.0.1"]).session() as session, self.assertRaises(requests.ReadTimeout):
                session.post(url, timeout=0.5)


class WebhookGuardSendTests(SendMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        grant(cls.user, "use_webhook_notifications")
        cls.user = User.objects.get(pk=cls.user.pk)

    def setUp(self):
        super().setUp()
        self.cs.notifications.webhook_block_private_addresses = True

    @mock.patch("viewer.notifications.channels.requests.post")
    def test_private_webhook_fails_without_retry(self, post):
        channel = self.make_channel(self.user, kind="webhook", config={"url": "http://169.254.169.254/latest/meta-data/"})
        delivery = self.queue(channel)

        self.process()

        post.assert_not_called()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, Status.FAILED)
        self.assertIn("169.254.169.254 is a private or local address", delivery.last_error)

    @mock.patch("socket.getaddrinfo", return_value=addrinfo("93.184.216.34"))
    @mock.patch("viewer.notifications.channels.requests.Session.post")
    def test_public_webhook_is_sent_through_the_guarded_session(self, session_post, getaddrinfo):
        session_post.return_value = response(204)
        channel = self.make_channel(self.user, kind="webhook")
        self.queue(channel)

        self.assertEqual(self.process().sent, 1)
        self.assertEqual(session_post.call_args.args[0], "https://hooks.example/x")

    def test_connection_to_a_private_address_is_blocked(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            url = "http://127.0.0.1:{}/hook".format(server.getsockname()[1])
            channel = self.make_channel(self.user, kind="webhook", config={"url": url})
            delivery = self.queue(channel)
            # As if the name resolved to a public address for the check, and to 127.0.0.1 for the request.
            with mock.patch.object(WebhookGuard, "check_url"):
                self.process()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, Status.FAILED)
        self.assertIn("127.0.0.1 is a private or local address", delivery.last_error)


class WebhookGuardFormTests(NotificationTestMixin, TestCase):
    user: User

    @classmethod
    def setUpTestData(cls):
        user = cls.make_user()
        grant(user, "use_webhook_notifications")
        cls.user = User.objects.get(pk=user.pk)

    def setUp(self):
        self.client.force_login(self.user)
        notification_settings = notifications_views.crawler_settings.notifications
        for name, value in (("webhook_block_private_addresses", True), ("webhook_allowed_hosts", ["ha.lan"])):
            patcher = mock.patch.object(notification_settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.url = reverse("viewer:notification-channel-new", args=["webhook"])
        self.data = {"name": "Hook", "enabled": "on", "event_types": [WANTED_GALLERY_FOUND]}

    def test_private_url_is_refused(self):
        response = self.client.post(self.url, {**self.data, "webhook_url": "http://127.0.0.1:8000/hook"})
        self.assertContains(response, "127.0.0.1 is a private or local address")
        self.assertFalse(NotificationChannel.objects.exists())

    def test_allowed_host_is_saved(self):
        self.client.post(self.url, {**self.data, "webhook_url": "https://ha.lan/hook"})
        self.assertEqual(NotificationChannel.objects.get().config, {"url": "https://ha.lan/hook"})

    @mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("no such host"))
    def test_unresolvable_url_is_saved(self, getaddrinfo):
        self.client.post(self.url, {**self.data, "webhook_url": "https://hooks.example/x"})
        self.assertTrue(NotificationChannel.objects.exists())

    def test_form_says_private_addresses_are_refused(self):
        self.assertContains(self.client.get(self.url), "doesn&#x27;t send webhooks to private or local addresses")


class SendMassHtmlMailTests(SimpleTestCase):
    def test_sends_html_alternative_via_default_mailer(self):
        from viewer.utils.functions import send_mass_html_mail

        sent = send_mass_html_mail(
            (("Hello", "plain body", "<p>html body</p>", "sender@example.com", ("user@example.com",)),)
        )
        self.assertEqual(sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.subject, "Hello")
        self.assertEqual(msg.body, "plain body")
        self.assertEqual(msg.to, ["user@example.com"])
        self.assertEqual(msg.alternatives, [("<p>html body</p>", "text/html")])

    @override_settings(
        MAILERS={
            "default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"},
            "dummy": {"BACKEND": "django.core.mail.backends.dummy.EmailBackend"},
        }
    )
    def test_using_selects_named_mailer(self):
        from viewer.utils.functions import send_mass_html_mail

        sent = send_mass_html_mail(
            (("Hello", "plain", "<p>html</p>", "sender@example.com", ("user@example.com",)),),
            using="dummy",
        )
        self.assertEqual(sent, 1)
        self.assertEqual(mail.outbox, [])

    def test_fail_silently_suppresses_smtp_and_os_errors_only(self):
        from viewer.utils.functions import send_mass_html_mail

        sample = (("Hello", "plain", "<p>html</p>", "sender@example.com", ("user@example.com",)),)
        for exc in (smtplib.SMTPException("smtp down"), OSError("network down")):
            fake_mailer = mock.Mock()
            fake_mailer.send_messages.side_effect = exc
            with mock.patch("viewer.utils.functions.mailers") as mock_mailers:
                mock_mailers.default = fake_mailer
                self.assertEqual(send_mass_html_mail(sample, fail_silently=True), 0)
                with self.assertRaises(type(exc)):
                    send_mass_html_mail(sample, fail_silently=False)

        fake_mailer = mock.Mock()
        fake_mailer.send_messages.side_effect = ValueError("bad header")
        with mock.patch("viewer.utils.functions.mailers") as mock_mailers:
            mock_mailers.default = fake_mailer
            with self.assertRaises(ValueError):
                send_mass_html_mail(sample, fail_silently=True)
