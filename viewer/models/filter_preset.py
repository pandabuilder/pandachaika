import itertools
import typing

from django.conf import settings
from django.db import models
import django.utils.timezone as django_tz
from django.utils.text import slugify


class SavedFilterPreset(models.Model):
    """A saved, named filter combination ("Smart View") reusable across manager views, file checks, search/RSS, CLI, and reports."""

    class Target(models.TextChoices):
        ARCHIVE = "archive", "Archives"
        GALLERY = "gallery", "Galleries"
        WANTED = "wanted", "Wanted galleries"

    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140, unique=True)
    description = models.TextField(blank=True, default="")
    target = models.CharField(max_length=20, choices=Target.choices, default=Target.ARCHIVE, db_index=True)
    filter_params = models.JSONField(default=dict, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="saved_filter_presets",
    )
    is_shared = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Visible to other users who have permission for this target and its filters.",
    )
    is_public = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Archive presets only: usable on public search and RSS when no private/staff filters are present.",
    )
    pin_to_report = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Archive presets only (staff): include a live count in the Admin Report watchlist.",
    )
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=django_tz.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["position", "name", "id"]
        indexes = [
            models.Index(fields=["target", "is_shared"], name="sfp_target_shared_idx"),
            models.Index(fields=["target", "owner"], name="sfp_target_owner_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.get_target_display()})"

    def _generate_unique_slug(self) -> str:
        base = slugify(self.name)[:120] or "preset"
        candidate = base
        for i in itertools.count(2):
            qs = SavedFilterPreset.objects.filter(slug=candidate)
            if self.pk is not None:
                qs = qs.exclude(pk=self.pk)
            if not qs.exists():
                return candidate
            suffix = f"-{i}"
            candidate = f"{base[: 140 - len(suffix)]}{suffix}"
        return base

    def save(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        if not self.slug:
            self.slug = self._generate_unique_slug()
        super().save(*args, **kwargs)
