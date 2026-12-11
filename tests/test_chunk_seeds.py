import hashlib
import subprocess
from pathlib import Path

import pytest

from zimit import zimit as app
from zimit.constants import (
    DEFAULT_CHUNK_SIZE,
    REDIS_DUMP_FILENAME,
    REDIS_TMPDIR_VARS,
)
from zimit.zimit import (
    chunk_seeds,
    clear_crawler_dedup_state,
    crawler_redis_dump,
    redis_server_is_running,
    seed_digest,
)


def record_warnings(monkeypatch) -> list[str]:
    """The warnings logged from here on ; the logger does not propagate to caplog"""
    warnings: list[str] = []

    class Recorder:
        def warning(self, message: str):
            warnings.append(message)

        def info(self, message: str):
            pass

    monkeypatch.setattr(app, "logger", Recorder())
    return warnings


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


def test_dedup_state_is_cleared_by_removing_the_redis_dump(monkeypatch, tmp_path):
    """Each chunk must capture everything its pages reference

    The crawler's "already fetched" and "already written" sets are global to its
    redis store, not scoped to one crawl, so without this a chunk holds only what
    earlier chunks had not already written -- and a chunk restored on its own, from
    a cache, would be missing it with nothing to say so.

    The crawler kills the redis-server it spawned as it exits, so the sets only
    reach the next chunk through the dump redis writes on its way out.
    """
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(app, "redis_server_is_running", lambda: False)
    dump = tmp_path / REDIS_DUMP_FILENAME
    dump.write_bytes(b"REDIS0011")

    clear_crawler_dedup_state()

    assert not dump.exists()


def test_dedup_state_waits_for_redis_to_be_gone(monkeypatch, tmp_path):
    """A dump removed while redis is still shutting down is written again

    redis writes it on its way out, which is a moment after the crawler that
    spawned it has exited -- which is all zimit gets to observe.
    """
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    dump = tmp_path / REDIS_DUMP_FILENAME
    checks = [True, True, False]  # still shutting down, then gone

    monkeypatch.setattr(
        app, "redis_server_is_running", lambda: checks.pop(0) if checks else False
    )
    # the dump redis writes as it stops: a clear which did not wait for it would
    # have removed the previous one and left this one behind
    monkeypatch.setattr(app.time, "sleep", lambda _: dump.write_bytes(b"REDIS0011"))

    clear_crawler_dedup_state()

    assert not checks
    assert not dump.exists()


def test_dedup_state_is_left_alone_if_redis_does_not_stop(monkeypatch, tmp_path):
    """Removing the dump under a running redis would achieve nothing"""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(app, "redis_server_is_running", lambda: True)
    monkeypatch.setattr(app.time, "sleep", lambda _: None)
    warnings = record_warnings(monkeypatch)
    dump = tmp_path / REDIS_DUMP_FILENAME
    dump.write_bytes(b"REDIS0011")

    clear_crawler_dedup_state(timeout=0.3)

    assert dump.exists()
    assert any("still running" in warning for warning in warnings)


def test_a_missing_dump_is_not_fatal(monkeypatch, tmp_path):
    """A crawl whose redis left no dump leaves nothing to drop, and no warning"""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(app, "redis_server_is_running", lambda: False)

    clear_crawler_dedup_state()  # must not raise


def test_an_unremovable_dump_is_not_fatal(monkeypatch, tmp_path):
    """Interdependent chunks are worse than ideal, a failed crawl is worse still"""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(app, "redis_server_is_running", lambda: False)
    warnings = record_warnings(monkeypatch)

    def refusing_unlink(_, **__):
        raise OSError("read-only file system")

    monkeypatch.setattr(Path, "unlink", refusing_unlink)

    clear_crawler_dedup_state()  # must not raise

    assert any("Could not remove" in warning for warning in warnings)


@pytest.mark.parametrize(
    "env,expected",
    [
        pytest.param({"TMPDIR": "/a"}, "/a/dump.rdb", id="tmpdir"),
        pytest.param({"TMP": "/b"}, "/b/dump.rdb", id="tmp"),
        pytest.param({"TEMP": "/c"}, "/c/dump.rdb", id="temp"),
        pytest.param({"TMPDIR": "/a/"}, "/a/dump.rdb", id="trailing_slash"),
        pytest.param(
            {"TMPDIR": "/a", "TMP": "/b"}, "/a/dump.rdb", id="nodes_own_order"
        ),
        pytest.param({}, "/tmp/dump.rdb", id="default"),  # noqa: S108
    ],
)
def test_crawler_redis_dump_follows_node_tmpdir(monkeypatch, env, expected):
    """Where the crawler spawns redis, hence where redis leaves its dump"""
    for variable in REDIS_TMPDIR_VARS:
        monkeypatch.delenv(variable, raising=False)
    for variable, value in env.items():
        monkeypatch.setenv(variable, value)

    assert crawler_redis_dump() == Path(expected)


def test_redis_server_is_running_reads_the_kernel_process_name(tmp_path):
    """redis rewrites its argv, so `comm` is what still says `redis-server`"""
    for pid, comm in ((1, "python3"), (42, "redis-server"), (43, "chrome")):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "comm").write_text(f"{comm}\n")
    # a process which went away between the listing and the read
    (tmp_path / "44").mkdir()
    # and something which is not a process at all
    (tmp_path / "self").mkdir()

    assert redis_server_is_running(proc=tmp_path)

    (tmp_path / "42" / "comm").write_text("redis-sentinel\n")

    assert not redis_server_is_running(proc=tmp_path)


def test_crawler_is_not_started_while_a_redis_still_holds_the_port(monkeypatch):
    """The crawler only tries to start redis once, so the port must be free

    `launchRedis()` is called a single time from `bootstrap()`, while
    `initRedisWaitForSuccess()` retries connecting forever. A crawl launched
    while the previous one's redis still holds 6379 fails to bind and then waits
    for a server that never arrives.
    """
    checks = [True, True, False]
    monkeypatch.setattr(
        app, "redis_server_is_running", lambda: checks.pop(0) if checks else False
    )
    monkeypatch.setattr(app.time, "sleep", lambda _: None)
    ran = []

    def fake_run(args, **_):
        # by the time the crawler starts, nothing may hold the port
        assert not app.redis_server_is_running()
        ran.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = app.run_crawler(["crawl", "--collection", "x"])

    assert result.returncode == 0
    assert ran == [["crawl", "--collection", "x"]]
    assert checks == []  # it waited through both busy checks


def test_crawler_is_started_anyway_if_redis_never_stops(monkeypatch):
    """A crawl that connects to someone else's redis beats not crawling at all"""
    monkeypatch.setattr(app, "wait_for_crawler_redis_to_stop", lambda: False)
    ran = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **_: (ran.append(args), subprocess.CompletedProcess(args, 0))[1],
    )

    assert app.run_crawler(["crawl"]).returncode == 0
    assert ran == [["crawl"]]


def test_wait_for_crawler_redis_to_stop_reports_whether_it_stopped(monkeypatch):
    monkeypatch.setattr(app.time, "sleep", lambda _: None)

    monkeypatch.setattr(app, "redis_server_is_running", lambda: False)
    assert app.wait_for_crawler_redis_to_stop() is True

    monkeypatch.setattr(app, "redis_server_is_running", lambda: True)
    assert app.wait_for_crawler_redis_to_stop(timeout=0.01) is False
