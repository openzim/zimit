"""
Main zimit run script
This script validates arguments with warc2zim, checks permissions
and then calls the Node based driver
"""

import atexit
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
from argparse import ArgumentParser, ArgumentTypeError
from http import HTTPStatus
from multiprocessing import Process, Value
from pathlib import Path
from zimit.translate import translate_warc

import inotify
import inotify.adapters
from warc2zim.main import main as warc2zim
from zimscraperlib.uri import rebuild_uri

from zimit.__about__ import __version__
from zimit.constants import (
    CHUNK_CACHE_PREFIX,
    CHUNK_CACHE_PREFIX_RE,
    CHUNK_COLLECTION_PREFIX,
    CRAWL_SHARE,
    DEFAULT_CHUNK_SIZE,
    EXIT_CODE_CHUNKED_COLLECTION_CONFLICT,
    EXIT_CODE_CRAWLER_SIZE_LIMIT_HIT,
    EXIT_CODE_CRAWLER_TIME_LIMIT_HIT,
    EXIT_CODE_SIGINT_RECEIVED,
    EXIT_CODE_WARC2ZIM_CHECK_FAILED,
    EXIT_CODE_WARC2ZIM_TEST_CRAWL_FAILED,
    LOAD_STATE_EXTRACTION_DONE,
    MAX_REPAIR_ROUNDS,
    NORMAL_WARC2ZIM_EXIT_CODE,
    PROGRESS_TOTAL,
    REDIS_DUMP_FILENAME,
    REDIS_SERVER_COMM,
    REDIS_SHUTDOWN_TIMEOUT,
    REDIS_TMPDIR_VARS,
    REPAIR_COLLECTION_PREFIX,
    logger,
)
from zimit.utils import download_file

temp_root_dir: Path | None = None

TEST_CRAWL_COLLECTION = "warc2zim-test"

# the crawler defaults to redis DB 0, which the full crawl keeps using. Hardcoded
# because zimit does not expose --redisStoreUrl ; should it ever do, this must
# derive from the value passed by the caller instead.
TEST_CRAWL_REDIS_URL = "redis://localhost:6379/1"


def crawl_progress(*, in_chunk: float, chunks_done: int, chunks_total: int) -> dict:
    """zimit progress of a crawl `chunks_done` chunks and `in_chunk` of one in

    Chunks weigh the same, since each holds about as many seeds, so a crawl is as
    far along as the chunks behind it, plus wherever the running one has reached
    inside its own slice. The crawl as a whole is `CRAWL_SHARE` of the workload.
    """
    fraction = min((chunks_done + in_chunk) / max(chunks_total, 1), 1.0)
    return {
        "done": round(PROGRESS_TOTAL * CRAWL_SHARE * fraction),
        "total": PROGRESS_TOTAL,
    }


def crawl_conv(data, *, chunks_done: int = 0, chunks_total: int = 1) -> dict:
    """Convert crawler progress into zimit progress

    The crawler reports on the crawl it is running, which in a chunked crawl is
    one chunk: its counts restart from zero at every chunk, and at every repair
    round, so they only say where the crawl as a whole stands once placed within
    the chunk being crawled -- hence the chunk counters.

    A page the crawler gave up on is as settled as one it captured, so both
    count: a crawl where most pages fail is progressing just as truly.
    """
    total = data["total"]
    settled = data["crawled"] + data.get("failed", 0)
    return crawl_progress(
        in_chunk=min(settled / total, 1.0) if total else 0.0,
        chunks_done=chunks_done,
        chunks_total=chunks_total,
    )


def warc2zim_conv(data) -> dict:
    """Convert warc2zim progress into zimit progress

    Conversion is the remaining `1 - CRAWL_SHARE` of the workload, on the same
    scale as crawl_progress(), so it starts where a complete crawl leaves off.
    """
    total = data["total"]
    processed = data["processed"] / total if total else 0.0
    return {
        "done": round(PROGRESS_TOTAL * (CRAWL_SHARE + (1 - CRAWL_SHARE) * processed)),
        "total": PROGRESS_TOTAL,
    }


def iter_warc_files(paths: list[Path]):
    """Yield concrete WARC files from a mixed list of files/directories."""
    for path in paths:
        if path.is_file():
            if path.suffix == ".warc" or "".join(path.suffixes[-2:]) == ".warc.gz":
                yield path
            continue
        if path.is_dir():
            for warc_file in sorted(path.rglob("*.warc")):
                if warc_file.is_file():
                    yield warc_file
            for warc_file in sorted(path.rglob("*.warc.gz")):
                if warc_file.is_file():
                    yield warc_file


class ProgressFileWatcher:
    def __init__(
        self, crawl_stats_path: Path, warc2zim_stats_path: Path, zimit_stats_path: Path
    ):
        self.crawl_stats_path = crawl_stats_path
        self.warc2zim_stats_path = warc2zim_stats_path
        self.zimit_stats_path = zimit_stats_path

        # touch them all so inotify is not unhappy on add_watch
        self.crawl_stats_path.touch()
        self.warc2zim_stats_path.touch()
        self.process = None

        # the watcher runs in its own process, while the chunk boundaries it weighs
        # the crawler's counts by are known to the parent only -- which writes
        # progress of its own at those boundaries. Hence shared memory, for the
        # counters and for the highest progress written so far alike.
        self.chunks_total = Value("i", 1)
        self.chunks_done = Value("i", 0)
        self.highest_done = Value("i", 0)

    def stop(self):
        if not self.process:
            return
        self.process.join(0.1)
        self.process.terminate()

    def set_chunks_total(self, chunks_total: int):
        """Declare how many chunks the crawl is split into"""
        self.chunks_total.value = chunks_total

    def chunk_completed(self):
        """Account for one chunk being done, crawled or restored from the cache

        A chunk restored from the cache runs no crawler, hence writes no stats
        file, so without this nothing would move progress for it.
        """
        with self.chunks_done.get_lock():
            self.chunks_done.value += 1
            chunks_done = self.chunks_done.value
        self.write_progress(
            crawl_progress(
                in_chunk=0,
                chunks_done=chunks_done,
                chunks_total=self.chunks_total.value,
            )
        )

    def write_progress(self, progress: dict):
        """Write zimit progress, never below what has already been written

        The crawler's counts restart from zero at each chunk and at each repair
        round, which says nothing about the crawl as a whole, so a conversion of
        them can come out below progress a consumer has already seen. Holding the
        lock over the write also keeps this process' writes and the watcher's from
        interleaving in the file.
        """
        with self.highest_done.get_lock():
            progress["done"] = max(progress["done"], self.highest_done.value)
            self.highest_done.value = progress["done"]
            with open(self.zimit_stats_path, "w") as ofh:
                json.dump(progress, ofh)

    def watch(self):
        self.process = Process(
            target=self.inotify_watcher,
            args=(
                str(self.crawl_stats_path),
                str(self.warc2zim_stats_path),
            ),
        )
        self.process.daemon = True
        self.process.start()

    def inotify_watcher(self, crawl_fpath: str, warc2zim_fpath: str):
        ino = inotify.adapters.Inotify()
        ino.add_watch(crawl_fpath, inotify.constants.IN_MODIFY)  # pyright: ignore
        ino.add_watch(warc2zim_fpath, inotify.constants.IN_MODIFY)  # pyright: ignore

        for _, _, fpath, _ in ino.event_gen(yield_nones=False):  # pyright: ignore
            if fpath not in (crawl_fpath, warc2zim_fpath):
                continue
            # open input and output separatly as to not clear output on error
            with open(fpath) as ifh:
                try:
                    data = json.load(ifh)
                    out = (
                        crawl_conv(
                            data,
                            chunks_done=self.chunks_done.value,
                            chunks_total=self.chunks_total.value,
                        )
                        if fpath == crawl_fpath
                        else warc2zim_conv(data)
                    )
                except Exception:  # nosec # noqa: S112
                    # simply ignore progress update should an error arise
                    # might be malformed input for instance
                    continue
                if not out:
                    continue
            self.write_progress(out)


class ConversionHeartbeat:
    def __init__(self, interval: float = 300.0):
        self.interval = interval
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_at = 0.0

    def __enter__(self):
        self._started_at = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._stop_event.set()
        if self._thread:
            self._thread.join()

    def _run(self):
        while not self._stop_event.wait(self.interval):
            elapsed = int(time.monotonic() - self._started_at)
            logger.info(f"warc2zim is still running after {elapsed}s")


def cleanup():
    if not temp_root_dir:
        logger.warning("Temporary root dir not already set, cannot clean this up")
        return
    logger.info("")
    logger.info("----------")
    logger.info(f"Cleanup, removing temp dir: {temp_root_dir}")
    shutil.rmtree(temp_root_dir)


def cancel_cleanup():
    logger.info(
        f"Temporary files have been kept in {temp_root_dir}, please clean them"
        " up manually once you don't need them anymore"
    )
    atexit.unregister(cleanup)


