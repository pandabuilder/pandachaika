#!/usr/bin/env python3
"""Standalone archive recreator for PandaGallery's ``archive_recreation`` tools.

Writes an optimized copy of a ZIP archive, applying the action recommended by an analyzer such as
``scripts/archive_bloat_analyzer.py``. Pages keep their name and position; their extension changes when their format
does (``001.png`` -> ``001.webp``). Files that aren't pages are copied unchanged. A page is only replaced when the new
encoding is smaller, so the original stays for pages that are already fine.

Actions:

- ``convert_png_l``: PNG pages whose pixels are gray become 8-bit grayscale PNGs (lossless with the default
  ``--gray-tolerance 0``), and RGBA PNGs with a fully opaque alpha drop it. Other pages are left alone.
- ``convert_webp``: pages become WebP (``--webp-quality``, or ``--webp-lossless``). ``--webp-method`` trades
  speed for size: 0 is about 3x faster than the default 4, for files a few percent bigger.
- ``convert_jpg``: PNG / WebP pages without transparency become JPEG (``--jpeg-quality``), grayscale when gray.
- ``reencode_jpg``: JPEG pages are saved again at ``--jpeg-quality``.
- ``downscale``: pages are resized by the analyzer's ``details.resdet_scale``, else down to ``--max-mp`` megapixels.
- ``optimize_png``: PNG pages are compressed again, losslessly: the same pixels, as 8-bit grayscale when they are
  exactly gray and without an alpha channel that is fully opaque.

``--png-optimizer`` pipes every PNG this script writes through an external lossless optimizer, PNG in on stdin and
out on stdout, for example ``--png-optimizer 'oxipng -o 2 -t 1 --strip safe --stdout -'``. Its output is used when
it's a smaller PNG; if the optimizer fails, the page keeps the PNG Pillow wrote.

Prints one JSON object: ``{"changed": bool, "summary": str, "pages": int, "pages_changed": int, ...}``. With
``"changed": false`` no output file is written. PandaGallery checks every page of the output against the original
before using it.

Dependencies: Python 3.10+ and Pillow (already in PandaGallery's virtualenv).

Example ``settings.yaml`` configuration:
    archive_recreation:
      enable: true
      default_tool: recreator
      tools:
        recreator:
          name: 'Archive Recreator'
          executable_path: 'python3 scripts/archive_recreator.py {input_archive} {output_archive} --analysis {analysis_json} --action {action}'
          extra_arguments: ['--jpeg-quality', '90']
"""

from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import typing
import zipfile

from PIL import Image

Image.MAX_IMAGE_PIXELS = 250_000_000

PAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
ZIP_EXTS = {".zip", ".cbz"}
ACTIONS = ("convert_png_l", "convert_webp", "convert_jpg", "reencode_jpg", "downscale", "optimize_png")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
WEBP_MAX_DIMENSION = 16383


class Options(typing.NamedTuple):
    action: str
    jpeg_quality: int
    webp_quality: int
    webp_lossless: bool
    webp_method: int
    gray_tolerance: int
    scale: float | None
    max_mp: float
    # argv of the external PNG optimizer, empty for none.
    png_optimizer: tuple[str, ...] = ()
    png_optimizer_timeout: float = 300.0


def is_page(name: str) -> bool:
    return "__MACOSX" not in name and os.path.splitext(name)[1].lower() in PAGE_EXTS


def is_gray(rgb: Image.Image, tolerance: int) -> bool:
    """Whether every pixel has R, G and B within ``tolerance`` of each other."""
    r, g, b = rgb.split()
    from PIL import ImageChops

    for x, y in ((r, g), (g, b), (r, b)):
        high = typing.cast(tuple[int, int], ImageChops.difference(x, y).getextrema())[1]
        if high > tolerance:
            return False
    return True


def opaque(image: Image.Image) -> bool:
    return image.getchannel("A").getextrema()[0] == 255


def has_alpha(image: Image.Image) -> bool:
    return image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info


