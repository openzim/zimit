import logging

from zimscraperlib.logging import getLogger

# codes mirroring browsertrix-crawler's own ExitCodes enum (SizeLimit/TimeLimit),
# kept equal to the crawler's actual values so comparisons against its returncode
# stay meaningful ; not to be confused with zimit's own codes below
EXIT_CODE_CRAWLER_SIZE_LIMIT_HIT = 14
EXIT_CODE_CRAWLER_TIME_LIMIT_HIT = 15

# code returned by warc2zim itself (not zimit) when called with no inputs, used to
# validate warc2zim arguments early ; not a zimit-owned code
NORMAL_WARC2ZIM_EXIT_CODE = 100

# zimit's own exit codes, kept in a dedicated 100+ range so they never collide with
# browsertrix-crawler's own exit codes (0-22) or with NORMAL_WARC2ZIM_EXIT_CODE above
EXIT_CODE_WARC2ZIM_CHECK_FAILED = 101
EXIT_CODE_SIGINT_RECEIVED = 102
EXIT_CODE_WARC2ZIM_TEST_CRAWL_FAILED = 103
EXIT_CODE_CHUNKED_COLLECTION_CONFLICT = 104
EXIT_CODE_HOMEPAGE_REDIRECT_LOOP = 105

# browsertrix-crawler's own LoadState enum (util/state.ts), kept equal to its values.
# A page that completes normally reaches BEHAVIORS_DONE ; one whose behaviors were
# skipped or timed out stops at EXTRACTION_DONE, and the crawler records it as crawled
# and exits 0 regardless, so this is the only signal that a capture was partial.
LOAD_STATE_EXTRACTION_DONE = 3
LOAD_STATE_BEHAVIORS_DONE = 4

# how many times a partially captured page is re-crawled before giving up on it
MAX_REPAIR_ROUNDS = 2

# collection name prefix for repair rounds. Deliberately not matching the `crawl-*`
# pattern find_warc_dirs() looks for, so a repair collection is never picked up by
# that lookup: its dirs are passed to warc2zim explicitly, and in order.
REPAIR_COLLECTION_PREFIX = "repair-"

# the crawler keeps the URLs it has already fetched and written in two redis sets
# (`s:fetchdupe` and `s:writedupe`), global to the store rather than scoped to one
# crawl, so they are dropped between chunks. There is no server to drop them from,
# though: the crawler spawns its own redis-server per crawl and kills it as it
# exits (`process.on("exit")` in its crawler.ts). What carries the sets into the
# next crawl is the dump redis writes while shutting down and reloads at startup,
# so that dump is what gets dropped. redis is spawned with no config file and its
# cwd set to Node's `os.tmpdir()`, hence its own default dump name, in TMPDIR (or
# TMP, or TEMP, in Node's order of preference) or else /tmp.
REDIS_DUMP_FILENAME = "dump.rdb"
REDIS_TMPDIR_VARS = ("TMPDIR", "TMP", "TEMP")

# the dump is only final once the server writing it is gone, which is a moment
# after the crawler that spawned it has exited, so it is waited for. `comm` is
# what identifies that process: redis rewrites its argv to "redis-server *:6379",
# leaving the name the kernel reports untouched.
REDIS_SERVER_COMM = "redis-server"
REDIS_SHUTDOWN_TIMEOUT = 30.0

# collection name prefix for the chunks of a chunked crawl. Unlike the repair
# prefix, this one *does* match the `crawl-*` pattern find_warc_dirs() looks for, so
# every chunk's WARCs are picked up by that lookup, in chunk order.
CHUNK_COLLECTION_PREFIX = "crawl-chunk-"

# default key prefix for cached chunks in the S3 bucket. Everything zimit writes
# lives under it, so a bucket lifecycle rule can expire the cache without touching
# anything else sharing the bucket. Overridable per crawl (--chunk-cache-prefix),
# because retention is a per-corpus decision: a month is plenty for a small wiki,
# while a corpus that takes weeks to crawl wants its chunks kept far longer.
CHUNK_CACHE_PREFIX = "zimit-chunk-cache"

# a prefix is one or more slash-separated segments, each starting with an
# alphanumeric. Anchored and segment-wise so that a prefix cannot be empty, start
# or end with a slash, or contain a `..` segment.
CHUNK_CACHE_PREFIX_RE = r"^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$"

# where the crawler's own version is read from, inside its image
CRAWLER_PACKAGE_JSON = "/app/package.json"

# how many seeds a chunk holds, on average. Small enough that losing one costs
# little, large enough that per-chunk overhead stays marginal: on a 1,000-page
# crawl, restarting the browser once per chunk was 1.2% of crawl time, and the ZIM
# is unaffected since warc2zim deduplicates by path. Nor are the WARCs much bigger:
# the chunks share one redis store, whose set of already-written URLs is global, so
# an asset several chunks reference is written by the first of them only.
DEFAULT_CHUNK_SIZE = 100

# zimit progress is reported on a fixed scale rather than as a page count: a
# chunked crawl only learns how many pages a chunk holds by crawling it, so page
# counts cannot add up to a total known in advance. The crawl is most of the
# workload, the conversion of its WARCs to a ZIM the rest.
PROGRESS_TOTAL = 100
CRAWL_SHARE = 0.9

REQUESTS_TIMEOUT = 10

logger = getLogger(name="zimit", level=logging.INFO)
