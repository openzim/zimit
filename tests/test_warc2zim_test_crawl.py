import io
import subprocess
from pathlib import Path

from warcio.warcwriter import WARCWriter

from zimit import zimit as zimit_module
from zimit.constants import EXIT_CODE_WARC2ZIM_TEST_CRAWL_FAILED
from zimit.zimit import run

TEST_DATA_DIR = Path(__file__).parent / "data"
COLLECTION = "test-collection"


def empty_warc_bytes() -> bytes:
    """A syntactically valid WARC with no response record, so warc2zim considers
    it unprocessable"""
    buffer = io.BytesIO()
    writer = WARCWriter(buffer, gzip=False)
    writer.write_record(
        writer.create_warcinfo_record(filename=None, info={"software": "test"})
    )
    return buffer.getvalue()


def make_fake_crawl(monkeypatch, warc_bytes_by_call: list[bytes]):
    """Replace the crawler subprocess call with a fake that drops a prepared WARC
    file into the collection directory the crawler would normally have created,
    one entry of warc_bytes_by_call per expected call (in order)."""
    calls: list[list[str]] = []

    def fake_run(args, check=False):  # noqa: ARG001, FBT002
        calls.append(args)
        cwd = Path(args[args.index("--cwd") + 1])
        # mimic the crawler, which defaults to a crawl-<timestamp> collection name
        collection = (
            args[args.index("--collection") + 1]
            if "--collection" in args
            else f"crawl-2026010100000{len(calls)}"
        )
        archive_dir = cwd / "collections" / collection / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        warc_bytes = warc_bytes_by_call[len(calls) - 1]
        (archive_dir / "data.warc").write_bytes(warc_bytes)
        return subprocess.CompletedProcess(args=args, returncode=0)

    monkeypatch.setattr(zimit_module.subprocess, "run", fake_run)
    return calls


def spy_on_warc2zim(monkeypatch) -> list[list[str]]:
    """Record the args of every warc2zim call, still running the real conversion"""
    warc2zim_calls: list[list[str]] = []
    real_warc2zim = zimit_module.warc2zim

    def spy(args):
        warc2zim_calls.append(list(args))
        return real_warc2zim(args)

    monkeypatch.setattr(zimit_module, "warc2zim", spy)
    return warc2zim_calls


def test_failing_test_crawl_blocks_full_crawl(tmp_path, monkeypatch):
    calls = make_fake_crawl(monkeypatch, [empty_warc_bytes()])

    zim_file = "test-crawl-failure.zim"
    result = run(
        [
            "--seeds",
            "https://example.com",
            "--collection",
            COLLECTION,
            "--output",
            str(tmp_path),
            "--zim-file",
            zim_file,
            "--name",
            "test-crawl-failure",
        ]
    )

    assert result == EXIT_CODE_WARC2ZIM_TEST_CRAWL_FAILED
    # the full crawl must never have been triggered
    assert len(calls) == 1
    assert not (tmp_path / zim_file).exists()


def test_successful_test_crawl_allows_full_crawl(tmp_path, monkeypatch):
    good_warc_bytes = (TEST_DATA_DIR / "example-response.warc").read_bytes()
    calls = make_fake_crawl(monkeypatch, [good_warc_bytes, good_warc_bytes])

    zim_file = "test-crawl-success.zim"
    result = run(
        [
            "--seeds",
            "https://example.com",
            "--collection",
            COLLECTION,
            "--output",
            str(tmp_path),
            "--zim-file",
            zim_file,
            "--name",
            "test-crawl-success",
        ]
    )

    assert result in (None, 0)
    # both the test crawl and the full crawl must have been triggered
    assert len(calls) == 2
    assert (tmp_path / zim_file).exists()


def test_test_crawl_warcs_are_not_converted_twice(tmp_path, monkeypatch):
    """Without --collection, full crawl WARCs are looked up with a recursive glob,
    which must not pick up the test crawl WARCs sitting in the same temp dir"""
    good_warc_bytes = (TEST_DATA_DIR / "example-response.warc").read_bytes()
    calls = make_fake_crawl(monkeypatch, [good_warc_bytes, good_warc_bytes])
    warc2zim_calls = spy_on_warc2zim(monkeypatch)

    zim_file = "no-collection.zim"
    result = run(
        [
            "--seeds",
            "https://example.com",
            "--output",
            str(tmp_path),
            "--zim-file",
            zim_file,
            "--name",
            "no-collection",
        ]
    )

    assert result in (None, 0)
    assert len(calls) == 2
    assert (tmp_path / zim_file).exists()

    # args check, test conversion, then final conversion
    assert len(warc2zim_calls) == 3
    final_inputs = [arg for arg in warc2zim_calls[-1] if "/collections/" in arg]
    assert len(final_inputs) == 1
    assert "warc2zim-test-crawl" not in final_inputs[0]


def test_test_crawl_uses_its_own_redis_db(tmp_path, monkeypatch):
    """The crawler tracks written URLs in a redis set which is not namespaced per
    crawl, so the test crawl must use its own redis DB, otherwise the full crawl
    writes no response record for any URL the test crawl already captured"""
    good_warc_bytes = (TEST_DATA_DIR / "example-response.warc").read_bytes()
    calls = make_fake_crawl(monkeypatch, [good_warc_bytes, good_warc_bytes])

    run(
        [
            "--seeds",
            "https://example.com",
            "--output",
            str(tmp_path),
            "--zim-file",
            "redis-db.zim",
            "--name",
            "redis-db",
        ]
    )

    assert len(calls) == 2
    test_crawl_args, full_crawl_args = calls

    assert test_crawl_args.count("--redisStoreUrl") == 1
    redis_url = test_crawl_args[test_crawl_args.index("--redisStoreUrl") + 1]
    assert redis_url == "redis://localhost:6379/1"

    # the full crawl keeps the crawler default, which is DB 0
    assert "--redisStoreUrl" not in full_crawl_args
