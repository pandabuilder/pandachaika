#!/usr/bin/env python3
"""Standalone archive bloat & upscale analyzer CLI for PandaGallery (/archive-analysis/).

Inspects a sample of interior image pages inside a ZIP archive (read-only) and prints a single JSON verdict
object to stdout conforming to PandaGallery's ``archive_analysis`` external tool contract.

Dependencies: Python 3.10+, Pillow, NumPy (already in PandaGallery's virtualenv).
Optional: ``resdet`` on PATH for classical resampling (bilinear/bicubic/lanczos/nearest) detection.

Example ``settings.yaml`` configuration:
    archive_analysis:
      enable: true
      default_tool: bloat_analyzer
      tools:
        bloat_analyzer:
          enable: true
          name: 'Bloat & Upscale Analyzer'
          description: 'Detects PNG/JPEG bloat, fake PNGs, 16-bit RGBA waste, extreme res, and classical upscaling.'
          executable_path: 'python3 scripts/archive_bloat_analyzer.py {archive}'
          extra_arguments: ['--samples', '6']
          timeout: 120
          default_mark_reason: 'bloated_archive'
          default_priority: 2.0
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import typing
import zipfile

import numpy as np
from PIL import Image

Image.MAX_IMAGE_PIXELS = 250_000_000

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# Standard IJG luminance quantization table (Q=50 baseline) used to estimate JPEG quality factor without ImageMagick.
_IJG_LUMA_Q50 = (
    16, 11, 10, 16, 24, 40, 51, 61,
    12, 12, 14, 19, 26, 58, 60, 55,
    14, 13, 16, 24, 40, 57, 69, 56,
    14, 17, 22, 29, 51, 87, 80, 62,
    18, 22, 37, 56, 68, 109, 103, 77,
    24, 35, 55, 64, 81, 104, 113, 92,
    49, 64, 78, 87, 103, 121, 120, 101,
    72, 92, 95, 98, 112, 100, 103, 99,
)


def parse_png_bit_depth(raw: bytes) -> int | None:
    """Read bit depth directly from PNG IHDR chunk (Pillow silently downcasts 16-bit RGBA to 8-bit)."""
    if len(raw) < 26 or not raw.startswith(PNG_SIGNATURE):
        return None
    if raw[12:16] != b"IHDR":
        return None
    # IHDR data starts at byte 16: width(4), height(4), bit_depth(1), color_type(1)
    bit_depth = struct.unpack(">B", raw[24:25])[0]
    return int(bit_depth)


def estimate_jpeg_quality(im: Image.Image) -> int | None:
    """Estimate IJG-equivalent JPEG quality factor (1-100) from Pillow's luminance quantization table."""
    qtables = getattr(im, "quantization", None)
    if not qtables or 0 not in qtables:
        return None
    luma = list(qtables[0])
    if len(luma) != 64:
        return None
    if all(v <= 1 for v in luma):
        return 100
    # Compute average scale factor relative to IJG Q50 baseline across AC/DC coefficients.
    ratios = [luma[i] / _IJG_LUMA_Q50[i] for i in range(64) if _IJG_LUMA_Q50[i] > 0]
    if not ratios:
        return None
    mean_ratio = sum(ratios) / len(ratios)
    if mean_ratio <= 0.02:
        return 100
    if mean_ratio < 1.0:
        # IJG formula: scale = 200 - 2*Q  =>  mean_ratio = (200 - 2*Q)/100
        q = 100.0 - 50.0 * mean_ratio
    else:
        # IJG formula: scale = 5000 / Q   =>  mean_ratio = 50 / Q
        q = 50.0 / mean_ratio
    return max(1, min(100, int(round(q))))


