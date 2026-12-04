import hashlib
import shutil
import subprocess

from zimit.constants import CRAWLER_REDIS_URL, DEFAULT_CHUNK_SIZE
from zimit.zimit import chunk_seeds, clear_crawler_dedup_state, seed_digest


def seeds(count, prefix="https://example.com/page-"):
    return [f"{prefix}{i}" for i in range(count)]


def test_digest_is_stable_across_processes():
    """`hash()` is salted per process, which would move boundaries between runs"""
    url = "https://example.com/page-0"
    expected = int.from_bytes(
        hashlib.blake2b(url.encode("utf-8"), digest_size=8).digest(), "big"
    )

    assert seed_digest(url) == expected


def test_every_seed_is_kept_in_order():
    original = seeds(5_000)

    chunks = chunk_seeds(original, DEFAULT_CHUNK_SIZE)

    assert [seed for chunk in chunks for seed in chunk] == original


def test_the_first_seed_stays_in_the_first_chunk():
    """It is also warc2zim's --url, and warc2zim aborts without a record for it"""
    original = seeds(5_000)

    chunks = chunk_seeds(original, DEFAULT_CHUNK_SIZE)

    assert chunks[0][0] == original[0]


def test_chunk_sizes_stay_within_their_bounds():
    chunks = chunk_seeds(seeds(25_513), 100)

    assert all(25 <= len(chunk) <= 400 for chunk in chunks[:-1])
    mean = sum(len(chunk) for chunk in chunks) / len(chunks)
    assert 70 < mean < 140  # averages the target, digests being random


def test_not_chunked_when_disabled_or_small_enough():
    assert chunk_seeds(seeds(5_000), 0) == [seeds(5_000)]
    assert chunk_seeds(seeds(5_000), -1) == [seeds(5_000)]
    assert chunk_seeds(seeds(10), 100) == [seeds(10)]
    assert chunk_seeds(seeds(100), 100) == [seeds(100)]


def test_inserting_a_seed_perturbs_one_chunk_not_all_of_them():
    """The reason boundaries are content-defined rather than positional

    With positional slices, inserting one seed renumbers every later chunk, so no
    chunk is recognisable from one run to the next and nothing can be reused.
    """
    before = seeds(5_000)
    after = [*before[:2_000], "https://example.com/brand-new", *before[2_000:]]

    chunks_before = [tuple(chunk) for chunk in chunk_seeds(before, DEFAULT_CHUNK_SIZE)]
    chunks_after = [tuple(chunk) for chunk in chunk_seeds(after, DEFAULT_CHUNK_SIZE)]

    unchanged = set(chunks_before) & set(chunks_after)
    # all but the one chunk the new seed landed in survive untouched
    assert len(unchanged) >= len(chunks_before) - 1

    # for contrast, positional slicing would keep only the chunks before the edit
    size = DEFAULT_CHUNK_SIZE
    positional_before = {
        tuple(before[i : i + size]) for i in range(0, len(before), size)
    }
    positional_after = {tuple(after[i : i + size]) for i in range(0, len(after), size)}
    assert len(positional_before & positional_after) < len(unchanged)


def test_a_single_seed():
    assert chunk_seeds(["https://example.com/"], 100) == [["https://example.com/"]]


def test_dedup_state_is_cleared_with_the_crawler_own_keys(monkeypatch):
    """Each chunk must capture everything its pages reference

    The crawler's "already fetched" and "already written" sets are global to its
    redis store, not scoped to one crawl, so without this a chunk holds only what
    earlier chunks had not already written -- and a chunk restored on its own, from
    a cache, would be missing it with nothing to say so.
    """
    calls = []
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/redis-cli")

    def fake_run(args, **_):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    clear_crawler_dedup_state()

    assert calls == [
        [
            "/usr/bin/redis-cli",
            "-u",
            CRAWLER_REDIS_URL,
            "del",
            "s:writedupe",
            "s:fetchdupe",
        ]
    ]


def test_a_missing_redis_cli_is_not_fatal(monkeypatch):
    """Interdependent chunks are worse than ideal, a failed crawl is worse still"""
    monkeypatch.setattr(shutil, "which", lambda _: None)

    clear_crawler_dedup_state()  # must not raise


def test_a_failing_redis_cli_is_not_fatal(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/redis-cli")

    def failing_run(args, **_):
        return subprocess.CompletedProcess(args, 1, stderr=b"no Redis")

    monkeypatch.setattr(subprocess, "run", failing_run)

    clear_crawler_dedup_state()  # must not raise
