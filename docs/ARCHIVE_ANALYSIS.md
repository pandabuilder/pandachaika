# Archive Quality & Bloat Analysis

Runs configurable external command-line analyzers against `.zip` archives in background workers (`/archive-analysis/`)
to find bloated containers, wasted PNG color modes/bit depths, fake PNGs, over-saved JPEGs, extreme resolutions, or
classically upscaled images.

Findings are stored in their own tables (`ArchiveAnalysisRun` / `ArchiveAnalysisResult`) so you can run audits, sort
results by estimated reclaimable space, and tune thresholds without flooding the archive marks queue
(`ArchiveManageEntry`). Writing system marks is opt-in — either per run or selectively from the results table.

---

## Bundled Analyzer (`scripts/archive_bloat_analyzer.py`)

PandaGallery ships with a standalone, read-only analyzer at `scripts/archive_bloat_analyzer.py` that implements the
external tool JSON contract.

### Dependencies

- **Required:** Python 3.10+, **Pillow**, and **NumPy** — all already installed in PandaGallery's environment (`.venv`
  / Docker image). **No external binaries are required.**
  - PNG 16-bit depth detection reads the raw PNG `IHDR` header directly in Python.
  - JPEG quality estimation reads Pillow's `quantization` tables using the IJG baseline formula (no ImageMagick or
    `exiftool` needed).
  - Re-encode bloat comparisons (8-bit grayscale PNG, JPEG Q88, WebP Q85) and fast 8×8 block SSIM run in-memory via
    Pillow and NumPy.
