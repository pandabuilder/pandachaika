import json
import logging
import re
import typing
from PIL import Image as PImage
from PIL import ImageFile
from django import forms
from django.core.exceptions import ValidationError
import django.db.models.options as options
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.files.storage import FileSystemStorage
from django.db import models
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import Lookup
from django.db.models.expressions import BaseExpression, Combinable
from django.db.models.sql.compiler import SQLCompiler
from django.utils.functional import cached_property

options.DEFAULT_NAMES += ("es_index_name", "es_mapping")
PImage.MAX_IMAGE_PIXELS = 200000000
EMPTY_TITLE = "No title"
ImageFile.LOAD_TRUNCATED_IMAGES = True

IMAGE_PHASH_BLACK = "0000000000000000"
IMAGE_PHASH_WHITE = "8000000000000000"

_PHASH_HEX_RE = re.compile(r"^[0-9a-fA-F]{16}$")
_SHA1_HEX_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_UINT64_SIGN_BIT = 1 << 63
_UINT64_MOD = 1 << 64

logger = logging.getLogger(__name__)


def phash_hex_to_int64(value: str | int) -> int:
    """Convert a 16-char hex pHash (or 64-bit int) into a signed 64-bit integer for PostgreSQL BIGINT."""
    if isinstance(value, int) and not isinstance(value, bool):
        if -_UINT64_SIGN_BIT <= value < _UINT64_SIGN_BIT:
            return value
        if _UINT64_SIGN_BIT <= value < _UINT64_MOD:
            return value - _UINT64_MOD
        raise ValueError(f"pHash integer out of 64-bit range: {value}")
    if isinstance(value, str):
        cleaned = value.strip()
        if not _PHASH_HEX_RE.match(cleaned):
            raise ValueError(f"Invalid 16-character hexadecimal pHash: {value!r}")
        unsigned = int(cleaned, 16)
        return unsigned - _UINT64_MOD if unsigned >= _UINT64_SIGN_BIT else unsigned
    raise ValueError(f"Invalid pHash value: {value!r}")


def int64_to_phash_hex(value: int) -> str:
    """Convert a signed 64-bit integer from PostgreSQL BIGINT back to a 16-char lowercase hex string."""
    return f"{int(value) & (_UINT64_MOD - 1):016x}"


def phash_bit_distance(phash1: str | int, phash2: str | int) -> int:
    """Return the exact 64-bit Hamming distance (0..64) between two pHashes."""
    a = phash_hex_to_int64(phash1)
    b = phash_hex_to_int64(phash2)
    return ((a ^ b) & (_UINT64_MOD - 1)).bit_count()


class PHashDistance(models.Expression):
    """PostgreSQL 17 native 64-bit pHash Hamming distance: ``bit_count(((lhs) # target)::bit(64))``."""

    output_field = models.IntegerField()

    def __init__(self, expression: str | Combinable | models.Expression, target_phash: str | int) -> None:
        super().__init__(output_field=models.IntegerField())
        self.source: Combinable | models.Expression = models.F(expression) if isinstance(expression, str) else expression
        self.target_int64: int = phash_hex_to_int64(target_phash)

    def get_source_expressions(self) -> list[typing.Any]:
        return [self.source]

    def set_source_expressions(self, exprs: typing.Sequence[Combinable | models.Expression]) -> None:
        self.source = exprs[0]

    def as_sql(
        self, compiler: SQLCompiler, connection: BaseDatabaseWrapper
    ) -> tuple[str, tuple[str | int, ...]]:
        lhs_sql, lhs_params = compiler.compile(typing.cast(BaseExpression, self.source))
        return f"bit_count((({lhs_sql}) # %s)::bit(64))", (*lhs_params, self.target_int64)


_M = typing.TypeVar("_M", bound=models.Model)


