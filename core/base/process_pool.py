import atexit
from collections.abc import Callable, Iterable
from concurrent.futures import BrokenExecutor, CancelledError, Future, ProcessPoolExecutor, as_completed, wait
import io
import logging
import multiprocessing
from multiprocessing.context import BaseContext
import os
import shutil
import threading
import typing
import zipfile
import zlib

logger = logging.getLogger(__name__)

_process_pool: ProcessPoolExecutor | None = None
_pool_lock = threading.Lock()


def _pool_initializer() -> None:
    """Initializer for child processes in the ProcessPoolExecutor.

    The pool uses forkserver where available, so children don't inherit any database connection. Only with fork
    (no forkserver) could they: then we must NOT call connection.close(), which sends a Terminate packet over the
    shared socket and kills the parent's connection. The connection object is disassociated from the socket instead.
    """
    try:
        from django import db
        for conn in db.connections.all():
            conn.connection = None
    except Exception:
        pass


def get_default_max_workers() -> int:
    """Determine the default number of worker processes for CPU-bound tasks.

    Uses settings.CRAWLER_SETTINGS.process_pool_workers if defined and positive;
    otherwise defaults to half of available CPU cores (at least 1).
    """
    try:
        from django.conf import settings
        crawler_settings = getattr(settings, "CRAWLER_SETTINGS", None)
        if crawler_settings and getattr(crawler_settings, "process_pool_workers", 0) > 0:
            return int(crawler_settings.process_pool_workers)
    except Exception:
        pass

    cpu = os.cpu_count() or 2
    return max(1, cpu // 2)


def get_process_pool(max_workers: int | None = None) -> ProcessPoolExecutor:
    """Get or create the singleton ProcessPoolExecutor."""
    global _process_pool
    with _pool_lock:
        if _process_pool is not None:
            if getattr(_process_pool, "_broken", False) or getattr(_process_pool, "_shutdown", False):
                try:
                    _process_pool.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    pass
                _process_pool = None

        if _process_pool is None:
            workers = max_workers or get_default_max_workers()
            start_methods = multiprocessing.get_all_start_methods()
            ctx: BaseContext
            if "forkserver" in start_methods:
                ctx = multiprocessing.get_context("forkserver")
            else:
                ctx = multiprocessing.get_context()
            _process_pool = ProcessPoolExecutor(
                max_workers=workers,
                mp_context=ctx,
                initializer=_pool_initializer,
            )
            logger.info("Initialized ProcessPoolExecutor with %d workers (context: %s)", workers, ctx)
        return _process_pool


def shutdown_process_pool(wait: bool = True, cancel_futures: bool = True) -> None:
    """Shutdown the singleton ProcessPoolExecutor if active."""
    global _process_pool
    with _pool_lock:
        if _process_pool is not None:
            try:
                _process_pool.shutdown(wait=wait, cancel_futures=cancel_futures)
            except Exception as e:
                # At interpreter exit the log handlers (the database one included) may already be closed.
                try:
                    logger.warning("Error shutting down ProcessPoolExecutor: %s", e)
                except Exception:
                    pass
            finally:
                _process_pool = None


# Automatically clean up worker processes on interpreter exit
atexit.register(shutdown_process_pool)


def run_in_pool[T](
    func: Callable[..., T],
    *args: typing.Any,
    timeout: float | None = None,
    fallback_in_process: bool = True,
    **kwargs: typing.Any,
) -> T:
    """Submit a task to the ProcessPoolExecutor and wait for its result.

    Releases the Python GIL during subprocess execution. If the process pool
    fails and fallback_in_process is True, executes the function synchronously.
    """
    try:
        pool = get_process_pool()
        future = pool.submit(func, *args, **kwargs)
        return future.result(timeout=timeout)
    except Exception as e:
        if fallback_in_process:
            logger.warning(
                "Process pool execution failed for %s, falling back to in-process: %s",
                getattr(func, "__name__", str(func)),
                e,
            )
            return func(*args, **kwargs)
        raise


def map_in_pool[T, R](
    func: Callable[[T], R],
    iterable: Iterable[T],
    timeout: float | None = None,
    chunksize: int = 1,
    fallback_in_process: bool = True,
) -> list[R]:
    """Map a function over an iterable using the ProcessPoolExecutor.

    Releases the Python GIL during subprocess execution. If the pool fails and
    fallback_in_process is True, maps over the iterable in-process.
    """
    items = list(iterable)
    if not items:
        return []
    try:
        pool = get_process_pool()
        return list(pool.map(func, items, timeout=timeout, chunksize=chunksize))
    except Exception as e:
        if fallback_in_process:
            logger.warning(
                "Process pool map failed for %s, falling back to in-process: %s",
                getattr(func, "__name__", str(func)),
                e,
            )
            return [func(item) for item in items]
        raise


def run_tasks_in_pool[T, R](
    func: Callable[[T], R],
    items: Iterable[T],
    on_task_done: Callable[[], None] | None = None,
) -> list[R]:
    """Run func over the items in the ProcessPoolExecutor, and return the results in the same order.

    For tasks that write files. Unlike map_in_pool:
    - An exception raised by func is raised here, instead of running every item again in-process. Only the items that
      the pool couldn't run (it's broken, or was shut down) are run in-process.
    - No task is still running when this returns or raises, so the caller can delete what they wrote.
    - on_task_done is called in the calling thread after each item, to report activity.
    """
    tasks = list(items)
    results: dict[int, R] = {}
    futures: dict[Future[R], int] = {}
    pool: ProcessPoolExecutor | None = None
    pool_error: BaseException | None = None

    try:
        try:
            pool = get_process_pool()
            for index, task in enumerate(tasks):
                futures[pool.submit(func, task)] = index
        except Exception as e:
            pool_error = e

        for future in as_completed(futures):
            try:
                results[futures[future]] = future.result()
            except (BrokenExecutor, CancelledError) as e:
                pool_error = e
                continue
            if on_task_done:
                on_task_done()
    finally:
        for future in futures:
            future.cancel()
        wait(futures)
        if pool is not None and isinstance(pool_error, BrokenExecutor):
            # The futures of a broken pool finish before its processes are terminated. Wait for them too.
            pool.shutdown(wait=True)

    if len(results) < len(tasks):
        logger.warning(
            "Process pool couldn't run %d of %d tasks of %s, running them in-process: %r",
            len(tasks) - len(results),
            len(tasks),
            getattr(func, "__name__", str(func)),
            pool_error,
        )
        for index, task in enumerate(tasks):
            if index not in results:
                results[index] = func(task)
                if on_task_done:
                    on_task_done()

    return [results[index] for index in range(len(tasks))]


# --- Standalone Worker Functions (Picklable across process boundaries) ---


def worker_calc_crc32(filepath: str, chunk_size: int = 1048576) -> str:
    """Calculate the CRC32 checksum of a file in 1MB chunks without newline scanning overhead."""
    if not os.path.isfile(filepath):
        raise FileNotFoundError(f"File not found: {filepath}")
    prev = 0
    with open(filepath, "rb") as f:
        while chunk := f.read(chunk_size):
            prev = zlib.crc32(chunk, prev)
    return "%08X" % (prev & 0xFFFFFFFF)


def worker_calc_zip_fileinfo_and_crc(
    filepath: str, get_extra_data: bool = True
) -> tuple[int, int, str, typing.Any]:
    """Calculate filesize, filecount, CRC32, and extra member data for a zip file in a worker process."""
    from core.base.utilities import get_zip_fileinfo

    filesize, filecount, other_file_data = get_zip_fileinfo(filepath, get_extra_data=get_extra_data)
    crc32 = worker_calc_crc32(filepath)
    return filesize, filecount, crc32, other_file_data


def _phash_of_image_bytes(raw_data: bytes) -> str:
    from PIL import Image as PImage
    import imagehash

    from core.base.image_ops import flatten_to_rgb

    im: PImage.Image = flatten_to_rgb(PImage.open(io.BytesIO(raw_data)))
    hash_result = str(imagehash.phash(im))
    im.close()
    return hash_result


# Pages of the same nested zip are hashed this many per pool job, so the nested zip is read once per job instead of
# once per page, while the pages of a big nested zip still spread over the pool.
NESTED_ZIP_PHASH_GROUP_SIZE = 16


def worker_calc_phash_for_zip_member_group(
    arguments: tuple[str, str | None, tuple[str, ...]],
) -> list[str | None]:
    """pHash of several members of a zip, or of one nested zip in it, in order (``None`` when one fails). The zip,
    and the nested zip, are opened once for all of them."""
    zip_path, nested_zip_name, member_names = arguments
    results: list[str | None] = []
    try:
        with zipfile.ZipFile(zip_path, "r") as my_zip:
            if nested_zip_name is None:
                source = my_zip
                nested: zipfile.ZipFile | None = None
            else:
                with my_zip.open(nested_zip_name) as nested_zip_file:
                    nested = zipfile.ZipFile(io.BytesIO(nested_zip_file.read()))
                source = nested
            try:
                for member_name in member_names:
                    try:
                        with source.open(member_name) as image_file:
                            results.append(_phash_of_image_bytes(image_file.read()))
                    except Exception as e:
                        logger.debug("Failed to calculate phash for %s in %s: %s", member_name, zip_path, e)
                        results.append(None)
            finally:
                if nested is not None:
                    nested.close()
    except Exception as e:
        logger.debug("Failed to open %s (nested: %s) for phash: %s", zip_path, nested_zip_name, e)
    return results + [None] * (len(member_names) - len(results))


def worker_calc_phash_for_zip_member(
    arguments: tuple[str, str, str | None],
) -> tuple[str, str | None]:
    """Calculate perceptual hash (pHash) for a single member inside a zip (or nested zip) file."""
    zip_path, member_name, nested_zip_name = arguments
    try:
        raw_data: bytes | None = None
        with zipfile.ZipFile(zip_path, "r") as my_zip:
            if nested_zip_name is None:
                with my_zip.open(member_name) as image_file:
                    raw_data = image_file.read()
            else:
                with my_zip.open(nested_zip_name) as nested_zip_file:
                    nested_zip_data = io.BytesIO(nested_zip_file.read())
                    with zipfile.ZipFile(nested_zip_data) as my_nested_zip:
                        with my_nested_zip.open(member_name) as image_file:
                            raw_data = image_file.read()

        if raw_data is None:
            return member_name, None

        return member_name, _phash_of_image_bytes(raw_data)
    except Exception as e:
        logger.debug("Failed to calculate phash for %s in %s: %s", member_name, zip_path, e)
        return member_name, None


def worker_calc_image_hash(
    image_path_or_bytes: str | bytes,
    algorithm: str = "phash",
) -> str | None:
    """Calculate pHash or SHA-1 for an image path or raw bytes."""
    try:
        from core.base import hashing

        fp: str | io.BytesIO = (
            io.BytesIO(image_path_or_bytes) if isinstance(image_path_or_bytes, bytes) else image_path_or_bytes
        )

        if algorithm == "phash":
            return hashing.calc_phash_from_file(fp)
        if algorithm == "sha1":
            if isinstance(fp, str):
                with open(fp, "rb") as f:
                    return hashing.calc_sha1(f)
            return hashing.calc_sha1(fp)
        return None
    except Exception as e:
        logger.debug("Failed to calculate %s for image: %s", algorithm, e)
        return None


def worker_generate_thumbnail_from_zip(
    zip_path: str,
    member_name: str,
    nested_zip_name: str | None,
    output_path: str,
    width: float = 250,
    height: float = 362.5,
    wide_width: float | None = 500,
) -> tuple[int, int] | None:
    """Extract member from zip, downsample to thumbnail dimensions using Lanczos, and write JPEG to output_path.

    This makes archive covers: the ones wider than tall fit in wide_width instead of width.
    """
    try:
        from PIL import Image as PImage
        from core.base.image_ops import img_to_thumbnail

        raw_data: bytes | None = None
        with zipfile.ZipFile(zip_path, "r") as my_zip:
            if nested_zip_name is None:
                with my_zip.open(member_name) as current_img:
                    raw_data = current_img.read()
            else:
                with my_zip.open(nested_zip_name) as current_zip:
                    with zipfile.ZipFile(current_zip) as my_nested_zip:
                        with my_nested_zip.open(member_name) as current_img:
                            raw_data = current_img.read()

        if raw_data is None:
            return None

        im: PImage.Image = PImage.open(io.BytesIO(raw_data))
        im = img_to_thumbnail(im, width, height, wide_width)
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        im.save(output_path, "JPEG")
        im_size = (im.size[0], im.size[1])
        im.close()
        return im_size
    except Exception as e:
        logger.error("Failed to generate thumbnail for %s (%s): %s", zip_path, member_name, e)
        return None


def worker_resize_image(
    input_path_or_bytes: str | bytes,
    output_path: str,
    width: float = 250,
    height: float = 362.5,
) -> tuple[int, int] | None:
    """Resize image to thumbnail dimensions using Lanczos and save JPEG to output_path."""
    try:
        from PIL import Image as PImage
        from core.base.image_ops import img_to_thumbnail

        fp: str | io.BytesIO = (
            io.BytesIO(input_path_or_bytes) if isinstance(input_path_or_bytes, bytes) else input_path_or_bytes
        )
        im: PImage.Image = PImage.open(fp)
        im = img_to_thumbnail(im, width, height)
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        im.save(output_path, "JPEG")
        im_size = (im.size[0], im.size[1])
        im.close()
        return im_size
    except Exception as e:
        logger.error("Failed to resize image to %s: %s", output_path, e)
        return None


class ExtractImageTask(typing.NamedTuple):
    """An image to extract from a zip file. The folders of the output paths must exist."""

    zip_path: str
    member_name: str
    nested_zip_name: str | None
    image_path: str
    thumbnail_path: str
    # (vertical, horizontal) maximum widths. None extracts the original file.
    max_widths: tuple[int, int] | None


class ExtractImageResult(typing.NamedTuple):
    image_size: tuple[int, int]
    thumbnail_size: tuple[int, int]


def _write_extracted_image(
    source: typing.IO[bytes], image_path: str, max_widths: tuple[int, int] | None
) -> None:
    from PIL import Image as PImage
    from core.base.image_ops import downscale_upright

    if max_widths is None:
        with open(image_path, "wb") as output:
            shutil.copyfileobj(source, output)
        return

    vertical_max_width, horizontal_max_width = max_widths
    # The member is read to its end, so that zipfile checks its CRC. Pillow alone could stop before that.
    with PImage.open(io.BytesIO(source.read())) as im:
        resized_im = downscale_upright(
            im, lambda width, height: (horizontal_max_width if width > height else vertical_max_width, 9999)
        )
        resized_im.save(image_path, "JPEG")


def worker_extract_image(task: ExtractImageTask) -> ExtractImageResult:
    """Extract an image from a zip (or nested zip) file, optionally resized, and create its thumbnail.

    The CRC of the image is checked while it's read: zipfile.BadZipFile is raised if it's wrong.
    """
    from PIL import Image as PImage
    from core.base.image_ops import img_to_thumbnail

    with (
        zipfile.ZipFile(task.zip_path, "r") as my_zip,
        my_zip.open(task.nested_zip_name or task.member_name) as current_file,
    ):
        if task.nested_zip_name:
            with zipfile.ZipFile(current_file) as my_nested_zip, my_nested_zip.open(task.member_name) as nested_file:
                _write_extracted_image(nested_file, task.image_path, task.max_widths)
        else:
            _write_extracted_image(current_file, task.image_path, task.max_widths)

    with PImage.open(task.image_path) as im:
        image_size = im.size
        thumb_im = img_to_thumbnail(im)
        thumb_im.save(task.thumbnail_path, "JPEG")
        return ExtractImageResult(image_size, thumb_im.size)


# --- High-Level Helper Functions (Bypass GIL from worker threads) ---


def calc_crc32_in_pool(filepath: str, timeout: float | None = None) -> str:
    """Calculate CRC32 in the ProcessPoolExecutor, releasing the calling thread's GIL."""
    return run_in_pool(worker_calc_crc32, filepath, timeout=timeout)


def recalc_archive_fileinfo_in_pool(
    filepath: str, get_extra_data: bool = True, timeout: float | None = None
) -> tuple[int, int, str, typing.Any]:
    """Calculate archive filesize, filecount, CRC32, and extra data in the ProcessPoolExecutor."""
    return run_in_pool(worker_calc_zip_fileinfo_and_crc, filepath, get_extra_data=get_extra_data, timeout=timeout)


def generate_thumbnail_in_pool(
    zip_path: str,
    member_name: str,
    nested_zip_name: str | None,
    output_path: str,
    width: float = 250,
    height: float = 362.5,
    wide_width: float | None = 500,
    timeout: float | None = None,
) -> tuple[int, int] | None:
    """Generate an archive cover thumbnail for a member in the ProcessPoolExecutor, releasing the GIL."""
    return run_in_pool(
        worker_generate_thumbnail_from_zip,
        zip_path,
        member_name,
        nested_zip_name,
        output_path,
        width,
        height,
        wide_width,
        timeout=timeout,
    )


def resize_image_in_pool(
    input_path_or_bytes: str | bytes,
    output_path: str,
    width: float = 250,
    height: float = 362.5,
    timeout: float | None = None,
) -> tuple[int, int] | None:
    """Resize an image to thumbnail dimensions in the ProcessPoolExecutor, releasing the GIL."""
    return run_in_pool(
        worker_resize_image,
        input_path_or_bytes,
        output_path,
        width,
        height,
        timeout=timeout,
    )


def calculate_phash_for_zip_member_tasks_in_pool(
    tasks: list[tuple[str, str, str | None]],
    timeout: float | None = None,
) -> list[str | None]:
    """pHash of each ``(zip_path, member_name, nested_zip_name)`` task, in the same order as ``tasks``.

    Unlike ``calculate_phash_for_zip_members_in_pool``, results are not keyed by member name, which is ambiguous
    when two nested zips have members with the same name (``a.zip/001.jpg`` and ``b.zip/001.jpg``). Consecutive pages
    of the same nested zip are hashed together, so the nested zip is read once per group instead of once per page.
    """
    if not tasks:
        return []
    groups: list[tuple[str, str | None, tuple[str, ...]]] = []
    for zip_path, member_name, nested_zip_name in tasks:
        if (
            nested_zip_name is not None
            and groups
            and groups[-1][0] == zip_path
            and groups[-1][1] == nested_zip_name
            and len(groups[-1][2]) < NESTED_ZIP_PHASH_GROUP_SIZE
        ):
            groups[-1] = (zip_path, nested_zip_name, groups[-1][2] + (member_name,))
        else:
            groups.append((zip_path, nested_zip_name, (member_name,)))
    chunksize = max(1, min(32, len(groups) // (get_default_max_workers() * 4) or 1))
    group_results = map_in_pool(worker_calc_phash_for_zip_member_group, groups, timeout=timeout, chunksize=chunksize)
    return [phash for results in group_results for phash in results]


def calculate_phash_for_zip_members_in_pool(
    tasks: list[tuple[str, str, str | None]],
    timeout: float | None = None,
    chunksize: int | None = None,
) -> dict[str, str]:
    """Map pHash calculation across archive members in the ProcessPoolExecutor."""
    if not tasks:
        return {}
    if chunksize is None:
        chunksize = max(1, min(32, len(tasks) // (get_default_max_workers() * 4) or 1))
    results = map_in_pool(
        worker_calc_phash_for_zip_member,
        tasks,
        timeout=timeout,
        chunksize=chunksize,
    )
    return {filename: hash_val for filename, hash_val in results if hash_val}
