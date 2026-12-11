"""Markup of archive mark comments (``ArchiveManageEntry.mark_comment``).

A comment is plain text with reference tokens, ``[[type:args]]`` or ``[[type:args|label]]``:

- ``[[archive:123]]``, ``[[gallery:45]]``, ``[[wanted-gallery:6|Some title]]``: a link to that object.
- ``[[compare:123,456]]`` or ``[[compare:123,456?algos=phash]]``: the archive comparison viewer for both archives.
- ``[[image:https://host/image.jpg|label]]``: a label that shows the image in a popover.
- ``[[link:https://host/page|label]]``: a plain link.

The comment is rendered to HTML when the mark is saved (``mark_comment_html``), so showing a mark costs no queries. The
rendering shows the state the referenced objects had then: deleted (the link is gone) or, for archives, binned and file
deleted. ``ArchiveMarkService`` renders the marks again when those states change.

This module doesn't import the models: the data migration uses it with the historical ones.
"""

import html
import re
import typing
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from django.urls import reverse
from django.utils.html import linebreaks

# Bump when the HTML changes: marks rendered with an older version are rendered again when shown, until
# ``manage.py rebuild_archive_marks`` stores the new HTML.
MARK_RENDER_VERSION = 1

ARCHIVE = "archive"
GALLERY = "gallery"
WANTED_GALLERY = "wanted-gallery"
COMPARE = "compare"
IMAGE = "image"
LINK = "link"

# Token types that point at a database object, with the id types they are counted under.
OBJECT_TYPES = (ARCHIVE, GALLERY, WANTED_GALLERY)

# The label can have single "]" (titles like "[Artist] Title" are common), but not "]]" or "[[" (``safe_label``
# replaces them). A label ending in "]" is followed by "]]]".
TOKEN_RE = re.compile(
    r"\[\[(archive|gallery|wanted-gallery|compare|image|link):([^\s|\]\[]+)"
    r"(?:\|((?:(?!\]\]|\[\[).)*(?:\](?=\]\]))?))?\]\]"
)
COMPARE_ARGS_RE = re.compile(r"^(\d+),(\d+)(?:\?algos=([\w,-]+))?$")

DEFAULT_LABELS = {COMPARE: "compare"}
PLAIN_LABELS = {ARCHIVE: "Archive {}", GALLERY: "Gallery {}", WANTED_GALLERY: "Wanted gallery {}"}


@dataclass(frozen=True)
class Token:
    type: str
    # One id for archive, gallery and wanted-gallery, the two archives for compare, none for image and link.
    ids: tuple[int, ...] = ()
    url: str = ""
    algos: str = ""
    label: str = ""

    @property
    def display_label(self) -> str:
        if self.label:
            return self.label
        if self.type in OBJECT_TYPES:
            return str(self.ids[0])
        return DEFAULT_LABELS.get(self.type, self.url)


@dataclass(frozen=True)
class ArchiveState:
    binned: bool = False
    file_deleted: bool = False


@dataclass
class TargetStates:
    """What the referenced objects looked like at render time. Ids missing from a mapping were deleted."""

    archives: dict[int, ArchiveState]
    galleries: set[int]
    wanted_galleries: set[int]

    @classmethod
    def empty(cls) -> "TargetStates":
        return cls(archives={}, galleries=set(), wanted_galleries=set())

    def exists(self, type_: str, pk: int) -> bool:
        if type_ == ARCHIVE:
            return pk in self.archives
        if type_ == GALLERY:
            return pk in self.galleries
        if type_ == WANTED_GALLERY:
            return pk in self.wanted_galleries
        return False


@dataclass
class ReferencedIds:
    archives: set[int]
    galleries: set[int]
    wanted_galleries: set[int]

    @classmethod
    def empty(cls) -> "ReferencedIds":
        return cls(archives=set(), galleries=set(), wanted_galleries=set())

    def update(self, other: "ReferencedIds") -> None:
        self.archives |= other.archives
        self.galleries |= other.galleries
        self.wanted_galleries |= other.wanted_galleries

    def __bool__(self) -> bool:
        return bool(self.archives or self.galleries or self.wanted_galleries)


