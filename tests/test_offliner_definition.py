"""Every flag Zimfarm can send must be one zimit or warc2zim accepts.

Zimfarm builds a command line from `offliner-definition.json`, deriving each flag
name from the entry: its `alias` verbatim when it has one, otherwise the camelCase
of its snake_case key. A flag that neither parser knows does not fail politely --
zimit forwards unknown arguments to warc2zim, so it surfaces as warc2zim exiting 2
over an unrecognised argument, and the task dies in the early warc2zim argument
check blaming the wrong tool.
"""

import io
import json
import re
from contextlib import redirect_stdout
from pathlib import Path

import pytest
from warc2zim.main import main as warc2zim

from zimit.zimit import run

FLAGS = json.loads(
    (Path(__file__).parent.parent / "offliner-definition.json").read_text()
)["flags"]


def cli_flag_name(key: str, flag: dict) -> str:
    """The flag name Zimfarm will put on the command line for this entry"""
    if flag.get("alias"):
        return str(flag["alias"])
    head, *rest = key.split("_")
    return head + "".join(part.capitalize() for part in rest)


@pytest.fixture(scope="module")
def accepted_flags() -> str:
    """Both tools' --help, whitespace collapsed since argparse wraps its output"""
    text = ""
    for func in (run, warc2zim):
        buffer = io.StringIO()
        try:
            with redirect_stdout(buffer):
                func(["--help"])
        except SystemExit:
            pass
        text += buffer.getvalue()
    return " ".join(text.split())


@pytest.mark.parametrize("key", sorted(FLAGS))
def test_every_defined_flag_is_accepted(key: str, accepted_flags: str):
    name = cli_flag_name(key, FLAGS[key])
    assert re.search(rf"--{re.escape(name)}\b", accepted_flags), (
        f"offliner-definition.json defines {key}, which Zimfarm would pass as "
        f"--{name}, but neither zimit nor warc2zim accepts it"
    )
