"""Run an external archive recreation tool and check the zip it writes, page by page, against the original.

A recreation tool (``archive_recreation.tools``) receives the original zip, the path to write the new one to and a
JSON file with the analysis verdict, and writes an optimized copy: pages may be re-encoded and change their file
extension (PNG -> WebP), but they must stay the same pages, in the same order. ``check_recreated_archive`` doesn't
trust the tool: it decodes every page of both zips and compares them. A page is

- identical: the same bytes,
- lossless: other bytes, same pixels (an RGB PNG of a gray page stored as an 8-bit grayscale PNG),
- lossy: other pixels, but the same size, and a pHash within ``max_phash_distance`` or a PSNR of at least
  ``min_psnr`` (a re-encoded JPEG),
- resized: smaller, same aspect ratio, and the same pHash or PSNR test against the original resized to its size
  (only when resizing is allowed).

Anything else (another page count, a page that looks different, other files added, dropped or changed) is an error.
"""

import contextlib
import hashlib
import io
import json
import logging
import math
import os
import shlex
import subprocess
import tempfile
import typing
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field

from PIL import Image, ImageChops, UnidentifiedImageError

from core.base.process_pool import get_default_max_workers, run_tasks_in_pool
from core.base.utilities import IMAGES_REGEX, ZIP_CONTAINER_REGEX, get_images_from_zip, open_zip_image

if typing.TYPE_CHECKING:
    from core.base.config_models import ArchiveRecreationToolConfig

logger = logging.getLogger(__name__)

# Pages are decoded a few at a time, but scans can be huge.
MAX_IMAGE_PIXELS = 250_000_000
# Largest relative difference between the aspect ratios of a page and its resized page.
MAX_ASPECT_RATIO_CHANGE = 0.02
# Modes Pillow compares pixel by pixel after converting to RGB(A). Others (16-bit, float) are compared by pHash.
COMPARABLE_MODES = {"1", "L", "LA", "P", "PA", "RGB", "RGBA", "RGBX", "CMYK", "YCbCr", "La", "RGBa"}


class RecreationError(Exception):
    pass


# ---------------------------------------------------------------------------- running the tool


@dataclass
class RecreationToolOutput:
    """What the tool printed. ``changed=False`` means it had nothing to do (no output file is expected)."""

    changed: bool = True
    summary: str = ""
    payload: dict[str, typing.Any] = field(default_factory=dict)


def build_recreation_command(
    tool: "ArchiveRecreationToolConfig",
    input_path: str,
    output_path: str,
    analysis_path: str,
    action: str,
    archive_id: int | None,
    title: str = "",
) -> list[str]:
    """argv for the tool, without a shell. The template is split before the placeholders are replaced, so a path or
    a title is always a single argument."""
    tokens = shlex.split(tool.executable_path or "")
    if not tokens:
        raise ValueError(f"Recreation tool '{tool.name or 'unnamed'}' has an empty executable_path.")
    if isinstance(tool.extra_arguments, str):
        extra = shlex.split(tool.extra_arguments) if tool.extra_arguments.strip() else []
    else:
        extra = [str(x) for x in (tool.extra_arguments or []) if str(x) != ""]
    combined = tokens + extra
    replacements = {
        "{input_archive}": input_path,
        "{output_archive}": output_path,
        "{analysis_json}": analysis_path,
        "{action}": action,
        "{archive_id}": str(archive_id or ""),
        "{title}": title,
    }
    argv = []
    for token in combined:
        for placeholder, value in replacements.items():
            token = token.replace(placeholder, value)
        argv.append(token)
    joined = " ".join(combined)
    if "{input_archive}" not in joined:
        argv.append(input_path)
    if "{output_archive}" not in joined:
        argv.append(output_path)
    return argv


def _parse_tool_stdout(stdout: str) -> dict[str, typing.Any]:
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
        for line in reversed(text.splitlines()):
            candidate = line.strip()
            if candidate.startswith("{") and candidate.endswith("}"):
                with contextlib.suppress(ValueError):
                    parsed = json.loads(candidate)
                    break
    return parsed if isinstance(parsed, dict) else {}


