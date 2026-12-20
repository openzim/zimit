"""Detection of bot-mitigation interstitials that turn the ZIM main page into a loop"""

import re
from collections.abc import Iterable, Iterator
from pathlib import Path
from urllib.parse import urljoin

from warcio.archiveiterator import ArchiveIterator
from warcio.recordloader import ArcWarcRecord

HTTP_STATUS_OK = 200
HTTP_STATUS_REDIRECT_MIN = 300
HTTP_STATUS_REDIRECT_MAX = 400
MAX_INTERSTITIAL_BODY_SIZE = 8192
MAX_INTERSTITIAL_VISIBLE_TEXT_LENGTH = 300
MAX_REDIRECT_HOPS = 5

_JS_REDIRECT_PATTERN = re.compile(
    r"""location(?:\.href)?\s*(?:=|\.(?:replace|assign)\s*\(\s*)(["'])(?P<target>[^"']+)\1""",
    re.IGNORECASE,
)
_SCRIPT_OR_STYLE_PATTERN = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_TAG_PATTERN = re.compile(r"<[^>]+>")


def find_homepage_interstitial_loop(
    homepage_url: str, warc_files: Iterable[Path]
) -> str | None:
    target = _find_interstitial_target(homepage_url, warc_files)
    if not target:
        return None
    if _same_url(target, homepage_url) or _redirects_back_to_homepage(
        homepage_url, target, warc_files
    ):
        return target
    return None


def _find_interstitial_target(
    homepage_url: str, warc_files: Iterable[Path]
) -> str | None:
    for record in _iter_responses(warc_files):
        if not _same_url(_response_url(record), homepage_url):
            continue
        if _status(record) != HTTP_STATUS_OK:
            continue
        target = _js_redirect_target(
            record.content_stream().read(),
            record.http_headers.get_header("Content-Type") or "",
        )
        return urljoin(homepage_url, target) if target else None
    return None


def _redirects_back_to_homepage(
    homepage_url: str, target: str, warc_files: Iterable[Path]
) -> bool:
    visited = {_normalized_url(target)}
    current = target
    for _ in range(MAX_REDIRECT_HOPS):
        location = _find_redirect_location(current, warc_files)
        if not location:
            return False
        next_url = urljoin(current, location)
        if _same_url(next_url, homepage_url):
            return True
        if _normalized_url(next_url) in visited:
            return False
        visited.add(_normalized_url(next_url))
        current = next_url
    return False


def _find_redirect_location(url: str, warc_files: Iterable[Path]) -> str | None:
    for record in _iter_responses(warc_files):
        if not _same_url(_response_url(record), url):
            continue
        if not HTTP_STATUS_REDIRECT_MIN <= _status(record) < HTTP_STATUS_REDIRECT_MAX:
            continue
        location = record.http_headers.get_header("Location")
        if location:
            return location
    return None


def _js_redirect_target(body: bytes, content_type: str) -> str | None:
    if not body or len(body) > MAX_INTERSTITIAL_BODY_SIZE:
        return None
    if content_type and "html" not in content_type.lower():
        return None
    markup = body.decode("utf-8", errors="ignore")
    redirect = _JS_REDIRECT_PATTERN.search(markup)
    if not redirect:
        return None
    without_scripts = _SCRIPT_OR_STYLE_PATTERN.sub(" ", markup)
    visible_text = " ".join(_TAG_PATTERN.sub(" ", without_scripts).split())
    if len(visible_text) > MAX_INTERSTITIAL_VISIBLE_TEXT_LENGTH:
        return None
    return redirect.group("target")


def _iter_responses(warc_files: Iterable[Path]) -> Iterator[ArcWarcRecord]:
    for warc_path in _iter_warc_paths(warc_files):
        with warc_path.open("rb") as stream:
            for record in ArchiveIterator(stream):
                if record.rec_type == "response":
                    yield record


def _iter_warc_paths(warc_files: Iterable[Path]) -> Iterator[Path]:
    for warc_file in warc_files:
        if warc_file.is_dir():
            yield from sorted(warc_file.rglob("*.warc*"))
        elif warc_file.is_file():
            yield warc_file


def _response_url(record: ArcWarcRecord) -> str:
    return record.rec_headers.get_header("WARC-Target-URI") or ""


def _status(record: ArcWarcRecord) -> int:
    status = record.http_headers.get_statuscode() if record.http_headers else None
    return int(status) if status else 0


def _normalized_url(url: str) -> str:
    return url.split("#", maxsplit=1)[0].rstrip("/")


def _same_url(left: str, right: str) -> bool:
    return _normalized_url(left) == _normalized_url(right)
