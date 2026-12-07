import io

from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from zimit.constants import (
    EXIT_CODE_HOMEPAGE_REDIRECT_LOOP,
    NORMAL_WARC2ZIM_EXIT_CODE,
)
from zimit.homepage import find_homepage_interstitial_loop
from zimit.zimit import run

HOME_URL = "https://example.com/"
TOKEN_URL = "https://example.com/redirect_TOKEN/"

INTERSTITIAL_HTML = (
    b'<html lang="en"><head></head><body><script>window.location.href='
    b"'/redirect_TOKEN/'</script><noscript>This website requires JS enabled"
    b" and cookies</noscript></body></html>"
)
REAL_HTML = (
    b"<html><head><title>Home</title></head><body><p>"
    + b"Real home page content. " * 40
    + b"</p></body></html>"
)


def write_warc(path, records):
    with path.open("wb") as output:
        writer = WARCWriter(output, gzip=True)
        for url, status, extra_headers, payload in records:
            writer.write_record(
                writer.create_warc_record(
                    url,
                    "response",
                    http_headers=StatusAndHeaders(
                        f"HTTP/1.1 {status}",
                        [
                            ("Content-Type", "text/html; charset=utf-8"),
                            ("Content-Length", str(len(payload))),
                            *extra_headers,
                        ],
                    ),
                    payload=io.BytesIO(payload),
                )
            )


def test_detects_homepage_interstitial_loop(tmp_path):
    warc_path = tmp_path / "interstitial.warc"
    write_warc(
        warc_path,
        [
            (HOME_URL, 200, [], INTERSTITIAL_HTML),
            (TOKEN_URL, 307, [("Location", "/")], b""),
        ],
    )

    assert find_homepage_interstitial_loop(HOME_URL, [warc_path]) == TOKEN_URL


def test_ignores_interstitial_redirecting_outside_of_a_loop(tmp_path):
    warc_path = tmp_path / "splash.warc"
    write_warc(
        warc_path,
        [
            (HOME_URL, 200, [], INTERSTITIAL_HTML),
            (TOKEN_URL, 302, [("Location", "/home")], b""),
            ("https://example.com/home", 200, [], REAL_HTML),
        ],
    )

    assert find_homepage_interstitial_loop(HOME_URL, [warc_path]) is None


def test_ignores_real_homepage(tmp_path):
    warc_path = tmp_path / "real.warc"
    write_warc(
        warc_path,
        [
            (HOME_URL, 200, [], REAL_HTML),
            (TOKEN_URL, 307, [("Location", "/")], b""),
        ],
    )

    assert find_homepage_interstitial_loop(HOME_URL, [warc_path]) is None


def test_conversion_fails_on_homepage_interstitial_loop(tmp_path):
    warc_path = tmp_path / "interstitial.warc"
    write_warc(
        warc_path,
        [
            (HOME_URL, 200, [], INTERSTITIAL_HTML),
            (TOKEN_URL, 307, [("Location", "/")], b""),
        ],
    )
    zim_file = "interstitial.zim"

    result = run(
        [
            "--seeds",
            HOME_URL,
            "--warcs",
            str(warc_path),
            "--output",
            str(tmp_path),
            "--zim-file",
            zim_file,
            "--name",
            "interstitial",
            "--title",
            "Interstitial",
            "--zim-lang",
            "eng",
        ]
    )

    assert result == EXIT_CODE_HOMEPAGE_REDIRECT_LOOP
    assert not (tmp_path / zim_file).exists()


def test_conversion_succeeds_on_real_homepage(tmp_path):
    warc_path = tmp_path / "real.warc"
    write_warc(warc_path, [(HOME_URL, 200, [], REAL_HTML)])
    zim_file = "real.zim"

    result = run(
        [
            "--seeds",
            HOME_URL,
            "--warcs",
            str(warc_path),
            "--output",
            str(tmp_path),
            "--zim-file",
            zim_file,
            "--name",
            "real",
            "--title",
            "Real",
            "--zim-lang",
            "eng",
        ]
    )

    assert result in (None, NORMAL_WARC2ZIM_EXIT_CODE)
    assert (tmp_path / zim_file).exists()
