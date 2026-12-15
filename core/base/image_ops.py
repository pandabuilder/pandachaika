from collections.abc import Callable

from PIL import ExifTags, Image, ImageOps


THUMBNAIL_WIDTH = 250
THUMBNAIL_HEIGHT = 362.5
# Archive covers wider than tall span two columns in the /search/ cover view, at the height of a vertical cover, so
# they get twice the width to keep the same pixel density.
WIDE_COVER_THUMBNAIL_WIDTH = 2 * THUMBNAIL_WIDTH


def img_to_thumbnail(
    im: Image.Image,
    width: float = THUMBNAIL_WIDTH,
    height: float = THUMBNAIL_HEIGHT,
    wide_width: float | None = None,
) -> Image.Image:
    """Downscale an image to RGB fitting in width x height, upright. Images wider than tall use wide_width instead,
    when given. It can modify the image it receives.

    RGB and grayscale images are resized before they're converted or rotated (see downscale_upright()), so big JPEGs
    are decoded directly at a smaller scale and grayscale pages are converted to RGB at thumbnail size.
    """

    def get_box(upright_width: int, upright_height: int) -> tuple[float, float]:
        if wide_width is not None and upright_width > upright_height:
            return wide_width, height
        return width, height

    return downscale_upright(im, get_box)


def wide_grayscale_to_l(im: Image.Image) -> Image.Image:
    """Convert a 16-bit, 32-bit integer or float grayscale image to 8-bit grayscale, scaling its values.

    Pillow's convert() clamps these values to 0-255 instead of scaling them, so a 16-bit image turns almost all
    white. Integer images are taken as 16-bit, the depth of PNG files ("I" is how older Pillow opened them), and
    float ones as 0-1. Other modes are returned as they are.
    """
    if im.mode.startswith("I"):
        return im.convert("I").point(lambda value: value / 257).convert("L")
    if im.mode == "F":
        return im.point(lambda value: value * 255).convert("L")
    return im


def flatten_to_rgb(im: Image.Image) -> Image.Image:
    """Convert an image to RGB, putting transparent images on a white background and scaling wide grayscale ones."""
    if im.mode == "RGB":
        return im
    if im.mode == "RGBA":
        canvas = Image.new("RGBA", im.size, (255, 255, 255, 255))
        canvas.paste(im, mask=im)
        return canvas.convert("RGB")
    return wide_grayscale_to_l(im).convert("RGB")


def downscale_upright(im: Image.Image, get_box: Callable[[int, int], tuple[float, float]]) -> Image.Image:
    """Downscale an image to RGB with its EXIF orientation applied. It can modify the image it receives.

    get_box receives the upright width and height, and returns the maximum ones. RGB and grayscale images are rotated
    after the resize: exif_transpose() decodes (and by default copies) the whole image, so calling it first keeps
    thumbnail() from decoding big JPEGs directly at a smaller scale.
    """
    # Some formats (TIFF) apply the orientation when they're loaded. JPEG doesn't, and must not be loaded yet.
    if im.format != "JPEG":
        im.load()

    if im.mode not in ("RGB", "L"):
        # Palette images can't be resized with Lanczos, so these need to be converted first.
        ImageOps.exif_transpose(im, in_place=True)
        im = wide_grayscale_to_l(im).convert("RGB")
        im.thumbnail(get_box(*im.size), Image.Resampling.LANCZOS)
        return im

    width, height = im.size
    if im.getexif().get(ExifTags.Base.Orientation, 1) in (5, 6, 7, 8):
        # Rotated by 90 degrees: the upright width is the stored height.
        max_width, max_height = get_box(height, width)
        box = (max_height, max_width)
    else:
        box = get_box(width, height)
    im.thumbnail(box, Image.Resampling.LANCZOS)
    ImageOps.exif_transpose(im, in_place=True)
    return im if im.mode == "RGB" else im.convert("RGB")
