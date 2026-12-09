"""--scopeIncludeRx and --scopeExcludeRx can each be passed more than once

The crawler collects every occurrence of either flag into a list of regexes, so
zimit must forward each one rather than keep only the last (#623).
"""

import pytest

from zimit import zimit


class CrawlerCmdLineBuiltError(Exception):
    """Raised to stop run() once the crawler command line is known"""


@pytest.fixture
def crawler_cmd_line(monkeypatch, tmp_path):
    """Run zimit with the given arguments, return the crawler command line"""

    def build(extra_args: list[str]) -> list[str]:
        built: list[str] = []
        real_get_crawler_cmd_line = zimit.get_crawler_cmd_line

        def capture(args):
            built.extend(real_get_crawler_cmd_line(args))
            raise CrawlerCmdLineBuiltError

        monkeypatch.setattr(zimit, "get_crawler_cmd_line", capture)
        with pytest.raises(CrawlerCmdLineBuiltError):
            zimit.run(
                [
                    "--seeds",
                    "https://example.com",
                    "--output",
                    str(tmp_path),
                    "--name",
                    "scope-test",
                    *extra_args,
                ]
            )
        return built

    return build


def flag_values(cmd_line: list[str], flag: str) -> list[str]:
    return [cmd_line[i + 1] for i, arg in enumerate(cmd_line) if arg == flag]


@pytest.mark.parametrize("flag", ["--scopeIncludeRx", "--scopeExcludeRx"])
def test_every_occurrence_is_forwarded(crawler_cmd_line, flag):
    cmd_line = crawler_cmd_line([flag, r"\?q=", flag, r"signup-landing\?"])
    assert flag_values(cmd_line, flag) == [r"\?q=", r"signup-landing\?"]


@pytest.mark.parametrize("flag", ["--scopeIncludeRx", "--scopeExcludeRx"])
def test_single_occurrence_is_forwarded(crawler_cmd_line, flag):
    cmd_line = crawler_cmd_line([flag, r"(\?q=|\?cid=)"])
    assert flag_values(cmd_line, flag) == [r"(\?q=|\?cid=)"]


def test_absent_is_not_forwarded(crawler_cmd_line):
    cmd_line = crawler_cmd_line([])
    assert "--scopeIncludeRx" not in cmd_line
    assert "--scopeExcludeRx" not in cmd_line