def phash_within_distance(
    queryset: models.QuerySet[_M],
    field_name: str,
    target_phash: str | int,
    max_distance: int = 0,
    *,
    distance_field: str = "phash_distance",
) -> models.QuerySet[_M]:
    """Filter ``queryset`` to rows whose ``PHashField`` is within ``max_distance`` bits of ``target_phash``.

    When ``max_distance == 0``, uses an exact equality lookup so PostgreSQL uses the partial B-tree index.
    When ``max_distance > 0``, uses PostgreSQL's native ``bit_count((phash # target)::bit(64)) <= max_distance``.
    """
    if max_distance < 0:
        raise ValueError("max_distance must be >= 0")
    target_hex = int64_to_phash_hex(phash_hex_to_int64(target_phash))
    if max_distance == 0:
        return queryset.filter(**{field_name: target_hex}).annotate(
            **{distance_field: models.Value(0, output_field=models.IntegerField())}
        )
    return (
        queryset.filter(**{f"{field_name}__isnull": False})
        .annotate(**{distance_field: PHashDistance(field_name, target_hex)})
        .filter(**{f"{distance_field}__lte": max_distance})
    )


if typing.TYPE_CHECKING:
    _PHashBase = models.Field[str | int | None, str | None]
    _SHA1Base = models.Field[str | bytes | bytearray | memoryview | None, str | None]
else:
    _PHashBase = models.BigIntegerField
    _SHA1Base = models.BinaryField


class PHashField(_PHashBase):
    """64-bit perceptual hash stored as PostgreSQL BIGINT (8 bytes) and exposed as 16-char lowercase hex."""

    description = "64-bit perceptual hash (BIGINT)"

    @cached_property
    def validators(self) -> list[typing.Any]:
        # Skip IntegerField's numeric min/max validators because Python values are hex strings.
        return list(super(models.IntegerField, self).validators)  # type: ignore[misc]

    def from_db_value(
        self, value: typing.Any, expression: typing.Any, connection: BaseDatabaseWrapper
    ) -> str | None:
        if value is None:
            return None
        return int64_to_phash_hex(value)

    def to_python(self, value: typing.Any) -> str | None:
        if value is None or value == "":
            return None
        if isinstance(value, int) and not isinstance(value, bool):
            try:
                return int64_to_phash_hex(phash_hex_to_int64(value))
            except ValueError as e:
                raise ValidationError(str(e), code="invalid") from e
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if not cleaned:
                return None
            if _PHASH_HEX_RE.match(cleaned):
                return cleaned
        raise ValidationError("Enter a valid 16-character hexadecimal pHash.", code="invalid")

    def get_prep_value(self, value: typing.Any) -> int | None:
        if value is None or value == "":
            return None
        return phash_hex_to_int64(value)

    def value_to_string(self, obj: models.Model) -> str:
        value = self.value_from_object(obj)
        return "" if value is None else str(value)

    def formfield(self, **kwargs: typing.Any) -> typing.Any:
        defaults: dict[str, typing.Any] = {
            "form_class": forms.CharField,
            "max_length": 16,
            "required": not self.blank,
        }
        defaults.update(kwargs)
        return models.Field.formfield(self, **defaults)


