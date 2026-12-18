import json
import subprocess

import pytest

from zimit.constants import MAX_REPAIR_ROUNDS
from zimit.zimit import (
    behaviors_are_enabled,
    find_partial_pages,
    get_crawler_cmd_line,
    repair_partial_captures,
    replace_flag_value,
    strip_flag,
)

HEADER = {"format": "json-pages-1.0", "id": "pages", "title": "Pages"}


def write_pages(pages_dir, rows, name="pages.jsonl"):
    pages_dir.mkdir(parents=True, exist_ok=True)
    (pages_dir / name).write_text(
        "".join(f"{json.dumps(row)}\n" for row in [HEADER, *rows])
    )


@pytest.mark.parametrize(
    "behaviors,expected",
    [
        (None, True),  # flag not passed: the crawler enables them by default
        ("autoplay,autofetch,autoscroll,siteSpecific", True),
        ("autoscroll", True),
        ("", False),
        (" ", False),
        (",", False),
    ],
)
def test_behaviors_are_enabled(behaviors, expected):
    assert behaviors_are_enabled(behaviors) is expected


def test_only_extraction_done_counts_as_partial(tmp_path):
    """The window is exactly EXTRACTION_DONE: behaviors skipped or timed out

    Lower values mean something else entirely -- a non-HTML page stops at
    FULL_PAGE_LOADED (2) because the crawler skips its post-crawl actions, and a
    page that failed stops at 0/1 and is the crawler's own retry business.
    """
    write_pages(
        tmp_path / "pages",
        [
            {"url": "https://example.com/done", "loadState": 4},
            {"url": "https://example.com/partial", "loadState": 3},
            {"url": "https://example.com/a.pdf", "loadState": 2},
            {"url": "https://example.com/slow", "loadState": 1},
            {"url": "https://example.com/failed", "loadState": 0},
        ],
    )

    assert find_partial_pages(tmp_path / "pages", behaviors_enabled=True) == [
        "https://example.com/partial"
    ]


def test_error_pages_are_not_repaired(tmp_path):
    """The crawler does not run behaviors on 4xx/5xx either, so they would never
    reach BEHAVIORS_DONE and would be repaired on every round forever"""
    write_pages(
        tmp_path / "pages",
        [
            {"url": "https://example.com/gone", "loadState": 3, "status": 404},
            {"url": "https://example.com/boom", "loadState": 3, "status": 500},
            {"url": "https://example.com/ok", "loadState": 3, "status": 200},
        ],
    )

    assert find_partial_pages(tmp_path / "pages", behaviors_enabled=True) == [
        "https://example.com/ok"
    ]


def test_extra_pages_are_scanned_too(tmp_path):
    """Seed pages land in pages.jsonl, deeper ones in extraPages.jsonl"""
    pages_dir = tmp_path / "pages"
    write_pages(pages_dir, [{"url": "https://example.com/seed", "loadState": 3}])
    write_pages(
        pages_dir,
        [{"url": "https://example.com/deep", "loadState": 3, "depth": 2}],
        name="extraPages.jsonl",
    )

    assert find_partial_pages(pages_dir, behaviors_enabled=True) == [
        "https://example.com/seed",
        "https://example.com/deep",
    ]


def test_duplicates_are_collapsed(tmp_path):
    write_pages(
        tmp_path / "pages",
        [
            {"url": "https://example.com/p", "loadState": 3},
            {"url": "https://example.com/p", "loadState": 3},
        ],
    )

    assert find_partial_pages(tmp_path / "pages", behaviors_enabled=True) == [
        "https://example.com/p"
    ]


def test_nothing_is_partial_when_behaviors_are_disabled(tmp_path):
    """With behaviors off, no page ever reaches BEHAVIORS_DONE, so the signal
    carries no information"""
    write_pages(tmp_path / "pages", [{"url": "https://example.com/p", "loadState": 3}])

    assert find_partial_pages(tmp_path / "pages", behaviors_enabled=False) == []


def test_unparsable_and_missing_input_is_survived(tmp_path):
    pages_dir = tmp_path / "pages"
    pages_dir.mkdir()
    (pages_dir / "pages.jsonl").write_text(
        'not json\n\n{"url": "https://example.com/p", "loadState": 3}\n'
    )

    assert find_partial_pages(pages_dir, behaviors_enabled=True) == [
        "https://example.com/p"
    ]
    assert find_partial_pages(tmp_path / "absent", behaviors_enabled=True) == []


class FakeRun:
    """Capture crawler invocations, and pretend each repair fixed its pages"""

    def __init__(self, tmp_path, *, returncode=0):
        self.tmp_path = tmp_path
        self.returncode = returncode
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs):  # noqa: ARG002
        self.calls.append(args)
        collection = args[args.index("--collection") + 1]
        (self.tmp_path / f"collections/{collection}/archive/").mkdir(parents=True)
        write_pages(
            self.tmp_path / f"collections/{collection}/pages",
            [{"url": "https://example.com/partial", "loadState": 4}],
        )
        return subprocess.CompletedProcess(args, self.returncode)


BASE_ARGS = [
    "crawl",
    "--collection",
    "crawl-1",
    "--seedFile",
    "/tmp/seeds.txt",  # noqa: S108
    "--depth",
    "10",
    "--pageLimit",
    "500",
    "--cwd",
    "/tmp/crawl",  # noqa: S108
]


class _CrawlerArgs:
    """The options the crawler command line reads, everything else unset"""

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)

    def __getattr__(self, name):
        return None


