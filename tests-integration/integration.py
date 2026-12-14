import glob
import json
import os
import re
import subprocess
from argparse import Namespace
from pathlib import Path

import pytest
from warcio import ArchiveIterator
from zimscraperlib.zim import Archive

from zimit.zimit import get_crawler_cmd_line


@pytest.mark.parametrize(
    "filename",
    [
        pytest.param("/output/tests_en_onepage.zim", id="onepage"),
        pytest.param("/output/tests_en_sizesoftlimit.zim", id="sizesoftlimit"),
        pytest.param("/output/tests_en_timesoftlimit.zim", id="timesoftlimit"),
        pytest.param("/output/tests_en_chunked.zim", id="chunked"),
    ],
)
def test_zim_created(filename):
    """Ensure ZIM file exists"""
    assert os.path.isfile(filename)


@pytest.mark.parametrize(
    "filename",
    [
        pytest.param("/output/tests_en_sizehardlimit.zim", id="sizehardlimit"),
        pytest.param("/output/tests_en_timehardlimit.zim", id="timehardlimit"),
    ],
)
def test_zim_not_created(filename):
    """Ensure ZIM file does not exists"""
    assert not os.path.exists(filename)


def test_zim_main_page():
    """Main page specified, http://website.test.openzim.org/http-return-codes.html,
    was a redirect to https
    Ensure main page is the redirected page"""

    main_entry = Archive(Path("/output/tests_en_onepage.zim")).main_entry
    assert main_entry.is_redirect
    assert (
        main_entry.get_redirect_entry().path
        == "-/website.test.openzim.org/http-return-codes.html"
    )


def test_zim_scraper():
    """Check content of scraper metadata"""

    zim_fh = Archive(Path("/output/tests_en_onepage.zim"))
    scraper = zim_fh.get_text_metadata("Scraper")
    assert "zimit " in scraper
    assert "warc2zim " in scraper
    assert "Browsertrix-Crawler " in scraper


def test_files_list():
    """Check that expected files are present in the ZIM at proper path"""
    zim_fh = Archive(Path("/output/tests_en_onepage.zim"))
    for expected_entry in [
        "_zim_static/__wb_module_decl.js",
        "_zim_static/wombat.js",
        "_zim_static/wombatSetup.js",
        "-/website.test.openzim.org/http-return-codes.html",
        "-/website.test.openzim.org/200-response",
        "-/website.test.openzim.org/201-response",
        "-/website.test.openzim.org/202-response",
        "-/website.test.openzim.org/301-external-redirect-ok",
        "-/website.test.openzim.org/301-internal-redirect-ok",
        "-/website.test.openzim.org/302-external-redirect-ok",
        "-/website.test.openzim.org/302-internal-redirect-ok",
        "-/website.test.openzim.org/307-external-redirect-ok",
        "-/website.test.openzim.org/307-internal-redirect-ok",
        "-/website.test.openzim.org/308-external-redirect-ok",
        "-/website.test.openzim.org/308-internal-redirect-ok",
        "-/website.test.openzim.org/http-return-codes.html",
        "-/website.test.openzim.org/icons/favicon.ico",
        "-/website.test.openzim.org/icons/site.webmanifest",
        "-/website.test.openzim.org/internal_redirect_target.html",
        "-/www.example.com/",
    ]:
        assert zim_fh.get_content(expected_entry)


def test_user_agent():
    """Test that mobile user agent was used

    Check is done in WARC request records with custom Zimit and email suffix
    """

    found = False
    for warc in glob.glob("/output/.tmp*/collections/crawl-*/archive/*.warc.gz"):
        with open(warc, "rb") as fh:
            for record in ArchiveIterator(fh):
                if record.rec_type == "request":
                    print(record.http_headers)  # noqa: T201
                    ua = record.http_headers.get_header("User-Agent")
                    if ua:
                        assert "Mozilla" in ua
                        assert ua.endswith(" +Zimit test@example.com")
                        found = True

    # should find at least one
    assert found


