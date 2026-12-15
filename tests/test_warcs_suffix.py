import shutil
import tarfile
from pathlib import Path

import pytest

from zimit import zimit as zimit_module
from zimit.zimit import run

TEST_DATA_DIR = Path(__file__).parent / "data"


def test_warcs_accepts_dotted_warc_filename(tmp_path):
    warc_path = tmp_path / "example.com.warc"
    shutil.copyfile(TEST_DATA_DIR / "example-response.warc", warc_path)

    zim_file = "dotted-warc.zim"
    result = run(
        [
            "--seeds",
            "https://example.com",
            "--warcs",
            str(warc_path),
            "--output",
            str(tmp_path),
            "--zim-file",
            zim_file,
            "--name",
            "dotted-warc",
        ]
    )

    assert result in (None, 0)
    assert (tmp_path / zim_file).exists()


def test_warcs_accepts_dotted_warc_gz_filename(tmp_path):
    warc_path = tmp_path / "example.com.2026-12.warc.gz"
    shutil.copyfile(TEST_DATA_DIR / "example-response.warc", warc_path)

    zim_file = "dotted-warc-gz.zim"
    result = run(
        [
            "--seeds",
            "https://example.com",
            "--warcs",
            str(warc_path),
            "--output",
            str(tmp_path),
            "--zim-file",
            zim_file,
            "--name",
            "dotted-warc-gz",
        ]
    )

    assert result in (None, 0)
    assert (tmp_path / zim_file).exists()


def test_warcs_accepts_dotted_tar_gz_archive(tmp_path):
    tar_path = tmp_path / "crawl.2026-12.tar.gz"
    with tarfile.open(tar_path, "w:gz") as fh:
        fh.add(TEST_DATA_DIR / "example-response.warc", arcname="example-response.warc")

    zim_file = "dotted-tar-gz.zim"
    result = run(
        [
            "--seeds",
            "https://example.com",
            "--warcs",
            str(tar_path),
            "--output",
            str(tmp_path),
            "--zim-file",
            zim_file,
            "--name",
            "dotted-tar-gz",
        ]
    )

    assert result in (None, 0)
    assert (tmp_path / zim_file).exists()


def test_warcs_accepts_dotted_url_with_query_and_uppercase(tmp_path, monkeypatch):
    def fake_download(_url: str, dest: Path) -> None:
        shutil.copyfile(TEST_DATA_DIR / "example-response.warc", dest)

    monkeypatch.setattr(zimit_module, "download_file", fake_download)

    zim_file = "dotted-url.zim"
    result = run(
        [
            "--seeds",
            "https://example.com",
            "--warcs",
            "https://example.org/dumps/site.v1.WARC?token=abc",
            "--output",
            str(tmp_path),
            "--zim-file",
            zim_file,
            "--name",
            "dotted-url",
        ]
    )

    assert result in (None, 0)
    assert (tmp_path / zim_file).exists()


@pytest.mark.parametrize("bad_name", ["archive.zip", "archive.warc.bak", ".warc"])
def test_warcs_rejects_unsupported_extensions(tmp_path, bad_name):
    bad_path = tmp_path / bad_name
    bad_path.write_bytes(b"")

    with pytest.raises(Exception, match="Unsupported file"):
        run(
            [
                "--seeds",
                "https://example.com",
                "--warcs",
                str(bad_path),
                "--output",
                str(tmp_path),
                "--zim-file",
                "bad.zim",
                "--name",
                "bad-warcs",
            ]
        )
