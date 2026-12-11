"""Generated archive marks: marks whose comment is built from their references, one line per referenced object.

The similarity checks write these (``ArchiveMarkService.set_generated_mark``). Because each line is a reference row
with its numbers in ``ArchiveMarkReference.data``, a line can be dropped when its archive is deleted or binned, or
added to another archive's mark (the reciprocal similarity marks), and the comment and priority rebuilt.

Like ``mark_markup``, this module doesn't import the models: the data migration parses the old comments with it.
"""

import re
import typing
from dataclasses import dataclass, field

from viewer.services import mark_markup as markup

# Mark priorities, higher is more urgent.
PRIORITY_SAME_CRC32 = 4.2
PRIORITY_SAME_FILE_INFO = 4.1
PRIORITY_SAME_TITLE = 0.5
PRIORITY_PHASH_TAGS = 0.5
# Upper bounds, scaled by the share of the archive's pages found in the other archive (or the hamming distance).
MAX_PRIORITY_SHA1 = 4.0
MAX_PRIORITY_PHASH = 3.0
MAX_PRIORITY_GALLERY_PHASH = 2.0

PHASH_ALGORITHM = "phash"

# Line data key: the line was found with binned archives included, so binning its archive doesn't drop it.
INCLUDE_BINNED = "include_binned"


@dataclass
class Line:
    target_id: int
    data: dict[str, typing.Any] = field(default_factory=dict)


def share_of_pages(filecount: typing.Any, found_count: int) -> float:
    # filecount can still be a string on an instance that was just filled from provider values.
    try:
        count = int(filecount or 0)
    except (TypeError, ValueError):
        return 0.0
    return found_count / count if count > 0 else 0.0


class GeneratedMarkKind:
    """How the lines of a generated mark are written, read back and scored."""

    # The type of the referenced objects: markup.ARCHIVE or markup.GALLERY.
    target_type = markup.ARCHIVE
    # When archive A's mark has a line for archive B, B's mark of the same reason gets one for A (if enabled).
    reciprocal = False

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def format_line(self, archive_id: int, line: Line) -> str:
        raise NotImplementedError

    def parse_line(self, archive_id: int, text: str) -> Line | None:
        raise NotImplementedError

    def priority(self, filecount: typing.Any, lines: list[Line]) -> float:
        raise NotImplementedError

    def sort(self, lines: list[Line]) -> list[Line]:
        return lines

    def mirror(self, line: Line, archive_id: int, archive_filecount: typing.Any) -> Line:
        """The line for archive_id in the mark of line's archive."""
        raise NotImplementedError

    def format(self, archive_id: int, lines: list[Line]) -> str:
        return "\n".join(self.format_line(archive_id, x) for x in lines)

    def parse(self, archive_id: int, text: str) -> list[Line] | None:
        """The lines of a comment, or None if one of them isn't in this kind's format."""
        lines = []
        for text_line in text.split("\n"):
            if not text_line.strip():
                continue
            line = self.parse_line(archive_id, text_line.strip())
            if line is None:
                return None
            lines.append(line)
        return lines


class SameFieldKind(GeneratedMarkKind):
    """Archives with the same value in a field: one link per line."""

    reciprocal = True
    line_re = re.compile(r"^\[\[archive:(\d+)\]\]$")

    def __init__(self, reason: str, priority: float) -> None:
        super().__init__(reason)
        self.fixed_priority = priority

    def format_line(self, archive_id: int, line: Line) -> str:
        return markup.archive_ref(line.target_id)

    def parse_line(self, archive_id: int, text: str) -> Line | None:
        match = self.line_re.match(text)
        return Line(int(match.group(1))) if match else None

    def priority(self, filecount: typing.Any, lines: list[Line]) -> float:
        return self.fixed_priority

    def mirror(self, line: Line, archive_id: int, archive_filecount: typing.Any) -> Line:
        return Line(archive_id)


