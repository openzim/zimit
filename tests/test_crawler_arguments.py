import subprocess

import pytest

from zimit import zimit as app


def create_warc_archive(build_dir):
    """Create the directory browsertrix would have filled with WARC files"""
    archive_dir = build_dir / "collections" / "crawl-1" / "archive"
    archive_dir.mkdir(parents=True)
    return archive_dir


def test_fail_on_failed_limit_is_forwarded_with_its_value(tmp_path, monkeypatch):
    build_dir = tmp_path / "build"
    create_warc_archive(build_dir)

    captured = {}

    def fake_crawler_run(cmd, **kwargs):  # noqa: ARG001
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(app.subprocess, "run", fake_crawler_run)
    monkeypatch.setattr(
        app,
        "warc2zim",
        lambda args: app.NORMAL_WARC2ZIM_EXIT_CODE,  # noqa: ARG005
    )

    result = app.run(
        [
            "--seeds",
            "https://example.com",
            "--build",
            str(build_dir),
            "--output",
            str(tmp_path),
            "--failOnFailedLimit",
            "5",
        ]
    )

    assert result == app.NORMAL_WARC2ZIM_EXIT_CODE
    crawler_cmd = captured["cmd"]
    assert "--failOnFailedLimit" in crawler_cmd
    assert crawler_cmd[crawler_cmd.index("--failOnFailedLimit") + 1] == "5"


def test_fail_on_failed_limit_requires_a_value():
    with pytest.raises(SystemExit):
        app.run(["--seeds", "https://example.com", "--failOnFailedLimit"])
