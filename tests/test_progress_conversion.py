import json

import pytest

from zimit.zimit import ProgressFileWatcher, crawl_conv, warc2zim_conv


@pytest.mark.parametrize(
    "data,kwargs,expected",
    [
        pytest.param(
            {"crawled": 0, "total": 0, "failed": 0},
            {},
            {"done": 0, "total": 100},
            id="crawl_not_started",
        ),
        pytest.param(
            {"crawled": 0, "total": 10, "failed": 0},
            {},
            {"done": 0, "total": 100},
            id="crawl_start",
        ),
        pytest.param(
            {"crawled": 5, "total": 10, "failed": 0},
            {},
            {"done": 45, "total": 100},
            id="crawl_middle",
        ),
        pytest.param(
            {"crawled": 10, "total": 10, "failed": 0},
            {},
            {"done": 90, "total": 100},
            id="crawl_end",
        ),
        pytest.param(
            # a page the crawler gave up on is as settled as one it captured
            {"crawled": 5, "total": 10, "failed": 5},
            {},
            {"done": 90, "total": 100},
            id="crawl_end_with_failures",
        ),
        pytest.param(
            {"crawled": 5, "total": 10},
            {},
            {"done": 45, "total": 100},
            id="crawl_without_failed_key",
        ),
        pytest.param(
            # the crawler's counts are about the chunk it is crawling, so the first
            # chunk of four spans the first quarter of the crawl's 90%
            {"crawled": 10, "total": 10, "failed": 0},
            {"chunks_done": 0, "chunks_total": 4},
            {"done": 22, "total": 100},
            id="chunked_first_chunk_end",
        ),
        pytest.param(
            {"crawled": 0, "total": 10, "failed": 0},
            {"chunks_done": 1, "chunks_total": 4},
            {"done": 22, "total": 100},
            id="chunked_second_chunk_start",
        ),
        pytest.param(
            {"crawled": 5, "total": 10, "failed": 0},
            {"chunks_done": 1, "chunks_total": 4},
            {"done": 34, "total": 100},
            id="chunked_second_chunk_middle",
        ),
        pytest.param(
            {"crawled": 10, "total": 10, "failed": 0},
            {"chunks_done": 3, "chunks_total": 4},
            {"done": 90, "total": 100},
            id="chunked_last_chunk_end",
        ),
        pytest.param(
            # a repair round crawls a handful of pages and reports them as a crawl
            # of its own, which must not carry the whole crawl to its end
            {"crawled": 2, "total": 2, "failed": 0},
            {"chunks_done": 1, "chunks_total": 4},
            {"done": 45, "total": 100},
            id="chunked_repair_round",
        ),
    ],
)
def test_crawl_conv(data, kwargs, expected):
    assert crawl_conv(data, **kwargs) == expected


@pytest.mark.parametrize(
    "data,expected",
    [
        pytest.param(
            {"processed": 0, "total": 100},
            {"done": 90, "total": 100},
            id="warc2zim_start",
        ),
        pytest.param(
            {"processed": 50, "total": 100},
            {"done": 95, "total": 100},
            id="warc2zim_middle",
        ),
        pytest.param(
            {"processed": 100, "total": 100},
            {"done": 100, "total": 100},
            id="warc2zim_end",
        ),
        pytest.param(
            {"processed": 0, "total": 0},
            {"done": 90, "total": 100},
            id="warc2zim_nothing_to_process",
        ),
    ],
)
def test_warc2zim_conv(data, expected):
    assert warc2zim_conv(data) == expected


def test_warc2zim_conv_rejects_legacy_key():
    """warc2zim renamed its progress key from `written` to `processed`

    The watcher silently ignores conversion errors, so a renamed key would
    otherwise go unnoticed until integration tests catch stale zimit progress.
    """
    with pytest.raises(KeyError):
        warc2zim_conv({"written": 100, "total": 100})


@pytest.fixture
def watcher(tmp_path):
    return ProgressFileWatcher(
        crawl_stats_path=tmp_path / "crawl.json",
        warc2zim_stats_path=tmp_path / "warc2zim.json",
        zimit_stats_path=tmp_path / "stats.json",
    )


def test_write_progress_never_goes_backwards(watcher):
    watcher.write_progress({"done": 45, "total": 100})
    watcher.write_progress({"done": 10, "total": 100})

    assert json.loads(watcher.zimit_stats_path.read_bytes()) == {
        "done": 45,
        "total": 100,
    }


def test_chunk_completed_moves_progress(watcher):
    """A chunk restored from the cache runs no crawler, hence writes no stats"""
    watcher.set_chunks_total(3)
    watcher.chunk_completed()

    assert json.loads(watcher.zimit_stats_path.read_bytes()) == {
        "done": 30,
        "total": 100,
    }

    watcher.chunk_completed()
    watcher.chunk_completed()

    assert json.loads(watcher.zimit_stats_path.read_bytes()) == {
        "done": 90,
        "total": 100,
    }
