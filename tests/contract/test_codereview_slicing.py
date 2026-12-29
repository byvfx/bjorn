"""The outside review's slice (tools/codereview/slicing.py) and how run.py finds clippa's Python."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "codereview"))

import run  # noqa: E402
import slicing  # noqa: E402


def diff_of(tmp_path: Path, before: dict[str, str], after: dict[str, str]) -> str:
    """A real `git diff` between two trees, so the parser is judged on git's own output."""
    for name, files in (("a", before), ("b", after)):
        for path, text in files.items():
            (tmp_path / name / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name / path).write_text(text, encoding="utf-8")
    out = subprocess.run(["git", "diff", "--no-index", "--no-color", "a", "b"], cwd=tmp_path,
                         capture_output=True, text=True, encoding="utf-8").stdout
    return out.replace("a/a/", "a/").replace("b/b/", "b/")


def numbered(n: int) -> str:
    return "".join(f"line {i}\n" for i in range(1, n + 1))


def test_changed_lines_are_the_new_files_added_lines(tmp_path: Path) -> None:
    old = numbered(100)
    new = old.replace("line 10\n", "line 10\n+++ not a header\n").replace("line 80\n", "changed 80\n")
    diff = diff_of(tmp_path, {"x.ts": old, "y.ts": numbered(50)},
                   {"x.ts": new, "y.ts": numbered(50).replace("line 30\n", "")})
    changed = slicing.changed_lines(diff)
    assert changed["x.ts"] == {11, 81}
    assert changed["y.ts"] == {30}  # a removal gives the line after it


def test_every_removal_in_a_hunk_is_near_a_kept_line(tmp_path: Path) -> None:
    old = numbered(300)
    new = "".join(f"line {i}\n" for i in range(1, 301) if i % 5 or i > 195)
    new = new.replace("line 200\n", "line 200\nadded\n")
    changed = slicing.changed_lines(diff_of(tmp_path, {"x.ts": old}, {"x.ts": new}))["x.ts"]
    assert {4 * k + 1 for k in range(1, 40)} <= changed  # after each removed line, in the new file


def test_a_long_file_is_cut_near_its_changes_and_a_short_one_goes_whole(tmp_path: Path) -> None:
    old = numbered(4000)
    new = old.replace("line 1500\n", "changed 1500\n")
    diff = diff_of(tmp_path, {"long.ts": old, "short.ts": "a\n"}, {"long.ts": new, "short.ts": "b\n"})
    out = slicing.slice_files({"long.ts": new, "short.ts": "b\n"}, diff)
    assert out["short.ts"] == "b\n"
    cut = out["long.ts"]
    assert len(new) > slicing.LONG and len(cut) < len(new) / 10
    assert "    1| line 1" in cut and f"{slicing.TOP:5}| line {slicing.TOP}" in cut
    assert " 1500| changed 1500" in cut
    assert f"{1500 - slicing.WINDOW:5}| line {1500 - slicing.WINDOW}" in cut
    assert f"{1500 - slicing.WINDOW - 1:5}|" not in cut
    assert f"[... lines {slicing.TOP + 1}-{1500 - slicing.WINDOW - 1} left out ...]" in cut
    assert cut.endswith(f"[... lines {1500 + slicing.WINDOW + 1}-4000 left out ...]")


def spec(sections: dict[str, str]) -> str:
    return "# **Spec**\n\n" + "".join(f"## **{k}**\n\n{v}\n\n" for k, v in sections.items())


def test_the_spec_keeps_its_headings_and_the_sections_the_diff_names_or_changes(tmp_path: Path) -> None:
    filler = "".join(f"A rule of its own, number {i}, that goes on for a while.\n" for i in range(400))
    before = spec({"5.1 Named": filler, "5.2 Touched short": "old\n", "5.3 Touched long": filler,
                   "5.4 Neither": filler})
    after = before.replace("old\n", "new\n").replace("number 200,", "number two hundred,")
    assert len(after) > slicing.LONG
    diff = diff_of(tmp_path, {slicing.SPEC: before, "code.ts": "a\n"},
                   {slicing.SPEC: after, "code.ts": "b // spec 5.1\n"})
    out = slicing.slice_files({slicing.SPEC: after}, diff)[slicing.SPEC]
    for heading in ("## **5.1 Named**", "## **5.2 Touched short**", "## **5.3 Touched long**",
                    "## **5.4 Neither**"):
        assert heading in out
    named = out.split("## **5.1 Named**")[-1]
    assert "number 0," in named and "number 399," in named  # whole
    assert "new\n" in out
    long = out.split("## **5.3 Touched long**")[-1]
    assert "number two hundred," in long and "number 197," in long
    assert "number 196," not in long and "[... part of this section left out ...]" in long
    assert out.count("number 50,") == 1  # 5.1 alone: 5.4 is left out


def test_clippa_python_is_read_from_its_shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLIPPA_PYTHON", raising=False)
    scripts = tmp_path / "venv" / "Scripts"
    scripts.mkdir(parents=True)
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    python.write_text("", encoding="utf-8")
    (scripts / "clippa.exe").write_text("", encoding="utf-8")
    cmd = tmp_path / "clippa.cmd"
    cmd.write_text(f'@"{scripts / "clippa.exe"}" %*\n', encoding="utf-8")
    assert run.clippa_python(str(cmd)) == str(python)
    assert run.clippa_python(str(scripts / "clippa.exe")) == str(python)
    monkeypatch.setenv("CLIPPA_PYTHON", "elsewhere")
    assert run.clippa_python(str(cmd)) == "elsewhere"


def test_clippa_python_says_what_to_set_when_there_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLIPPA_PYTHON", raising=False)
    shim = tmp_path / "clippa"
    shim.write_text("#!/bin/sh\nexec clippa-somewhere \"$@\"\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="CLIPPA_PYTHON"):
        run.clippa_python(str(shim))
