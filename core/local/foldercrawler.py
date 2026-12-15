# -*- coding: utf-8 -*-
import argparse
import fnmatch
import logging
import os
import re
import time
import zlib
from collections.abc import Sequence
from zipfile import BadZipFile, ZipFile

from core.base.crawl_requests import (
    ArgumentParserError,
    FolderCrawlRequest,
    YieldingArgumentParser,
    add_folder_crawler_arguments,
    isolate_crawl_settings,
)
from core.base.setup import Settings
from core.base.types import DataDict
from core.base.utilities import calc_crc32, get_zip_fileinfo, replace_illegal_name
from core.matching.engine import MatchingEngine, MatchingOptions
from core.matching.types import MatchingMode, MatchTarget

from viewer.models import Archive
from viewer.services.archive_recreation import schedule_ingest_optimization

logger = logging.getLogger(__name__)


class FolderCrawler(object):

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.parse_error = False

    def get_args(self, arg_line: Sequence[str]) -> argparse.Namespace | ArgumentParserError:
        """Thin CLI argparse adapter retained for CLI callers and tests."""
        parser = YieldingArgumentParser(prog="PandaBackupFolder")
        add_folder_crawler_arguments(parser)
        try:
            args = parser.parse_args(list(arg_line))
            self.parse_error = False
        except ArgumentParserError as e:
            self.parse_error = True
            return e

        if args.rename_to_title:
            if args.rename_to_title[0] == "rename":
                args.folder = args.rename_to_title[1:]
            else:
                args.folder = args.rename_to_title

        return args

    def start_crawling(self, arg_line: Sequence[str] | FolderCrawlRequest) -> DataDict | None:
        """Run the folder crawler from a typed ``FolderCrawlRequest`` or CLI argv tokens."""
        if isinstance(arg_line, FolderCrawlRequest):
            return self.crawl(arg_line)

        try:
            request = FolderCrawlRequest.from_argv(arg_line)
            self.parse_error = False
        except ArgumentParserError as e:
            self.parse_error = True
            logger.info(str(e))
            return None

        return self.crawl(request)

    def crawl(self, request: FolderCrawlRequest) -> DataDict | None:
        """Execute a typed ``FolderCrawlRequest`` without mutating ``self.settings`` in place."""
        current_settings = isolate_crawl_settings(self.settings)

        files: list[str] = []
        do_not_replace = False
        values: DataDict = {}

        if request.remove_missing_files:
            found_archives = Archive.objects.all()

            removed = 0
            if found_archives:
                logger.info("Checking {} archives for existence in filesystem".format(found_archives.count()))
                for archive in found_archives:
                    # Offloaded archives are in the cold storage bucket, which might just not be mounted.
                    if archive.is_cold_stored:
                        continue
                    if not os.path.isfile(archive.zipped.path):
                        Archive.objects.delete_by_filter(pk=archive.pk)
                        removed += 1

            return {"mode": "remove_missing_files", "removed": removed}
        elif request.display_missing_files:
            found_archives = Archive.objects.all()

            missing = 0
            if found_archives:
                logger.info("Checking {} archives for existence in filesystem".format(found_archives.count()))
                for archive in found_archives:
                    if archive.is_cold_stored:
                        continue
                    if not os.path.isfile(archive.zipped.path):
                        missing += 1
                        logger.info("Filename: {} doesn't exist".format(archive.zipped.path))
            return {"mode": "display_missing_files", "missing": missing}
        elif request.rematch_non_matches:
            current_settings.rematch_file_list = ["non-match"]
            current_settings.rematch_file = True
            found_archives = Archive.objects.filter(match_type="non-match")
            if found_archives:
                logger.info("Scanning {} archives with non-matches".format(found_archives.count()))
                for archive in found_archives:
                    if os.path.isfile(archive.zipped.path):
                        files.append(archive.zipped.path)
        elif request.rematch_by_match_type:
            current_settings.rematch_file_list = [request.rematch_by_match_type]
            current_settings.rematch_file = True
            current_settings.replace_metadata = True
            found_archives = Archive.objects.filter(match_type=request.rematch_by_match_type)
            if found_archives:
                logger.info(
                    "Scanning {} archives matched by {}".format(found_archives.count(), request.rematch_by_match_type)
                )
                for archive in found_archives:
                    if os.path.isfile(archive.zipped.path):
                        files.append(archive.zipped.path)
        elif request.rematch_wrong_filesize:
            current_settings.rematch_file = True
            current_settings.replace_metadata = True
            do_not_replace = True
            found_archives = Archive.objects.exclude(match_type="non-match", gallery_id__isnull=True)
            if found_archives:
                for archive in found_archives:
                    if not os.path.isfile(archive.zipped.path):
                        continue
                    if not archive.gallery or archive.filesize == archive.gallery.filesize:
                        continue
                    files.append(archive.zipped.path)
                logger.info("Scanning {} archives matched with wrong filesize".format(len(files)))
        elif request.recalc_missing_crc32:
            found_archives = Archive.objects.filter(crc32="")
            recalculated = 0
            missing = 0

            if found_archives:
                logger.info("Calculating {} archives with missing CRC32".format(found_archives.count()))
                for cnt, archive in enumerate(found_archives):
                    if os.path.isfile(archive.zipped.path):
                        crc32 = calc_crc32(archive.zipped.path, use_pool=True)
                        logger.info(
                            "Working on archive {} of {}, CRC32: {}".format((cnt + 1), found_archives.count(), crc32)
                        )
                        values = {"crc32": crc32}
                        Archive.objects.add_or_update_from_values(values, pk=archive.pk)
                        recalculated += 1
                    else:
                        missing += 1
                        logger.info(
                            "Archive {} of {}, path: {} does not exist".format(
                                (cnt + 1), found_archives.count(), archive.zipped.path
                            )
                        )
            return {"mode": "recalc_missing_crc32", "recalculated": recalculated, "missing": missing}
        elif request.all_filenames_to_title:
            archives_filename_to_title = Archive.objects.exclude(title="")
            wrong_names = 0
            renamed = 0

            if archives_filename_to_title:
                logger.info("Checking {} archives".format(archives_filename_to_title.count()))
                for archive in archives_filename_to_title:
                    if not archive.title:
                        continue
                    current_path = os.path.join(
                        os.path.dirname(archive.zipped.path), replace_illegal_name(archive.title) + ".zip"
                    )

                    if archive.zipped.path != current_path and not os.path.isfile(
                        os.path.join(current_settings.MEDIA_ROOT, current_path)
                    ):
                        logger.info("Filename should be {} but it's {}".format(current_path, archive.zipped.path))
                        wrong_names += 1
                        if request.all_filenames_to_title_apply:
                            os.rename(archive.zipped.path, os.path.join(current_settings.MEDIA_ROOT, current_path))
                            values = {
                                "zipped": current_path,
                            }
                            Archive.objects.add_or_update_from_values(values, pk=archive.pk)
                            renamed += 1
            return {"mode": "filenames_to_title", "wrong_names": wrong_names, "renamed": renamed}
        elif (
            request.rematch_from_internal_gallery_titles is not None
            or request.display_match_from_internal_gallery_titles is not None
        ):
            apply_matches = request.rematch_from_internal_gallery_titles is not None
            cutoff = float(
                request.rematch_from_internal_gallery_titles
                if request.rematch_from_internal_gallery_titles is not None
                else request.display_match_from_internal_gallery_titles or 0.0
            )

            non_matched_archives = Archive.objects.filter(match_type="non-match", gallery__isnull=True)
            logger.info(
                "Matching against the local gallery database, {} archives with no match".format(
                    non_matched_archives.count()
                )
            )
            engine = MatchingEngine(
                current_settings,
                MatchingOptions(
                    mode=MatchingMode.OFFLINE,
                    methods=("title",),
                    cutoff=cutoff,
                    max_matches=1,
                    auto_link=True,
                    auto_link_cutoff=cutoff,
                ),
            )
            for archive in non_matched_archives:
                if not archive.zipped.name:
                    continue
                outcome = engine.process(MatchTarget.from_archive(archive, use_title=False))
                if outcome.best is None:
                    continue
                logger.info("Path: {}\nGal title: {}".format(archive.zipped.name, outcome.best.title))
                if apply_matches:
                    engine.link_archive(archive, outcome.best)
            logger.info("Local gallery matching ended: {}".format(engine.report.summary()))
            return {"mode": "internal_gallery_titles", "applied": apply_matches, **self.report_dict(engine)}
        else:
            for folder in request.folders:
                p = os.path.normpath(os.path.join(current_settings.MEDIA_ROOT, folder))
                if not p.startswith(current_settings.MEDIA_ROOT):
                    continue
                folder = os.path.relpath(p, current_settings.MEDIA_ROOT).replace("\\", "/")
                if os.path.isdir(os.path.join(current_settings.MEDIA_ROOT, folder)):
                    for root, _, filenames in os.walk(os.path.join(current_settings.MEDIA_ROOT, str(folder))):
                        for filename_filter in current_settings.filename_filter:
                            for filename in fnmatch.filter(filenames, filename_filter):
                                files.append(os.path.relpath(os.path.join(root, filename), current_settings.MEDIA_ROOT))
                elif os.path.isfile(os.path.join(current_settings.MEDIA_ROOT, folder)):
                    files.append(folder)

        if request.rename_to_title:
            logger.info("Checking {} archives".format(len(files)))
            wrong_names = 0
            renamed = 0
            for filepath in files:
                archive_to_rename = Archive.objects.filter(zipped=filepath).first()

                if archive_to_rename and archive_to_rename.title:
                    current_path = os.path.join(
                        os.path.dirname(filepath), replace_illegal_name(archive_to_rename.title) + ".zip"
                    )

                    if filepath != current_path and not os.path.isfile(
                        os.path.join(current_settings.MEDIA_ROOT, current_path)
                    ):
                        logger.info("Filename should be {} but it's {}".format(current_path, filepath))
                        wrong_names += 1
                        if request.rename_to_title_apply:
                            os.rename(
                                os.path.join(current_settings.MEDIA_ROOT, filepath),
                                os.path.join(current_settings.MEDIA_ROOT, current_path),
                            )
                            values = {
                                "zipped": current_path,
                            }
                            Archive.objects.add_or_update_from_values(values, zipped=filepath)
                            renamed += 1
            return {"mode": "rename_to_title", "files": len(files), "wrong_names": wrong_names, "renamed": renamed}

        if request.reason:
            current_settings.archive_reason = request.reason

        if request.source:
            current_settings.archive_source = request.source

        # The creation of the files list ends here. From here onwards, it's processing them.
        summary: DataDict = {
            "mode": "match",
            "files": len(files),
            "matched": 0,
            "unmatched": 0,
            "copied": 0,
            "corrupt": 0,
            "already_matched": 0,
        }

        if len(files) == 0:
            logger.info("No file matching needed, skipping matchers")
        else:
            logger.info("Starting checks for {} archives".format(len(files)))

            match_mode = MatchingMode(request.match_mode)
            engine = MatchingEngine(
                current_settings,
                MatchingOptions(mode=match_mode, auto_link=True, cutoff=0.4),
            )
            logger.info("Matching files with {}".format(engine))
            # Possible matches for the files that couldn't be matched. Offline mode already has them.
            internal_engine: MatchingEngine | None = None

            for cnt, filepath in enumerate(files):
                logger.info("Checking file: {} of {}, path: {}".format((cnt + 1), len(files), filepath))

                title = re.sub("[_]", " ", os.path.splitext(os.path.basename(filepath))[0])
                archive_to_process = Archive.objects.filter(zipped=filepath).first()
                if not current_settings.rehash_files and archive_to_process:
                    crc32 = archive_to_process.crc32
                else:
                    crc32 = calc_crc32(os.path.join(current_settings.MEDIA_ROOT, filepath))

                if archive_to_process:
                    if request.force_rematch:
                        logger.info("Doing a forced rematch")
                    elif (
                        archive_to_process.match_type in current_settings.rematch_file_list
                        or request.rematch_wrong_filesize
                    ):
                        if current_settings.rematch_file:
                            logger.info("File was already matched before, but rematch is ordered")
                        else:
                            logger.info("File was already matched before, not rematching")
                            summary["already_matched"] += 1
                            continue
                    else:
                        logger.info("Match already saved, skipping")
                        summary["already_matched"] += 1
                        continue
                else:
                    # Test for corrupt files
                    except_at_open = False
                    return_error = None
                    error_details = ""
                    try:
                        with ZipFile(os.path.join(current_settings.MEDIA_ROOT, filepath), "r") as my_zip:
                            return_error = my_zip.testzip()
                    except (BadZipFile, NotImplementedError, zlib.error) as e:
                        except_at_open = True
                        error_details = f"{type(e).__name__}: {e}"
                    if return_error:
                        error_details = f"Corrupt file: {return_error}"
                    if except_at_open or return_error:
                        logger.warning(
                            "File check on zipfile failed ({}) on file: {}, marking as corrupt.".format(
                                error_details or "unknown error", filepath
                            )
                        )
                        filesize, filecount, other_file_datas = get_zip_fileinfo(
                            os.path.join(current_settings.MEDIA_ROOT, filepath), get_extra_data=True
                        )
                        values = {
                            "title": title,
                            "title_jpn": "",
                            "zipped": filepath,
                            "crc32": crc32,
                            "match_type": "corrupt",
                            "filesize": filesize,
                            "filecount": filecount,
                            "source_type": "folder",
                            "origin": Archive.ORIGIN_FOLDER_SCAN,
                        }
                        if current_settings.archive_reason:
                            values.update({"reason": current_settings.archive_reason})
                        if current_settings.archive_details:
                            values.update({"details": current_settings.archive_details})
                        if current_settings.archive_source:
                            values.update({"source_type": current_settings.archive_source})
                        resulting_archive = Archive.objects.update_or_create_by_values_and_gid(
                            values, None, zipped=filepath, skip_zip_check=True
                        )
                        resulting_archive.fill_other_file_data(other_file_datas)
                        if current_settings.mark_similar_new_archives:
                            resulting_archive.create_marks_for_similar_archives()
                        summary["corrupt"] += 1
                        continue

                    # Look for previous matches
                    archive_to_process = Archive.objects.filter(crc32=crc32).first()
                    if archive_to_process:
                        if current_settings.copy_match_file:
                            logger.info("Found previous match by CRC32, copying its values")
                            filesize, filecount, other_file_datas = get_zip_fileinfo(
                                os.path.join(current_settings.MEDIA_ROOT, filepath), get_extra_data=True
                            )
                            values = {
                                "title": archive_to_process.title,
                                "title_jpn": archive_to_process.title_jpn,
                                "zipped": filepath,
                                "crc32": crc32,
                                "match_type": archive_to_process.match_type,
                                "filesize": filesize,
                                "filecount": filecount,
                                "gallery_id": archive_to_process.gallery_id,
                                "source_type": archive_to_process.source_type,
                                "origin": Archive.ORIGIN_FOLDER_SCAN,
                            }
                            if current_settings.archive_reason:
                                values.update({"reason": current_settings.archive_reason})
                            if current_settings.archive_details:
                                values.update({"details": current_settings.archive_details})
                            if current_settings.archive_source:
                                values.update({"source_type": current_settings.archive_source})
                            resulting_archive = Archive.objects.add_or_update_from_values(
                                values, zipped=filepath, skip_zip_check=True
                            )
                            resulting_archive.fill_other_file_data(other_file_datas)
                            if current_settings.mark_similar_new_archives:
                                resulting_archive.create_marks_for_similar_archives()
                            schedule_ingest_optimization(resulting_archive, "folder")
                            summary["copied"] += 1
                            continue
                        else:
                            logger.info("Matching independently and ignoring previous match")

                start_time = time.perf_counter()

                target_filesize: int | None = None
                if match_mode == MatchingMode.OFFLINE:
                    target_filesize = get_zip_fileinfo(os.path.join(current_settings.MEDIA_ROOT, filepath))[0]
                target = MatchTarget(
                    file_path=filepath,
                    crc32=crc32,
                    filesize=target_filesize,
                    # archive_to_process may be another archive with the same CRC32 at this point.
                    archive_id=Archive.objects.filter(zipped=filepath).values_list("pk", flat=True).first(),
                )
                outcome = engine.process(target)
                match_result = False
                best = outcome.best
                if best is not None:
                    linked_archive = engine.link_file(filepath, crc32, best)
                    match_result = linked_archive is not None
                    if linked_archive is not None:
                        schedule_ingest_optimization(linked_archive, "folder")

                end_time = time.perf_counter()

                logger.info("Time taken to match file {}: {:.2f} seconds.".format(filepath, (end_time - start_time)))

                summary["matched" if match_result else "unmatched"] += 1
                if not match_result and not do_not_replace:
                    logger.info("Could not match with any matcher, adding as non-match.")
                    filesize, filecount, other_file_datas = get_zip_fileinfo(
                        os.path.join(current_settings.MEDIA_ROOT, filepath), get_extra_data=True
                    )
                    values = {
                        "title": title,
                        "title_jpn": "",
                        "zipped": filepath,
                        "crc32": crc32,
                        "match_type": "non-match",
                        "filesize": filesize,
                        "filecount": filecount,
                        "source_type": "folder",
                        "origin": Archive.ORIGIN_FOLDER_SCAN,
                    }
                    if current_settings.archive_reason:
                        values.update({"reason": current_settings.archive_reason})
                    if current_settings.archive_details:
                        values.update({"details": current_settings.archive_details})
                    if current_settings.archive_source:
                        values.update({"source_type": current_settings.archive_source})
                    archive = Archive.objects.update_or_create_by_values_and_gid(
                        values, None, zipped=filepath, skip_zip_check=True
                    )

                    archive.fill_other_file_data(other_file_datas)
                    if current_settings.mark_similar_new_archives:
                        archive.create_marks_for_similar_archives()
                    schedule_ingest_optimization(archive, "folder")

                    if current_settings.internal_matches_for_non_matches:
                        logger.info("Generating possible internal matches.")
                        if match_mode == MatchingMode.OFFLINE:
                            engine.save_possible_matches(archive, outcome.candidates)
                        else:
                            if internal_engine is None:
                                internal_engine = MatchingEngine(
                                    current_settings,
                                    MatchingOptions(mode=MatchingMode.OFFLINE, cutoff=0.4, clean_title=True),
                                )
                            internal_engine.match_archive(archive)
                        logger.info(
                            "Generated matches for {}, found {}".format(
                                archive.zipped.path, archive.possible_matches.count()
                            )
                        )
                elif match_result and best is not None:
                    result_message = (
                        "Matched title: {}\n"
                        "Matched link: {}\n"
                        "Matched type: {}\n"
                        "Matcher: {}\n"
                        "Match count: {}\n".format(
                            best.title, best.link, best.found_by, best.matcher, len(outcome.candidates)
                        )
                    )
                    logger.info(result_message)

            logger.info("Folder crawler matching ({}): {}".format(match_mode, engine.report.summary()))
            summary["match_mode"] = match_mode.value
            summary["errors"] = engine.report.errors
            if engine.report.skipped_providers:
                summary["skipped_providers"] = dict(engine.report.skipped_providers)

        logger.info("Folder crawler done.")
        return summary

    @staticmethod
    def report_dict(engine: MatchingEngine) -> DataDict:
        report = engine.report
        result: DataDict = {
            "processed": report.processed,
            "with_candidates": report.with_candidates,
            "linked": report.linked,
            "errors": report.errors,
        }
        if report.skipped_providers:
            result["skipped_providers"] = dict(report.skipped_providers)
        return result
