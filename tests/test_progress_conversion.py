import pytest

from zimit.zimit import crawl_conv, warc2zim_conv


@pytest.mark.parametrize(
    "data,expected",
    [
        pytest.param(
            {"crawled": 0, "total": 9},
            {"done": 0, "total": 10},
            id="crawl_start",
        ),
        pytest.param(
            {"crawled": 9, "total": 9},
            {"done": 9, "total": 10},
            id="crawl_end",
        ),
    ],
)
def test_crawl_conv(data, expected):
    assert crawl_conv(data) == expected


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
