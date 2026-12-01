import shutil
import subprocess

import pytest

from zimit.constants import BUILTIN_BEHAVIORS_DIR

BUILTIN_BEHAVIORS = sorted(BUILTIN_BEHAVIORS_DIR.glob("*.js"))


def test_builtin_behaviors_present():
    """built-in behaviors must be found where zimit copies them from"""
    assert BUILTIN_BEHAVIORS


@pytest.mark.parametrize(
    "behavior", BUILTIN_BEHAVIORS, ids=[path.name for path in BUILTIN_BEHAVIORS]
)
@pytest.mark.skipif(shutil.which("node") is None, reason="node is not available")
def test_builtin_behavior_is_single_expression(behavior, tmp_path):
    """each behavior must be a single JS expression

    The crawler splices a behavior file's raw text directly into a
    `self.__bx_behaviors.load(<file contents>)` call. Two top-level statements
    are a syntax error once spliced, which silently kills the whole init script
    for every page - including the built-in autoscroll/autoplay/autofetch
    behaviors - rather than just the offending file. Check the file the way the
    crawler actually uses it.
    """
    spliced = tmp_path / f"{behavior.stem}-spliced.js"
    spliced.write_text(
        f"self.__bx_behaviors.load(\n{behavior.read_text()}\n);\n", encoding="utf-8"
    )

    result = subprocess.run(
        [shutil.which("node") or "node", "--check", str(spliced)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