def run(raw_args):
    parser = ArgumentParser(
        description="Run a browser-based crawl on the specified URL and convert to ZIM"
    )

    parser.add_argument(
        "--seeds",
        help="The seed URL(s) to start crawling from. Multile seed URL must be "
        "separated by a comma (usually not needed, these are just the crawl seeds). "
        "First seed URL is used as ZIM homepage",
    )

    parser.add_argument(
        "--name",
        help="ZIM name. Also names the S3 key prefix chunks are cached under, "
        "unless --chunk-cache-prefix is set",
    )
    parser.add_argument("--title", help="WARC and ZIM title")
    parser.add_argument("--description", help="WARC and ZIM description")
    parser.add_argument("--long-description", help="ZIM long description metadata")

    parser.add_argument(
        "--seedFile",
        help="If set, read a list of seed urls, one per line. Can be a local file or "
        "the HTTP(s) URL to an online file.",
    )

    parser.add_argument(
        "--s3-url-with-credentials",
        help="S3 bucket to cache crawled chunks in, so that a later run resumes "
        "from them instead of re-crawling. A chunk is only cached once its crawl "
        "succeeded and its partial captures were repaired. Expiry is left to a "
        "bucket lifecycle rule.",
    )

    parser.add_argument(
        "--chunk-cache-prefix",
        type=valid_chunk_cache_prefix,
        help="S3 key prefix the chunk cache lives under. Defaults to "
        f"{CHUNK_CACHE_PREFIX}/<name>, so that every ZIM name has a cache of its "
        "own, which can be cleared or given its own retention by a bucket "
        "lifecycle rule without affecting anything else in the bucket. Used as "
        "is when set: the name is not appended.",
    )

    parser.add_argument(
        "--chunk-size",
        type=int,
        default=DEFAULT_CHUNK_SIZE,
        help="Crawl the seeds in chunks of about this many, each into its own "
        "collection, so that a failure costs one chunk rather than the whole "
        f"crawl. Applies to --seeds and --seedFile alike. Default is "
        f"{DEFAULT_CHUNK_SIZE}. Set to 0 to crawl every seed in one go (not "
        "recommended).",
    )

    parser.add_argument(
        "-w", "--workers", type=int, help="Number of parallel workers. Default is 1."
    )

    parser.add_argument(
        "--crawlId",
        help="A user provided ID for this crawl or crawl configuration (can also be "
        "set via CRAWL_ID env var, defaults to machine hostname)",
    )

    parser.add_argument(
        "--waitUntil",
        help="Puppeteer page.goto() condition to wait for before continuing. One of "
        "load, domcontentloaded, networkidle0 or networkidle2, or a "
        "comma-separated combination of those. Default is load,networkidle2",
    )

    parser.add_argument(
        "--depth",
        help="The depth of the crawl for all seeds. Default is -1 (infinite).",
        type=int,
    )

    parser.add_argument(
        "--extraHops",
        help="Number of extra 'hops' to follow, beyond the current scope. "
        "Default is 0.",
        type=int,
    )

    parser.add_argument(
        "--pageLimit",
        help="Limit crawl to this number of pages. Default is 0 (no limit).",
        type=int,
    )

    parser.add_argument(
        "--maxPageLimit",
        help="Maximum pages to crawl, overriding pageLimit if both are set. Default is "
        "0 (no limit)",
        type=int,
    )

    parser.add_argument(
        "--pageLoadTimeout",
        help="Timeout for each page to load (in seconds). Default is 90 secs.",
        type=int,
    )

    parser.add_argument(
        "--scopeType",
        help="A predfined scope of the crawl. For more customization, "
        "use 'custom' and set scopeIncludeRx/scopeExcludeRx regexes. Default is custom"
        "if scopeIncludeRx is set, prefix otherwise.",
        choices=["page", "page-spa", "prefix", "host", "domain", "any", "custom"],
    )

    parser.add_argument(
        "--scopeIncludeRx",
        help="Regex of page URLs that should be included in the crawl (defaults to "
        "the immediate directory of URL)",
    )

    parser.add_argument(
        "--scopeExcludeRx",
        help="Regex of page URLs that should be excluded from the crawl",
    )

    parser.add_argument(
        "--allowHashUrls",
        help="Allow Hashtag URLs, useful for single-page-application crawling or "
        "when different hashtags load dynamic content",
        action="store_true",
    )

    parser.add_argument(
        "--selectLinks",
        help="One or more selectors for extracting links, in the format "
        "[css selector]->[property to use],[css selector]->@[attribute to use]",
    )

    parser.add_argument(
        "--clickSelector",
        help="Selector for elements to click when using the autoclick behavior. Default"
        " is 'a'",
    )

    parser.add_argument(
        "--blockRules",
        help="Additional rules for blocking certain URLs from being loaded, by URL "
        "regex and optionally via text match in an iframe",
    )

    parser.add_argument(
        "--blockMessage",
        help="If specified, when a URL is blocked, a record with this error message is"
        " added instead",
    )

    parser.add_argument(
        "--blockAds",
        help="If set, block advertisements from being loaded (based on Stephen Black's"
        " blocklist). Note that some bad domains are also blocked by zimit"
        " configuration even if this option is not set.",
        action="store_true",
    )

    parser.add_argument(
        "--adBlockMessage",
        help="If specified, when an ad is blocked, a record with this error message is"
        " added instead",
    )

    parser.add_argument(
        "--collection",
        help="Collection name to crawl to (replay will be accessible "
        "under this name in pywb preview). Default is crawl-@ts.",
    )

    parser.add_argument(
        "--headless",
        help="Run in headless mode, otherwise start xvfb",
        action="store_true",
    )

    parser.add_argument(
        "--driver",
        help="Custom driver for the crawler, if any",
    )

    parser.add_argument(
        "--generateCDX",
        help="If set, generate index (CDXJ) for use with pywb after crawl is done",
        action="store_true",
    )

    parser.add_argument(
        "--combineWARC",
        help="If set, combine the warcs",
        action="store_true",
    )

    parser.add_argument(
        "--rolloverSize",
        help="If set, declare the rollover size. Default is 1000000000.",
        type=int,
    )

    parser.add_argument(
        "--generateWACZ",
        help="If set, generate WACZ on disk",
        action="store_true",
    )

    parser.add_argument(
        "--logging",
        help="Crawler logging configuration",
    )

    parser.add_argument(
        "--logLevel",
        help="Comma-separated list of log levels to include in logs",
    )

    parser.add_argument(
        "--logContext",
        help="Comma-separated list of contexts to include in logs",
        choices=[
            "general",
            "worker",
            "recorder",
            "recorderNetwork",
            "writer",
            "state",
            "redis",
            "storage",
            "text",
            "exclusion",
            "screenshots",
            "screencast",
            "originOverride",
            "healthcheck",
            "browser",
            "blocking",
            "behavior",
            "behaviorScript",
            "jsError",
            "fetch",
            "pageStatus",
            "memoryStatus",
            "crawlStatus",
            "links",
            "sitemap",
            "wacz",
            "replay",
            "proxy",
        ],
    )

    parser.add_argument(
        "--logExcludeContext",
        help="Comma-separated list of contexts to NOT include in logs. Default is "
        "recorderNetwork,jsError,screencast",
        choices=[
            "general",
            "worker",
            "recorder",
            "recorderNetwork",
            "writer",
            "state",
            "redis",
            "storage",
            "text",
            "exclusion",
            "screenshots",
            "screencast",
            "originOverride",
            "healthcheck",
            "browser",
            "blocking",
            "behavior",
            "behaviorScript",
            "jsError",
            "fetch",
            "pageStatus",
            "memoryStatus",
            "crawlStatus",
            "links",
            "sitemap",
            "wacz",
            "replay",
            "proxy",
        ],
    )

    parser.add_argument(
        "--text",
        help="Extract initial (default) or final text to pages.jsonl or WARC resource"
        " record(s)",
    )

    # cwd is manipulated directly by zimit, based on --output / --build, we do not want
    # to expose this setting

    parser.add_argument(
        "--mobileDevice",
        help="Emulate mobile device by name from "
        "https://github.com/puppeteer/puppeteer/blob/"
        "main/packages/puppeteer-core/src/common/Device.ts",
    )

    parser.add_argument(
        "--userAgent",
        help="Override default user-agent with specified value ; --userAgentSuffix and "
        "--adminEmail have no effect when this is set",
    )

    parser.add_argument(
        "--userAgentSuffix",
        help="Append suffix to existing browser user-agent "
        "(ex: +MyCrawler, info@example.com)",
        default="+Zimit",
    )

    parser.add_argument(
        "--useSitemap",
        help="If set, use the URL as sitemap to get additional URLs for the crawl "
        "(usually /sitemap.xml)",
    )

    parser.add_argument(
        "--sitemapFromDate",
        help="If set, filter URLs from sitemaps to those greater than or equal to (>=)"
        " provided ISO Date string (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS or partial date)",
    )

    parser.add_argument(
        "--sitemapToDate",
        help="If set, filter URLs from sitemaps to those less than or equal to (<=) "
        "provided ISO Date string (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS or partial date)",
    )

    parser.add_argument(
        "--useRobots",
        "--robots",
        help="If set, fetch and respect page disallows specified in per-host "
        "robots.txt",
        action="store_true",
    )

    parser.add_argument(
        "--statsFilename",
        help="If set, output crawl stats as JSON to this file. These are the stats "
        "of the crawl the crawler is running, which in a chunked crawl is one "
        "chunk, see --chunk-size ; --zimit-progress-file reports on the run as a "
        "whole. Relative filename resolves to output directory, see --output.",
    )

    parser.add_argument(
        "--zimit-progress-file",
        help="If set, output zimit stats as JSON to this file. Forces the creation of"
        "crawler and warc2zim stats as well. If --statsFilename and/or "
        "--warc2zim-progress-file are not set, default temporary files will be used. "
        "Relative filename resolves to output directory, see --output.",
    )

    parser.add_argument(
        "--warc2zim-progress-file",
        help="If set, output warc2zim stats as JSON to this file. Relative filename "
        "resolves to output directory, see --output.",
    )

    parser.add_argument(
        "--behaviors",
        help="Which background behaviors to enable on each page. Default is autoplay,"
        "autofetch,autoscroll,siteSpecific",
    )

    parser.add_argument(
        "--behaviorTimeout",
        help="If >0, timeout (in seconds) for in-page behavior will run on each page. "
        "If 0, a behavior can run until finish. Default is 90.",
        type=int,
    )

    parser.add_argument(
        "--postLoadDelay",
        help="If >0, amount of time to sleep (in seconds) after page has loaded, before"
        " taking screenshots / getting text / running behaviors. Default is 0.",
        type=int,
    )

    parser.add_argument(
        "--pageExtraDelay",
        help="If >0, amount of time to sleep (in seconds) after behaviors "
        "before moving on to next page. Default is 0.",
        type=int,
    )

    parser.add_argument(
        "--dedupPolicy",
        help="Deduplication policy. Default is skip",
        choices=["skip", "revisit", "keep"],
    )

    parser.add_argument(
        "--profile",
        help="Path or HTTP(S) URL to tar.gz file which contains the browser profile "
        "directory",
    )

    parser.add_argument(
        "--screenshot",
        help="Screenshot options for crawler. One of view, thumbnail, fullPage, "
        "fullPageFinal or a comma-separated combination of those.",
    )

    parser.add_argument(
        "--screencastPort",
        help="If set to a non-zero value, starts an HTTP server with screencast "
        "accessible on this port.",
        type=int,
    )

    parser.add_argument(
        "--screencastRedis",
        help="If set, will use the state store redis pubsub for screencasting",
        action="store_true",
    )

    parser.add_argument(
        "--warcInfo",
        help="Optional fields added to the warcinfo record in combined WARCs",
    )

    parser.add_argument(
        "--saveState",
        help="If the crawl state should be serialized to the crawls/ directory. "
        "Defaults to 'partial', only saved when crawl is interrupted",
        choices=["never", "partial", "always"],
    )

    parser.add_argument(
        "--saveStateInterval",
        help="If save state is set to 'always', also save state during the crawl at "
        "this interval (in seconds). Default to 300.",
        type=int,
    )

    parser.add_argument(
        "--saveStateHistory",
        help="Number of save states to keep during the duration of a crawl. "
        "Default to 5.",
        type=int,
    )

    size_group = parser.add_mutually_exclusive_group()
    size_group.add_argument(
        "--sizeSoftLimit",
        help="If set, save crawl state and stop crawl if WARC size exceeds this value. "
        "ZIM will still be created.",
        type=int,
    )
    size_group.add_argument(
        "--sizeHardLimit",
        help="If set, exit crawler and fail the scraper immediately if WARC size "
        "exceeds this value",
        type=int,
    )

    parser.add_argument(
        "--diskUtilization",
        help="Save state and exit if disk utilization exceeds this percentage value."
        " Default (if not set) is 90%%. Set to 0 to disable disk utilization check.",
        type=int,
        default=90,
    )

    time_group = parser.add_mutually_exclusive_group()
    time_group.add_argument(
        "--timeSoftLimit",
        help="If set, save crawl state and stop crawl if WARC WARC(s) creation takes "
        "longer than this value, in seconds. ZIM will still be created.",
        type=int,
    )
    time_group.add_argument(
        "--timeHardLimit",
        help="If set, exit crawler and fail the scraper immediately if WARC(s) creation"
        " takes longer than this value, in seconds",
        type=int,
    )

    parser.add_argument(
        "--healthCheckPort",
        help="port to run healthcheck on",
        type=int,
    )

    parser.add_argument(
        "--overwrite",
        help="overwrite current crawl data: if set, existing collection directory "
        "will be deleted before crawl is started",
        action="store_true",
    )

    parser.add_argument(
        "--waitOnDone",
        help="if set, wait for interrupt signal when finished instead of exiting",
        action="store_true",
    )

    parser.add_argument(
        "--restartsOnError",
        help="if set, assume will be restarted if interrupted, don't run post-crawl "
        "processes on interrupt",
        action="store_true",
    )

    parser.add_argument(
        "--netIdleWait",
        help="If set, wait for network idle after page load and after behaviors are "
        "done (in seconds). if -1 (default), determine based on scope.",
        type=int,
    )

    parser.add_argument(
        "--lang",
        help="Set the language used by the browser, must be ISO-639-1 country language "
        "code",
    )

    parser.add_argument(
        "--originOverride",
        help="if set, will redirect requests from each origin in key to origin in the "
        "value, eg. --originOverride https://host:port=http://alt-host:alt-port",
    )

    parser.add_argument(
        "--logErrorsToRedis",
        help="If set, write error messages to redis",
        action="store_true",
    )

    parser.add_argument(
        "--writePagesToRedis",
        help="If set, write page objects to redis",
        action="store_true",
    )

    parser.add_argument(
        "--maxPageRetries",
        help="If set, number of times to retry a page that failed to load before page"
        " is considered to have failed. Default is 2.",
        type=int,
    )

    parser.add_argument(
        "--failOnFailedSeed",
        help="If set, crawler will fail with exit code 1 if any seed fails. When "
        "combined with --failOnInvalidStatus, will result in crawl failing with exit "
        "code 1 if any seed has a 4xx/5xx response",
        action="store_true",
    )

    parser.add_argument(
        "--failOnFailedLimit",
        help="If set, save state and exit if number of failed pages exceeds this value",
        action="store_true",
    )

    parser.add_argument(
        "--failOnInvalidStatus",
        help="If set, will treat pages with 4xx or 5xx response as failures. When "
        "combined with --failOnFailedLimit or --failOnFailedSeed may result in crawl "
        "failing due to non-200 responses",
        action="store_true",
    )

    # customBehaviors not included because it has special handling
    # debugAccessRedis not included due to custom redis engine in zimit

    parser.add_argument(
        "--debugAccessBrowser",
        help="if set, allow debugging browser on port 9222 via CDP",
        action="store_true",
    )

    parser.add_argument(
        "--warcPrefix",
        help="prefix for WARC files generated, including WARCs added to WACZ",
    )

    parser.add_argument(
        "--serviceWorker",
        help="service worker handling: disabled, enabled or disabled-if-profile. "
        "Default: disabled.",
    )

    parser.add_argument(
        "--proxyServer",
        help="if set, will use specified proxy server. Takes precedence over any env "
        "var proxy settings",
    )

    parser.add_argument(
        "--dryRun",
        help="If true, no archive data is written to disk, only pages and logs (and "
        "optionally saved state).",
        action="store_true",
    )

    parser.add_argument(
        "--qaSource",
        help="Required for QA mode. Path to the source WACZ or multi WACZ file for QA",
    )

    parser.add_argument(
        "--qaDebugImageDiff",
        help="if specified, will write crawl.png, replay.png and diff.png for each "
        "page where they're different",
        action="store_true",
    )

    parser.add_argument(
        "--sshProxyPrivateKeyFile",
        help="path to SSH private key for SOCKS5 over SSH proxy connection",
    )

    parser.add_argument(
        "--sshProxyKnownHostsFile",
        help="path to SSH known hosts file for SOCKS5 over SSH proxy connection",
    )

    parser.add_argument(
        "--keep",
        help="In case of failure, WARC files and other temporary files (which are "
        "stored as a subfolder of output directory) are always kept, otherwise "
        "they are automatically deleted. Use this flag to always keep WARC files, "
        "even in case of success.",
        action="store_true",
    )

    parser.add_argument(
        "--output",
        help="Output directory for ZIM. Default to /output.",
        default="/output",
    )

    parser.add_argument(
        "--build",
        help="Build directory for WARC files (if not set, output directory is used)",
    )

    parser.add_argument("--adminEmail", help="Admin Email for Zimit crawler")

    parser.add_argument(
        "--custom-css",
        help="[warc2zim] Custom CSS file URL/path to inject into all articles",
    )

    parser.add_argument(
        "--config",
        help="Path to YAML config file. If set, browsertrix-crawler will use this file"
        "to configure the crawling behaviour if not set via argument.",
    )

    parser.add_argument(
        "--version",
        help="Display scraper version and exit",
        action="version",
        version=f"Zimit {__version__}",
    )

    parser.add_argument(
        "--zim-lang",
        help="Language metadata of ZIM "
        "(warc2zim --lang param). ISO-639-3 code. "
        "Retrieved from homepage if found, fallback to `eng`",
    )

    parser.add_argument(
        "--custom-behaviors",
        help="JS code for custom behaviors to customize crawler. Single string with "
        "individual JS files URL/path separated by a comma",
    )

    parser.add_argument(
        "--warcs",
        help="Directly convert WARC archives to ZIM, by-passing the crawling phase. "
        "This argument must contain the path or HTTP(S) URL to either warc.gz files or"
        "to a tar or tar.gz containing the warc.gz files. Single value with individual "
        "path/URLs separated by comma",
    )

    parser.add_argument(
        "--acceptable-crawler-exit-codes",
        help="Non-zero crawler exit codes to consider as acceptable to continue with "
        " conversion of WARC to ZIM. Flag partialZim will be set in statsFilename (if "
        " used). Single value with individual error codes separated by comma",
    )

    parser.add_argument(
        "--translate",
        help="If Set, translates the scrapped content into specific language "
        "(ISO 639-1 code, ex: en, fr, es...). Default is no translation.",
    )

    # by design, all unknown args are for warc2zim ; known one are either for crawler
    # or shared
    known_args, warc2zim_args = parser.parse_known_args(raw_args)

    if known_args.name:
        warc2zim_args += ["--name", known_args.name]

    if not known_args.chunk_cache_prefix:
        try:
            known_args.chunk_cache_prefix = default_chunk_cache_prefix(known_args.name)
        except ArgumentTypeError as exc:
            if known_args.s3_url_with_credentials:
                parser.error(
                    f"cannot derive the chunk cache prefix from --name: {exc} ; "
                    "set --chunk-cache-prefix"
                )
            # no cache, hence no use for a prefix
            known_args.chunk_cache_prefix = CHUNK_CACHE_PREFIX

    # pass a scraper suffix to warc2zim so that both zimit and warc2zim versions are
    # associated with the ZIM ; make it a CSV for easier parsing
    warc2zim_args.append("--scraper-suffix")
    warc2zim_args.append(f"zimit {__version__}")

    # pass url and output to warc2zim also
    if known_args.output:
        warc2zim_args.append("--output")
        warc2zim_args.append(known_args.output)

    user_agent_suffix = known_args.userAgentSuffix
    if known_args.adminEmail:
        user_agent_suffix += f" {known_args.adminEmail}"

    # set temp dir to use for this crawl
    global temp_root_dir  # noqa: PLW0603
    if known_args.build:
        # use build dir argument if passed
        temp_root_dir = Path(known_args.build)
        temp_root_dir.mkdir(parents=True, exist_ok=True)
    else:
        # make new randomized temp dir
        temp_root_dir = Path(tempfile.mkdtemp(dir=known_args.output, prefix=".tmp"))

    seeds = []
    if known_args.seeds:
        seeds += [get_cleaned_url(url) for url in known_args.seeds.split(",")]
    seed_versions: dict[str, str] = {}
    if known_args.seedFile:
        if re.match(r"^https?\://", known_args.seedFile):
            with tempfile.NamedTemporaryFile(
                dir=temp_root_dir,
                prefix="seeds_",
                suffix=".txt",
                delete_on_close=True,
            ) as filename:
                seed_file = Path(filename.name)
                s3_key = (
                    seed_file_s3_key(
                        known_args.seedFile, known_args.s3_url_with_credentials
                    )
                    if known_args.s3_url_with_credentials
                    else None
                )
                if s3_key:
                    # the seed file is in the bucket we hold credentials for, so
                    # fetch it as an object: a plain GET only works if it is public
                    logger.info(f"Fetching seed file {s3_key} from the S3 bucket")
                    ChunkCache(
                        known_args.s3_url_with_credentials,
                        known_args.chunk_cache_prefix,
                    ).storage.download_file(s3_key, seed_file)
                else:
                    download_file(known_args.seedFile, seed_file)
                file_seeds, seed_versions = parse_seed_file(seed_file.read_text())
        else:
            file_seeds, seed_versions = parse_seed_file(
                Path(known_args.seedFile).read_text()
            )
        seeds += [get_cleaned_url(url) for url in file_seeds]
    warc2zim_args.append("--url")
    warc2zim_args.append(seeds[0])

    if known_args.custom_css:
        warc2zim_args += ["--custom-css", known_args.custom_css]

    if known_args.title:
        warc2zim_args.append("--title")
        warc2zim_args.append(known_args.title)

    if known_args.description:
        warc2zim_args.append("--description")
        warc2zim_args.append(known_args.description)

    if known_args.long_description:
        warc2zim_args.append("--long-description")
        warc2zim_args.append(known_args.long_description)

    if known_args.zim_lang:
        warc2zim_args.append("--lang")
        warc2zim_args.append(known_args.zim_lang)

    if known_args.overwrite:
        warc2zim_args.append("--overwrite")

    logger.info("----------")
    logger.info("Testing warc2zim args")
    logger.info("Running: warc2zim " + " ".join(warc2zim_args))
    res = warc2zim(warc2zim_args)
    if res != NORMAL_WARC2ZIM_EXIT_CODE:
        logger.info("Exiting, invalid warc2zim params")
        return EXIT_CODE_WARC2ZIM_CHECK_FAILED

    # only trigger cleanup when the keep argument is passed without a custom build dir.
    if not known_args.build and not known_args.keep:
        atexit.register(cleanup)

    # copy / download custom behaviors to one single folder and configure crawler
    if known_args.custom_behaviors:
        behaviors_dir = temp_root_dir / "custom-behaviors"
        behaviors_dir.mkdir()
        for custom_behavior in [
            custom_behavior.strip()
            for custom_behavior in known_args.custom_behaviors.split(",")
        ]:
            behaviors_file = tempfile.NamedTemporaryFile(
                dir=behaviors_dir,
                prefix="behavior_",
                suffix=".js",
                delete_on_close=False,
            )
            if re.match(r"^https?\://", custom_behavior):
                logger.info(
                    f"Downloading browser profile from {custom_behavior} "
                    f"to {behaviors_file.name}"
                )
                download_file(custom_behavior, Path(behaviors_file.name))
            else:
                logger.info(
                    f"Copying browser profile from {custom_behavior} "
                    f"to {behaviors_file.name}"
                )
                shutil.copy(custom_behavior, behaviors_file.name)
        known_args.customBehaviors = str(behaviors_dir)
    else:
        known_args.customBehaviors = None

    crawler_args = get_crawler_cmd_line(known_args)
    crawler_args.append("--seedFile")
    crawler_args.append(str(write_seed_file(seeds, temp_root_dir)))

    crawler_args.append("--userAgentSuffix")
    crawler_args.append(user_agent_suffix)

    crawler_args.append("--cwd")
    crawler_args.append(str(temp_root_dir))

    # run a single-page test crawl and a real (not just args-check) warc2zim
    # conversion of its result, so that most warc2zim failures are caught before
    # running the full crawl, which can take a very long time. Skipped when WARCs
    # are passed directly (no crawl happens) or in dry-run (no WARC would be
    # produced to test against).
    if not known_args.warcs and not known_args.dryRun:
        test_crawl_dir = temp_root_dir / "warc2zim-test-crawl"
        test_crawl_dir.mkdir(parents=True, exist_ok=True)
        test_output_dir = temp_root_dir / "warc2zim-test-output"
        test_output_dir.mkdir(parents=True, exist_ok=True)

        test_crawler_args = strip_flag(crawler_args, "--cwd")
        test_crawler_args = strip_flag(test_crawler_args, "--pageLimit")
        test_crawler_args = strip_flag(test_crawler_args, "--maxPageLimit")
        test_crawler_args = strip_flag(test_crawler_args, "--collection")
        test_crawler_args += [
            "--cwd",
            str(test_crawl_dir),
            "--pageLimit",
            "1",
            "--maxPageLimit",
            "1",
            # a collection name which cannot match the `crawl-*` pattern the full
            # crawl WARCs are looked up with, so that this test crawl WARC is never
            # picked up by that (recursive) lookup and converted twice
            "--collection",
            TEST_CRAWL_COLLECTION,
            # the crawler isolates a crawl by redis DB, not by crawlId: crawlId
            # namespaces the structures shared by the instances of one crawl. State
            # it keeps DB-wide includes the set of URLs already written to a WARC,
            # and a URL found there is skipped entirely (redirects excepted), so a
            # second crawl in the same DB produces WARCs with no response record
            # for anything the first one captured. Hence a dedicated DB, the full
            # crawl keeping the crawler default.
            "--redisStoreUrl",
            TEST_CRAWL_REDIS_URL,
        ]

        logger.info("")
        logger.info("----------")
        logger.info(
            "Running a single-page test crawl, to catch most warc2zim failures "
            "before running the full crawl"
        )
        test_crawl = run_crawler(test_crawler_args)
        if test_crawl.returncode != 0:
            logger.error(
                f"Test crawl returned an error: {test_crawl.returncode}, scraper "
                "exiting"
            )
            cancel_cleanup()
            return test_crawl.returncode

        test_warc2zim_args = replace_flag_value(
            warc2zim_args, "--output", str(test_output_dir)
        )
        if "--overwrite" not in test_warc2zim_args:
            test_warc2zim_args.append("--overwrite")
        test_warc2zim_args.extend(
            str(warc_file)
            for warc_file in find_warc_dirs(test_crawl_dir, TEST_CRAWL_COLLECTION)
        )

        logger.info("")
        logger.info("Running warc2zim on test crawl result")
        test_warc2zim_exit_code = warc2zim(test_warc2zim_args)
        if test_warc2zim_exit_code:
            logger.error(
                "warc2zim failed on test crawl content, exiting before running "
                f"the full crawl (exit code {test_warc2zim_exit_code})"
            )
            cancel_cleanup()
            return EXIT_CODE_WARC2ZIM_TEST_CRAWL_FAILED
        logger.info("Test crawl and conversion succeeded, continuing with full crawl")

    output_dir = Path(known_args.output)
    warc2zim_stats_file = (
        Path(known_args.warc2zim_progress_file)
        if known_args.warc2zim_progress_file
        else temp_root_dir / "warc2zim.json"
    )
    if not warc2zim_stats_file.is_absolute():
        warc2zim_stats_file = output_dir / warc2zim_stats_file
        warc2zim_stats_file.parent.mkdir(parents=True, exist_ok=True)
    warc2zim_stats_file.unlink(missing_ok=True)

    crawler_stats_file = (
        Path(known_args.statsFilename)
        if known_args.statsFilename
        else temp_root_dir / "crawl.json"
    )
    if not crawler_stats_file.is_absolute():
        crawler_stats_file = output_dir / crawler_stats_file
        crawler_stats_file.parent.mkdir(parents=True, exist_ok=True)
    crawler_stats_file.unlink(missing_ok=True)

    zimit_stats_file = (
        Path(known_args.zimit_progress_file)
        if known_args.zimit_progress_file
        else temp_root_dir / "stats.json"
    )
    if not zimit_stats_file.is_absolute():
        zimit_stats_file = output_dir / zimit_stats_file
        zimit_stats_file.parent.mkdir(parents=True, exist_ok=True)
    zimit_stats_file.unlink(missing_ok=True)

    watcher: ProgressFileWatcher | None = None
    if known_args.zimit_progress_file:
        # setup inotify crawler progress watcher
        watcher = ProgressFileWatcher(
            zimit_stats_path=zimit_stats_file,
            crawl_stats_path=crawler_stats_file,
            warc2zim_stats_path=warc2zim_stats_file,
        )
        logger.info(
            f"Writing zimit progress to {watcher.zimit_stats_path}, crawler progress to"
            f" {watcher.crawl_stats_path} and warc2zim progress to "
            f"{watcher.warc2zim_stats_path}"
        )
        # update crawler command
        crawler_args.append("--statsFilename")
        crawler_args.append(str(crawler_stats_file))
        # update warc2zim command
        warc2zim_args.append("-v")
        warc2zim_args.append("--progress-file")
        warc2zim_args.append(str(warc2zim_stats_file))
        watcher.watch()
    else:
        if known_args.statsFilename:
            logger.info(f"Writing crawler progress to {crawler_stats_file}")
            crawler_args.append("--statsFilename")
            crawler_args.append(str(crawler_stats_file))
        if known_args.warc2zim_progress_file:
            logger.info(f"Writing warc2zim progress to {warc2zim_stats_file}")
            warc2zim_args.append("-v")
            warc2zim_args.append("--progress-file")
            warc2zim_args.append(str(warc2zim_stats_file))

    logger.info("")
    logger.info("----------")
    logger.info(
        f"Output to tempdir: {temp_root_dir} - "
        f"{'will keep' if known_args.keep else 'will delete'}"
    )

    partial_zim = False

    # if warc files are passed, do not run browsertrix crawler but fetch the files if
    # they are provided as an HTTP URL + extract the archive if it is a tar.gz
    warc_files: list[Path] = []
    if known_args.warcs:
        for warc_location in [
            warc_location.strip() for warc_location in known_args.warcs.split(",")
        ]:
            suffix = "".join(Path(urllib.parse.urlparse(warc_location).path).suffixes)
            if suffix not in {".tar", ".tar.gz", ".warc", ".warc.gz"}:
                raise Exception(f"Unsupported file at {warc_location}")

            filename = tempfile.NamedTemporaryFile(
                dir=temp_root_dir,
                prefix="warc_",
                suffix=suffix,
                delete_on_close=False,
            )

            if not re.match(r"^https?\://", warc_location):
                # warc_location is not a URL, so it is a path, simply add it to the list
                if not Path(warc_location).exists():
                    raise Exception(f"Impossible to find file at {warc_location}")

                # if it is a plain warc or warc.gz, simply add it to the list
                if suffix in {".warc", ".warc.gz"}:
                    warc_files.append(Path(warc_location))
                    continue

                # otherwise extract tar.gz but do not delete it afterwards
                extract_path = temp_root_dir / f"{filename.name}_files"
                logger.info(
                    f"Extracting WARC(s) from {warc_location} to {extract_path}"
                )
                with tarfile.open(warc_location, "r") as fh:
                    # Extract all the contents to the specified directory
                    fh.extractall(path=extract_path, filter="data")
                warc_files.append(Path(extract_path))
                continue

            # warc_location is a URL, let's download it to a temp name to avoid name
            # collisions
            warc_file = Path(filename.name)
            logger.info(f"Downloading WARC(s) from {warc_location} to {warc_file}")
            download_file(warc_location, warc_file)

            # if it is a plain warc or warc.gz, simply add it to the list
            if suffix in {".warc", ".warc.gz"}:
                warc_files.append(warc_file)
                continue

            # otherwise extract tar.gz and delete it afterwards
            extract_path = temp_root_dir / f"{filename.name}_files"
            logger.info(f"Extracting WARC(s) from {warc_file} to {extract_path}")
            with tarfile.open(warc_file, "r") as fh:
                # Extract all the contents to the specified directory
                fh.extractall(path=extract_path, filter="data")
            logger.info(f"Deleting archive at {warc_file}")
            warc_file.unlink()
            warc_files.append(Path(extract_path))

    else:
        # the seeds are crawled in chunks, each into its own collection, so that a
        # failure costs one chunk rather than the whole crawl. Whether they came
        # from --seeds or --seedFile makes no difference: what matters is how many
        # there are. The first chunk is crawled first and holds the first seed,
        # which warc2zim needs a record for.
        chunks = chunk_seeds(seeds, known_args.chunk_size)
        collection = known_args.collection
        if len(chunks) > 1:
            logger.info(
                f"Crawling {len(seeds)} seeds in {len(chunks)} chunks of about "
                f"{known_args.chunk_size}"
            )
            if collection:
                logger.error(
                    f"--collection {collection} cannot be used with a chunked "
                    "crawl: each chunk needs its own collection. Pass --chunk-size "
                    "0 to crawl every seed in one go, or drop --collection."
                )
                cancel_cleanup()
                return EXIT_CODE_CHUNKED_COLLECTION_CONFLICT

        if watcher:
            # progress is weighed by chunk, the crawler only reporting on the one
            # it is crawling
            watcher.set_chunks_total(len(chunks))

        chunk_cache = (
            ChunkCache(
                known_args.s3_url_with_credentials, known_args.chunk_cache_prefix
            )
            if known_args.s3_url_with_credentials
            else None
        )
        repair_dirs: list[Path] = []

        soft_limit_hit = False
        # whether a crawl has written to the crawler's dedup sets since they were
        # last dropped. Until one has there is nothing to drop, and no redis
        # shutdown to wait for -- a chunk restored from the cache runs no crawler
        dedup_state_dirty = False
        for index, chunk in enumerate(chunks):
            chunk_args = crawler_args
            chunk_collection = collection
            cache_key = None
            if len(chunks) > 1:
                chunk_collection = f"{CHUNK_COLLECTION_PREFIX}{index:05d}"
                chunk_dir = temp_root_dir / chunk_collection
                chunk_dir.mkdir(parents=True, exist_ok=True)
                chunk_args = replace_flag_value(
                    crawler_args, "--seedFile", str(write_seed_file(chunk, chunk_dir))
                )
                # a per-chunk collection also gives the chunk its own crawlId, which
                # the crawler derives from hostname and collection, hence its own
                # page queue: without that, a chunk would skip pages a previous one
                # had already seen
                chunk_args = replace_flag_value(
                    chunk_args, "--collection", chunk_collection
                )
                logger.info("")
                logger.info(
                    f"Crawling chunk {index + 1}/{len(chunks)} ({len(chunk)} seeds)"
                )

            if chunk_cache and chunk_collection:
                cache_key = chunk_cache_key(chunk, seed_versions)
                if chunk_cache.fetch(
                    cache_key, temp_root_dir / f"collections/{chunk_collection}"
                ):
                    logger.info(
                        f"Restored this chunk from the cache ({cache_key}), not "
                        "crawling it"
                    )
                    if watcher:
                        watcher.chunk_completed()
                    continue

            if dedup_state_dirty:
                # so that this chunk captures everything its pages reference,
                # rather than only what earlier chunks had not already written
                clear_crawler_dedup_state()
                dedup_state_dirty = False

            crawl = run_crawler(chunk_args)
            dedup_state_dirty = True

            if (
                crawl.returncode == EXIT_CODE_CRAWLER_SIZE_LIMIT_HIT
                and known_args.sizeSoftLimit
            ):
                logger.info(
                    "Crawl size soft limit hit. Continuing with warc2zim conversion."
                )
                if known_args.zimit_progress_file:
                    partial_zim = True
                soft_limit_hit = True
            elif (
                crawl.returncode == EXIT_CODE_CRAWLER_TIME_LIMIT_HIT
                and known_args.timeSoftLimit
            ):
                logger.info(
                    "Crawl time soft limit hit. Continuing with warc2zim conversion."
                )
                if known_args.zimit_progress_file:
                    partial_zim = True
                soft_limit_hit = True
            elif crawl.returncode != 0:
                logger.error(
                    f"Crawl returned an error: {crawl.returncode}, scraper exiting"
                )
                cancel_cleanup()
                return crawl.returncode

            # a crawl can exit 0 having captured some pages incompletely ; repair
            # those now, while the crawler is still around -- and, for a chunk
            # about to be cached, before anything is stored
            repair_dirs += repair_partial_captures(
                crawler_args=chunk_args,
                temp_root_dir=temp_root_dir,
                pages_dirs=(
                    [temp_root_dir / f"collections/{chunk_collection}/pages/"]
                    if chunk_collection
                    else [
                        warc_dir.parent / "pages"
                        for warc_dir in find_warc_dirs(temp_root_dir, collection)
                    ]
                ),
                behaviors_enabled=behaviors_are_enabled(known_args.behaviors),
                round_offset=index * MAX_REPAIR_ROUNDS,
            )

            chunk_archive = (
                temp_root_dir / f"collections/{chunk_collection}/archive/"
                if chunk_collection
                else None
            )
            if (
                chunk_cache
                and cache_key
                and not soft_limit_hit
                and chunk_archive
                and chunk_archive.exists()
            ):
                logger.info(f"Caching this chunk as {cache_key}")
                chunk_cache.store(cache_key, chunk_archive)

            if watcher:
                watcher.chunk_completed()

            if soft_limit_hit:
                # the limits are for the crawl as a whole, not for one chunk
                logger.info("Not crawling the remaining chunks")
                break

        warc_files = find_warc_dirs(temp_root_dir, collection) + repair_dirs

    logger.info("")
    logger.info("----------")
    logger.info(
        f"Processing WARC files in/at "
        f"{' '.join(str(warc_file) for warc_file in warc_files)}"
    )

    if known_args.translate:  # Call Translate before warc2zim if called
        logger.info(f"Translating content to {known_args.translate} before warc2zim")
        translation_targets = list(iter_warc_files(warc_files))
        if len(translation_targets) == 0:
            raise RuntimeError("No WARC files found to translate")
        for warc_file in translation_targets:
            translate_warc(warc_file, known_args.translate)

    warc2zim_args.extend(str(warc_file) for warc_file in warc_files)

    logger.info(f"Calling warc2zim with these args: {warc2zim_args}")

    with ConversionHeartbeat():
        warc2zim_exit_code = warc2zim(warc2zim_args)

    if known_args.zimit_progress_file and zimit_stats_file.exists():
        stats_content = json.loads(zimit_stats_file.read_bytes())
        stats_content["partialZim"] = partial_zim
        zimit_stats_file.write_text(json.dumps(stats_content))

    # also call cancel_cleanup when --keep, even if it is not supposed to be registered,
    # so that we will display temporary files location just like in other situations
    if warc2zim_exit_code or known_args.keep:
        cancel_cleanup()

    return warc2zim_exit_code