def encode(image: Image.Image, fmt: str, opts: Options) -> bytes:
    buffer = io.BytesIO()
    if fmt == "PNG":
        image.save(buffer, format="PNG", optimize=True)
    elif fmt == "JPEG":
        image.save(buffer, format="JPEG", quality=opts.jpeg_quality, optimize=True)
    elif fmt == "WEBP":
        if opts.webp_lossless:
            image.save(buffer, format="WEBP", lossless=True, quality=100, method=opts.webp_method)
        else:
            image.save(buffer, format="WEBP", quality=opts.webp_quality, method=opts.webp_method)
    else:
        raise ValueError(fmt)
    return buffer.getvalue()


EXTENSIONS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}


def gray_or_color(image: Image.Image, tolerance: int) -> Image.Image:
    """L when the pixels are gray (within tolerance), else RGB, or RGBA when the alpha is used."""
    if image.mode in ("L", "1"):
        return image.convert("L")
    if has_alpha(image):
        rgba = image.convert("RGBA")
        if not opaque(rgba):
            return rgba
        rgb = rgba.convert("RGB")
    else:
        rgb = image.convert("RGB")
    return rgb.convert("L") if is_gray(rgb, tolerance) else rgb


def to_8bit_gray(image: Image.Image) -> Image.Image:
    """16-bit grayscale to 8-bit (keeps the high byte)."""
    return image.convert("I").point(lambda value: value * (1 / 256)).convert("L")


def png_bit_depth(data: bytes) -> int:
    """Bit depth from the PNG header (Pillow decodes 16-bit color as 8-bit)."""
    if len(data) >= 25 and data.startswith(PNG_SIGNATURE) and data[12:16] == b"IHDR":
        return data[24]
    return 8