def test_stats_output_standard():
    """Counts of the crawl seeded at http-return-codes.html

    These depend on the *deployed* test website, not on this repository, so they
    go stale whenever openzim/warc2zim's `test-website` tag moves and not when
    anything here changes: a page added to that website, or a new Caddy route
    linked from a crawled page, shifts them.
    """
    assert json.loads(Path("/output/crawl.json").read_bytes()) == {
        "crawled": 18,
        "pending": 0,
        "pendingPages": [],
        "total": 36,
        "failed": 18,
        "limit": {"max": 0, "hit": False},
        "excluded": 0,
    }

    # warc2zim progress counts all WARC records, not only the items it added to the ZIM
    assert json.loads(Path("/output/warc2zim.json").read_bytes()) == {
        "processed": 146,
        "total": 146,
    }

    # zimit progress is reported on a fixed 0-100 scale, the crawl accounting for
    # the first 90 of it and the conversion for the rest
    assert json.loads(Path("/output/stats.json").read_bytes()) == {
        "done": 100,
        "total": 100,
        "partialZim": False,
    }


def test_stats_output_chunked():
    """A chunked crawl reaches the end of the scale just like a single-chunk one

    Each chunk reports its own crawl from zero, so a conversion of the crawler's
    counts taken at face value would have left progress wherever the last chunk's
    own crawl happened to end.
    """
    assert json.loads(Path("/output/stats_chunked.json").read_bytes()) == {
        "done": 100,
        "total": 100,
        "partialZim": False,
    }


@pytest.mark.parametrize(
    "filename",
    [
        pytest.param("/output/stats_sizesoftlimit.json", id="sizesoftlimit"),
        pytest.param("/output/stats_timesoftlimit.json", id="timesoftlimit"),
    ],
)
def test_stats_output_softlimit(filename):
    file = Path(filename)
    assert file.exists
    content = json.loads(file.read_bytes())
    assert "done" in content
    assert "total" in content
    assert "partialZim" in content
    assert content["partialZim"]


class EveryArgSet(Namespace):
    """A parsed command line on which every argument is set

    Any attribute not explicitly assigned reads as a non-empty string, so
    get_crawler_cmd_line() forwards every argument it knows about.
    """

    def __getattr__(self, name: str) -> str:
        return "1"


def test_crawler_accepts_every_forwarded_flag():
    """Every flag zimit puts on the crawler command line must be one it knows

    Browsertrix Crawler's yargs parser is not strict: an unknown option is
    silently ignored, so a flag the crawler renamed or dropped (as it did
    --dedupPolicy) would keep being accepted by zimit and have no effect.
    This checks the *output* of get_crawler_cmd_line(), so that the renames it
    applies on the way out (sizeSoftLimit -> sizeLimit, ...) are accounted for.
    """
    crawler_help = subprocess.run(
        ["crawl", "--help"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    accepted = set(re.findall(r"--([A-Za-z][\w-]*)", crawler_help))
    # sanity check that the help was actually parsed
    assert {"seedFile", "scopeExcludeRx", "sizeLimit"} <= accepted

    # the soft and hard variants of each limit are mutually exclusive in zimit's
    # parser, and both become the same crawler flag, so only one can be set
    every_arg_set = EveryArgSet(sizeHardLimit=None, timeHardLimit=None)
    forwarded_list = [
        arg[2:] for arg in get_crawler_cmd_line(every_arg_set) if arg.startswith("--")
    ]
    assert forwarded_list, "get_crawler_cmd_line() forwarded nothing"
    # yargs turns a repeated string option into an array, which the crawler does
    # not expect (a doubled --collection crashes it)
    duplicates = {name for name in forwarded_list if forwarded_list.count(name) > 1}
    assert not duplicates, "zimit forwards these flags more than once: " + ", ".join(
        sorted(duplicates)
    )
    forwarded = set(forwarded_list)
    assert not forwarded - accepted, (
        "zimit forwards flags that browsertrix-crawler does not accept: "
        + ", ".join(sorted(forwarded - accepted))
    )