def strip_flag(args: list[str], flag: str) -> list[str]:
    """Return a copy of args with every occurrence of flag and its value removed"""
    result = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg == flag:
            skip_next = True
            continue
        result.append(arg)
    return result


def replace_flag_value(args: list[str], flag: str, value: str) -> list[str]:
    """Return a copy of args with flag's value replaced (or flag+value appended)"""
    result = list(args)
    try:
        result[result.index(flag) + 1] = value
    except ValueError:
        result += [flag, value]
    return result


def crawler_redis_dump() -> Path:
    """The dump the crawler's next redis would load, carrying the dedup sets over

    redis is spawned by the crawler with its cwd set to Node's `os.tmpdir()` and
    no config file, so the dump lands there under redis' own default name.
    `os.tmpdir()` is TMPDIR, TMP or TEMP, in that order, falling back to /tmp.
    """
    for variable in REDIS_TMPDIR_VARS:
        value = os.environ.get(variable)
        if value:
            return Path(value.rstrip("/")) / REDIS_DUMP_FILENAME
    return Path("/tmp") / REDIS_DUMP_FILENAME  # noqa: S108


def redis_server_is_running(*, proc: Path = Path("/proc")) -> bool:
    """Whether a redis-server process is alive, by the name the kernel reports"""
    for pid_dir in proc.glob("[0-9]*"):
        try:
            if (pid_dir / "comm").read_text().strip() == REDIS_SERVER_COMM:
                return True
        except OSError:  # a process which went away, or is not ours to read
            continue
    return False


