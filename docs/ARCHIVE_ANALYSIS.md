# Archive Quality & Bloat Analysis, Recreation / Optimization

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
   - **Lossless recompression test (`optimize_png`):** For PNGs, re-encodes the same pixels in memory
     (`compress_level=9`, as `L` when the page is exactly gray, without an alpha channel that is fully opaque) to
     measure how badly the PNG was compressed (`png_recompress_savings_pct`). 16-bit color PNGs are skipped (Pillow
     decodes them as 8-bit). A PNG optimizer like oxipng usually saves more than this estimate.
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
| 7 | `container_bloat` (tag `png_poor_compression`) | PNG where compressing the same pixels again saves ≥ `--min-lossless-pct` (default 15%) and ≥ `--min-savings-mb`: PNGs saved without or with fast compression. Lossless, so the bar is lower than for the lossy fixes | `optimize_png` |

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
- `--min-lossless-pct PCT` — minimum lossless PNG recompression savings to recommend `optimize_png` (default: `15.0`).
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
  parallel_archives: 4   # archives a run analyzes at the same time
```

An analysis run checks `parallel_archives` archives at the same time (4 by default), each with its own analyzer
process. The bundled analyzer uses one core and a few hundred MB per archive (about 10 s for a 40-page archive with
resdet, half of it in resdet), so lower it on a small server or raise it on a big one.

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
   - Filter by **Category** pills or **Recommendation** pills (`convert_png_l`, `optimize_png`, `convert_webp`, `reencode_jpg`, `downscale`, etc.).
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

---

## Recreating / Optimizing Archives (`archive_recreation`)

Findings can be acted on: a **recreation tool** writes an optimized copy of the archive (8-bit grayscale PNGs, WebP,
re-encoded JPEGs, downscaled pages), and PandaGallery checks it page by page before using it. This works from analysis
results, from the archive manager, or automatically when new archives are ingested.

### Setup

```yaml
archive_recreation:
  enable: true
  default_tool: recreator
  tools:
    recreator:
      enable: true
      name: 'Archive Recreator'
      executable_path: '/path/to/pandagallery/.venv/bin/python /path/to/pandagallery/scripts/archive_recreator.py {input_archive} {output_archive} --analysis {analysis_json} --action {action}'
      extra_arguments: ['--jpeg-quality', '90', '--webp-quality', '90']
      timeout: 1800
      actions: []            # recommended_action tokens it handles, empty = all
  max_phash_distance: 6      # a re-encoded page passes with a pHash this close...
  min_psnr: 30.0             # ...or with at least this PSNR against the original
  min_savings_pct: 5.0       # discard new files that don't save at least this much
  review_by_default: true
  ingest:
    enable: false
    analysis_tool: ''        # archive_analysis tool, default: archive_analysis.default_tool
    recreation_tool: ''      # default: archive_recreation.default_tool
    actions: ['convert_png_l', 'optimize_png']
    allow_lossy: false
    sources: ['upload', 'download', 'folder']
    delay_seconds: 60
    write_marks: false
