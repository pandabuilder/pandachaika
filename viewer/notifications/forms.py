import typing

from django import forms

from viewer.models import NotificationChannel
from viewer.notifications.events import subscribable_event_types
from viewer.notifications.webhook_guard import BlockedAddressError, WebhookGuard

if typing.TYPE_CHECKING:
    from django.contrib.auth.models import User

    from core.base.setup import Settings

PUSHOVER_PRIORITIES = (
    (-2, "Lowest (no alert)"),
    (-1, "Low (quiet)"),
    (0, "Normal"),
    (1, "High (bypasses quiet hours)"),
)

# Form fields of each channel kind, and the key they're stored as in NotificationChannel.config.
KIND_FIELDS: dict[str, dict[str, str]] = {
    NotificationChannel.Kind.PUSHOVER: {
        "pushover_user_key": "user_key",
        "pushover_token": "token",
        "pushover_device": "device",
        "pushover_sound": "sound",
        "pushover_priority": "priority",
    },
    NotificationChannel.Kind.WEBHOOK: {
        "webhook_url": "url",
        "webhook_secret": "secret",
        "webhook_skip_tls_verify": "skip_tls_verify",
    },
    NotificationChannel.Kind.EMAIL: {
        "email_address": "address",
    },
}
# Not shown back once saved: left blank, the stored value is kept.
SECRET_FIELDS = {"pushover_token", "webhook_secret"}