def wait_for_crawler_redis_to_stop(*, timeout: float = REDIS_SHUTDOWN_TIMEOUT) -> bool:
    """Wait until no redis-server is running, returning whether it stopped

    The crawler starts its own redis and kills it as it exits, but it only ever
    tries once: `launchRedis()` is called a single time from `bootstrap()`, while
    `initRedisWaitForSuccess()` retries *connecting* forever. A crawl launched
    while the previous one's redis still holds port 6379 therefore fails to bind,
    and then waits for a server that will never arrive.

    Measured in the crawler image, the port becomes reusable about 200ms after
    the previous redis is signalled, and starting a second redis immediately
    after signalling the first fails to bind 10 times out of 10. Chunked crawling
    and the repair rounds make such back-to-back launches routine, and one lost
    race hangs the scraper indefinitely -- observed as 17 hours of `Waiting for
    redis at redis://localhost:6379/0`, once a second, on a repair crawl launched
    in the same second as the chunk crawl before it.
    """
    deadline = time.monotonic() + timeout
    while redis_server_is_running() and time.monotonic() < deadline:
        time.sleep(0.1)
    return not redis_server_is_running()


def run_crawler(args: list[str]) -> subprocess.CompletedProcess[bytes]:
    """Run one crawler invocation, once it can start a redis of its own"""
    if not wait_for_crawler_redis_to_stop():
        logger.warning(
            f"A redis-server is still running after {REDIS_SHUTDOWN_TIMEOUT}s ; "
            "starting the crawler anyway, which will use that server rather than "
            "one of its own"
        )
    logger.info("Running: " + " ".join(args))
    return subprocess.run(args, check=False)


