from collections.abc import Callable

from PIL import ExifTags, Image, ImageOps
import numpy as np


def convert(img, target_type_min, target_type_max, target_type):
    i_min = img.min()
    i_max = img.max()

    a = (target_type_max - target_type_min) / (i_max - i_min)
    b = target_type_max - a * i_max
    new_img = (a * img + b).astype(target_type)
    return new_img


# Adapted from https://github.com/bertsky/core/blob/061bae37f79aaac5aea64cf9afb8e1429b8243f5/ocrd/ocrd/workspace.py#L407
def img_to_thumbnail(im: Image.Image, width: float = 250, height: float = 362.5) -> Image.Image:
    if im.mode.startswith("I") or im.mode.startswith("F"):
        arr_image = np.array(im)
        if arr_image.dtype.kind == "i" or arr_image.dtype.kind == "u":
            arr_image = convert(arr_image, 0, 255, np.uint8)
        elif arr_image.dtype.kind == "f":
            # float needs to be scaled from [0,1.0] to [0,255]
            arr_image *= 255
            arr_image = arr_image.astype(np.uint8)
        im = Image.fromarray(arr_image)
    else:
        if im.mode != "RGB":
            im = im.convert("RGB")
    im = ImageOps.exif_transpose(im)
    im.thumbnail((width, height), Image.Resampling.LANCZOS)

    return im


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
        im = im.convert("RGB")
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