class NotificationChannelForm(forms.ModelForm):
    event_types = forms.MultipleChoiceField(
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Notify me of",
    )

    pushover_user_key = forms.CharField(
        required=False,
        max_length=50,
        label="User key",
        help_text="Your user (or group) key, from the Pushover dashboard.",
    )
    pushover_token = forms.CharField(
        required=False,
        max_length=50,
        label="Application token",
        widget=forms.PasswordInput(render_value=False),
    )
    pushover_device = forms.CharField(
        required=False, max_length=100, label="Device", help_text="Blank sends to all your devices."
    )
    pushover_sound = forms.CharField(
        required=False, max_length=50, label="Sound", help_text="E.g. pushover, bike, siren. Blank uses your default."
    )
    pushover_priority = forms.TypedChoiceField(
        choices=PUSHOVER_PRIORITIES, coerce=int, initial=0, required=False, label="Priority"
    )

    webhook_url = forms.URLField(
        required=False,
        max_length=1000,
        assume_scheme="https",
        label="URL",
        help_text="Receives a JSON POST for each notification.",
    )
    webhook_secret = forms.CharField(
        required=False,
        max_length=200,
        label="Signing secret",
        widget=forms.PasswordInput(render_value=False),
        help_text=(
            "Optional. Each request then has an X-Panda-Signature: sha256=<HMAC-SHA256 of the body> header."
        ),
    )
    webhook_skip_tls_verify = forms.BooleanField(
        required=False,
        label="Allow self-signed certificates",
        help_text=(
            "Don't verify the server's HTTPS certificate. Only for services on your own network: "
            "anyone between this server and the URL could then read or change the requests."
        ),
    )
    clear_webhook_secret = forms.BooleanField(required=False, label="Remove the signing secret")

    email_address = forms.EmailField(
        required=False,
        label="Address",
        help_text="Blank uses your account email.",
    )

    class Meta:
        model = NotificationChannel
        fields = ["name", "enabled"]
        labels = {"enabled": "Enabled"}

    def __init__(
        self,
        *args: typing.Any,
        user: "User",
        kind: str,
        crawler_settings: "Settings",
        **kwargs: typing.Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.user = user
        self.kind = kind
        self.crawler_settings = crawler_settings
        self.label_suffix = ""
        events = subscribable_event_types(user)
        typing.cast(forms.ChoiceField, self.fields["event_types"]).choices = [(event.key, event.label) for event in events]
        self.event_descriptions = {event.key: event.description for event in events}
        self.fields["name"].widget.attrs.update({"placeholder": "E.g. My phone, New archives webhook", "autocomplete": "off"})

        config = self.instance.config if self.instance.pk else {}
        if self.instance.pk:
            self.initial["event_types"] = list(self.instance.event_types or [])
        else:
            self.initial["event_types"] = [event.key for event in events if event.default]
            self.initial["name"] = NotificationChannel.Kind(kind).label
        for field_name, config_key in KIND_FIELDS.get(kind, {}).items():
            if field_name not in SECRET_FIELDS and config_key in config:
                self.initial[field_name] = config[config_key]

        if kind == NotificationChannel.Kind.PUSHOVER:
            if config.get("token"):
                self.fields["pushover_token"].help_text = "Saved. Leave blank to keep it."
            elif crawler_settings.notifications.pushover_app_token:
                self.fields["pushover_token"].help_text = "Optional: blank uses the server's application token."
            else:
                self.fields["pushover_token"].help_text = "Create an application on the Pushover site to get one."
        if kind == NotificationChannel.Kind.WEBHOOK and config.get("secret"):
            self.fields["webhook_secret"].help_text = "Saved. Leave blank to keep it."
        if kind == NotificationChannel.Kind.WEBHOOK and crawler_settings.notifications.webhook_block_private_addresses:
            self.fields["webhook_url"].help_text += " This server doesn't send webhooks to private or local addresses."
        if kind == NotificationChannel.Kind.EMAIL:
            self.fields["email_address"].widget.attrs["placeholder"] = getattr(user, "email", "") or "you@example.com"

        for name, field in self.fields.items():
            if isinstance(field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
                field.widget.attrs.setdefault("class", "form-check-input")
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs.setdefault("class", "form-select form-select-sm")
            else:
                field.widget.attrs.setdefault("class", "form-control form-control-sm")

    @property
    def kind_fields(self) -> list[forms.BoundField]:
        names = list(KIND_FIELDS.get(self.kind, {}))
        if self.kind == NotificationChannel.Kind.WEBHOOK and (self.instance.config or {}).get("secret"):
            names.append("clear_webhook_secret")
        return [self[name] for name in names]

    def clean(self) -> dict[str, typing.Any]:
        cleaned = super().clean() or {}
        config = self.instance.config if self.instance.pk else {}
        if self.kind == NotificationChannel.Kind.PUSHOVER:
            if not cleaned.get("pushover_user_key"):
                self.add_error("pushover_user_key", "The user key is required.")
            if (
                not cleaned.get("pushover_token")
                and not config.get("token")
                and not self.crawler_settings.notifications.pushover_app_token
            ):
                self.add_error("pushover_token", "The application token is required (the server doesn't set one).")
        elif self.kind == NotificationChannel.Kind.WEBHOOK:
            if not cleaned.get("webhook_url"):
                self.add_error("webhook_url", "The URL is required.")
            else:
                try:
                    WebhookGuard.from_settings(self.crawler_settings.notifications).check_url(cleaned["webhook_url"])
                except BlockedAddressError as e:
                    self.add_error("webhook_url", str(e))
                except OSError:
                    # Can't resolve it now: it's checked again on each send.
                    pass
        return cleaned

    def build_config(self) -> dict[str, typing.Any]:
        old_config = self.instance.config if self.instance.pk else {}
        config: dict[str, typing.Any] = {}
        for field_name, config_key in KIND_FIELDS.get(self.kind, {}).items():
            value = self.cleaned_data.get(field_name)
            if field_name in SECRET_FIELDS and not value:
                value = old_config.get(config_key, "")
            if value in (None, "") or value is False:
                continue
            config[config_key] = value
        if self.kind == NotificationChannel.Kind.WEBHOOK and self.cleaned_data.get("clear_webhook_secret"):
            config.pop("secret", None)
        return config

    def save(self, commit: bool = True) -> NotificationChannel:
        channel = super().save(commit=False)
        channel.user = self.user  # type: ignore[assignment]
        channel.kind = self.kind
        channel.config = self.build_config()
        channel.event_types = list(self.cleaned_data.get("event_types") or [])
        if commit:
            channel.save()
        return channel