def _parse_token(match: re.Match[str]) -> Token | None:
    type_, args, label = match.group(1), match.group(2), (match.group(3) or "").strip()
    if type_ in OBJECT_TYPES:
        if not args.isdigit():
            return None
        return Token(type_, ids=(int(args),), label=label)
    if type_ == COMPARE:
        compare = COMPARE_ARGS_RE.match(args)
        if not compare:
            return None
        return Token(type_, ids=(int(compare.group(1)), int(compare.group(2))), algos=compare.group(3) or "", label=label)
    if not _is_safe_url(args):
        return None
    return Token(type_, url=args, label=label)


def parse(text: str) -> list[str | Token]:
    """The comment as text segments and tokens. Malformed tokens stay as text."""
    segments: list[str | Token] = []
    position = 0
    for match in TOKEN_RE.finditer(text):
        token = _parse_token(match)
        if token is None:
            continue
        if match.start() > position:
            segments.append(text[position : match.start()])
        segments.append(token)
        position = match.end()
    if position < len(text):
        segments.append(text[position:])
    return segments


def tokens(text: str) -> list[Token]:
    return [x for x in parse(text) if isinstance(x, Token)]


def referenced_ids(text: str) -> ReferencedIds:
    ids = ReferencedIds.empty()
    for token in tokens(text):
        if token.type in (ARCHIVE, COMPARE):
            ids.archives.update(token.ids)
        elif token.type == GALLERY:
            ids.galleries.update(token.ids)
        elif token.type == WANTED_GALLERY:
            ids.wanted_galleries.update(token.ids)
    return ids


def load_states(
    ids: ReferencedIds,
    archive_model: typing.Any,
    gallery_model: typing.Any,
    wanted_gallery_model: typing.Any,
) -> TargetStates:
    """One query per referenced object type. The models are arguments so the data migration can pass its own."""
    states = TargetStates.empty()
    if ids.archives:
        states.archives = {
            pk: ArchiveState(binned=binned, file_deleted=file_deleted)
            for pk, binned, file_deleted in archive_model.objects.filter(pk__in=ids.archives).values_list(
                "pk", "binned", "file_deleted"
            )
        }
    if ids.galleries:
        states.galleries = set(gallery_model.objects.filter(pk__in=ids.galleries).values_list("pk", flat=True))
    if ids.wanted_galleries:
        states.wanted_galleries = set(
            wanted_gallery_model.objects.filter(pk__in=ids.wanted_galleries).values_list("pk", flat=True)
        )
    return states


# Building comments.


def safe_label(label: typing.Any) -> str:
    """A label that can't end the token early or start another one."""
    text = " ".join(str(label).split())
    while "]]" in text or "[[" in text:
        text = text.replace("]]", "] ]").replace("[[", "[ [")
    return text


def _with_label(body: str, label: typing.Any = None) -> str:
    label_text = safe_label(label) if label is not None else ""
    return "[[{}|{}]]".format(body, label_text) if label_text else "[[{}]]".format(body)


def archive_ref(archive_id: int, label: typing.Any = None) -> str:
    return _with_label("{}:{}".format(ARCHIVE, archive_id), label)


def gallery_ref(gallery_id: int, label: typing.Any = None) -> str:
    return _with_label("{}:{}".format(GALLERY, gallery_id), label)


def wanted_gallery_ref(wanted_gallery_id: int, label: typing.Any = None) -> str:
    return _with_label("{}:{}".format(WANTED_GALLERY, wanted_gallery_id), label)


def compare_ref(archive_id: int, other_id: int, algos: str = "", label: typing.Any = None) -> str:
    body = "{}:{},{}".format(COMPARE, archive_id, other_id)
    if algos:
        body += "?algos={}".format(algos)
    return _with_label(body, label)