class MatchCountKind(GeneratedMarkKind):
    """Archives sharing pages: how many pages matched, the other archive's page count, and a link to compare them."""

    reciprocal = True

    def __init__(self, reason: str, max_priority: float, algos: str = "") -> None:
        super().__init__(reason)
        self.max_priority = max_priority
        self.algos = algos
        self.line_re = re.compile(
            r"^\[\[archive:(\d+)\]\]: (\d+) matches, other has (\d+|None), \[\[compare:(\d+),(\d+){}(?:\|compare)?\]\]$".format(
                re.escape("?algos=" + algos) if algos else ""
            )
        )

    def format_line(self, archive_id: int, line: Line) -> str:
        return "{}: {} matches, other has {}, {}".format(
            markup.archive_ref(line.target_id),
            line.data.get("matches", 0),
            line.data.get("other_count"),
            markup.compare_ref(archive_id, line.target_id, algos=self.algos),
        )

    def parse_line(self, archive_id: int, text: str) -> Line | None:
        match = self.line_re.match(text)
        if not match or int(match.group(1)) != int(match.group(5)):
            return None
        other_count = None if match.group(3) == "None" else int(match.group(3))
        return Line(int(match.group(1)), {"matches": int(match.group(2)), "other_count": other_count})

    def priority(self, filecount: typing.Any, lines: list[Line]) -> float:
        return max(
            (share_of_pages(filecount, int(x.data.get("matches", 0))) * self.max_priority for x in lines),
            default=0.0,
        )

    def sort(self, lines: list[Line]) -> list[Line]:
        return sorted(lines, key=lambda x: int(x.data.get("matches", 0)), reverse=True)

    def mirror(self, line: Line, archive_id: int, archive_filecount: typing.Any) -> Line:
        # Matches count each hash as many times as both archives have it, so they're the same from both sides.
        try:
            other_count = int(archive_filecount) if archive_filecount is not None else None
        except (TypeError, ValueError):
            other_count = None
        return Line(archive_id, {"matches": line.data.get("matches", 0), "other_count": other_count})


class TagTranslationKind(GeneratedMarkKind):
    """Archives that, from their tags and shared pHashes, look like a translation of this one. Not reciprocal: the
    description only reads right from one side."""

    line_re = re.compile(
        r"^\[\[archive:(\d+)\]\]: (.+), \[\[compare:(\d+),(\d+)\?algos=" + PHASH_ALGORITHM + r"(?:\|compare)?\]\]$"
    )

    def format_line(self, archive_id: int, line: Line) -> str:
        return "{}: {}, {}".format(
            markup.archive_ref(line.target_id),
            line.data.get("description", ""),
            markup.compare_ref(archive_id, line.target_id, algos=PHASH_ALGORITHM),
        )

    def parse_line(self, archive_id: int, text: str) -> Line | None:
        match = self.line_re.match(text)
        if not match or int(match.group(1)) != int(match.group(4)):
            return None
        return Line(int(match.group(1)), {"description": match.group(2)})

    def priority(self, filecount: typing.Any, lines: list[Line]) -> float:
        return PRIORITY_PHASH_TAGS

    def sort(self, lines: list[Line]) -> list[Line]:
        return sorted(lines, key=lambda x: x.target_id, reverse=True)


class GalleryPhashKind(GeneratedMarkKind):
    """The archive's thumbnail differs from its gallery's."""

    target_type = markup.GALLERY
    # Older marks said "is high", some without "(thumbnail to thumbnail)".
    line_re = re.compile(
        r"^Hamming distance to Gallery(?: \(thumbnail to thumbnail\))? \[\[gallery:(\d+)\]\]: "
        r"(?:is greater than 0 \(max is 16\)|is high): (\d+)$"
    )

    def format_line(self, archive_id: int, line: Line) -> str:
        return "Hamming distance to Gallery (thumbnail to thumbnail) {}: is greater than 0 (max is 16): {}".format(
            markup.gallery_ref(line.target_id), line.data.get("hamming", 0)
        )

    def parse_line(self, archive_id: int, text: str) -> Line | None:
        match = self.line_re.match(text)
        return Line(int(match.group(1)), {"hamming": int(match.group(2)), "hash_length": 16}) if match else None

    def priority(self, filecount: typing.Any, lines: list[Line]) -> float:
        return max(
            (
                int(x.data.get("hamming", 0)) / int(x.data.get("hash_length") or 16) * MAX_PRIORITY_GALLERY_PHASH
                for x in lines
            ),
            default=0.0,
        )


GENERATED_KINDS: dict[str, GeneratedMarkKind] = {
    kind.reason: kind
    for kind in (
        SameFieldKind("same_crc32", PRIORITY_SAME_CRC32),
        SameFieldKind("same_file_info", PRIORITY_SAME_FILE_INFO),
        SameFieldKind("same_title", PRIORITY_SAME_TITLE),
        MatchCountKind("images_sha1_similarity", MAX_PRIORITY_SHA1),
        MatchCountKind("images_phash_similarity", MAX_PRIORITY_PHASH, algos=PHASH_ALGORITHM),
        TagTranslationKind("phash_tags_similarity"),
        GalleryPhashKind("gallery_phash_similarity"),
    )
}
