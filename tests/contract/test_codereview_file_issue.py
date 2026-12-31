"""Filing a review finding as an issue by area (tools/codereview/file_issue.py, areas.json)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "codereview"))

import file_issue  # noqa: E402

AREAS = file_issue.load_areas()
FORM = REPO / ".github" / "ISSUE_TEMPLATE" / "found-in-review.yml"


def tracked() -> list[str]:
    # -z: without it git quotes a path with a character outside ASCII ("caf\\303\\251.md").
    out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, check=True, capture_output=True,
                         text=True, encoding="utf-8").stdout
    return [line for line in out.split("\0") if line]


@pytest.mark.parametrize(("glob", "path", "matches"), [
    ("recipes/nuke_*", "recipes/nuke_shot_comp.yaml", True),
    ("recipes/nuke_*", "recipes/nuke/shot_comp.py", False),
    ("tools/*", "tools/workspace-packages.mjs", True),
    ("tools/*", "tools/shot/rate.py", False),
    ("packages/cli/**", "packages/cli/src/cli.ts", True),
    ("packages/cli/**", "packages/cli", False),
    ("*.md", "AGENTS.md", True),
    ("*.md", "docs/DEMO.md", False),
    ("*", ".gitignore", True),
    ("tests/contract/test_nuke_*.py", "tests/contract/test_nuke_values.py", True),
    ("a.b", "aXb", False),
])
def test_glob(glob: str, path: str, matches: bool) -> None:
    assert bool(file_issue.glob_regex(glob).match(path)) is matches


@pytest.mark.parametrize(("path", "area"), [
    ("packages/orchestrator/src/pi_host.ts", "orchestrator"),
    ("recipes/nuke_shot_comp_roto.yaml", "nuke"),
    ("recipes/nightly_slapcomp.yaml", "orchestrator"),
    ("tests/contract/test_nuke_worker.py", "nuke"),
    ("tests/contract/test_schema_parity.py", "contracts"),
    ("tests/contract/test_sidecar_rpc.py", "sidecar-server"),
    ("tests/contract/review_loop.test.ts", "review-tooling"),
    ("tools/codereview/run.py", "review-tooling"),
    (".claude/workflows/review-loop.js", "review-tooling"),
    (".github/workflows/check.yml", "build-and-ci"),
    ("tools/shot/shot_create.py", "shot-tools"),
    ("tests/contract/test_shot_create.py", "shot-tools"),
    ("tests/contract/jetstream.test.ts", "bus"),
    ("tests/e2e/phase3.bus.test.ts", "comfyui"),
    ("tests/e2e/phase1.bus.test.ts", "orchestrator"),
    ("AGENTS.md", "docs"),
    ("pyproject.toml", "build-and-ci"),
    (".\\tools\\shot\\rate.py", "shot-tools"),
])
def test_area_of(path: str, area: str) -> None:
    assert file_issue.area_of(path, AREAS) == area


def test_every_tracked_file_has_an_area() -> None:
    missing = []
    for path in tracked():
        try:
            file_issue.area_of(path, AREAS)
        except ValueError:
            missing.append(path)
    assert missing == []


def test_every_glob_matches_a_tracked_file() -> None:
    """A glob no file matches is stale (a folder moved) and would let the next one win."""
    files = tracked()
    stale = [(a.name, g) for a in AREAS for g in a.globs
             if not any(file_issue.glob_regex(g).match(f) for f in files)]
    assert stale == []


def test_area_names_are_unique_and_label_safe() -> None:
    names = [a.name for a in AREAS]
    assert len(names) == len(set(names))
    assert all(file_issue.re.fullmatch(r"[a-z][a-z0-9-]*", n) for n in names)


def test_form_matches_the_script() -> None:
    form = yaml.safe_load(FORM.read_text(encoding="utf-8"))
    fields = {f["id"]: f for f in form["body"]}
    assert form["labels"] == [file_issue.LABEL]
    assert fields["area"]["attributes"]["options"] == [a.name for a in AREAS]
    assert fields["tier"]["attributes"]["options"] == list(file_issue.TIERS)
    assert fields["corner"]["attributes"]["options"] == list(file_issue.CORNERS)
    # The script's body has the form's sections, so issues filed either way read the same.
    text = file_issue.body(where=["x"], tier="Minor", why="w", origin="o", corner="outside-diff",
                           found_by="f", needs=None, what="h")
    for field in form["body"]:
        if field["id"] == "area":
            continue  # a label, not a section
        heading = field["attributes"]["label"]
        if field["id"] == "why":
            heading = "Tier"  # tier and its reason share a section
        assert f"### {heading}\n" in text, heading


class FakeGh:
    def __init__(self, milestones: Sequence[str] = ("Phase 4",), labels: Sequence[str] = (),
                 open_issues: Sequence[dict] = ()) -> None:
        self.milestones = list(milestones)
        self.labels = list(labels)
        self.issues = list(open_issues)
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, args: Sequence[str], stdin: str | None) -> str:
        args = list(args)
        self.calls.append((args, stdin))
        if args[0] == "api":
            return "\n".join(self.milestones)
        if args[:2] == ["label", "list"]:
            return "\n".join(self.labels)
        if args[:2] == ["label", "create"]:
            self.labels.append(args[2])
            return ""
        if args[:2] == ["issue", "create"]:
            labels = [args[i + 1] for i, a in enumerate(args) if a == "--label"]
            if unknown := [n for n in labels if n not in self.labels]:
                # As gh does: a label the repository lacks fails the create.
                raise subprocess.CalledProcessError(1, "gh", stderr=f"'{unknown[0]}' not found")
            self.issues.append({"number": 900 + len(self.issues), "title": args[3],
                                "labels": [{"name": n} for n in labels], "milestone": None})
            return "https://github.com/o/r/issues/900\n"
        if args[:2] == ["issue", "list"]:
            return json.dumps(self.issues)
        raise AssertionError(args)

    def made(self) -> list[list[str]]:
        return [a for a, _ in self.calls if a[1] == "create"]


ARGS = ["--title", "The loop knows a finding by its wording",
        "--where", ".claude/workflows/review-loop.js:83", "--tier", "Minor",
        "--why", "a call order nothing ships", "--origin", "main",
        "--corner", "outside-diff", "--found-by", "Astra, round 1 of #110, finding 3",
        "--what", "Two defects, one key.", "--milestone", "Phase 4"]


def test_files_with_area_label_and_milestone() -> None:
    gh = FakeGh()
    assert file_issue.main(ARGS, run=gh) == 0
    review_label, area_label, issue_create = gh.made()
    assert review_label[:3] == ["label", "create", "found-in-review"]
    assert area_label[:3] == ["label", "create", "area:review-tooling"]
    assert issue_create[issue_create.index("--milestone") + 1] == "Phase 4"
    assert [issue_create[i + 1] for i, a in enumerate(issue_create) if a == "--label"] == [
        "found-in-review", "area:review-tooling"]
    stdin = next(s for a, s in gh.calls if a[:2] == ["issue", "create"])
    assert "- `.claude/workflows/review-loop.js:83`" in stdin
    assert "Minor: a call order nothing ships" in stdin


def test_an_existing_area_label_is_not_made_again() -> None:
    gh = FakeGh(labels=["found-in-review", "area:review-tooling"])
    assert file_issue.main(ARGS, run=gh) == 0
    assert [a[:2] for a in gh.made()] == [["issue", "create"]]


def test_a_missing_milestone_files_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    gh = FakeGh(milestones=["Phase 3"])
    assert file_issue.main(ARGS, run=gh) == 2
    assert gh.made() == []
    assert "'Phase 4'" in capsys.readouterr().err


def test_a_path_not_in_the_checkout_files_nothing() -> None:
    gh = FakeGh()
    args = list(ARGS)
    args[args.index("--where") + 1] = "pi_host.ts:12"
    assert file_issue.main(args, run=gh) == 2
    assert gh.calls == []


def test_the_third_open_issue_says_the_area_is_due(capsys: pytest.CaptureFixture[str]) -> None:
    earlier = [{"number": n, "title": "t", "milestone": None,
                "labels": [{"name": "found-in-review"}, {"name": "area:review-tooling"}]}
               for n in (111, 112)]
    gh = FakeGh(labels=["area:review-tooling"], open_issues=earlier)
    assert file_issue.main(ARGS, run=gh) == 0
    assert "area:review-tooling has 3 open issues: it is due" in capsys.readouterr().out


def test_dry_run_calls_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    gh = FakeGh()
    assert file_issue.main([*ARGS, "--dry-run"], run=gh) == 0
    assert gh.calls == []
    out = capsys.readouterr().out
    assert "labels: found-in-review, area:review-tooling" in out
    assert "### What happens\n\nTwo defects, one key." in out


def test_missing_fields_are_named(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        file_issue.main(["--title", "t"], run=FakeGh())
    assert "--where" in capsys.readouterr().err


def test_due_report_groups_by_area() -> None:
    def issue(n: int, *labels: str) -> dict:
        return {"number": n, "title": f"t{n}", "milestone": {"title": "Phase 4"},
                "labels": [{"name": x} for x in ("found-in-review", *labels)]}
    report = file_issue.due_report([issue(1, "area:nuke"), issue(2, "area:cli"),
                                    issue(3, "area:nuke"), issue(4, "area:nuke"), issue(5)])
    lines = report.splitlines()
    assert lines[0] == "nuke: 3 open  due"
    assert "cli: 1 open" in lines
    assert "(none): 1 open" in lines
    assert "  #5 [Phase 4] t5" in lines


def test_dry_run_prints_any_character_to_a_narrow_stdout() -> None:
    """Piped on Windows, stdout is cp1252: the script's text must not end the run there."""
    env = {k: v for k, v in file_issue.os.environ.items()
           if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["PYTHONIOENCODING"] = "cp1252"
    args = list(ARGS)
    args[args.index("--what") + 1] = "a \u2192 b"
    done = subprocess.run([sys.executable, str(REPO / "tools" / "codereview" / "file_issue.py"),
                           *args, "--dry-run"], cwd=REPO, env=env, capture_output=True)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert "a \u2192 b" in done.stdout.decode("utf-8")


class FailingListGh(FakeGh):
    """gh that fails on `issue list`, as a rate limit or a dropped connection does."""

    def __call__(self, args: Sequence[str], stdin: str | None) -> str:
        if list(args[:2]) == ["issue", "list"]:
            raise subprocess.CalledProcessError(1, ["gh", *args], stderr="API rate limit exceeded")
        return super().__call__(args, stdin)


def test_a_failed_count_after_filing_still_says_filed(capsys: pytest.CaptureFixture[str]) -> None:
    """The issue exists: an exit code of failure would have it filed again."""
    gh = FailingListGh(labels=["area:review-tooling"])
    assert file_issue.main(ARGS, run=gh) == 0
    out, err = capsys.readouterr()
    assert "issues/900" in out
    assert "API rate limit exceeded" in err
    assert len(gh.issues) == 1


def test_due_says_why_gh_failed(capsys: pytest.CaptureFixture[str]) -> None:
    assert file_issue.main(["--due"], run=FailingListGh()) == 1
    assert "gh failed: API rate limit exceeded" in capsys.readouterr().err


def test_a_minor_in_the_diff_whose_fix_is_not_small_has_a_true_reason(
        capsys: pytest.CaptureFixture[str]) -> None:
    """AGENTS.md sends any Minor whose fix is not small to an issue, new corner or not."""
    args = list(ARGS)
    args[args.index("--corner") + 1] = "fix-is-not-small"
    assert file_issue.main([*args, "--dry-run"], run=FakeGh()) == 0
    assert "(`fix-is-not-small`)" in capsys.readouterr().out


def test_utf8_streams_never_write_a_lone_surrogate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Made UTF-8, a lone surrogate (an argument not valid text) is `?` on stdout and escaped on
    stderr, whatever handler the streams had (Windows gives stdout surrogateescape)."""
    out, err = io.BytesIO(), io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(out, encoding="cp1252", newline="\n",
                                                        errors="surrogateescape"))
    monkeypatch.setattr(sys, "stderr", io.TextIOWrapper(err, encoding="cp1252", newline="\n"))
    file_issue.utf8_streams()
    print("x\udcff \u2192")
    print("x\udcff \u2192", file=sys.stderr)
    sys.stdout.flush()
    sys.stderr.flush()
    assert out.getvalue() == "x? \u2192\n".encode()
    assert err.getvalue() == "x\\udcff \u2192\n".encode()


def test_a_path_through_dot_dot_gets_the_area_of_where_it_lands() -> None:
    assert file_issue.area_of("tools/shot/../codereview/file_issue.py", AREAS) == "review-tooling"
    with pytest.raises(ValueError):
        file_issue.area_of("../elsewhere/x.py", AREAS)


@pytest.mark.parametrize("what", ["", "  \n"])
def test_an_empty_what_happens_files_nothing(what: str) -> None:
    gh = FakeGh()
    args = list(ARGS)
    args[args.index("--what") + 1] = what
    assert file_issue.main(args, run=gh) == 2
    assert gh.calls == []


def test_a_list_cut_at_the_limit_says_so(capsys: pytest.CaptureFixture[str]) -> None:
    many = [{"number": n, "title": "t", "milestone": None, "labels": []}
            for n in range(file_issue.LIST_LIMIT)]
    assert len(file_issue.open_issues(FakeGh(open_issues=many))) == file_issue.LIST_LIMIT
    assert "the counts may be short" in capsys.readouterr().err


def test_due_report_says_every_area_is_due_at_a_phase_end() -> None:
    issue = {"number": 1, "title": "t", "milestone": None,
             "labels": [{"name": "found-in-review"}, {"name": "area:cli"}]}
    assert file_issue.due_report([issue]).endswith(
        "At the end of a phase every area listed is due, whatever its count.")