def image_ref(url: str, label: typing.Any = None) -> str:
    return _with_label("{}:{}".format(IMAGE, url), label)


def link_ref(url: str, label: typing.Any = None) -> str:
    return _with_label("{}:{}".format(LINK, url), label)


# URLs.


def _is_safe_url(url: str) -> bool:
    """http(s) URLs and paths on this site: never javascript: or protocol relative URLs."""
    if url.startswith("/"):
        return not url.startswith("//")
    return urlsplit(url).scheme in ("http", "https")


def object_url(type_: str, pk: int) -> str:
    if type_ == ARCHIVE:
        return reverse("viewer:archive", args=(pk,))
    if type_ == GALLERY:
        return reverse("viewer:gallery", args=(pk,))
    return reverse("viewer:wanted-gallery", args=(pk,))


def token_url(token: Token) -> str:
    if token.type in OBJECT_TYPES:
        return object_url(token.type, token.ids[0])
    if token.type == COMPARE:
        url = reverse("viewer:compare-archives-viewer") + "?archives={}&archives={}".format(*token.ids)
        if token.algos:
            url += "&algos={}".format(token.algos)
        return url
    return token.url


# Rendering.

_BADGE = '<span class="badge bg-secondary mark-ref-state" title="{title}">{text}</span>'


def _escape(value: str) -> str:
    return html.escape(value, quote=True)


def _render_text(text: str) -> str:
    from viewer.templatetags.viewer_extras import urlizer_all_rel

    return urlizer_all_rel(text, nofollow=True, autoescape=True)


def _render_token(token: Token, states: TargetStates) -> str:
    label = _escape(token.display_label)

    if token.type in OBJECT_TYPES:
        pk = token.ids[0]
        if not states.exists(token.type, pk):
            return '<span class="mark-ref mark-ref-missing">{}</span> {}'.format(
                label, _BADGE.format(title="It was deleted", text="deleted")
            )
        result = '<a href="{}" class="mark-ref mark-ref-{}">{}</a>'.format(
            _escape(token_url(token)), token.type, label
        )
        if token.type == ARCHIVE:
            state = states.archives[pk]
            if state.binned:
                result += " " + _BADGE.format(title="In the recycle bin", text="binned")
            if state.file_deleted:
                result += " " + _BADGE.format(title="Its file was deleted", text="file deleted")
        return result

    if token.type == COMPARE:
        if not all(states.exists(ARCHIVE, pk) for pk in token.ids):
            return '<span class="mark-ref mark-ref-missing">{}</span>'.format(label)
        return '<a href="{}" class="mark-ref mark-ref-compare">{}</a>'.format(_escape(token_url(token)), label)

    if token.type == IMAGE:
        return '<a href="#" class="img-preview" data-image-url="{}" rel="popover">{}</a>'.format(
            _escape(token.url), label
        )

    return '<a href="{}" rel="noopener noreferrer nofollow">{}</a>'.format(_escape(token.url), label)


def render_html(text: str, states: TargetStates) -> str:
    """The comment as HTML: text escaped, URLs linked, paragraphs and line breaks, tokens as links."""
    parts = []
    for segment in parse(text):
        if isinstance(segment, Token):
            parts.append(_render_token(segment, states))
        else:
            parts.append(_render_text(segment))
    # The rendered parts have no line breaks of their own: only the text's become <p> and <br>.
    return linebreaks("".join(parts), autoescape=False)


def render_plain(text: str, absolute_url: Callable[[str], str] | None = None) -> str:
    """The comment as plain text, for messages sent outside the site: each token as "label <url>". No queries."""
    parts = []
    for segment in parse(text):
        if isinstance(segment, Token):
            if segment.label:
                label = segment.label
            elif segment.type in PLAIN_LABELS:
                label = PLAIN_LABELS[segment.type].format(segment.ids[0])
            else:
                label = segment.display_label
            url = token_url(segment)
            if absolute_url:
                url = absolute_url(url)
            parts.append(label if label == url else "{} <{}>".format(label, url))
        else:
            parts.append(segment)
    return "".join(parts)