def list_images_in_zip(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    items = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        base = os.path.basename(info.filename)
        if base.startswith(".") or "__MACOSX" in info.filename:
            continue
        ext = os.path.splitext(base)[1].lower()
        if ext in IMAGE_EXTS:
            items.append(info)
    items.sort(key=lambda x: x.filename)
    return items


def sample_indices(n: int, k: int = 6) -> list[int]:
    if n <= 0:
        return []
    start = 1 if n >= 5 else 0
    end = n - 1 if n >= 6 else n
    pool = list(range(start, end))
    if len(pool) <= k:
        return pool
    if k <= 1:
        return [pool[len(pool) // 2]]
    step = (len(pool) - 1) / (k - 1)
    return sorted({pool[round(i * step)] for i in range(k)})


def compute_psnr(a: np.ndarray, b: np.ndarray) -> float:
    diff = a.astype(np.float32) - b.astype(np.float32)
    mse = float(np.mean(diff * diff))
    if mse <= 1e-10:
        return 99.0
    return 10.0 * math.log10((255.0 * 255.0) / mse)


def compute_fast_ssim(a: np.ndarray, b: np.ndarray) -> float:
    """Fast 8x8 block SSIM on 2D float32 luminance arrays."""
    h, w = a.shape
    h8, w8 = (h // 8) * 8, (w // 8) * 8
    if h8 < 8 or w8 < 8:
        return 1.0
    a_blk = a[:h8, :w8].reshape(h8 // 8, 8, w8 // 8, 8).transpose(0, 2, 1, 3).reshape(-1, 64)
    b_blk = b[:h8, :w8].reshape(h8 // 8, 8, w8 // 8, 8).transpose(0, 2, 1, 3).reshape(-1, 64)
    mu_a = a_blk.mean(axis=1)
    mu_b = b_blk.mean(axis=1)
    var_a = a_blk.var(axis=1)
    var_b = b_blk.var(axis=1)
    cov = ((a_blk - mu_a[:, None]) * (b_blk - mu_b[:, None])).mean(axis=1)
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    num = (2.0 * mu_a * mu_b + c1) * (2.0 * cov + c2)
    den = (mu_a * mu_a + mu_b * mu_b + c1) * (var_a + var_b + c2)
    return float(np.mean(num / den))


def jpeg_blockiness_score(gray: np.ndarray) -> float:
    """Detect periodic 8x8 JPEG DCT block boundaries inside non-JPEG containers (fake PNGs)."""
    h, w = gray.shape
    if h < 64 or w < 64:
        return 1.0
    ch, cw = min(h, 1500), min(w, 1500)
    y0, x0 = (h - ch) // 2, (w - cw) // 2
    sub = gray[y0 : y0 + ch, x0 : x0 + cw]

    dx = np.abs(np.diff(sub, axis=1))
    dy = np.abs(np.diff(sub, axis=0))
    col_means = [float(dx[:, offset::8].mean()) for offset in range(8)]
    row_means = [float(dy[offset::8, :].mean()) for offset in range(8)]

    def peak_ratio(vals: list[float]) -> float:
        med = statistics.median(vals)
        if med < 0.25:
            return 1.0
        return max(vals) / med

    return max(peak_ratio(col_means), peak_ratio(row_means))


def run_resdet_isotropic(
    gray: np.ndarray,
    tmpdir: str,
    idx: int,
    resdet_bin: str,
    min_conf: float = 0.65,
) -> dict[str, typing.Any] | None:
    """Run ``resdet -v 3`` on a central crop (<=2400x2400) and return the best isotropic upscale candidate.

    Filtering for dim >= 300, scale in [1.20, 4.5], and |scale_w - scale_h| <= 12% eliminates both spurious tiny
    low-frequency bins and halftone manga screentone false positives.
    """
    h, w = gray.shape
    ch, cw = min(h, 2400), min(w, 2400)
    y0, x0 = (h - ch) // 2, (w - cw) // 2
    crop = gray[y0 : y0 + ch, x0 : x0 + cw].astype(np.uint8)
    rd_path = os.path.join(tmpdir, f"resdet_{idx}.png")
    Image.fromarray(crop, mode="L").save(rd_path, format="PNG", compress_level=1)

    try:
        proc = subprocess.run(
            [resdet_bin, "-v", "3", rd_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None

    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None

    def parse_line(ln: str, dim_size: int) -> list[tuple[int, float, float]]:
        out: list[tuple[int, float, float]] = []
        for tok in ln.split():
            if ":" not in tok:
                continue
            d_s, c_s = tok.split(":", 1)
            try:
                dim = int(d_s)
                conf = float(c_s)
            except ValueError:
                continue
            if conf < min_conf or dim < 300:
                continue
            scale = dim_size / dim
            if 1.20 <= scale <= 4.5:
                out.append((dim, conf, scale))
        return out

    w_cands = parse_line(lines[0], cw)
    h_cands = parse_line(lines[1], ch)
    best: dict[str, typing.Any] | None = None
    for _, conf_w, scale_w in w_cands:
        for _, conf_h, scale_h in h_cands:
            if abs(scale_w - scale_h) / max(scale_w, scale_h) <= 0.12:
                score = min(conf_w, conf_h)
                if best is None or score > best["confidence"]:
                    best = {
                        "scale": round((scale_w + scale_h) / 2.0, 2),
                        "confidence": round(score, 3),
                    }
    return best


def analyze_page(
    raw: bytes,
    ext: str,
    tmpdir: str,
    idx: int,
    resdet_bin: str | None,
) -> dict[str, typing.Any]:
    orig_size = len(raw)
    png_bit_depth = parse_png_bit_depth(raw)

    with Image.open(io.BytesIO(raw)) as im:
        fmt = (im.format or ext.lstrip(".")).upper()
        mode = im.mode
        w, h = im.size
        jpeg_q = estimate_jpeg_quality(im) if fmt == "JPEG" else None
        im.load()

        useless_alpha = False
        effectively_gray = False
        exactly_gray = False
        if mode in ("RGBA", "LA"):
            alpha = np.array(im.getchannel("A"))
            if int(alpha.min()) == 255:
                useless_alpha = True

        if mode in ("RGB", "RGBA", "P"):
            rgb = np.array(im.convert("RGB"))
            sub_rgb = rgb[::2, ::2]
            rg = np.abs(sub_rgb[:, :, 0].astype(np.int16) - sub_rgb[:, :, 1].astype(np.int16))
            gb = np.abs(sub_rgb[:, :, 1].astype(np.int16) - sub_rgb[:, :, 2].astype(np.int16))
            channel_diff = np.maximum(rg, gb)
            if float(np.percentile(channel_diff, 99.0)) <= 4.0:
                effectively_gray = True
                exactly_gray = int(channel_diff.max()) == 0
            gray = np.array(im.convert("L"), dtype=np.float32)
        else:
            effectively_gray = True
            gray = np.array(im.convert("L"), dtype=np.float32)

        target_im = im.convert("L") if effectively_gray else im.convert("RGB")

        # 1. Lossless 8-bit grayscale PNG savings (only when source is PNG with wasted channels/bit-depth)
        png_l_savings: float | None = None
        if fmt == "PNG" and effectively_gray and (mode in ("RGB", "RGBA", "LA") or (png_bit_depth or 8) > 8):
            buf_png = io.BytesIO()
            im.convert("L").save(buf_png, format="PNG", compress_level=6)
            png_l_savings = 1.0 - (len(buf_png.getvalue()) / max(orig_size, 1))

        # 1b. Lossless recompression savings (optimize_png): the same pixels, as L when exactly gray and without an
        # opaque alpha, compressed again. 16-bit RGB(A) is skipped: Pillow decodes it as 8-bit.
        png_opt_savings: float | None = None
        if fmt == "PNG" and ((png_bit_depth or 8) <= 8 or mode.startswith("I")):
            lossless_im: Image.Image = im
            if mode == "RGBA" and useless_alpha:
                lossless_im = im.convert("RGB")
            if exactly_gray and lossless_im.mode == "RGB":
                lossless_im = lossless_im.convert("L")
            buf_opt = io.BytesIO()
            lossless_im.save(buf_opt, format="PNG", compress_level=9)
            png_opt_savings = 1.0 - (len(buf_opt.getvalue()) / max(orig_size, 1))

        # 2. Lossy JPEG Q88 savings + SSIM on central <=2400x2400 crop
        buf_jpg = io.BytesIO()
        target_im.save(buf_jpg, format="JPEG", quality=88)
        jpg88_bytes = buf_jpg.getvalue()
        jpg88_savings = 1.0 - (len(jpg88_bytes) / max(orig_size, 1))
        with Image.open(io.BytesIO(jpg88_bytes)) as rim:
            rgray = np.array(rim.convert("L"), dtype=np.float32)

        ch, cw = min(h, 2400), min(w, 2400)
        y0, x0 = (h - ch) // 2, (w - cw) // 2
        gray_sub = gray[y0 : y0 + ch, x0 : x0 + cw]
        rgray_sub = rgray[y0 : y0 + ch, x0 : x0 + cw]
        jpg88_ssim = compute_fast_ssim(gray_sub, rgray_sub)

        # 3. Lossy WebP Q85 savings (skip >40MP or >16383px to avoid VP8 partition overflow)
        webp85_savings: float | None = None
        if w * h <= 40_000_000 and max(w, h) <= 16383:
            try:
                buf_webp = io.BytesIO()
                target_im.save(buf_webp, format="WEBP", quality=85, method=0)
                webp85_savings = 1.0 - (len(buf_webp.getvalue()) / max(orig_size, 1))
            except Exception:
                webp85_savings = None

        # 4. 0.5x Lanczos round-trip softness check on central crop
        half_w, half_h = max(1, cw // 2), max(1, ch // 2)
        g_im = Image.fromarray(gray_sub.astype(np.uint8), mode="L")
        rt_im = g_im.resize((half_w, half_h), Image.Resampling.LANCZOS).resize((cw, ch), Image.Resampling.LANCZOS)
        rt50_psnr = compute_psnr(gray_sub, np.array(rt_im, dtype=np.float32))

    bpp = (orig_size * 8.0) / max(w * h, 1)
    blockiness = jpeg_blockiness_score(gray) if fmt != "JPEG" else 1.0
    resdet_iso = run_resdet_isotropic(gray, tmpdir, idx, resdet_bin) if resdet_bin else None

    return {
        "w": w,
        "h": h,
        "mp": (w * h) / 1_000_000.0,
        "fmt": fmt,
        "mode": mode,
        "png_bit_depth": png_bit_depth,
        "bytes": orig_size,
        "bpp": bpp,
        "eff_gray": effectively_gray,
        "useless_alpha": useless_alpha,
        "jpeg_q": jpeg_q,
        "blockiness": blockiness,
        "png_l_savings": png_l_savings,
        "png_opt_savings": png_opt_savings,
        "jpg88_savings": jpg88_savings,
        "jpg88_ssim": jpg88_ssim,
        "webp85_savings": webp85_savings,
        "rt50_psnr": rt50_psnr,
        "resdet_iso": resdet_iso,
    }


def _severity_from_savings(savings_mb: float, savings_pct: float, base: float = 1.5) -> float:
    score = base
    if savings_mb >= 150:
        score += 2.0
    elif savings_mb >= 60:
        score += 1.5
    elif savings_mb >= 20:
        score += 1.0
    elif savings_mb >= 8:
        score += 0.5
    if savings_pct >= 75:
        score += 0.8
    elif savings_pct >= 55:
        score += 0.5
    elif savings_pct >= 35:
        score += 0.2
    return round(min(4.5, max(0.5, score)), 2)


def analyze_archive(
    archive_path: str,
    samples: int = 6,
    min_savings_pct: float = 35.0,
    min_savings_mb: float = 5.0,
    extreme_mp: float = 45.0,
    use_resdet: bool = True,
    min_lossless_pct: float = 15.0,
) -> dict[str, typing.Any]:
    disk_size = os.path.getsize(archive_path)
    resdet_bin = shutil.which("resdet") if use_resdet else None

    pages: list[dict[str, typing.Any]] = []
    total_pages = 0
    with zipfile.ZipFile(archive_path, "r") as zf:
        imgs = list_images_in_zip(zf)
        total_pages = len(imgs)
        if total_pages == 0:
            return {
                "flagged": False,
                "category": "other",
                "current_size": disk_size,
                "summary": "No image files found in archive.",
                "details": {"total_pages": 0},
            }
        idxs = sample_indices(total_pages, k=max(1, samples))
        with tempfile.TemporaryDirectory() as tmpdir:
            for pos, i in enumerate(idxs):
                info = imgs[i]
                ext = os.path.splitext(info.filename)[1].lower()
                raw = zf.read(info)
                try:
                    pages.append(analyze_page(raw, ext, tmpdir, pos, resdet_bin))
                except Exception:
                    continue

    if not pages:
        raise RuntimeError("Could not decode any sampled images from archive.")

    n = len(pages)
    fmt_mode = statistics.mode(p["fmt"] for p in pages)
    color_mode = statistics.mode(p["mode"] for p in pages)
    med_w = int(statistics.median(p["w"] for p in pages))
    med_h = int(statistics.median(p["h"] for p in pages))
    med_mp = round(statistics.median(p["mp"] for p in pages), 2)
    med_bpp = round(statistics.median(p["bpp"] for p in pages), 2)
    med_mb = round(statistics.median(p["bytes"] for p in pages) / (1024 * 1024), 2)
    gray_pct = round(100.0 * sum(1 for p in pages if p["eff_gray"]) / n, 1)
    useless_alpha_pct = round(100.0 * sum(1 for p in pages if p["useless_alpha"]) / n, 1)
    bit16_pct = round(100.0 * sum(1 for p in pages if (p["png_bit_depth"] or 8) > 8) / n, 1)

    jpeg_qs = [p["jpeg_q"] for p in pages if p["jpeg_q"] is not None]
    med_jpeg_q = int(round(statistics.median(jpeg_qs))) if jpeg_qs else None
    med_blk = round(statistics.median(p["blockiness"] for p in pages), 3)
    med_rt50 = round(statistics.median(p["rt50_psnr"] for p in pages), 1)
    med_jpg88_sav = round(100.0 * statistics.median(p["jpg88_savings"] for p in pages), 1)
    med_jpg88_ssim = round(statistics.median(p["jpg88_ssim"] for p in pages), 4)

    webp_vals = [p["webp85_savings"] for p in pages if p["webp85_savings"] is not None]
    med_webp85_sav = round(100.0 * statistics.median(webp_vals), 1) if webp_vals else None

    png_l_vals = [p["png_l_savings"] for p in pages if p["png_l_savings"] is not None]
    med_png_l_sav = round(100.0 * statistics.median(png_l_vals), 1) if png_l_vals else None

    png_opt_vals = [p["png_opt_savings"] for p in pages if p["png_opt_savings"] is not None]
    med_png_opt_sav = round(100.0 * statistics.median(png_opt_vals), 1) if png_opt_vals else None

    iso_hits = [p["resdet_iso"] for p in pages if p["resdet_iso"] is not None]
    resdet_scale = round(statistics.median(h["scale"] for h in iso_hits), 2) if iso_hits else None
    resdet_conf = round(statistics.median(h["confidence"] for h in iso_hits), 3) if iso_hits else None

    # Decision & classification rules (ordered by specificity and safety).
    tags: list[str] = []
    category = "other"
    recommended_action = ""
    est_savings_pct = 0.0
    flagged = False
    reasons: list[str] = []

    is_halftone_crisp = med_rt50 < 23.0 and gray_pct >= 75.0
    disk_mb = disk_size / (1024 * 1024)

    # Collect cause tags
    if bit16_pct >= 50.0:
        tags.append("png_16bit")
    if fmt_mode == "PNG" and gray_pct >= 75.0 and color_mode in ("RGB", "RGBA", "LA"):
        tags.append("gray_in_rgb")
    if useless_alpha_pct >= 50.0:
        tags.append("useless_alpha")
    if fmt_mode == "PNG" and med_blk >= 1.09:
        tags.append("fake_png")
    if fmt_mode == "JPEG" and med_jpeg_q is not None and med_jpeg_q >= 96:
        tags.append(f"jpg_q{med_jpeg_q}")
    if len(iso_hits) >= max(2, math.ceil(n * 0.5)) and (resdet_scale or 1.0) >= 1.25 and med_rt50 >= 26.0:
        tags.append(f"resdet_{resdet_scale}x")
    if med_mp >= extreme_mp:
        tags.append(f"extreme_{int(round(med_mp))}mp")

    # 1. Lossless-fixable PNG mode/depth bloat first (prefer lossless whenever it beats or matches lossy,
    #    especially 16-bit / RGBA / RGB on grayscale halftone manga).
    best_lossy_sav = max(med_jpg88_sav, med_webp85_sav if med_webp85_sav is not None else -999.0)
    if (
        fmt_mode == "PNG"
        and med_png_l_sav is not None
        and med_png_l_sav >= min_savings_pct
        and (disk_mb * med_png_l_sav / 100.0) >= min_savings_mb
        and (is_halftone_crisp or "png_16bit" in tags or med_png_l_sav >= best_lossy_sav - 15.0)
    ):
        flagged = True
        category = "png_mode_bloat"
        recommended_action = "convert_png_l"
        est_savings_pct = med_png_l_sav
        depth_txt = "16-bit " if "png_16bit" in tags else ""
        reasons.append(
            f"{depth_txt}{color_mode} PNG on {gray_pct:.0f}% grayscale pages ({med_w}x{med_h}, {med_mb} MB/p). "
            f"Lossless 8-bit grayscale PNG saves ~{med_png_l_sav:.0f}%."
        )

    # 2. Fake PNG (JPEG 8x8 block traces inside PNG container where lossy saves significantly more than lossless)
    elif "fake_png" in tags and best_lossy_sav >= min_savings_pct and (disk_mb * best_lossy_sav / 100.0) >= min_savings_mb:
        flagged = True
        category = "fake_png"
        if med_webp85_sav is not None and med_webp85_sav >= med_jpg88_sav + 5.0:
            recommended_action = "convert_webp"
            est_savings_pct = med_webp85_sav
        else:
            recommended_action = "convert_jpg"
            est_savings_pct = med_jpg88_sav
        reasons.append(
            f"PNG shows JPEG 8x8 block traces (blockiness {med_blk}, {med_mb} MB/p, BPP {med_bpp}). "
            f"Re-encoding saves ~{est_savings_pct:.0f}% (SSIM {med_jpg88_ssim})."
        )

    # 3. Over-saved JPEG (Q >= 96 with major re-encode savings at high SSIM)
    elif (
        fmt_mode == "JPEG"
        and med_jpeg_q is not None
        and med_jpeg_q >= 95
        and best_lossy_sav >= min_savings_pct
        and med_jpg88_ssim >= 0.96
        and (disk_mb * best_lossy_sav / 100.0) >= min_savings_mb
    ):
        flagged = True
        category = "jpeg_overquality"
        if med_webp85_sav is not None and med_webp85_sav >= med_jpg88_sav + 12.0:
            recommended_action = "convert_webp"
            est_savings_pct = med_webp85_sav
        else:
            recommended_action = "reencode_jpg"
            est_savings_pct = med_jpg88_sav
        extra_note = " (100% grayscale stored in RGB)" if (color_mode == "RGB" and gray_pct >= 90.0) else ""
        reasons.append(
            f"Over-saved JPEG Q{med_jpeg_q}{extra_note} ({med_w}x{med_h}, {med_mb} MB/p, BPP {med_bpp}). "
            f"Re-encoding saves ~{est_savings_pct:.0f}% (JPG Q88 SSIM {med_jpg88_ssim})."
        )

    # 4. General PNG / container bloat (e.g. full-color artbook as 14 BPP PNG, or RGBA PNG where lossy saves >> lossless)
    elif (
        fmt_mode == "PNG"
        and best_lossy_sav >= max(min_savings_pct, 50.0)
        and med_jpg88_ssim >= 0.95
        and (disk_mb * best_lossy_sav / 100.0) >= min_savings_mb
    ):
        flagged = True
        category = "png_mode_bloat" if ("gray_in_rgb" in tags or "useless_alpha" in tags) else "container_bloat"
        if med_webp85_sav is not None and med_webp85_sav >= med_jpg88_sav + 5.0:
            recommended_action = "convert_webp"
            est_savings_pct = med_webp85_sav
        else:
            recommended_action = "convert_jpg"
            est_savings_pct = med_jpg88_sav
        lossless_note = f" (or lossless 8-bit PNG-L: ~{med_png_l_sav:.0f}%)" if med_png_l_sav and med_png_l_sav >= 30 else ""
        reasons.append(
            f"Bloated {color_mode} PNG ({med_w}x{med_h}, {med_mb} MB/p, BPP {med_bpp}). "
            f"{recommended_action} saves ~{est_savings_pct:.0f}% at SSIM {med_jpg88_ssim}{lossless_note}."
        )

    # 5. Classical upscaling detected via isotropic resdet + soft round-trip
    elif any(t.startswith("resdet_") for t in tags):
        flagged = True
        category = "classical_upscale"
        recommended_action = "downscale"
        scale = resdet_scale or 1.5
        est_savings_pct = round(min(85.0, (1.0 - 1.0 / (scale * scale)) * 100.0), 1)
        est_w = int(round(med_w / scale))
        est_h = int(round(med_h / scale))
        reasons.append(
            f"Classical upscale detected on {len(iso_hits)}/{n} sampled pages "
            f"(resdet ~{scale}x, conf {resdet_conf}, est. native ~{est_w}x{est_h}, rt50 {med_rt50} dB)."
        )

    # 6. Extreme resolution (e.g. >45 MP per page)
    elif med_mp >= extreme_mp and disk_mb >= 40.0:
        flagged = True
        category = "extreme_resolution"
        recommended_action = "downscale"
        est_savings_pct = 50.0
        reasons.append(
            f"Extreme resolution {med_w}x{med_h} ({med_mp:.1f} MP/page, {med_mb} MB/p, {total_pages}p)."
        )

    # 7. Poorly compressed PNG: compressing the same pixels again saves enough (PNGs saved without or with fast
    #    compression). A lower bar than the lossy fixes, as nothing is lost.
    elif (
        fmt_mode == "PNG"
        and med_png_opt_sav is not None
        and med_png_opt_sav >= min_lossless_pct
        and (disk_mb * med_png_opt_sav / 100.0) >= min_savings_mb
    ):
        flagged = True
        category = "container_bloat"
        recommended_action = "optimize_png"
        est_savings_pct = med_png_opt_sav
        tags.append("png_poor_compression")
        reasons.append(
            f"Poorly compressed {color_mode} PNG ({med_w}x{med_h}, {med_mb} MB/p, BPP {med_bpp}). "
            f"Lossless recompression saves ~{med_png_opt_sav:.0f}% (more with a PNG optimizer like oxipng)."
        )

    est_savings_bytes = max(0, int(round(disk_size * (est_savings_pct / 100.0)))) if flagged else 0
    est_new_size = max(0, disk_size - est_savings_bytes) if flagged else disk_size
    est_savings_mb = est_savings_bytes / (1024 * 1024)

    if recommended_action:
        tags.append(f"rec:{recommended_action}")

    mark_reason = "upscaled_archive" if category == "classical_upscale" else "bloated_archive"
    severity = _severity_from_savings(est_savings_mb, est_savings_pct) if flagged else 0.0

    return {
        "flagged": flagged,
        "category": category,
        "recommended_action": recommended_action,
        "severity": severity,
        "current_size": disk_size,
        "estimated_new_size": est_new_size if flagged else None,
        "estimated_savings_bytes": est_savings_bytes,
        "estimated_savings_pct": round(est_savings_pct, 1) if flagged else None,
        "mark_reason": mark_reason if flagged else "",
        "mark_extra": ";".join(dict.fromkeys(tags))[:200],
        "summary": " ".join(reasons) if reasons else f"Clean ({fmt_mode}/{color_mode} {med_w}x{med_h}, {med_mb} MB/p, BPP {med_bpp}).",
        "details": {
            "total_pages": total_pages,
            "sampled_pages": n,
            "format": fmt_mode,
            "mode": color_mode,
            "median_width": med_w,
            "median_height": med_h,
            "median_mp": med_mp,
            "median_mb_per_page": med_mb,
            "median_bpp": med_bpp,
            "grayscale_pct": gray_pct,
            "useless_alpha_pct": useless_alpha_pct,
            "png_16bit_pct": bit16_pct,
            "jpeg_quality": med_jpeg_q,
            "jpeg_blockiness": med_blk,
            "rt50_psnr": med_rt50,
            "png_l_savings_pct": med_png_l_sav,
            "png_recompress_savings_pct": med_png_opt_sav,
            "jpg88_savings_pct": med_jpg88_sav,
            "jpg88_ssim": med_jpg88_ssim,
            "webp85_savings_pct": med_webp85_sav,
            "resdet_available": bool(resdet_bin),
            "resdet_hits": len(iso_hits),
            "resdet_scale": resdet_scale,
            "resdet_confidence": resdet_conf,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Analyze a ZIP archive for image bloat, fake PNGs, over-saved JPEGs, and classical upscaling."
    )
    parser.add_argument("archive", help="Path to the .zip archive to analyze (read-only).")
    parser.add_argument("--samples", type=int, default=6, help="Number of interior pages to sample (default: 6).")
    parser.add_argument(
        "--min-savings-pct",
        type=float,
        default=35.0,
        help="Minimum estimated size savings percentage to flag bloat (default: 35.0).",
    )
    parser.add_argument(
        "--min-savings-mb",
        type=float,
        default=5.0,
        help="Minimum estimated absolute size savings in MB to flag bloat (default: 5.0).",
    )
    parser.add_argument(
        "--extreme-mp",
        type=float,
        default=45.0,
        help="Median megapixels per page above which to flag extreme_resolution (default: 45.0).",
    )
    parser.add_argument(
        "--min-lossless-pct",
        type=float,
        default=15.0,
        help="Minimum lossless PNG recompression savings percentage to recommend optimize_png (default: 15.0).",
    )
    parser.add_argument("--no-resdet", action="store_true", help="Disable resdet classical upscaling check.")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")
    args = parser.parse_args(argv)

    if not os.path.isfile(args.archive):
        print(f"Archive file not found: {args.archive}", file=sys.stderr)
        return 2

    try:
        result = analyze_archive(
            args.archive,
            samples=args.samples,
            min_savings_pct=args.min_savings_pct,
            min_savings_mb=args.min_savings_mb,
            extreme_mp=args.extreme_mp,
            use_resdet=not args.no_resdet,
            min_lossless_pct=args.min_lossless_pct,
        )
    except Exception as e:
        print(f"Analysis failed: {e}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2 if args.pretty else None, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