def clear_crawler_dedup_state(*, timeout: float = REDIS_SHUTDOWN_TIMEOUT) -> None:
    """Drop the crawler's cross-chunk dedup sets, so the next chunk stands alone

    The crawler keeps the URLs it has already fetched and written in redis, in
    sets that are global to the store rather than scoped to one crawl. Left alone,
    an asset several chunks reference is written by the first of them only — which
    is fine for converting one run, but makes a chunk's WARCs depend on which
    other chunks happened to be crawled before it. A chunk restored on its own
    would then be missing what another chunk had supplied, and nothing would say
    so.

    Dropping them between chunks costs one copy of each shared asset (~1.3% of
    WARC bytes on a 1,000-page crawl, and nothing at all in the ZIM, which
    warc2zim deduplicates by path) and makes every chunk valid on its own.

    There is no server to drop them from: the crawler spawns its own redis-server
    and kills it as it exits, so between two crawls nothing is listening. What
    carries the sets over is the dump redis writes while shutting down, which its
    successor reloads, so removing that dump is what empties the next chunk's
    sets. It takes the rest of the store with it -- page queues keyed by the
    crawlId of a chunk already crawled, which nothing reads again.

    The dump is only final once the server writing it is gone, and that is a
    moment after the crawler which spawned it has exited: a dump removed while
    redis is still shutting down is simply written again.

    Best effort: if this fails the crawl is still correct, its chunks merely stay
    interdependent, so it warns rather than failing.
    """
    if not wait_for_crawler_redis_to_stop(timeout=timeout):
        logger.warning(
            f"A redis-server is still running after {timeout}s, leaving the "
            "crawler dedup state alone: this chunk will not capture what an "
            "earlier one already wrote"
        )
        return

    dump = crawler_redis_dump()
    try:
        dump.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            f"Could not remove the crawler redis dump at {dump} ({exc}), leaving "
            "the crawler dedup state alone: this chunk will not capture what an "
            "earlier one already wrote"
        )