def run_recreation_tool(
    tool: "ArchiveRecreationToolConfig",
    input_path: str,
    output_path: str,
    analysis: dict[str, typing.Any],
    action: str,
    archive_id: int | None = None,
    title: str = "",
    temp_dir: str | None = None,
) -> RecreationToolOutput:
    """Run the tool, raising ``RecreationError`` when it fails or writes nothing although it says it changed it."""
    fd, analysis_path = tempfile.mkstemp(prefix="recreate_analysis_", suffix=".json", dir=temp_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as analysis_file:
            json.dump(analysis, analysis_file, ensure_ascii=False, default=str)
        try:
            argv = build_recreation_command(tool, input_path, output_path, analysis_path, action, archive_id, title)
        except ValueError as e:
            raise RecreationError(str(e)) from e
        try:
            proc = subprocess.run(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                shell=False,
                timeout=max(10, int(tool.timeout)),
            )
        except FileNotFoundError as e:
            raise RecreationError(f"Recreation tool not found: {argv[0]}") from e
        except PermissionError as e:
            raise RecreationError(f"Permission denied running the recreation tool: {argv[0]}") from e
        except subprocess.TimeoutExpired as e:
            raise RecreationError(f"The recreation tool timed out after {tool.timeout}s.") from e
        except OSError as e:
            raise RecreationError(f"Could not run the recreation tool: {e}") from e
    finally:
        with contextlib.suppress(OSError):
            os.remove(analysis_path)

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RecreationError(f"The recreation tool exited with code {proc.returncode}: {err[:500]}")
    payload = _parse_tool_stdout(proc.stdout)
    changed = bool(payload.get("changed", True))
    output = RecreationToolOutput(changed=changed, summary=str(payload.get("summary") or "")[:2000], payload=payload)
    if changed and not os.path.isfile(output_path):
        raise RecreationError("The recreation tool didn't write the new archive.")
    return output


# ---------------------------------------------------------------------------- checking the new zip


@dataclass
class RecreationCheck:
    error: str = ""
    pages: int = 0
    identical: int = 0
    lossless: int = 0
    lossy: int = 0
    resized: int = 0
    # Over the pages whose pHash was compared (those whose PSNR didn't pass by itself), None if none was.
    max_phash_distance: int | None = None
    max_pixel_difference: int = 0
    min_psnr: float | None = None
    # Positions (1 based) of the pages that aren't identical.
    changed_pages: list[int] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.error

    @property
    def is_lossy(self) -> bool:
        return bool(self.lossy or self.resized)

    def to_dict(self) -> dict[str, typing.Any]:
        return {
            "pages": self.pages,
            "identical": self.identical,
            "lossless": self.lossless,
            "lossy": self.lossy,
            "resized": self.resized,
            "max_phash_distance": self.max_phash_distance,
            "max_pixel_difference": self.max_pixel_difference,
            "min_psnr": round(self.min_psnr, 2) if self.min_psnr is not None else None,
        }

    def describe(self) -> str:
        if self.error:
            return self.error
        parts = [f"{self.pages} pages"]
        for label, count in (
            ("identical", self.identical),
            ("same pixels", self.lossless),
            ("re-encoded", self.lossy),
            ("resized", self.resized),
        ):
            if count:
                parts.append(f"{count} {label}")
        if self.lossy or self.resized:
            if self.max_phash_distance is not None:
                parts.append(f"max pHash distance {self.max_phash_distance}")
            if self.min_psnr is not None:
                parts.append(f"min PSNR {self.min_psnr:.1f} dB")
        return ", ".join(parts)

    def add(self, position: int, result: "PageComparison") -> str:
        """Count a compared page. Returns its error, if it has one."""
        if result.error:
            return result.error
        if result.kind == "identical":
            self.identical += 1
            return ""
        self.changed_pages.append(position)
        if result.kind == "lossless":
            self.lossless += 1
        elif result.kind == "resized":
            self.resized += 1
        else:
            self.lossy += 1
        self.max_pixel_difference = max(self.max_pixel_difference, result.max_pixel_difference)
        if result.psnr is not None:
            self.min_psnr = result.psnr if self.min_psnr is None else min(self.min_psnr, result.psnr)
        if result.phash_distance is not None:
            self.max_phash_distance = max(self.max_phash_distance or 0, result.phash_distance)
        return ""


def _other_files(current_zip: zipfile.ZipFile) -> dict[str, int]:
    """Files that aren't pages: name -> CRC."""
    return {
        info.filename: info.CRC
        for info in current_zip.infolist()
        if not info.is_dir() and "__MACOSX" not in info.filename and not IMAGES_REGEX.search(info.filename)
    }


def has_nested_zips(current_zip: zipfile.ZipFile) -> bool:
    return any(ZIP_CONTAINER_REGEX.search(name) for name in current_zip.namelist())


def _read_page(current_zip: zipfile.ZipFile, entry: typing.Any) -> bytes:
    with open_zip_image(current_zip, entry) as image_file:
        return image_file.read()


def _open_image(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def _has_alpha(image: Image.Image) -> bool:
    return image.mode in ("RGBA", "LA", "PA", "RGBa", "La") or "transparency" in image.info


def _comparable_pair(source: Image.Image, target: Image.Image) -> tuple[Image.Image, Image.Image]:
    if source.mode == "L" and target.mode == "L":
        return source, target
    mode = "RGBA" if _has_alpha(source) or _has_alpha(target) else "RGB"
    return (source if source.mode == mode else source.convert(mode)), (target if target.mode == mode else target.convert(mode))


def pixel_difference(source: Image.Image, target: Image.Image) -> tuple[int, float] | None:
    """(largest difference of a channel, PSNR in dB) between two images of the same size, or None when they can't
    be compared pixel by pixel (16-bit or float modes). The PSNR comes from the histogram of the difference, so no
    copy of the pixels is made."""
    if source.mode not in COMPARABLE_MODES or target.mode not in COMPARABLE_MODES:
        return None
    a, b = _comparable_pair(source, target)
    return _difference_stats(ImageChops.difference(a, b))


def _difference_stats(difference: Image.Image) -> tuple[int, float]:
    histogram = difference.histogram()
    bands = len(histogram) // 256
    total = 0
    squared = 0
    largest = 0
    for band in range(bands):
        counts = histogram[band * 256 : (band + 1) * 256]
        for value, count in enumerate(counts):
            if count:
                squared += count * value * value
                total += count
                largest = max(largest, value)
    mse = squared / total if total else 0.0
    psnr = 99.0 if mse <= 1e-10 else 10.0 * math.log10(255.0 * 255.0 / mse)
    return largest, psnr


def resized_psnr(source: Image.Image, target: Image.Image) -> float | None:
    """PSNR between the target and the source resized to its size."""
    if source.mode not in COMPARABLE_MODES or target.mode not in COMPARABLE_MODES:
        return None
    a, b = _comparable_pair(source, target)
    a = a.resize(b.size, Image.Resampling.LANCZOS)
    return _difference_stats(ImageChops.difference(a, b))[1]


def phash_distance(source: Image.Image, target: Image.Image) -> int:
    import imagehash

    return int(imagehash.phash(source) - imagehash.phash(target))


def _aspect_ratio_kept(source: tuple[int, int], target: tuple[int, int]) -> bool:
    source_ratio = source[0] / max(source[1], 1)
    target_ratio = target[0] / max(target[1], 1)
    return abs(source_ratio - target_ratio) / max(source_ratio, 1e-9) <= MAX_ASPECT_RATIO_CHANGE


def check_recreated_archive(
    source_path: str,
    target_path: str,
    max_phash_distance: int = 6,
    allow_resize: bool = False,
    activity_cb: Callable[[], None] | None = None,
    min_psnr: float = 30.0,
    in_process: bool = False,
) -> RecreationCheck:
    """Compare every page of the recreated zip with the original's. ``RecreationCheck.error`` says why it's rejected.

    Pages are compared in the shared process pool, a window of them at a time so a big archive isn't read into memory
    at once (``in_process`` compares them in this process instead)."""
    check = RecreationCheck()
    try:
        with zipfile.ZipFile(source_path, "r") as source_zip, zipfile.ZipFile(target_path, "r") as target_zip:
            bad_member = target_zip.testzip()
            if bad_member:
                check.error = f"The new zip is corrupt: CRC check failed on {bad_member}"
                return check
            if has_nested_zips(source_zip):
                check.error = "The original has nested zips, flatten them first"
                return check
            if has_nested_zips(target_zip):
                check.error = "The new zip has nested zips"
                return check
            source_others = _other_files(source_zip)
            target_others = _other_files(target_zip)
            if source_others != target_others:
                missing = sorted(set(source_others) - set(target_others))
                added = sorted(set(target_others) - set(source_others))
                changed = sorted(n for n in set(source_others) & set(target_others) if source_others[n] != target_others[n])
                details = []
                if missing:
                    details.append("missing " + ", ".join(missing[:5]))
                if added:
                    details.append("added " + ", ".join(added[:5]))
                if changed:
                    details.append("changed " + ", ".join(changed[:5]))
                check.error = "Files that aren't pages differ: " + "; ".join(details)
                return check

            source_pages = get_images_from_zip(source_zip)
            target_pages = get_images_from_zip(target_zip)
            check.pages = len(source_pages)
            if not source_pages:
                check.error = "The original has no pages"
                return check
            if len(source_pages) != len(target_pages):
                check.error = f"Page count changed from {len(source_pages)} to {len(target_pages)}"
                return check

            window = max(1, get_default_max_workers()) * 2
            for first in range(0, len(source_pages), window):
                if callable(activity_cb):
                    activity_cb()
                tasks = [
                    PageTask(
                        position,
                        _read_page(source_zip, source_entry),
                        _read_page(target_zip, target_entry),
                        max_phash_distance,
                        allow_resize,
                        min_psnr,
                    )
                    for position, (source_entry, target_entry) in enumerate(
                        zip(source_pages[first : first + window], target_pages[first : first + window]),
                        start=first + 1,
                    )
                ]
                if in_process:
                    results = [compare_page(task) for task in tasks]
                else:
                    results = run_tasks_in_pool(compare_page, tasks, on_task_done=activity_cb)
                for task, result in zip(tasks, results):
                    error = check.add(task.position, result)
                    if error:
                        check.error = error
                        return check
    except (zipfile.BadZipFile, NotImplementedError, zlib.error, OSError, EOFError) as e:
        check.error = f"Could not read the zips: {e}"
    return check


class PageTask(typing.NamedTuple):
    position: int
    source_data: bytes
    target_data: bytes
    max_phash_distance: int
    allow_resize: bool
    min_psnr: float


@dataclass
class PageComparison:
    # identical, lossless, lossy or resized; empty with an error.
    kind: str = ""
    error: str = ""
    max_pixel_difference: int = 0
    psnr: float | None = None
    # Only calculated when the PSNR doesn't pass by itself.
    phash_distance: int | None = None


def compare_page(task: PageTask) -> PageComparison:
    """Compare a page of the original with the same page of the new zip. Runs in the process pool."""
    previous_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max(previous_limit or 0, MAX_IMAGE_PIXELS)
    try:
        return _compare_page(task)
    finally:
        Image.MAX_IMAGE_PIXELS = previous_limit


def _compare_page(task: PageTask) -> PageComparison:
    position = task.position
    if hashlib.sha1(task.source_data).digest() == hashlib.sha1(task.target_data).digest():
        return PageComparison(kind="identical")
    try:
        source = _open_image(task.source_data)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as e:
        return PageComparison(error=f"Page {position} of the original can't be decoded: {e}")
    try:
        target = _open_image(task.target_data)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as e:
        source.close()
        return PageComparison(error=f"Page {position} of the new zip can't be decoded: {e}")
    try:
        result = PageComparison()
        if source.size == target.size:
            stats = pixel_difference(source, target)
            if stats is not None and stats[0] == 0:
                return PageComparison(kind="lossless")
            if stats is not None:
                result.max_pixel_difference, result.psnr = stats
            result.kind = "lossy"
        else:
            if not task.allow_resize:
                return PageComparison(
                    error="Page {} changed size from {}x{} to {}x{}".format(position, *source.size, *target.size)
                )
            if target.size[0] > source.size[0] or target.size[1] > source.size[1]:
                return PageComparison(
                    error="Page {} got bigger, from {}x{} to {}x{}".format(position, *source.size, *target.size)
                )
            if not _aspect_ratio_kept(source.size, target.size):
                return PageComparison(
                    error="Page {} changed its aspect ratio, from {}x{} to {}x{}".format(
                        position, *source.size, *target.size
                    )
                )
            result.psnr = resized_psnr(source, target)
            result.kind = "resized"
        if result.psnr is not None and result.psnr >= task.min_psnr:
            return result
        # pHash says whether it's the same picture, but flips bits on pages with little structure (gradients,
        # noise), where the PSNR is the better judge. A different page fails both.
        result.phash_distance = phash_distance(source, target)
        if result.phash_distance > task.max_phash_distance:
            psnr_text = f", PSNR {result.psnr:.1f} dB, min {task.min_psnr:g}" if result.psnr is not None else ""
            result.error = (
                f"Page {position} looks different "
                f"(pHash distance {result.phash_distance}, max {task.max_phash_distance}{psnr_text})"
            )
        return result
    finally:
        source.close()
        target.close()
