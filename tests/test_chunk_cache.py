from argparse import ArgumentTypeError

import pytest

from zimit.constants import CHUNK_CACHE_PREFIX
from zimit.zimit import (
    ChunkCache,
    chunk_cache_key,
    default_chunk_cache_prefix,
    parse_seed_file,
    seed_file_s3_key,
    valid_chunk_cache_prefix,
)

S3_URL = (
    "https://s3.us-west-1.wasabisys.com/"
    "?keyId=KEY&secretAccessKey=SECRET&bucketName=org-kiwix-zimit"
)


def test_plain_seed_file_is_still_read():
    seeds, versions = parse_seed_file(
        "https://example.com/a\nhttps://example.com/b\n\n"
    )

    assert seeds == ["https://example.com/a", "https://example.com/b"]
    assert versions == {}


def test_jsonl_seed_file_carries_opaque_versions():
    seeds, versions = parse_seed_file(
        '{"url": "https://example.com/a", "version": 17}\n'
        '{"url": "https://example.com/b", "version": "deadbeef"}\n'
        '{"url": "https://example.com/c"}\n'
    )

    assert seeds == [
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/c",
    ]
    # whatever the producer put there, kept verbatim as a string
    assert versions == {
        "https://example.com/a": "17",
        "https://example.com/b": "deadbeef",
    }


def test_both_forms_can_be_mixed_and_bad_json_is_survived():
    """A line that is not JSON is taken as a URL, as it always was ; only a
    malformed JSON line, or a JSON line with no url, is dropped"""
    seeds, versions = parse_seed_file(
        "https://example.com/a\n"
        '{"url": "https://example.com/b", "version": 2}\n'
        '{"url": "https://example.com/c", "version":\n'  # truncated JSON
        '{"version": 1}\n'  # no url
    )

    assert seeds == ["https://example.com/a", "https://example.com/b"]
    assert versions == {"https://example.com/b": "2"}


def test_cache_key_depends_on_membership_and_versions():
    chunk = ["https://example.com/a", "https://example.com/b"]
    base = chunk_cache_key(chunk, {})

    assert chunk_cache_key(chunk, {}) == base  # stable
    assert chunk_cache_key([*chunk, "https://example.com/c"], {}) != base
    assert chunk_cache_key(chunk, {chunk[0]: "2"}) != base  # page changed
    # a version on a seed that is not in this chunk changes nothing for it
    assert chunk_cache_key(chunk, {"https://example.com/z": "9"}) == base


def test_cache_key_distinguishes_a_moved_version():
    """Two seeds swapping versions must not collide"""
    chunk = ["https://example.com/a", "https://example.com/b"]

    assert chunk_cache_key(chunk, {chunk[0]: "1"}) != chunk_cache_key(
        chunk, {chunk[1]: "1"}
    )


@pytest.mark.parametrize(
    "seed_file_url,expected",
    [
        # path-style and virtual-hosted-style, both in the configured bucket
        (
            "https://s3.us-west-1.wasabisys.com/org-kiwix-zimit/seeds/scp.jsonl",
            "seeds/scp.jsonl",
        ),
        (
            "https://org-kiwix-zimit.s3.us-west-1.wasabisys.com/seeds/scp.jsonl",
            "seeds/scp.jsonl",
        ),
        # right endpoint, wrong bucket
        ("https://s3.us-west-1.wasabisys.com/other-bucket/seeds.jsonl", None),
        # a host we hold no credentials for, however much it looks the part
        ("https://evil.example.com/org-kiwix-zimit/seeds.jsonl", None),
        ("https://org-kiwix-zimit.evil.example.com/seeds.jsonl", None),
        # the bucket itself, with no key
        ("https://s3.us-west-1.wasabisys.com/org-kiwix-zimit/", None),
        ("https://example.com/seeds.jsonl", None),
    ],
)
def test_credentials_are_only_used_for_the_configured_endpoint_and_bucket(
    seed_file_url, expected
):
    assert seed_file_s3_key(seed_file_url, S3_URL) == expected


def test_no_bucket_configured_means_no_signing():
    assert (
        seed_file_s3_key(
            "https://s3.us-west-1.wasabisys.com/b/seeds.jsonl",
            "https://s3.us-west-1.wasabisys.com/?keyId=K&secretAccessKey=S",
        )
        is None
    )


@pytest.mark.parametrize(
    "value,expected",
    [
        ("zimit-chunk-cache", "zimit-chunk-cache"),
        ("/caches/gentoo/", "caches/gentoo"),  # slashes trimmed
        ("  spaced  ", "spaced"),
        ("ok_1.2-3", "ok_1.2-3"),
    ],
)
def test_usable_cache_prefixes(value, expected):
    assert valid_chunk_cache_prefix(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "/",
        "../etc",  # no `..` segment
        "caches//x",  # no empty segment
        "-leading-dash",  # each segment starts alphanumeric
        "caches/.hidden",
        "has space",
        "has$dollar",
    ],
)
def test_unusable_cache_prefixes(value):
    with pytest.raises(ArgumentTypeError):
        valid_chunk_cache_prefix(value)


def test_default_cache_prefix_is_per_zim_name():
    """So that one recipe's cache can be cleared, or kept longer, on its own"""
    assert default_chunk_cache_prefix("gentoo_en_all") == (
        "zimit-chunk-cache/gentoo_en_all"
    )
    assert default_chunk_cache_prefix("wiki.example_en_all") != (
        default_chunk_cache_prefix("wiki.example_fr_all")
    )
    # no name: warc2zim refuses the run anyway
    assert default_chunk_cache_prefix(None) == CHUNK_CACHE_PREFIX
    assert default_chunk_cache_prefix("") == CHUNK_CACHE_PREFIX


@pytest.mark.parametrize("name", ["a/b", "../other", ".hidden", "has space"])
def test_default_cache_prefix_refuses_a_name_that_would_escape_it(name):
    with pytest.raises(ArgumentTypeError):
        default_chunk_cache_prefix(name)


def test_object_key_sits_under_the_configured_prefix():
    """Retention is set per prefix, so the prefix has to reach the key

    A lifecycle rule filters on prefix and nothing else, which is how a corpus
    that is expensive to re-crawl keeps its chunks longer than the default.
    """
    cache = ChunkCache.__new__(ChunkCache)  # no bucket needed for this
    cache.prefix = "caches/gentoo"

    assert cache.object_key("abc123") == "caches/gentoo/abc123.tar.gz"

    cache.prefix = CHUNK_CACHE_PREFIX
    assert cache.object_key("abc123") == "zimit-chunk-cache/abc123.tar.gz"