def seed_file_s3_key(seed_file_url: str, s3_url: str) -> str | None:
    """The object key for a seed file living in the configured bucket, if it does

    Returns `None` when the seed file is somewhere else, in which case it is
    fetched over plain HTTP like any other URL -- which already works for a
    public bucket. Credentials are only ever used when **both** the endpoint and
    the bucket match the ones they were configured for: zimit must never send
    them to a host it was not given them for.

    Both S3 URL styles are recognised: path-style
    (`https://endpoint/bucket/key`) and virtual-hosted-style
    (`https://bucket.endpoint/key`).
    """
    configured = urllib.parse.urlsplit(s3_url)
    bucket = urllib.parse.parse_qs(configured.query).get("bucketName", [None])[0]
    if not bucket or not configured.hostname:
        return None

    seed = urllib.parse.urlsplit(seed_file_url)
    if not seed.hostname:
        return None

    path = seed.path.lstrip("/")
    if seed.hostname == configured.hostname:
        prefix = f"{bucket}/"
        if not path.startswith(prefix):
            return None
        # the bucket root is not an object
        return path[len(prefix) :] or None
    if seed.hostname == f"{bucket}.{configured.hostname}":
        return path or None
    return None


def valid_chunk_cache_prefix(value: str) -> str:
    """Normalise and check the chunk cache's key prefix

    Checked at parse time rather than at upload time, so a typo fails before a
    long crawl rather than after it.
    """
    prefix = value.strip().strip("/")
    if not re.match(CHUNK_CACHE_PREFIX_RE, prefix):
        raise ArgumentTypeError(
            f"{value!r} is not a usable S3 key prefix: expected slash-separated "
            "segments of letters, digits, dot, dash or underscore, each starting "
            "with a letter or digit"
        )
    return prefix


def default_chunk_cache_prefix(name: str | None) -> str:
    """The chunk cache's key prefix when none is set: one per ZIM name

    A cache key says which seeds a chunk holds, not how they were crawled, so two
    recipes sharing a prefix would also share any chunk they have in common,
    whatever their crawl settings ; and nothing in a key tells which recipe an
    object belongs to, so one recipe's cache could not be cleared alone. Keeping
    each name under its own prefix settles both.

    Falls back to the bare prefix without a name, which only happens when
    warc2zim is about to refuse the run for that very reason.
    """
    if not name:
        return CHUNK_CACHE_PREFIX
    # a single segment: a name must not nest under, let alone leave, the root
    if "/" in name:
        raise ArgumentTypeError(f"{name!r} holds a slash")
    return valid_chunk_cache_prefix(f"{CHUNK_CACHE_PREFIX}/{name}")


