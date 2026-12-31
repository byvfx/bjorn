"""A review finding the pull request does not fix, filed as an issue (AGENTS.md, Checks).

The issue gets the label `found-in-review`, the label of its area (`areas.json` beside this
script, from the first file named) and the milestone of the phase it was found in. Findings
are fixed by area, not one by one: an area is due at the end of its phase, or earlier once it
has three open issues. No model is in this.

    uv run python tools/codereview/file_issue.py --title "..." \\
        --where packages/orchestrator/src/pi_host.ts:812 --tier Minor \\
        --why "takes an envelope made by hand" --origin "the change as first pushed (abc1234)" \\
        --corner outside-diff --found-by "Astra, round 1 of #110, finding 3" \\
        --what-file notes.md --milestone "Phase 4"
    uv run python tools/codereview/file_issue.py ... --dry-run   print the issue, file nothing
    uv run python tools/codereview/file_issue.py --due           open issues by area; which are due

Needs the `gh` command, signed in. The milestone must already exist: a phase's milestone is
made by hand, once.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

HERE = Path(os.path.abspath(__file__)).parent
ROOT = HERE.parents[1]
AREAS = HERE / "areas.json"

LABEL = "found-in-review"
AREA_PREFIX = "area:"
AREA_COLOUR = "c5def5"
DUE_AT = 3  # open issues in one area that make it due before its phase ends
TIERS = ("Blocker", "Major", "Minor", "Note")
# Why the pull request leaves it (AGENTS.md, Checks: a new corner, or a Minor whose fix is not
# small). The issue form has the same.
CORNERS = {
    "fix-is-not-small": "a Minor whose fix is not small or does not stay where the finding is",
    "outside-diff": "it is in code the pull request does not change",
    "not-its-purpose": "it is about behaviour the pull request is not for",
    "fix-is-new-machinery": "its fix needs a new loop, retry, stored state, contract change or file",
    "after-smallest-fix": "a Blocker or Major closed with the smallest fix; this is the proper design",
    "note-about-main": "main has it too",
}

Runner = Callable[[Sequence[str], str | None], str]


@dataclass(frozen=True)
class Area:
    name: str
    about: str
    globs: tuple[str, ...]


def glob_regex(glob: str) -> re.Pattern[str]:
    """`*` within one folder, `**` (a whole segment) at any depth, nothing else special."""
    out = ""
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out += "(?:[^/]+/)*"
            i += 3
        elif glob.startswith("**", i):
            out += ".*"
            i += 2
        elif glob[i] == "*":
            out += "[^/]*"
            i += 1
        else:
            out += re.escape(glob[i])
            i += 1
    return re.compile(out + r"\Z")


def load_areas(path: Path = AREAS) -> list[Area]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [Area(a["area"], a["about"], tuple(a["paths"])) for a in data["areas"]]


def area_of(file: str, areas: Sequence[Area]) -> str:
    """The first area with a glob that matches the repository path `file`."""
    file = posixpath.normpath(file.replace("\\", "/"))
    if file.startswith(("../", "/")) or file == "..":
        raise ValueError(f"{file} is not a path inside the repository")
    for area in areas:
        if any(glob_regex(g).match(file) for g in area.globs):
            return area.name
    raise ValueError(f"no area in areas.json matches {file}: add one")


def path_of(where: str) -> str:
    """`path:line` or `path:line-line` to the path."""
    return re.sub(r":[0-9]+(?:-[0-9]+)?\Z", "", where)


def body(*, where: Sequence[str], tier: str, why: str, origin: str, corner: str,
         found_by: str, needs: str | None, what: str) -> str:
    """The issue's text, in the sections of the issue form (.github/ISSUE_TEMPLATE)."""
    places = "\n".join(f"- `{w}`" for w in where)
    return "\n\n".join([
        f"### Where\n\n{places}",
        f"### Tier\n\n{tier}: {why}",
        f"### Origin\n\n{origin}",
        f"### Why the pull request leaves it\n\n{CORNERS[corner]} (`{corner}`)",
        f"### Found by\n\n{found_by}",
        f"### What would make it worse\n\n{needs or 'Nothing named: it is reachable as it is.'}",
        f"### What happens\n\n{what.strip()}",
    ]) + "\n"


def gh(args: Sequence[str], stdin: str | None = None) -> str:
    return subprocess.run(["gh", *args], cwd=ROOT, input=stdin, check=True,
                          capture_output=True, text=True, encoding="utf-8").stdout


def open_milestones(run: Runner) -> list[str]:
    out = run(["api", "repos/{owner}/{repo}/milestones?state=open&per_page=100",
               "--jq", ".[].title"], None)
    return [line for line in out.splitlines() if line]


def ensure_labels(area: Area, run: Runner) -> None:
    """Both labels the issue gets: `gh issue create` refuses a label the repository lacks."""
    out = run(["label", "list", "--limit", "500", "--json", "name", "--jq", ".[].name"], None)
    have = out.splitlines()
    wanted = [(LABEL, "Found in a code review and left by its pull request (AGENTS.md, Checks)"),
              (AREA_PREFIX + area.name, f"Review findings about {area.about}")]
    for name, description in wanted:
        if name not in have:
            run(["label", "create", name, "--color", AREA_COLOUR,
                 "--description", description[:100]], None)


LIST_LIMIT = 500


def open_issues(run: Runner) -> list[dict]:
    out = run(["issue", "list", "--label", LABEL, "--state", "open", "--limit", str(LIST_LIMIT),
               "--json", "number,title,labels,milestone"], None)
    issues = json.loads(out or "[]")
    if len(issues) >= LIST_LIMIT:
        print(f"file_issue: the list stopped at {LIST_LIMIT} open issues: the counts may be short",
              file=sys.stderr)
    return issues


