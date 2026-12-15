import typing

from PIL import Image as PImage
from PIL import UnidentifiedImageError
import imagehash

from core.base.image_ops import flatten_to_rgb, wide_grayscale_to_l
from core.base.utilities import sha1_from_file_object

OBLIGATORY_HASH_ALGORITHMS: tuple[str, ...] = ("sha1", "phash")


def calc_sha1(fp: typing.IO[bytes]) -> str:
    """Compute the lowercase 40-char hexadecimal SHA-1 digest of a file-like object."""
    return sha1_from_file_object(fp, True)


def calc_phash(image: PImage.Image) -> str:
    """Compute the lowercase 16-char hexadecimal 64-bit pHash of a Pillow image."""
    if image.mode != "RGBA":
        grayscale = wide_grayscale_to_l(image)
        if grayscale.mode == "L":
            # phash() converts to L itself, and L -> RGB -> L gives back the same values: skip the full-size round trip.
            return str(imagehash.phash(grayscale))
    return str(imagehash.phash(flatten_to_rgb(image)))


def calc_phash_from_file(fp: typing.IO[bytes] | typing.BinaryIO | str) -> str | None:
    """Compute the lowercase 16-char hexadecimal pHash of an image path or file-like object."""
    try:
        if isinstance(fp, str):
            with open(fp, "rb") as file_obj:
                with PImage.open(file_obj) as image:
                    return calc_phash(image)
        with PImage.open(fp) as image:
            return calc_phash(image)
    except (UnidentifiedImageError, OSError):
        return None
