"""Where notifications are sent: each channel kind turns a ``NotificationMessage`` into a request to its service.

To add a channel kind: add it to ``NotificationChannel.Kind``, subclass ``BaseChannel`` here (and register it in
``CHANNEL_TYPES``), and add its settings to ``viewer.notifications.forms.NotificationChannelForm``.
"""

import hashlib
import hmac
import json
import logging
import smtplib
import typing
import warnings
from urllib.parse import urlsplit

import requests
import urllib3
from django.utils import timezone

from viewer.notifications.events import NotificationMessage
from viewer.notifications.webhook_guard import BlockedAddressError, WebhookGuard

if typing.TYPE_CHECKING:
    from core.base.setup import Settings
    from viewer.models import NotificationChannel, NotificationDelivery

logger = logging.getLogger(__name__)

PUSHOVER_API_URL = "https://api.pushover.net/1/messages.json"
USER_AGENT = "PandaBackup-Notifications/1.0"


class DeliveryError(Exception):
    """The notification couldn't be sent. ``retryable``: the problem may go away (outage, timeout, rate limit)."""

    def __init__(self, message: str, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


def post(url: str, timeout: float, session: requests.Session | None = None, **kwargs: typing.Any) -> requests.Response:
    headers = {"User-Agent": USER_AGENT, **kwargs.pop("headers", {})}
    sender = session.post if session is not None else requests.post
    try:
        return sender(url, timeout=timeout, headers=headers, allow_redirects=False, **kwargs)
    except BlockedAddressError as e:
        raise DeliveryError(str(e), retryable=False) from e
    except requests.RequestException as e:
        raise DeliveryError("Request failed: {}".format(e)) from e


def check_response(response: requests.Response, service: str, detail: str = "") -> None:
    if 200 <= response.status_code < 300:
        return
    retryable = response.status_code == 429 or response.status_code >= 500
    if not detail:
        detail = (response.text or "").strip()[:300]
    raise DeliveryError(
        "{} answered HTTP {}{}".format(service, response.status_code, ": {}".format(detail) if detail else ""),
        retryable=retryable,
    )


class BaseChannel:
    kind: typing.ClassVar[str]
    label: typing.ClassVar[str]
    icon: typing.ClassVar[str]
    # Permission ("app_label.codename") the user needs to use this kind of channel. None: anyone.
    permission: typing.ClassVar[str | None] = None

    def __init__(self, channel: "NotificationChannel", crawler_settings: "Settings") -> None:
        self.channel = channel
        self.config: dict[str, typing.Any] = channel.config or {}
        self.settings = crawler_settings

    @property
    def timeout(self) -> float:
        return float(self.settings.notifications.request_timeout)

    def send(self, message: NotificationMessage, delivery: "NotificationDelivery") -> None:
        """Send the message, or raise ``DeliveryError``."""
        raise NotImplementedError

    @classmethod
    def summary(cls, config: dict[str, typing.Any]) -> str:
        """Short description of where it sends, without secrets."""
        return ""


class PushoverChannel(BaseChannel):
    kind = "pushover"
    label = "Pushover"
    icon = "fas fa-mobile-alt"

    def send(self, message: NotificationMessage, delivery: "NotificationDelivery") -> None:
        token = self.config.get("token") or self.settings.notifications.pushover_app_token
        user_key = self.config.get("user_key")
        if not token:
            raise DeliveryError("No Pushover application token (set one on the channel, or notifications.pushover_app_token).", retryable=False)
        if not user_key:
            raise DeliveryError("No Pushover user key.", retryable=False)
        payload: dict[str, typing.Any] = {
            "token": token,
            "user": user_key,
            "title": message.display_title[:250],
            "message": (message.message or message.title)[:1024],
        }
        if message.url:
            payload["url"] = message.url[:512]
            payload["url_title"] = (message.url_title or message.url)[:100]
        for field in ("device", "sound"):
            if self.config.get(field):
                payload[field] = self.config[field]
        if self.config.get("priority") not in (None, "", 0, "0"):
            payload["priority"] = int(self.config["priority"])

        response = post(PUSHOVER_API_URL, self.timeout, data=payload)
        detail = ""
        try:
            errors = response.json().get("errors")
            if errors:
                detail = "; ".join(str(x) for x in errors)
        except ValueError:
            pass
        check_response(response, "Pushover", detail)

    @classmethod
    def summary(cls, config: dict[str, typing.Any]) -> str:
        user_key = str(config.get("user_key") or "")
        text = "user …{}".format(user_key[-4:]) if user_key else "no user key"
        if config.get("device"):
            text += ", device {}".format(config["device"])
        return text


class WebhookChannel(BaseChannel):
    """POSTs the notification as JSON (the event, a text message and the structured data), signed with ``secret``."""

    kind = "webhook"
    label = "Webhook"
    icon = "fas fa-plug"
    permission = "viewer.use_webhook_notifications"

    def body(self, message: NotificationMessage, delivery: "NotificationDelivery") -> dict[str, typing.Any]:
        return {
            "event": message.event_type,
            "delivery_id": delivery.pk,
            "sent_at": timezone.now().isoformat(),
            "title": message.title,
            "message": message.message,
            "url": message.url,
            "site": {"name": message.site, "url": message.site_url},
            "data": message.data,
        }

    def send(self, message: NotificationMessage, delivery: "NotificationDelivery") -> None:
        url = self.config.get("url") or ""
        if urlsplit(url).scheme not in ("http", "https"):
            raise DeliveryError("The webhook URL must be an http(s) URL.", retryable=False)
        content = json.dumps(self.body(message, delivery), default=str).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "X-Panda-Event": message.event_type,
            "X-Panda-Delivery": str(delivery.pk),
        }
        secret = self.config.get("secret")
        if secret:
            signature = hmac.new(str(secret).encode("utf-8"), content, hashlib.sha256).hexdigest()
            headers["X-Panda-Signature"] = "sha256={}".format(signature)
        guard = WebhookGuard.from_settings(self.settings.notifications)
        session = None
        if guard.active:
            try:
                guard.check_url(url)
            except BlockedAddressError as e:
                raise DeliveryError(str(e), retryable=False) from e
            except OSError as e:
                raise DeliveryError("Couldn't resolve {}: {}".format(urlsplit(url).hostname, e)) from e
            session = guard.session()
        try:
            if self.config.get("skip_tls_verify"):
                # Self-signed certificates (local services): the user chose not to verify, so don't warn on every send.
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", urllib3.exceptions.InsecureRequestWarning)
                    response = post(url, self.timeout, session=session, data=content, headers=headers, verify=False)
            else:
                response = post(url, self.timeout, session=session, data=content, headers=headers)
        finally:
            if session is not None:
                session.close()
        check_response(response, "The webhook")

    @classmethod
    def summary(cls, config: dict[str, typing.Any]) -> str:
        url = str(config.get("url") or "")
        host = urlsplit(url).hostname or "no URL"
        if config.get("skip_tls_verify") and url.startswith("https"):
            host += " (certificate not verified)"
        return host