```

Like the analyzers, tools run in the **worker** process, without a shell.

### Bundled Recreator (`scripts/archive_recreator.py`)

Needs only Pillow. Pages keep their name and position; the extension changes with the format (`001.png` ->
`001.webp`), unless another file already has that name. Files that aren't pages are copied unchanged. A page is only
replaced when its new encoding is smaller (except for `downscale`).

| Action | What it does |
| :--- | :--- |
| `convert_png_l` | PNG pages whose pixels are gray become 8-bit grayscale PNGs; RGBA PNGs with an opaque alpha drop it; 16-bit grayscale keeps the high byte. Lossless with the default `--gray-tolerance 0`; raise it (the analyzer uses 4) to also convert near-gray pages, which is lossy. |
| `convert_webp` | Pages become WebP at `--webp-quality` (90), or `--webp-lossless`. `--webp-method` (0-6, default 4) trades speed for size: 0 encodes about 2-3x faster, for files a few percent bigger. Pages over 16383 px stay. |
| `convert_jpg` | PNG / WebP pages without transparency become JPEG at `--jpeg-quality` (90), grayscale when gray. |
| `reencode_jpg` | JPEG pages are saved again at `--jpeg-quality`. |
| `downscale` | Pages are resized (Lanczos) by the analyzer's `details.resdet_scale` for `classical_upscale`, or `--scale`, else down to `--max-mp` megapixels (25). |
| `optimize_png` | PNG pages are compressed again, **losslessly**: the same pixels, saved as 8-bit grayscale when they are exactly gray and without an alpha channel that is fully opaque; palette, grayscale and 16-bit grayscale pages keep their mode, and 16-bit color pages are left alone. Best with `--png-optimizer`. |

It can run on its own: `uv run python scripts/archive_recreator.py in.zip out.zip --action convert_png_l`. Pages are
encoded in parallel, `--jobs` at a time (4 by default).

#### Using a PNG Optimizer (oxipng)

Pillow compresses PNGs with zlib and doesn't try other filters or deflate strategies. A dedicated optimizer such as
[oxipng](https://github.com/shssoichiro/oxipng) does, and gets PNGs smaller with the same pixels. It works on single
PNG files, not on zips, so the recreator runs it for you: `--png-optimizer` pipes **every PNG the recreator writes**
through a command that reads a PNG on stdin and writes the optimized PNG to stdout. That covers `optimize_png`,
`convert_png_l` and `downscale` of PNG pages; no extra script is needed.

1. Install oxipng where the **workers** run (it's a single binary): your distribution's package, a release binary
   from its GitHub page, or `cargo install oxipng`. In Docker, add it to the `worker` image.
2. Add it to the recreator tool's arguments:

```yaml
archive_recreation:
  tools:
    recreator:
      executable_path: '/path/to/pandagallery/.venv/bin/python /path/to/pandagallery/scripts/archive_recreator.py {input_archive} {output_archive} --analysis {analysis_json} --action {action}'
      extra_arguments: ['--png-optimizer', 'oxipng -o 2 -t 1 --strip safe --stdout -']