class ChunkCache:
    """Keeps completed chunks' WARCs in S3, so a later run resumes from them

    A chunk is stored only once its crawl has exited 0 and its partial captures
    have been repaired, so nothing in the bucket is ever an incomplete capture.

    Expiry is deliberately not implemented here: nothing a scraper run can do
    would clean up keys no later run will ever look for again. A bucket lifecycle
    expiration rule scoped to the key prefix is the right mechanism -- and it has
    to be a lifecycle rule rather than Wasabi compliance retention, which also
    makes objects immutable and so would break overwriting a re-crawled chunk.

    The prefix is configurable because retention is a per-corpus decision: a month
    suits a small wiki, while a corpus that takes weeks to crawl wants its chunks
    kept far longer, and a lifecycle rule tells them apart only by prefix. Such a
    rule should filter on the prefix *with* its trailing slash, or it would also
    match a sibling prefix that merely starts with the same characters.
    """

    def __init__(self, s3_url: str, prefix: str = CHUNK_CACHE_PREFIX):
        from kiwixstorage import KiwixStorage  # noqa: PLC0415

        self.prefix = prefix
        self.storage = KiwixStorage(s3_url)
        self.storage.check_credentials(list_buckets=True, failsafe=False)

    def object_key(self, cache_key: str) -> str:
        return f"{self.prefix}/{cache_key}.tar.gz"

    def fetch(self, cache_key: str, collection_dir: Path) -> bool:
        """Restore a cached chunk's `archive/` into collection_dir, if cached

        The payload holds the WARC dir under a fixed name, not under the
        collection it was crawled as: which chunk of a run a given set of seeds
        is depends on the run, while its contents do not.
        """
        key = self.object_key(cache_key)
        if not self.storage.has_object(key):
            return False
        dest_dir = collection_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        archive = dest_dir / "chunk.tar.gz"
        try:
            self.storage.download_file(key, archive)
            with tarfile.open(archive, "r:gz") as fh:
                fh.extractall(path=dest_dir, filter="data")
        except Exception as exc:
            # a cache that cannot be read is a slow crawl, not a failed one
            logger.warning(f"Could not restore chunk {cache_key}: {exc}")
            return False
        finally:
            archive.unlink(missing_ok=True)
        return True

    def store(self, cache_key: str, source_dir: Path) -> None:
        """Store a completed chunk's WARCs under its cache key"""
        archive = source_dir.parent / f"{cache_key}.tar.gz"
        try:
            with tarfile.open(archive, "w:gz") as fh:
                fh.add(source_dir, arcname="archive")
            self.storage.upload_file(archive, self.object_key(cache_key))
        except Exception as exc:
            # failing to cache costs the next run some time, nothing more
            logger.warning(f"Could not store chunk {cache_key}: {exc}")
        finally:
            archive.unlink(missing_ok=True)


def parse_seed_file(content: str) -> tuple[list[str], dict[str, str]]:
    """Read a seed file, returning its URLs and any per-seed versions

    Two forms are accepted, and may be mixed. One URL per line is the historical
    form. A line starting with `{` is read as JSON, `{"url": ..., "version": ...}`,
    where `version` is **opaque**: zimit never interprets it, and only folds it
    into the chunk cache key, so that a seed whose content changed invalidates the
    chunk holding it. For a wiki it is naturally a revision count ; for anything
    else it is whatever the producer of the seed file wants it to be.
    """
    seeds: list[str] = []
    versions: dict[str, str] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith("{"):
            seeds.append(line)
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            logger.warning(f"Ignoring unparsable seed file line: {line[:100]}")
            continue
        url = entry.get("url")
        if not url:
            logger.warning(f"Ignoring seed file entry without url: {line[:100]}")
            continue
        seeds.append(url)
        if entry.get("version") is not None:
            versions[url] = str(entry["version"])
    return seeds, versions