def by_area(issues: Sequence[dict]) -> dict[str, list[dict]]:
    """Open issues by their area label; `(none)` for one with no area label."""
    grouped: dict[str, list[dict]] = {}
    for issue in issues:
        names = [lab["name"] for lab in issue.get("labels", [])]
        area = next((n.removeprefix(AREA_PREFIX) for n in names if n.startswith(AREA_PREFIX)),
                    "(none)")
        grouped.setdefault(area, []).append(issue)
    return grouped


def due_report(issues: Sequence[dict]) -> str:
    lines = []
    for area, items in sorted(by_area(issues).items(), key=lambda kv: (-len(kv[1]), kv[0])):
        mark = "  due" if area != "(none)" and len(items) >= DUE_AT else ""
        lines.append(f"{area}: {len(items)} open{mark}")
        for i in items:
            milestone = (i.get("milestone") or {}).get("title") or "no milestone"
            lines.append(f"  #{i['number']} [{milestone}] {i['title']}")
    if not lines:
        return "no open found-in-review issues"
    # The end of a phase is the user's word, not anything on GitHub (AGENTS.md, Checks).
    lines.append("\nAt the end of a phase every area listed is due, whatever its count.")
    return "\n".join(lines)


def file_issue(args: argparse.Namespace, run: Runner, areas: Sequence[Area]) -> int:
    for where in args.where:
        if not (ROOT / path_of(where)).is_file():
            print(f"file_issue: {path_of(where)} is not a file of this checkout: give the "
                  "repository path", file=sys.stderr)
            return 2
    name = args.area or area_of(path_of(args.where[0]), areas)
    area = next((a for a in areas if a.name == name), None)
    if area is None:
        print(f"file_issue: no area {name} in areas.json", file=sys.stderr)
        return 2
    what = args.what if args.what is not None else Path(args.what_file).read_text(encoding="utf-8")
    if not what.strip():
        print("file_issue: what happens is empty: give the inputs and the wrong result",
              file=sys.stderr)
        return 2
    text = body(where=args.where, tier=args.tier, why=args.why, origin=args.origin,
                corner=args.corner, found_by=args.found_by, needs=args.needs, what=what)
    labels = [LABEL, AREA_PREFIX + area.name]
    if args.dry_run:
        print(f"title: {args.title}\nlabels: {', '.join(labels)}\nmilestone: {args.milestone}\n")
        print(text)
        return 0
    milestones = open_milestones(run)
    if args.milestone not in milestones:
        known = ", ".join(milestones) or "none"
        print(f"file_issue: no open milestone {args.milestone!r} (open: {known}). "
              "A phase's milestone is made by hand, once.", file=sys.stderr)
        return 2
    ensure_labels(area, run)
    command = ["issue", "create", "--title", args.title, "--body-file", "-",
               "--milestone", args.milestone]
    for label in labels:
        command += ["--label", label]
    print(run(command, text).strip())
    try:
        in_area = by_area(open_issues(run)).get(area.name, [])
    except subprocess.CalledProcessError as e:
        # Filed: a failure now must not read as one, or the finding is filed again.
        print(f"file_issue: filed, but the area's count failed: {(e.stderr or '').strip()}",
              file=sys.stderr)
        return 0
    if len(in_area) >= DUE_AT:
        print(f"area:{area.name} has {len(in_area)} open issues: it is due for its pass "
              "(AGENTS.md, Checks)")
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="File a review finding as a found-in-review issue.")
    p.add_argument("--due", action="store_true", help="list open issues by area; file nothing")
    p.add_argument("--title")
    p.add_argument("--where", action="append", metavar="PATH[:LINE]",
                   help="a repository path, with its line; repeat for more (the first gives the area)")
    p.add_argument("--area", help="the area, when the first --where is not the place to fix")
    p.add_argument("--tier", choices=TIERS)
    p.add_argument("--why", help="why that tier: what goes wrong, and what it takes")
    p.add_argument("--origin", help="the change as first pushed, a fix for an earlier round, or main")
    p.add_argument("--corner", choices=sorted(CORNERS), help="why the pull request leaves it")
    p.add_argument("--found-by", help="which review, round and finding, or the run that showed it")
    p.add_argument("--needs", help="what would make it reachable or worse, if it is not now")
    what = p.add_mutually_exclusive_group()
    what.add_argument("--what", help="what happens: the inputs and the wrong result")
    what.add_argument("--what-file", help="the same, from a Markdown file")
    p.add_argument("--milestone", help="the phase it was found in, as its milestone is named")
    p.add_argument("--dry-run", action="store_true", help="print the issue; file nothing")
    return p


REQUIRED = ("title", "where", "tier", "why", "origin", "corner", "found_by", "milestone")


def main(argv: Sequence[str] | None = None, run: Runner = gh) -> int:
    p = parser()
    args = p.parse_args(argv)
    missing = [f"--{n.replace('_', '-')}" for n in REQUIRED if not getattr(args, n)]
    if args.what is None and args.what_file is None:
        missing.append("--what or --what-file")
    if missing and not args.due:
        p.error("needs " + ", ".join(missing))
    try:
        if args.due:
            print(due_report(open_issues(run)))
            return 0
        return file_issue(args, run, load_areas())
    except ValueError as e:
        p.error(str(e))
    except subprocess.CalledProcessError as e:
        print(f"file_issue: gh failed: {(e.stderr or '').strip()}", file=sys.stderr)
        return 1


def utf8_streams() -> None:
    """Piped on Windows, stdout is cp1252, and an issue's text may hold any character. An
    argument that is not valid text (a lone surrogate) prints as `?` on stdout, escaped on
    stderr: never as raw bytes, never as a traceback."""
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")


if __name__ == "__main__":
    utf8_streams()
    raise SystemExit(main())