- **Optional:** [`resdet`](https://github.com/0x09/resdet) on `PATH` for **classical upscaling** detection
  (bilinear, bicubic, Lanczos, nearest-neighbor).
  - The script checks `shutil.which("resdet")` automatically. If `resdet` is not installed, every bloat/format/mode/fake-PNG/JPEG-quality/extreme-resolution check still runs normally, and only classical upscale detection is skipped (`details.resdet_available: false`).
  - Pass `--no-resdet` to disable `resdet` even if it is installed.

### How It Works

For each archive (opened strictly **read-only**):

1. **Page sampling:** Lists image members inside the `.zip` (ignoring hidden files and `__MACOSX`) and picks up to
   `--samples` evenly spaced **interior** pages (skipping the first and last pages when the archive has ≥ 5–6 pages so
   color covers and credit pages don't skew the median).
2. **Per-page measurements:**
   - **Dimensions, format, mode, BPP:** Width, height, megapixels, container format, Pillow color mode, and
     bits-per-pixel (`bytes * 8 / (width * height)`).
   - **Raw PNG bit depth (`IHDR`):** Detects 16-bit PNGs (e.g., 16-bit RGBA), which Pillow otherwise downcasts silently
     to 8-bit.
   - **Wasted channels:** Flags `RGB`/`RGBA`/`P` pages where 99% of pixels have `max(|R-G|, |G-B|) <= 4`
     (`grayscale_pct`), and `RGBA`/`LA` pages whose alpha channel is 100% opaque (`useless_alpha_pct`).
   - **Lossless 8-bit `PNG-L` test:** For PNGs that are effectively grayscale but stored as `RGB`, `RGBA`, `LA`, or
     16-bit, re-encodes in memory to 8-bit grayscale PNG (`mode="L"`, `compress_level=6`) to measure **lossless** size
     savings.
   - **Lossy re-encode & SSIM test:** Re-encodes to JPEG Q88 (and WebP Q85 when ≤ 40 MP and ≤ 16383 px to avoid VP8
     partition overflow) and computes fast 8×8 block SSIM on a central crop (≤ 2400×2400).
   - **JPEG 8×8 blockiness (`fake_png`):** On non-JPEG images, compares pixel gradients across 8-pixel grid boundaries
     against internal gradients across all 8 phase offsets to spot JPEGs that were decoded and re-saved as PNG.
   - **JPEG quality (`jpeg_quality`):** Estimates IJG quality (1–100) from the luminance quantization table.
   - **0.5× round-trip softness (`rt50_psnr`):** Downscales a central crop to 0.5× with Lanczos, upscales back to 1×,
     and measures PSNR. Crisp native halftone manga scores ~16–22 dB; soft 2× upscales score ~32–36+ dB.
   - **Filtered isotropic `resdet` (if installed):** Runs `resdet -v 3` on a central crop (≤ 2400×2400) and keeps only
     candidates with `dim >= 300`, scale in `[1.20, 4.5]`, `confidence >= 0.65`, and **isotropic** scaling
     (`|scale_w - scale_h| / max <= 12%`). This eliminates both spurious tiny low-frequency bins and periodic halftone
     screentone false positives.
3. **Archive-level classification** (using medians across sampled pages, in priority order):

| Priority | Category | Typical Trigger | Recommended Action |
| :---: | :--- | :--- | :--- |
| 1 | `png_mode_bloat` | 16-bit or `RGB`/`RGBA`/`LA` PNG on ≥ 75% grayscale pages where lossless 8-bit `PNG-L` saves ≥ `--min-savings-pct` (preferred ahead of lossy on crisp halftone manga) | `convert_png_l` |
| 2 | `fake_png` | PNG with JPEG 8×8 blockiness ≥ `1.09` and large lossy savings | `convert_webp` / `convert_jpg` |
| 3 | `jpeg_overquality` | JPEG with estimated `Q >= 95`, high SSIM (≥ 0.96), and savings ≥ `--min-savings-pct` | `reencode_jpg` / `convert_webp` |
| 4 | `container_bloat` / `png_mode_bloat` | PNG (e.g., full-color artbook at high BPP) where lossy saves ≥ 50% at SSIM ≥ 0.95 | `convert_webp` / `convert_jpg` |
| 5 | `classical_upscale` | Majority of sampled pages hit isotropic `resdet` (≥ 1.25×) AND `rt50_psnr >= 26 dB` | `downscale` |
| 6 | `extreme_resolution` | Median megapixels ≥ `--extreme-mp` (default 45 MP) and archive ≥ 40 MB | `downscale` |

> [!NOTE]
> **AI / neural upscaling (Waifu2x, Real-ESRGAN, MangaJaNai, etc.):** `resdet` only detects classical mathematical
> resampling (bilinear, bicubic, Lanczos, nearest-neighbor). Because neural upscalers synthesize sharp edges, they will
> not trigger `classical_upscale` — though AI-upscaled archives saved as bloated PNGs or Q99 JPEGs will still be caught
> by the bloat/resolution checks. You can plug a separate ML/ONNX detector in as an additional named tool under
> `archive_analysis.tools`.

### Standalone CLI Usage

You can run the script directly on any `.zip` archive to inspect its output or tune thresholds before running a batch:

```bash
uv run python scripts/archive_bloat_analyzer.py /path/to/archive.zip --pretty
```

Available flags:

- `--samples N` — number of interior pages to sample (default: `6`).
- `--min-savings-pct PCT` — minimum estimated savings percentage to flag bloat (default: `35.0`).
- `--min-savings-mb MB` — minimum estimated absolute savings in MB to flag bloat (default: `5.0`).
- `--extreme-mp MP` — median megapixels per page above which to flag `extreme_resolution` (default: `45.0`).
- `--no-resdet` — disable `resdet` classical upscaling checks.
- `--pretty` — pretty-print the JSON output.

---

## Setup in `settings.yaml`

Enable `archive_analysis` and register one or more named tools under `tools`:

```yaml
archive_analysis:
  enable: true
  default_tool: bloat_analyzer
  tools:
    bloat_analyzer:
      enable: true
      name: 'Bloat & Upscale Analyzer'
      description: 'Checks PNG/JPEG encoding bloat, fake PNGs, 16-bit RGBA waste, extreme res, and classical upscaling (resdet).'
      # Use the Python interpreter that has Pillow and NumPy installed:
      executable_path: '/path/to/pandagallery/.venv/bin/python /path/to/pandagallery/scripts/archive_bloat_analyzer.py {archive}'
      extra_arguments: ['--samples', '6']
      timeout: 120
      default_mark_reason: 'bloated_archive'
      default_priority: 2.0
      clear_mark_on_pass: false
```

In Docker deployments, `/app/.venv/bin/python` (or `python3` if the venv is on `PATH`) and `/app/scripts/archive_bloat_analyzer.py` are available inside the `worker` container. Remember that external tools execute inside the **worker** process (`manage.py run_workers`), so the executable and any optional binaries like `resdet` must be installed in the worker environment.

---

## Using `/archive-analysis/`

Open **Data → Archive quality / bloat analysis** (staff only).

1. **Pick a tool and scope:**
   - **All archives**, **Media subfolders**, **Specific archives** (picker or ad-hoc filter), or a **Saved filter preset (Smart View)**.
   - **Tip for large libraries:** Rather than scanning tens of thousands of already-compact archives, create a Smart View in `/manage-archives/` (for example, large archives or PNG archives) and target that preset first.
2. **Choose whether to write marks automatically:**
   - Leave **"Write system marks for flagged archives"** unchecked while exploring or tuning thresholds.
   - Check it (or use the **"Write / update system marks"** bulk action on filtered results afterward) when you want flagged archives to receive `ArchiveManageEntry` system marks (`origin=System`, with structured tags in `mark_extra`).
   - If `clear_mark_on_pass: true` is set on the tool and `write_marks` is enabled, archives that pass cleanly have any stale system mark with `default_mark_reason` removed automatically (user marks are never touched).
3. **Review and act on results:**
   - Filter by **Category** pills or **Recommendation** pills (`convert_png_l`, `convert_webp`, `reencode_jpg`, `downscale`, etc.).
   - Sort by **Reclaimable bytes ↓**, **Savings % ↓**, **Severity ↓**, **Current size ↓**, or **Archive ID ↓**.
   - Select specific rows or tick **Apply to all N result(s) in this filter** to write system marks, re-analyze selected archives, or dismiss findings.

---

## Writing a Custom External Analyzer (Tool Contract)

Any executable or script can be configured under `archive_analysis.tools`.

### Invocation

- `executable_path` is tokenized with `shlex.split` **before** placeholder substitution and executed with `shell=False` (preventing shell injection from archive filenames/titles).
- Supported placeholders: `{archive}` (absolute file path on disk), `{archive_id}`, and `{title}`. If `{archive}` is omitted from `executable_path` and `extra_arguments`, the archive path is appended as the final argument.
- Exit code `0` means success; any non-zero exit code, timeout, or invalid JSON is recorded as an `Analysis error` (`category="error"`) result without aborting the rest of the run.

### Stdout JSON Schema

Print a single JSON object to `stdout` (if a tool emits diagnostic lines before the JSON, the parser falls back to the last `{...}` line):

```json
{
  "flagged": true,
  "category": "png_mode_bloat",
  "recommended_action": "convert_png_l",
  "severity": 3.5,
  "current_size": 148018773,
  "estimated_new_size": 58023359,
  "estimated_savings_bytes": 89995414,
  "estimated_savings_pct": 60.8,
  "mark_reason": "bloated_archive",
  "mark_extra": "png_16bit;gray_in_rgb;useless_alpha;rec:convert_png_l",
  "summary": "16-bit RGBA PNG on 100% grayscale pages (4961x7016, 13.24 MB/p). Lossless 8-bit grayscale PNG saves ~61%.",
  "details": {
    "format": "PNG",
    "mode": "RGBA",
    "median_width": 4961,
    "median_height": 7016,
    "median_bpp": 3.19
  }
}
```

| Field | Type | Required | Notes |
| :--- | :--- | :---: | :--- |
| `flagged` | `bool` | Yes | `false` counts the archive as OK (no `ArchiveAnalysisResult` row created). |
| `category` | `string` | No | One of `png_mode_bloat`, `container_bloat`, `fake_png`, `jpeg_overquality`, `classical_upscale`, `extreme_resolution`, `other` (defaults to `other`). |
| `recommended_action` | `string` | No | Short token (≤ 60 chars) shown as a filterable pill (e.g. `convert_png_l`, `convert_webp`, `reencode_jpg`, `downscale`). |
| `severity` | `float` | No | Clamped to `0.0–5.0` (aliases: `priority`, `mark_priority`; defaults to `tool.default_priority`). |
| `current_size` | `int` | No | Archive size in bytes (defaults to `os.stat(archive_path).st_size`). |
| `estimated_new_size` | `int` | No | Estimated size in bytes after optimization (auto-derived if savings are given). |
| `estimated_savings_bytes` | `int` | No | Estimated reclaimable bytes (auto-derived from `estimated_new_size` or `estimated_savings_pct` if omitted). |
| `estimated_savings_pct` | `float` | No | Estimated percentage reduction (auto-derived from bytes if omitted). |
| `mark_reason` | `string` | No | `ArchiveManageEntry.mark_reason` when writing marks (defaults to `tool.default_mark_reason`). |
| `mark_extra` | `string` | No | Machine-filterable tag string (≤ 200 chars) written to `ArchiveManageEntry.mark_extra`. |
| `summary` | `string` | No | Human-readable explanation (alias: `mark_comment`), also used as the mark comment. |
| `details` | `object` | No | Arbitrary structured metrics stored in `ArchiveAnalysisResult.details` (also intended to feed future automated recreation tools). |