def test_a_user_collection_reaches_the_crawler_once():
    """The repair round replaces the collection by replacing the flag's value

    That only works with one ``--collection``: a second copy keeps the value the
    user passed, and the crawler honours the last one, so the repair would write
    into the main crawl's collection and its own archive would never be found.
    """
    args = get_crawler_cmd_line(_CrawlerArgs(collection="mycoll"))

    assert args.count("--collection") == 1
    assert args[args.index("--collection") + 1] == "mycoll"

    repair = replace_flag_value(
        strip_flag(args, "--seedFile"), "--collection", "repair-1"
    )
    assert repair.count("--collection") == 1
    assert repair[repair.index("--collection") + 1] == "repair-1"
    assert "mycoll" not in repair


def test_repair_recrawls_only_the_partial_pages(tmp_path, monkeypatch):
    write_pages(
        tmp_path / "collections/crawl-1/pages",
        [
            {"url": "https://example.com/partial", "loadState": 3},
            {"url": "https://example.com/fine", "loadState": 4},
        ],
    )
    fake = FakeRun(tmp_path)
    monkeypatch.setattr(subprocess, "run", fake)

    dirs = repair_partial_captures(
        crawler_args=BASE_ARGS,
        temp_root_dir=tmp_path,
        pages_dirs=[tmp_path / "collections/crawl-1/pages"],
        behaviors_enabled=True,
    )

    assert len(fake.calls) == 1
    args = fake.calls[0]
    # exactly the partial page, and no link following
    seed_file = args[args.index("--seedFile") + 1]
    assert open(seed_file).read().splitlines() == ["https://example.com/partial"]
    assert args[args.index("--depth") + 1] == "0"
    # a page budget from the main crawl must not truncate the repair
    assert "--pageLimit" not in args
    # its own collection, so the next round has exactly one pass to look at
    assert args[args.index("--collection") + 1] == "repair-1"
    # and no redis store of its own: the page queue is keyed on crawlId, which
    # the collection name already changes, while the global set of URLs already
    # written to a WARC is what keeps the repair to writing only the delta
    assert "--redisStoreUrl" not in args
    # and its WARCs are handed back, to be converted after the main crawl's
    assert dirs == [tmp_path / "collections/repair-1/archive/"]


def test_no_crawl_when_nothing_is_partial(tmp_path, monkeypatch):
    write_pages(
        tmp_path / "collections/crawl-1/pages",
        [{"url": "https://example.com/fine", "loadState": 4}],
    )
    fake = FakeRun(tmp_path)
    monkeypatch.setattr(subprocess, "run", fake)

    assert (
        repair_partial_captures(
            crawler_args=BASE_ARGS,
            temp_root_dir=tmp_path,
            pages_dirs=[tmp_path / "collections/crawl-1/pages"],
            behaviors_enabled=True,
        )
        == []
    )
    assert fake.calls == []


def test_rounds_are_bounded_and_each_scans_only_the_previous_pass(
    tmp_path, monkeypatch
):
    """A page that stays partial must not loop forever

    This also pins why each round gets its own collection: the crawler appends to
    pages.jsonl, so a round scanning the collection it just wrote into would keep
    seeing the row it had already repaired.
    """

    class NeverFixed(FakeRun):
        def __call__(self, args, **kwargs):  # noqa: ARG002
            collection = args[args.index("--collection") + 1]
            (self.tmp_path / f"collections/{collection}/archive/").mkdir(parents=True)
            write_pages(
                self.tmp_path / f"collections/{collection}/pages",
                [{"url": "https://example.com/partial", "loadState": 3}],
            )
            self.calls.append(args)
            return subprocess.CompletedProcess(args, 0)

    write_pages(
        tmp_path / "collections/crawl-1/pages",
        [{"url": "https://example.com/partial", "loadState": 3}],
    )
    fake = NeverFixed(tmp_path)
    monkeypatch.setattr(subprocess, "run", fake)

    dirs = repair_partial_captures(
        crawler_args=BASE_ARGS,
        temp_root_dir=tmp_path,
        pages_dirs=[tmp_path / "collections/crawl-1/pages"],
        behaviors_enabled=True,
    )

    assert len(fake.calls) == MAX_REPAIR_ROUNDS
    assert len(dirs) == MAX_REPAIR_ROUNDS
    assert [args[args.index("--collection") + 1] for args in fake.calls] == [
        "repair-1",
        "repair-2",
    ]


def test_a_failed_repair_is_not_fatal(tmp_path, monkeypatch):
    """The crawl is still usable, with a few incomplete pages"""
    write_pages(
        tmp_path / "collections/crawl-1/pages",
        [{"url": "https://example.com/partial", "loadState": 3}],
    )
    fake = FakeRun(tmp_path, returncode=1)
    monkeypatch.setattr(subprocess, "run", fake)

    assert (
        repair_partial_captures(
            crawler_args=BASE_ARGS,
            temp_root_dir=tmp_path,
            pages_dirs=[tmp_path / "collections/crawl-1/pages"],
            behaviors_enabled=True,
        )
        == []
    )


def test_rounds_of_different_chunks_get_their_own_collections(tmp_path, monkeypatch):
    """Two chunks must not repair into the same collection

    A repair collection is scanned by the next round, so sharing one between
    chunks would have a chunk's round read another chunk's rows.
    """
    write_pages(
        tmp_path / "collections/crawl-chunk-00001/pages",
        [{"url": "https://example.com/partial", "loadState": 3}],
    )
    fake = FakeRun(tmp_path)
    monkeypatch.setattr(subprocess, "run", fake)

    repair_partial_captures(
        crawler_args=BASE_ARGS,
        temp_root_dir=tmp_path,
        pages_dirs=[tmp_path / "collections/crawl-chunk-00001/pages"],
        behaviors_enabled=True,
        round_offset=2 * MAX_REPAIR_ROUNDS,
    )

    assert [args[args.index("--collection") + 1] for args in fake.calls] == ["repair-5"]
