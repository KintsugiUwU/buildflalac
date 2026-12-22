"""Every AppleScript compiles: the Mac app's, the Mac script, and the code that one builds.

Only a Mac can tell; the Mac app workflow runs these.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from flalac import itunes

SCRIPT = Path(itunes.__file__).parent / "static" / "flalac-mac.applescript"


def scripts() -> dict[str, str]:
    text = SCRIPT.read_text(encoding="utf-8")
    found = {
        name: getattr(itunes, name).replace("APP", "Music") for name in ("READ", "APPLY", "ADD")
    }
    found["mac"] = text
    for n, code in enumerate(re.findall(r'set code to "((?:[^"\\]|\\.|" & appName & ")*)"', text)):
        code = code.replace('" & appName & "', "Music")
        found[f"mac-code-{n}"] = re.sub(r"\\(.)", r"\1", code)
    return found


def test_the_code_the_mac_script_builds_is_found():
    code = scripts()
    assert "readLibrary" in code["mac"] and "return {pids" in code["mac-code-0"]
    assert code["mac-code-1"].startswith("on run {adds") and code["mac-code-1"].endswith("end run")


@pytest.mark.skipif(shutil.which("osacompile") is None, reason="needs a Mac")
@pytest.mark.parametrize("name", list(scripts()))
def test_it_compiles(name, tmp_path):
    source = tmp_path / "script.applescript"
    source.write_text(scripts()[name], encoding="utf-8")
    result = subprocess.run(
        ["osacompile", "-o", str(tmp_path / "script.scpt"), str(source)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