class EmailChannel(BaseChannel):
    """Emails the notification, with the server's SMTP settings (``mail_logging``)."""

    kind = "email"
    label = "Email"
    icon = "fas fa-envelope"

    def address(self) -> str:
        return str(self.config.get("address") or self.channel.user.email or "")

    def send(self, message: NotificationMessage, delivery: "NotificationDelivery") -> None:
        from django.utils.html import linebreaks, urlize

        from viewer.utils.functions import send_mass_html_mail

        if not self.settings.mail_logging.enable:
            raise DeliveryError("Email isn't set up on this server (mail_logging).", retryable=False)
        address = self.address()
        if not address:
            raise DeliveryError("No email address: set one on the channel or on the account.", retryable=False)
        text = message.message
        if message.url:
            text += "\n\n{}: {}".format(message.url_title or "Link", message.url)
        if message.site:
            text += "\n\n--\nSent by {}{}.".format(
                message.site, " ({})".format(message.site_url) if message.site_url else ""
            )
        email = (message.display_title, text, urlize(linebreaks(text)), self.settings.mail_logging.from_, (address,))
        try:
            send_mass_html_mail((email,), fail_silently=False)
        except (smtplib.SMTPException, OSError) as e:
            raise DeliveryError("Sending the email failed: {}".format(e)) from e
        except ValueError as e:
            raise DeliveryError("Invalid email: {}".format(e), retryable=False) from e

    @classmethod
    def summary(cls, config: dict[str, typing.Any]) -> str:
        return str(config.get("address") or "account email")


CHANNEL_TYPES: dict[str, type[BaseChannel]] = {
    channel_type.kind: channel_type for channel_type in (PushoverChannel, WebhookChannel, EmailChannel)
}


def user_can_use_kind(user: typing.Any, kind: str) -> bool:
    channel_type = CHANNEL_TYPES.get(kind)
    if channel_type is None:
        return False
    return channel_type.permission is None or user.has_perm(channel_type.permission)


def get_channel(channel: "NotificationChannel", crawler_settings: "Settings") -> BaseChannel:
    channel_type = CHANNEL_TYPES.get(channel.kind)
    if channel_type is None:
        raise DeliveryError("Unknown channel kind: {}".format(channel.kind), retryable=False)
    return channel_type(channel, crawler_settings)