class SHA1Field(_SHA1Base):
    """160-bit SHA-1 digest stored as 20-byte PostgreSQL BYTEA and exposed as 40-char lowercase hex."""

    description = "160-bit SHA-1 digest (BYTEA)"

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        kwargs.setdefault("editable", True)
        super().__init__(*args, **kwargs)

    def deconstruct(self) -> tuple[str, str, typing.Sequence[typing.Any], dict[str, typing.Any]]:
        name, path, args, kwargs = super().deconstruct()
        if kwargs.get("editable") is True:
            del kwargs["editable"]
        return name, path, args, kwargs

    @cached_property
    def validators(self) -> list[typing.Any]:
        return list(super(models.BinaryField, self).validators)  # type: ignore[misc]

    def from_db_value(
        self, value: typing.Any, expression: typing.Any, connection: BaseDatabaseWrapper
    ) -> str | None:
        if value is None:
            return None
        return bytes(value).hex()

    def to_python(self, value: typing.Any) -> str | None:
        if value is None or value == "":
            return None
        if isinstance(value, (bytes, bytearray, memoryview)):
            raw = bytes(value)
            if len(raw) == 20:
                return raw.hex()
            raise ValidationError("SHA-1 digest must be exactly 20 bytes.", code="invalid")
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if not cleaned:
                return None
            if _SHA1_HEX_RE.match(cleaned):
                return cleaned
        raise ValidationError("Enter a valid 40-character hexadecimal SHA-1 hash.", code="invalid")

    def get_prep_value(self, value: typing.Any) -> bytes | None:
        if value is None or value == "":
            return None
        if isinstance(value, (bytes, bytearray, memoryview)):
            raw = bytes(value)
            if len(raw) != 20:
                raise ValueError(f"SHA-1 digest must be 20 bytes, got {len(raw)}")
            return raw
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                return None
            if not _SHA1_HEX_RE.match(cleaned):
                raise ValueError(f"Invalid 40-character hexadecimal SHA-1 hash: {value!r}")
            return bytes.fromhex(cleaned.lower())
        raise ValueError(f"Invalid SHA-1 value: {value!r}")

    def get_db_prep_value(
        self, value: typing.Any, connection: BaseDatabaseWrapper, prepared: bool = False
    ) -> typing.Any:
        if not prepared:
            value = self.get_prep_value(value)
        if value is not None:
            return typing.cast(typing.Any, connection).Database.Binary(value)
        return value

    def value_to_string(self, obj: models.Model) -> str:
        value = self.value_from_object(obj)
        return "" if value is None else str(value)

    def formfield(self, **kwargs: typing.Any) -> typing.Any:
        defaults: dict[str, typing.Any] = {
            "form_class": forms.CharField,
            "max_length": 40,
            "required": not self.blank,
        }
        defaults.update(kwargs)
        return models.Field.formfield(self, **defaults)


class ImageField(models.ImageField):
    """ImageField that leaves the width/height fields empty when its file is missing.

    Django reads the file to fill empty width/height fields every time a row is loaded, so a row whose file was
    deleted would raise on load, breaking every page that lists it (archive page, admin, workers)."""

    def update_dimension_fields(
        self, instance: models.Model, force: bool = False, *args: typing.Any, **kwargs: typing.Any
    ) -> None:
        try:
            super().update_dimension_fields(instance, force, *args, **kwargs)
        except OSError as e:
            logger.debug(
                "Could not read the size of %s of %s %s: %s", self.name, type(instance).__name__, instance.pk, e
            )


class OriginalFilenameFileSystemStorage(FileSystemStorage):
    def get_valid_name(self, name):
        """
        Return a filename, based on the provided filename, that's suitable for
        use in the target storage system.
        """
        return name


fs = OriginalFilenameFileSystemStorage()


class SpacedSearch(Lookup):
    lookup_name = "ss"

    def as_sql(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper) -> tuple[str, typing.Any]:
        lhs, lhs_params = self.process_lhs(compiler, connection)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        params = tuple(lhs_params) + tuple(rhs_params)
        return "%s LIKE %s" % (lhs, rhs), params

    def as_postgresql(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper) -> tuple[str, typing.Any]:
        lhs, lhs_params = self.process_lhs(compiler, connection)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        params = tuple(lhs_params) + tuple(rhs_params)
        return "%s ILIKE %s" % (lhs, rhs), params


models.CharField.register_lookup(SpacedSearch)
models.FileField.register_lookup(SpacedSearch)


class ItemProperties(models.Model):
    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["content_type", "object_id", "name"],
                name="itemprop_unique_ct_obj_name",
            ),
        ]

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, db_index=False)
    object_id = models.PositiveBigIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    name = models.CharField(max_length=50)
    tag = models.CharField(max_length=50, default="", blank=True)
    value = models.TextField(default="", blank=True)

    @property
    def parsed_json(self) -> typing.Any:
        """Attempt to decode JSON value if string starts with '[' or '{'."""
        if not self.value or not isinstance(self.value, str):
            return None
        val_str = self.value.strip()
        if not (val_str.startswith("[") or val_str.startswith("{")):
            return None
        try:
            return json.loads(val_str)
        except (ValueError, TypeError):
            return None