def chunk_cache_key(chunk: list[str], versions: dict[str, str]) -> str:
    """The value that decides whether a stored chunk may be reused

    Folds the chunk's membership and each seed's opaque version. Membership is
    taken in the chunk's own order, which `chunk_seeds()` keeps stable.

    Neither the crawler's version nor warc2zim's is folded in. A warc2zim upgrade
    must reuse chunks: WARCs are its input, so a conversion-side fix is applied
    by rebuilding over the same chunks instead of re-crawling. A crawler upgrade
    seldom changes captures enough to be worth re-crawling everything ; should
    one do, the cache is to be cleared by hand.

    Completeness is not folded in, because an incomplete chunk is never uploaded
    at all: a chunk is stored only once its crawl has exited 0 and its partial
    captures have been repaired. That matters -- neither membership nor versions
    change when a page merely outran its load budget, so a partial chunk that did
    reach the bucket would satisfy every later run and make the loss permanent.
    """
    digest = hashlib.sha256()
    for seed in chunk:
        digest.update(seed.encode("utf-8"))
        digest.update(b"@")
        digest.update(versions.get(seed, "").encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()[:32]


def seed_digest(seed: str) -> int:
    """A stable 64-bit digest of a seed URL

    `hash()` would not do: it is salted per process, so chunk boundaries would
    move between runs and no chunk could ever be recognised again.
    """
    return int.from_bytes(
        hashlib.blake2b(seed.encode("utf-8"), digest_size=8).digest(), "big"
    )


def chunk_seeds(seeds: list[str], chunk_size: int) -> list[list[str]]:
    """Split seeds into chunks of about `chunk_size`, on content-defined boundaries

    Returns a single chunk when chunking is disabled or there are no more seeds
    than one chunk would hold, so the caller can apply this unconditionally.

    A boundary falls where the seed's own digest says so, rather than every
    `chunk_size` seeds. Positional slices would renumber every later chunk when a
    single seed is added or removed, so no chunk would be recognisable from one
    run to the next ; with content-defined boundaries such an edit perturbs the
    one chunk around it and leaves the rest identical. That is what makes it
    possible to reuse a chunk across runs later on.

    Order is preserved, so the first seed stays in the first chunk -- which
    matters because it is also warc2zim's `--url`, and warc2zim aborts without a
    record for it.

    A chunk is never shorter than a quarter of the target nor longer than four
    times it: digests are random, so both tails would otherwise be unbounded.
    """
    if chunk_size <= 0 or len(seeds) <= chunk_size:
        return [list(seeds)]

    minimum = max(1, chunk_size // 4)
    maximum = chunk_size * 4
    # expected gap after `minimum` is 1/probability, so chunks average chunk_size
    threshold = (1 << 64) // max(1, chunk_size - minimum)

    chunks: list[list[str]] = []
    current: list[str] = []
    for seed in seeds:
        current.append(seed)
        if len(current) >= maximum or (
            len(current) >= minimum and seed_digest(seed) < threshold
        ):
            chunks.append(current)
            current = []
    if current:
        chunks.append(current)
    return chunks


def repair_partial_captures(
    *,
    crawler_args: list[str],
    temp_root_dir: Path,
    pages_dirs: list[Path],
    behaviors_enabled: bool,
    round_offset: int = 0,
) -> list[Path]:
    """Re-crawl the pages a crawl captured incompletely, returning their WARC dirs

    A repair re-crawls exactly the pages concerned, with `--depth 0` so it does
    not follow their links: what went wrong on a partial page is its
    subresources, not link discovery, and the neighbours were captured by the
    pass that found them. Re-crawling the whole crawl would be the wrong shape --
    most crawls of a slow site have at least one partial page, so that re-crawls
    nearly everything to fix one or two, and since the slowness belongs to the
    site each attempt surfaces a different set.

    Each round crawls into its own collection, for two reasons. The crawler
    *appends* to `pages.jsonl`, so a round that scanned the collection it just
    wrote into would keep seeing the partial row it had already repaired and burn
    every round on the same page. And it gives the next round exactly one pass to
    scan. These collection names deliberately do not match the `crawl-*` pattern
    `find_warc_dirs()` looks for, so the dirs are returned explicitly instead,
    and appended after the main crawl's: warc2zim keeps the first record it sees
    for a path, so the main pass stays authoritative for the page itself while
    the repair supplies what was missing from it.

    It does not need its own redis store, though it shares one with the crawl it
    is repairing. Two things combine to make that work. The page queue is keyed
    on crawlId, which the crawler derives from hostname and collection, so a
    repair round still loads a page the main pass already crawled. The set of
    URLs already written to a WARC is global to the redis store, so what the
    repair writes is exactly the delta: the page and the resources already
    captured are skipped, and only what the main pass missed is recorded.

    Verified by crawling one page, adding a resource to it, and re-crawling the
    same URL into another collection against the same redis: the second
    collection held that one new resource and nothing else.
    """
    repair_dirs: list[Path] = []

    for round_nb in range(1, MAX_REPAIR_ROUNDS + 1):
        partial: list[str] = []
        for pages_dir in pages_dirs:
            partial += find_partial_pages(
                pages_dir, behaviors_enabled=behaviors_enabled
            )
        partial = list(dict.fromkeys(partial))

        if not partial:
            if round_nb == 1:
                logger.info("No partially captured page to repair")
            return repair_dirs

        # offset by the chunk, so each chunk's rounds get collections of their own
        collection = f"{REPAIR_COLLECTION_PREFIX}{round_offset + round_nb}"
        logger.info("")
        logger.info("----------")
        logger.info(
            f"Repair round {round_nb}/{MAX_REPAIR_ROUNDS}: re-crawling "
            f"{len(partial)} partially captured page(s)"
        )

        collection_dir = temp_root_dir / collection
        collection_dir.mkdir(parents=True, exist_ok=True)
        seed_file = write_seed_file(partial, collection_dir)
        repair_args = strip_flag(crawler_args, "--seedFile")
        repair_args = strip_flag(repair_args, "--pageLimit")
        repair_args = strip_flag(repair_args, "--maxPageLimit")
        repair_args = replace_flag_value(repair_args, "--seedFile", str(seed_file))
        repair_args = replace_flag_value(repair_args, "--depth", "0")
        repair_args = replace_flag_value(repair_args, "--collection", collection)

        repair = run_crawler(repair_args)
        if repair.returncode != 0:
            # a failed repair leaves the crawl exactly as it was, which is a
            # usable ZIM with a few incomplete pages, so this is not fatal
            logger.warning(
                f"Repair round {round_nb} returned {repair.returncode} ; keeping "
                "the pages as they were captured"
            )
            return repair_dirs

        archive_dir = temp_root_dir / f"collections/{collection}/archive/"
        if archive_dir.exists():
            repair_dirs.append(archive_dir)

        # the next round looks at what this one produced, and only at that
        pages_dirs = [temp_root_dir / f"collections/{collection}/pages/"]

    logger.info(
        f"Stopping after {MAX_REPAIR_ROUNDS} repair round(s) ; any page still "
        "incomplete is kept as captured"
    )
    return repair_dirs


def behaviors_are_enabled(behaviors: str | None) -> bool:
    """Whether the crawler will run behaviors on each page

    `None` means the flag was not passed, so the crawler applies its own default
    (`autoplay,autofetch,autoscroll,siteSpecific`), which enables them.
    """
    if behaviors is None:
        return True
    return any(behavior.strip() for behavior in behaviors.split(","))


def partially_captured_url(line: str, *, source: str) -> str | None:
    """The URL of one `pages.jsonl` row, if that row is a partial capture"""
    if not line.strip():
        return None
    try:
        row = json.loads(line)
    except json.JSONDecodeError:
        logger.warning(f"Ignoring unparsable {source} line: {line[:100]}")
        return None
    # the first line is a header, carrying no url
    url = row.get("url")
    if not url:
        return None
    status = row.get("status")
    if status and int(status) >= HTTPStatus.BAD_REQUEST:
        return None
    if row.get("loadState") != LOAD_STATE_EXTRACTION_DONE:
        return None
    return str(url)


def find_partial_pages(pages_dir: Path, *, behaviors_enabled: bool) -> list[str]:
    """URLs of the pages this crawl captured incompletely

    When a page outruns its load budget the crawler skips its behaviors, records
    the page as crawled and exits 0, so neither the exit code nor the WARC says
    the capture was partial. What it does record is `loadState` in `pages.jsonl`,
    and a page whose behaviors were skipped -- or timed out -- stops at
    `EXTRACTION_DONE` instead of reaching `BEHAVIORS_DONE`.

    Selecting that one-value window rather than "anything below BEHAVIORS_DONE"
    is deliberate: a non-HTML page stops at `FULL_PAGE_LOADED` because the
    crawler skips all post-crawl actions for it, and a page that genuinely failed
    stops lower still and is the crawler's own retry business, not ours. Pages
    answering 4xx/5xx are excluded for the same reason -- the crawler does not
    run behaviors on them either, so they would be flagged forever.

    With behaviors disabled there is no such window and this is always empty.
    """
    if not behaviors_enabled:
        return []

    partial: list[str] = []
    # seed pages land in pages.jsonl, pages found by link extraction (depth > 0)
    # in extraPages.jsonl ; both can be partial
    for name in ("pages.jsonl", "extraPages.jsonl"):
        pages_file = pages_dir / name
        if not pages_file.exists():
            continue
        for line in pages_file.read_text().splitlines():
            url = partially_captured_url(line, source=name)
            if url:
                partial.append(url)

    # a page can appear in both files across rounds ; keep the first occurrence
    return list(dict.fromkeys(partial))


def write_seed_file(seeds: list[str], dest_dir: Path) -> Path:
    """Write the resolved seeds to a file, for the crawler's `--seedFile`

    The crawler is handed a file rather than one `--seeds` argument per seed
    because argv is bounded: `execve` limits argv plus the environment to
    `ARG_MAX`, 2 MiB on a typical Linux host, and a 25k-seed list of
    average-length URLs already accounts for about 1.8 MB of that. A larger seed
    list fails with `E2BIG` and nothing in the output explains why.

    The crawler splits this file on newlines and ignores empty entries, so a
    trailing newline is safe. Order is preserved: the caller relies on the first
    seed staying first, since it is also what warc2zim is given as `--url`.
    """
    seed_file = dest_dir / "seeds.txt"
    seed_file.write_text("".join(f"{seed}\n" for seed in seeds))
    return seed_file


def find_warc_dirs(root_dir: Path, collection: str | None) -> list[Path]:
    """Locate the directory(ies) holding WARC files produced by a crawl"""
    if collection:
        return [root_dir.joinpath(f"collections/{collection}/archive/")]

    warc_dirs = sorted(
        root_dir.rglob("collections/crawl-*/archive/"),
        key=lambda path: path.lstat().st_mtime,
    )
    if len(warc_dirs) == 0:
        raise RuntimeError(
            "Failed to find directory where WARC files have been created"
        )
    elif len(warc_dirs) > 1:
        logger.info(
            "Found many WARC files directories, combining pages from all of them"
        )
        for directory in warc_dirs:
            logger.info(f"- {directory}")
    return warc_dirs


def get_cleaned_url(url: str):
    parsed_url = urllib.parse.urlparse(url)

    # remove explicit port in URI for default-for-scheme as browsers does it
    if parsed_url.scheme == "https" and parsed_url.port == 443:  # noqa: PLR2004
        parsed_url = rebuild_uri(parsed_url, port="")
    if parsed_url.scheme == "http" and parsed_url.port == 80:  # noqa: PLR2004
        parsed_url = rebuild_uri(parsed_url, port="")

    return parsed_url.geturl()


def get_crawler_cmd_line(args):
    """Build the command line for Browsertrix crawler"""
    node_cmd = ["crawl"]
    for arg in [
        "title",
        "description",
        "workers",
        "crawlId",
        "waitUntil",
        "depth",
        "extraHops",
        "pageLimit",
        "maxPageLimit",
        "pageLoadTimeout",
        "scopeType",
        "scopeIncludeRx",
        "scopeExcludeRx",
        "collection",
        "allowHashUrls",
        "selectLinks",
        "clickSelector",
        "blockRules",
        "blockMessage",
        "blockAds",
        "adBlockMessage",
        "collection",
        "headless",
        "driver",
        "generateCDX",
        "combineWARC",
        "rolloverSize",
        "generateWACZ",
        "logging",
        "logLevel",
        "logContext",
        "logExcludeContext",
        "text",
        "mobileDevice",
        "userAgent",
        # userAgentSuffix (manipulated),
        "useSitemap",
        "sitemapFromDate",
        "sitemapToDate",
        "useRobots",
        # statsFilename (manipulated),
        "behaviors",
        "behaviorTimeout",
        "postLoadDelay",
        "pageExtraDelay",
        "dedupPolicy",
        "profile",
        "screenshot",
        "screencastPort",
        "screencastRedis",
        "warcInfo",
        "saveState",
        "saveStateInterval",
        "saveStateHistory",
        "sizeSoftLimit",
        "sizeHardLimit",
        "diskUtilization",
        "timeSoftLimit",
        "timeHardLimit",
        "healthCheckPort",
        "overwrite",
        "waitOnDone",
        "restartsOnError",
        "netIdleWait",
        "lang",
        "originOverride",
        "logErrorsToRedis",
        "writePagesToRedis",
        "maxPageRetries",
        "failOnFailedSeed",
        "failOnFailedLimit",
        "failOnInvalidStatus",
        "debugAccessBrowser",
        "warcPrefix",
        "serviceWorker",
        "proxyServer",
        "dryRun",
        "qaSource",
        "qaDebugImageDiff",
        "sshProxyPrivateKeyFile",
        "sshProxyKnownHostsFile",
        "customBehaviors",
        "config",
    ]:
        value = getattr(args, arg)
        if arg == "userAgent":
            # - strip leading whitespace which are not allowed on some websites
            # - strip trailing whitespace which are either not allowed if no suffix is
            # used, or duplicate with the automatically added one if a suffix is there
            # - value is None when userAgent is not passed
            if value:
                value = value.strip()
            if not value:
                # ignore empty userAgent arg and keep crawler default value if empty
                continue
        if value is None or (isinstance(value, bool) and value is False):
            continue
        node_cmd.append(
            "--"
            + (
                "sizeLimit"
                if arg in ["sizeSoftLimit", "sizeHardLimit"]
                else "timeLimit"
                if arg in ["timeSoftLimit", "timeHardLimit"]
                else arg
            )
        )
        if not isinstance(value, bool):
            node_cmd.append(str(value))

    return node_cmd


def sigint_handler(*args):  # noqa: ARG001
    logger.info("")
    logger.info("")
    logger.info("SIGINT/SIGTERM received, stopping zimit")
    logger.info("")
    logger.info("")
    sys.exit(EXIT_CODE_SIGINT_RECEIVED)


def zimit():
    sys.exit(run(sys.argv[1:]))


signal.signal(signal.SIGINT, sigint_handler)
signal.signal(signal.SIGTERM, sigint_handler)


if __name__ == "__main__":
    zimit()