```

`extra_arguments` items are passed as single arguments, so the whole optimizer command goes in one item (in
`executable_path`, quote it: `--png-optimizer 'oxipng -o 2 -t 1 --strip safe --stdout -'`).

The oxipng flags:

| Flag | Why |
| :--- | :--- |
| `-` and `--stdout` | Read the PNG from stdin and write the result to stdout, the contract of `--png-optimizer`. |
| `-o 2` | Optimization level (0-6, max). 2 is a good default; higher levels try more combinations, for a little more savings at a much higher cost. |
| `-t 1` | One thread per page: the recreator already encodes `--jobs` pages in parallel. |
| `--strip safe` | Drops metadata chunks, keeping the ones that change how the page looks (color profile, gamma). Leave it out to keep every chunk. |
| `-z` / `--zopfli` | Optional: smaller still, but many times slower. |

How it behaves:

- The optimizer's output is used only when it's a valid PNG smaller than what Pillow wrote. If it fails or times out
  (`--png-optimizer-timeout`, 300 s per page), the page keeps Pillow's PNG and the run's notes say
  `changed, png optimizer failed`. If the command isn't found, the run fails right away.
- The optimizer isn't trusted: the page by page check below still compares every page with the original, so a
  lossy optimizer (pngquant, for example) is rejected unless the result passes as lossy, and only with `allow_lossy` at
  ingestion.
- It's slower. On 20 synthetic 1500×2150 grayscale pages saved at fast compression, with `--jobs 4`:

| | Time | Size |
| :--- | ---: | ---: |
| Original | | 35.6 MB |
| `optimize_png`, Pillow only | 4.2 s | 33.5 MB |
| `optimize_png` + `oxipng -o 2` | 11.7 s | 32.3 MB |
| `optimize_png` + `oxipng -o 4` | 19.2 s | 32.2 MB |

  Real archives saved without compression gain much more; already well compressed ones gain little, and the analyzer
  only recommends `optimize_png` past `--min-lossless-pct`.

### Tool Contract

- Placeholders: `{input_archive}` (the original, read only), `{output_archive}` (where to write the new zip, in the
  same folder as the original), `{analysis_json}` (a JSON file with the verdict: `category`, `recommended_action`,
  `summary`, `details`… plus `archive_id`, `title` and `action`), `{action}`, `{archive_id}` and `{title}`. Without
  `{input_archive}` / `{output_archive}`, both paths are appended.
- Exit code `0` means success. A non-zero exit code or a timeout is recorded as **Failed**.
- Stdout may be a JSON object: `{"changed": false, "summary": "..."}` means there was nothing to do (no output file
  is expected, recorded as **Skipped**); `summary` is shown with the result.

### The Page by Page Check

The new zip is never trusted. It's rejected when:

- it fails its CRC check, or either zip has nested zips (flatten them first),
- the files that aren't pages differ (added, missing or changed),
- the page count changes, or a page in the same position:
  - changes size (unless the action is `downscale`: then it must be smaller with the same aspect ratio),
  - doesn't decode,
  - has other pixels **and** a pHash distance over `max_phash_distance` **and** a PSNR under `min_psnr` (pHash
    alone flips bits on pages with little structure, like gradients or noise).

Each page is counted as *identical* (same bytes), *same pixels* (lossless), *re-encoded* (lossy) or *resized*. The
pHash is only calculated for the pages whose PSNR is under `min_psnr`, so `max pHash distance` in a summary covers
those pages only. Pages are compared in the shared process pool (`process_pool_workers`, half the cores by default), a
few at a time. A recreation with re-encoded or resized pages is flagged **Lossy**. A file where no page changed, or that saves less than
`min_savings_pct`, is discarded (**Skipped**).

### From Analysis Results and the Archive Manager

On `/archive-analysis/`, select results (or **Apply to all** in a filter, e.g. `rec=convert_png_l` for lossless only)
and pick **Recreate / optimize**. The second select uses another action instead of the recommended one. In the archive
manager, the `recreate_archives` action (`modify_archive_tools`, with `recreate_mode=review|replace|in_place` and
`recreate_action`) does the same for the selected archives, using each one's latest analysis result, or analyzing it
first. Skipped and failed recreations can be retried from `/archive-recreations/` in any of the three modes.

There are three modes. In the first two, the new file becomes a **new archive** with the original's metadata, tags
(with their origin), matches, alternative sources, options, creation date, page edits (hand reordered or deleted
pages), properties (contextual information; the hashes of changed pages are calculated again) and hand written marks:

- **For review** (default, `review_by_default`): the new archive is private and the original stays. On
  `/archive-recreations/`, **Accept** sends the original to the Recycle Bin, moves its groups, bookmarks, reading
  history and preferences to the new archive, and gives it the original's public state; **Reject** deletes the new
  archive and its file.
- **Replace the originals**: accepted right away.
- **Replace the files, keep the archives** (`in_place`): the archive's file is replaced in place, as
  [at ingestion](#at-ingestion): same archive, nothing new and nothing in the Recycle Bin, and the **original file is
  deleted**, so there's no undo. Unlike at ingestion it applies any action, lossy ones too, to archives already
  optimized or marked `wrong_file`. An expanded archive is reduced first (its expanded images are of the old file).
  The system mark the analysis wrote (its `mark_reason`) is cleared, and the hashes of pages whose pixels changed
  are calculated again.

### At Ingestion

With `archive_recreation.ingest.enable`, new archives are analyzed and, when the recommended action is one of `actions`,
their file is **replaced in place**: the same archive (and page rows) with the new file, its CRC32, sizes, SHA1s and
image data updated, and the original file deleted. No new archive is created and nothing goes to the Recycle Bin.

- It runs in the background workers (`archive_ingest_optimize`), `delay_seconds` after an upload, a folder crawl
  adding or matching a file, or a download finishing. Downloads are checked first as before (size against the gallery,
  panda's page SHA1s), so the optimized file never fails them.
- It skips archives that are still downloading, recycled, extracted, marked `wrong_file`, or already optimized or
  analyzed at ingestion.
- Lossy results are discarded unless `allow_lossy` is on, so the defaults (`convert_png_l` and `optimize_png`,
  lossless with the bundled recreator) never change a pixel.
- Flagged archives whose action isn't in `actions` are recorded as skipped (and get a system mark with
  `write_marks`): recreate them later from `/archive-recreations/`, which uses the verdict they got.

### What Changes for Optimized Archives

- Nothing marks them in red or as wrong files: their recreation records, and the gallery's size shown next to the
  archive's total image size, tell them apart.
- Their size no longer matches the gallery's: the `wrong_file` check compares the gallery with the size before the
  first recreation, and they're left out of **Archives not matching gallery filesize** and the `diff-filesize` filter.
- Their CRC32 and page SHA1s are new, so other copies of the original file are no longer found by CRC32 or SHA1
  (pHash still finds them). The original CRC32 is kept on the recreation record.