# Converting URLs and the old markup to tokens.

_OBJECT_PATH_RES = (
    (re.compile(r"/archive/(\d+)/?$"), ARCHIVE),
    (re.compile(r"/gallery/(\d+)/?$"), GALLERY),
    (re.compile(r"/wanted-gallery/(\d+)/?$"), WANTED_GALLERY),
)
_COMPARE_PATH_RE = re.compile(r"/compare-archives-viewer/?$")


def url_to_token(url: str, label: str = "") -> str | None:
    """The token for a URL of this site's archives, galleries, wanted galleries or archive comparisons."""
    parts = urlsplit(url)
    for path_re, type_ in _OBJECT_PATH_RES:
        match = path_re.search(parts.path)
        if match and not parts.query:
            pk = int(match.group(1))
            return _with_label("{}:{}".format(type_, pk), None if label in ("", str(pk), url) else label)
    if _COMPARE_PATH_RE.search(parts.path):
        query = parse_qs(parts.query)
        archives = query.get("archives", [])
        if len(archives) == 2 and all(x.isdigit() for x in archives):
            algos = ",".join(query.get("algos", []))
            return compare_ref(
                int(archives[0]),
                int(archives[1]),
                algos=algos,
                label=None if label in ("", DEFAULT_LABELS[COMPARE]) else label,
            )
    return None


# The label ends at the last ")(" before a URL (labels can have parentheses: "COMIC LO English (exact with date)").
_LEGACY_SPECIAL_RE = re.compile(r"\(special-link\):\((.*?)\)\(([^()\s]+)\)")
_LEGACY_SPECIAL_OLD_RE = re.compile(r"special-link:(/archive/\d+/?)")
_LEGACY_POPOVER_IMG_RE = re.compile(r"\(popover-img\):\((.*?)\)\(([^()\s]+)\)")


def convert_legacy(text: str) -> str:
    """Replace the old ``(special-link):(label)(url)``, ``special-link:/archive/N/`` and ``(popover-img):(label)(url)``
    markup with tokens."""

    def special(match: re.Match[str]) -> str:
        label, url = match.group(1) or "", match.group(2)
        token = url_to_token(url, label)
        if token:
            return token
        if _is_safe_url(url) and not re.search(r"\s", url):
            return link_ref(url, label or None)
        return match.group(0)

    def popover(match: re.Match[str]) -> str:
        label, url = match.group(1) or "", match.group(2)
        if _is_safe_url(url) and not re.search(r"\s", url):
            return image_ref(url, label or None)
        return match.group(0)

    text = _LEGACY_SPECIAL_RE.sub(special, text)
    text = _LEGACY_SPECIAL_OLD_RE.sub(lambda m: url_to_token(m.group(1)) or m.group(0), text)
    text = _LEGACY_POPOVER_IMG_RE.sub(popover, text)
    return text


_URL_RE = re.compile(r"https?://[^\s<>\"'\]\[]+")


def convert_site_urls(text: str, hosts: Iterable[str]) -> str:
    """Replace URLs of this site's objects (on one of the hosts) with tokens. Text inside tokens is left alone."""
    hosts = {x.lower() for x in hosts if x}
    if not hosts:
        return text

    def replace(match: re.Match[str]) -> str:
        url = match.group(0)
        # Trailing punctuation is the sentence's, not the URL's.
        trail = ""
        while url and url[-1] in ".,;:!?)":
            trail = url[-1] + trail
            url = url[:-1]
        if urlsplit(url).netloc.lower() not in hosts:
            return match.group(0)
        token = url_to_token(url)
        return token + trail if token else match.group(0)

    result = []
    position = 0
    for match in TOKEN_RE.finditer(text):
        result.append(_URL_RE.sub(replace, text[position : match.start()]))
        result.append(match.group(0))
        position = match.end()
    result.append(_URL_RE.sub(replace, text[position:]))
    return "".join(result)
