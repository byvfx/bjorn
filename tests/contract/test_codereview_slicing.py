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
    out = subprocess.run(["git", "-c", "core.quotePath=true", "diff", "--no-index", "--no-color", "a", "b"], cwd=tmp_path,
                         capture_output=True, text=True, encoding="utf-8").stdout
    return out.replace("a/a/", "a/").replace("b/b/", "b/")


def numbered(n: int) -> str:
    return "".join(f"line {i}\n" for i in range(1, n + 1))


def test_changed_lines_are_the_new_files_added_lines(tmp_path: Path) -> None:
    old = numbered(100)
    # "++ x" added is the diff row "+++ x": inside a hunk it is a line, not a file's header
    new = old.replace("line 10\n", "line 10\n++ not a header\n").replace("line 80\n", "changed 80\n")
    diff = diff_of(tmp_path, {"x.ts": old, "y.ts": numbered(50)},
                   {"x.ts": new, "y.ts": numbered(50).replace("line 30\n", "")})
    changed = slicing.changed_lines(diff)
    assert set(changed) == {"x.ts", "y.ts"}
    assert changed["x.ts"] == {11, 80, 81}
    assert changed["y.ts"] == {29, 30}  # a removal gives the lines either side of it


def test_line_numbers_are_gits_and_a_quoted_name_is_read(tmp_path: Path) -> None:
    old = numbered(4000).replace("line 10\n", "a\fb\n")  # Python's splitlines splits at \f
    new = old.replace("line 1500\n", "changed 1500\n")
    name = "tests/é.ts"
    diff = diff_of(tmp_path, {name: old}, {name: new})
    assert '"b/tests/' in diff  # git quotes the name
    cut = slicing.slice_files({name: new}, diff)[name]
    assert " 1500| changed 1500" in cut


def test_every_removal_in_a_hunk_is_near_a_kept_line(tmp_path: Path) -> None:
    old = numbered(300)
    new = "".join(f"line {i}\n" for i in range(1, 301) if i % 5 or i > 195)
    new = new.replace("line 200\n", "line 200\nadded\n")
    changed = slicing.changed_lines(diff_of(tmp_path, {"x.ts": old}, {"x.ts": new}))["x.ts"]
    assert {4 * k + 1 for k in range(1, 40)} <= changed  # after each removed line, in the new file


def test_a_deletion_with_no_context_is_near_the_lines_either_side() -> None:
    diff = "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -100,2 +99,0 @@\n-x\n-y\n@@ -1,1 +0,0 @@\n-z\n"
    assert slicing.changed_lines(diff) == {"f": {1, 99, 100}}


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
    first = 1499 - slicing.WINDOW  # the replaced line's removal gives line 1499 too
    assert f"{first:5}| line {first}" in cut
    assert f"{first - 1:5}|" not in cut
    assert f"[... lines {slicing.TOP + 1}-{first - 1} left out ...]" in cut
    assert cut.endswith(f"[... lines {1500 + slicing.WINDOW + 1}-4000 left out ...]")


def spec(sections: dict[str, str]) -> str:
    return "# **Spec**\n\n" + "".join(f"## **{k}**\n\n{v}\n\n" for k, v in sections.items())


def test_the_spec_keeps_its_headings_and_the_sections_the_diff_names_or_changes(tmp_path: Path) -> None:
    filler = "".join(f"A rule of its own, number {i}, that goes on for a while.\n" for i in range(400))
    before = spec({"5.1 Named": filler, "5.2 Touched short": "old\n", "5.3 Touched long": filler,
                   "5.4 Neither": "".join(f"Untouched, line {i}.\n" for i in range(400))})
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
    # the replaced line's removal gives the line before it too
    assert "number two hundred," in long and "number 196," in long
    assert "number 195," not in long and "[... part of this section left out ...]" in long
    assert long.rstrip().endswith("[... the rest of this section left out ...]")
    assert "Untouched, line" not in out  # 5.4: its heading alone


def test_a_fence_inside_a_longer_fence_hides_no_heading() -> None:
    rows = ["## **6.6 Six**", "````markdown", "```", "## **9.9 Not a heading**", "```", "````",
            "## **6.7 Seven**", "~~~", "## **9.8 Not either**", "~~~"]
    assert [n for _, _, n in slicing._headings(rows)] == ["6.6", "6.7"]


@pytest.mark.parametrize("named, sent, not_sent", [
    ("spec sections 6.6 and 5.9", ["6.6 Six", "5.9 Nine"], ["6.2 Two"]),
    ("spec 5.9, 6.6", ["5.9 Nine", "6.6 Six"], ["6.2 Two"]),
    ("section 6.2.1", ["6.2.1 Ops"], ["6.2 Two"]),  # the subsection, not its parent's first part
    ("§6.2", ["6.2 Two", "6.2.1 Ops"], ["6.6 Six"]),  # a section with its subsections
    ("section 6.6.4", ["6.6 Six"], ["6.2 Two"]),  # no 6.6.4: its parent
    ("spec 6.15", [], ["6.2 Two", "6.6 Six", "6.2.1 Ops"]),  # no 6.15, and no whole chapter 6
    ("sections 5.9, 6.2.1, and 6.6", ["5.9 Nine", "6.2.1 Ops", "6.6 Six"], ["6.2 Two"]),
    ("section 5.9, or 6.6", ["5.9 Nine", "6.6 Six"], ["6.2 Two"]),
])
def test_the_spec_sections_named_in_this_repositorys_ways(tmp_path: Path, named: str, sent: list[str],
                                                          not_sent: list[str]) -> None:
    filler = "".join(f"A rule, number {i}, that goes on.\n" for i in range(300))
    text = ("# **5\\. Five**\n\n## **5.9 Nine**\n\nnine body\n\n"
            "# **6\\. Six chapter**\n\nchapter body\n\n## **6.2 Two**\n\ntwo body\n\n"
            "## **6.2.1 Ops**\n\nops body\n\n## **6.6 Six**\n\nsix body\n\n## **12 Prompts**\n\n"
            "```\n### 6.6 not a heading, in a fence\nfenced body\n```\n\n" + filler)
    diff = diff_of(tmp_path, {"code.ts": "a\n"}, {"code.ts": f"b // {named}\n"})
    out = slicing.slice_spec(text, set(), diff)
    for title in sent:
        assert f"{title.split(' ', 1)[1].lower()} body" in out, title
    for title in not_sent:
        assert f"{title.split(' ', 1)[1].lower()} body" not in out, title
    assert "fenced body" not in out and "chapter body" not in out
    assert "not a heading, in a fence" not in out.split("[The spec, cut")[1].split("\n\n")[1]


def test_a_new_long_file_goes_whole_not_numbered(tmp_path: Path) -> None:
    text = numbered(4000)
    diff = diff_of(tmp_path, {"other.ts": "a\n"}, {"other.ts": "a\n", "new.ts": text})
    assert slicing.slice_files({"new.ts": text}, diff)["new.ts"] == text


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


@pytest.mark.parametrize("header, name", [
    ('"b/tests/\\303\\251.ts"', "tests/é.ts"),
    ('"b/tests/雪\\tcase.ts"', "tests/雪\tcase.ts"),  # core.quotePath false: the character itself
    ('"b/a \\"q\\" \\\\ b.ts"', 'a "q" \\ b.ts'),
])
def test_a_quoted_header_is_read_whatever_quotePath_is(header: str, name: str) -> None:
    assert slicing._path(header) == name