def run_png_optimizer(data: bytes, opts: Options) -> tuple[bytes, str]:
    """(PNG, note): the optimizer's output when it's a smaller PNG, else ``data``."""
    try:
        proc = subprocess.run(
            list(opts.png_optimizer),
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=opts.png_optimizer_timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return data, "png optimizer failed"
    if proc.returncode != 0 or not proc.stdout.startswith(PNG_SIGNATURE):
        return data, "png optimizer failed"
    if len(proc.stdout) >= len(data):
        return data, ""
    return proc.stdout, ""


def process_page(name: str, data: bytes, opts: Options) -> tuple[str, bytes | None, str]:
    """(new name, new bytes or None to keep the page, note)."""
    base, ext = os.path.splitext(name)
    ext = ext.lower()
    if ext == ".gif":
        return name, None, "gif kept"
    try:
        with Image.open(io.BytesIO(data)) as source:
            source.load()
            fmt = (source.format or "").upper()
            new_image: Image.Image | None = None
            new_fmt = fmt
            if opts.action == "convert_png_l":
                if fmt != "PNG":
                    return name, None, "not a png"
                if source.mode.startswith("I"):
                    new_image = to_8bit_gray(source)
                else:
                    candidate = gray_or_color(source, opts.gray_tolerance)
                    if candidate.mode == source.mode and "transparency" not in source.info:
                        return name, None, "not gray" if candidate.mode != "L" else "already gray"
                    new_image = candidate
                new_fmt = "PNG"
            elif opts.action == "convert_webp":
                if max(source.size) > WEBP_MAX_DIMENSION:
                    return name, None, "too large for webp"
                new_image = gray_or_color(source, 0)
                new_fmt = "WEBP"
            elif opts.action == "convert_jpg":
                if fmt == "JPEG":
                    return name, None, "already jpeg"
                candidate = gray_or_color(source, opts.gray_tolerance)
                if candidate.mode == "RGBA":
                    return name, None, "transparent"
                new_image, new_fmt = candidate, "JPEG"
            elif opts.action == "reencode_jpg":
                if fmt != "JPEG":
                    return name, None, "not a jpeg"
                new_image = source if source.mode in ("L", "RGB") else source.convert("RGB")
                new_fmt = "JPEG"
            elif opts.action == "downscale":
                width, height = source.size
                factor = 1.0 / opts.scale if opts.scale and opts.scale > 1.0 else 1.0
                megapixels = width * height / 1_000_000
                if factor == 1.0 and megapixels > opts.max_mp:
                    factor = (opts.max_mp / megapixels) ** 0.5
                if factor >= 0.99:
                    return name, None, "small enough"
                size = (max(1, round(width * factor)), max(1, round(height * factor)))
                working = source if source.mode in ("L", "RGB", "RGBA") else source.convert(
                    "RGBA" if has_alpha(source) else "RGB"
                )
                new_image = working.resize(size, Image.Resampling.LANCZOS)
                new_fmt = fmt if fmt in EXTENSIONS else "PNG"
                if new_fmt == "JPEG" and new_image.mode == "RGBA":
                    new_image = new_image.convert("RGB")
            elif opts.action == "optimize_png":
                if fmt != "PNG":
                    return name, None, "not a png"
                if png_bit_depth(data) > 8 and not source.mode.startswith("I"):
                    # Pillow decodes 16-bit color as 8-bit: saving it again would drop the low byte.
                    return name, None, "16-bit color kept"
                # Only reductions that keep every pixel: exactly gray to L, a fully opaque alpha dropped. Palette,
                # grayscale and 16-bit pages keep their mode.
                new_image = gray_or_color(source, 0) if source.mode in ("RGB", "RGBA") else source
                new_fmt = "PNG"
            else:
                raise ValueError(f"Unknown action {opts.action}")
            encoded = encode(new_image, new_fmt, opts)
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        return name, None, f"error: {e}"
    note = "changed"
    if new_fmt == "PNG" and opts.png_optimizer:
        encoded, optimizer_note = run_png_optimizer(encoded, opts)
        if optimizer_note:
            note = f"changed, {optimizer_note}"
    if len(encoded) >= len(data) and opts.action != "downscale":
        return name, None, "not smaller"
    new_ext = ext if (new_fmt == fmt and ext in (".jpg", ".jpeg", ".png", ".webp")) else EXTENSIONS[new_fmt]
    return base + new_ext, encoded, note


def scale_from_analysis(analysis: dict[str, typing.Any]) -> float | None:
    details = analysis.get("details") or {}
    if analysis.get("category") != "classical_upscale":
        return None
    try:
        scale = float(details.get("resdet_scale") or 0)
    except (TypeError, ValueError):
        return None
    return scale if scale > 1.0 else None


def recreate(input_path: str, output_path: str, opts: Options, jobs: int) -> dict[str, typing.Any]:
    with zipfile.ZipFile(input_path, "r") as source_zip:
        infos = [info for info in source_zip.infolist() if not info.is_dir()]
        if any(os.path.splitext(info.filename)[1].lower() in ZIP_EXTS for info in infos):
            raise RuntimeError("The archive has nested zips, flatten them first")
        pages = [info for info in infos if is_page(info.filename)]
        results: dict[str, tuple[str, bytes | None, str]] = {}
        jobs = max(1, jobs)
        with concurrent.futures.ProcessPoolExecutor(max_workers=jobs) as pool:
            # A few pages at a time, so a big archive isn't read into memory at once.
            for start in range(0, len(pages), jobs * 2):
                batch = pages[start : start + jobs * 2]
                futures = {
                    pool.submit(process_page, info.filename, source_zip.read(info), opts): info.filename
                    for info in batch
                }
                for future in concurrent.futures.as_completed(futures):
                    results[futures[future]] = future.result()

        taken = {info.filename for info in infos}
        renamed: dict[str, str] = {}
        for name, (new_name, new_data, _) in results.items():
            if new_data is None or new_name == name:
                continue
            if new_name in taken:
                # Another file already has that name: keep the page as it was.
                results[name] = (name, None, "name taken")
                continue
            taken.add(new_name)
            renamed[name] = new_name

        changed = [name for name, (_, new_data, _) in results.items() if new_data is not None]
        notes: dict[str, int] = {}
        for _, _, note in results.values():
            notes[note] = notes.get(note, 0) + 1
        summary = {
            "pages": len(pages),
            "pages_changed": len(changed),
            "notes": notes,
            "action": opts.action,
        }
        if not changed:
            return {"changed": False, "summary": f"No page changed ({opts.action})", **summary}

        with zipfile.ZipFile(output_path, "w", allowZip64=True) as target_zip:
            for info in infos:
                new_name, new_data, _ = results.get(info.filename, (info.filename, None, ""))
                if new_data is None:
                    with source_zip.open(info) as source_file:
                        target_info = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                        target_info.compress_type = info.compress_type
                        target_info.external_attr = info.external_attr
                        with target_zip.open(target_info, "w", force_zip64=info.file_size > 0x7FFFFFFF) as out:
                            while chunk := source_file.read(1024 * 1024):
                                out.write(chunk)
                else:
                    target_info = zipfile.ZipInfo(new_name, date_time=info.date_time)
                    target_info.compress_type = zipfile.ZIP_STORED
                    target_info.external_attr = info.external_attr
                    target_zip.writestr(target_info, new_data)

    before, after = os.path.getsize(input_path), os.path.getsize(output_path)
    return {
        "changed": True,
        "summary": f"{len(changed)} of {len(pages)} pages changed ({opts.action}), {before} -> {after} bytes",
        "before_bytes": before,
        "after_bytes": after,
        **summary,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write an optimized copy of a ZIP archive of images.")
    parser.add_argument("input", help="The original .zip archive (read only).")
    parser.add_argument("output", help="Where to write the new .zip archive.")
    parser.add_argument("--analysis", help="JSON file with the analysis verdict (recommended_action, details).")
    parser.add_argument("--action", default="", help=f"One of {', '.join(ACTIONS)} (default: from the analysis).")
    parser.add_argument("--jpeg-quality", type=int, default=90, help="JPEG quality (default: 90).")
    parser.add_argument("--webp-quality", type=int, default=90, help="WebP quality (default: 90).")
    parser.add_argument("--webp-lossless", action="store_true", help="Lossless WebP.")
    parser.add_argument(
        "--webp-method",
        type=int,
        default=4,
        help="WebP effort, 0 (fastest) to 6 (smallest files) (default: 4).",
    )
    parser.add_argument(
        "--gray-tolerance",
        type=int,
        default=0,
        help="Largest R/G/B difference of a pixel still converted to gray (default: 0, lossless).",
    )
    parser.add_argument("--scale", type=float, default=None, help="downscale: divide the size by this factor.")
    parser.add_argument(
        "--max-mp", type=float, default=25.0, help="downscale: megapixels per page without a scale (default: 25)."
    )
    parser.add_argument(
        "--png-optimizer",
        default="",
        help=(
            "Lossless PNG optimizer every PNG written goes through, PNG on stdin to PNG on stdout "
            "(e.g. 'oxipng -o 2 -t 1 --strip safe --stdout -')."
        ),
    )
    parser.add_argument(
        "--png-optimizer-timeout", type=float, default=300.0, help="Seconds per page for --png-optimizer (default: 300)."
    )
    parser.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1), help="Pages encoded in parallel.")
    args = parser.parse_args(argv)

    analysis: dict[str, typing.Any] = {}
    if args.analysis:
        try:
            with open(args.analysis, encoding="utf-8") as analysis_file:
                loaded = json.load(analysis_file)
            if isinstance(loaded, dict):
                analysis = loaded
        except (OSError, ValueError) as e:
            print(f"Could not read the analysis file: {e}", file=sys.stderr)
            return 2
    action = args.action or str(analysis.get("action") or analysis.get("recommended_action") or "")
    if action not in ACTIONS:
        print(json.dumps({"changed": False, "summary": f"Unsupported action '{action}'"}))
        return 0
    opts = Options(
        action=action,
        jpeg_quality=max(1, min(100, args.jpeg_quality)),
        webp_quality=max(1, min(100, args.webp_quality)),
        webp_lossless=args.webp_lossless,
        webp_method=max(0, min(6, args.webp_method)),
        gray_tolerance=max(0, min(255, args.gray_tolerance)),
        scale=args.scale or scale_from_analysis(analysis),
        max_mp=max(0.5, args.max_mp),
        png_optimizer=tuple(shlex.split(args.png_optimizer)),
        png_optimizer_timeout=max(1.0, args.png_optimizer_timeout),
    )
    if opts.png_optimizer and shutil.which(opts.png_optimizer[0]) is None:
        print(f"PNG optimizer not found: {opts.png_optimizer[0]}", file=sys.stderr)
        return 2
    if not os.path.isfile(args.input):
        print(f"Archive not found: {args.input}", file=sys.stderr)
        return 2
    try:
        result = recreate(args.input, args.output, opts, args.jobs)
    except Exception as e:
        if os.path.exists(args.output):
            os.remove(args.output)
        print(f"Recreation failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
