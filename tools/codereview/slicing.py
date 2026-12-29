"""The changed files of a review, cut to what is near the diff (`run.py --slice`).

No model: plain text work. The diff always goes whole. A file over `LONG` characters is cut:
code to its first `TOP` lines and `WINDOW` lines either side of each changed line, with its line
numbers kept; the spec to its headings, the sections the diff names by number ("spec 6.14",
"section 5.12") in full, and the other sections the diff changes, whole when short and a few lines
around each change when long. Measured on #95's first push (2026-12-29): about 184k tokens in
became 82k, $2.04 became $1.06, with the findings of a full look (docs/log/2026-12.md).
"""

from __future__ import annotations

import re

LONG = 30_000  # characters: a file longer than this is cut
TOP = 60  # lines kept at the top of a code file (its imports)
WINDOW = 40  # lines kept either side of a changed line in a code file
SECTION_LONG = 8_000  # characters: a changed spec section longer than this is cut too
SECTION_WINDOW = 3  # lines kept either side of a change in such a section
SPEC = "docs/ARCHITECTURE_SPEC.md"

_HUNK = re.compile(r"^@@ -[0-9]+(?:,[0-9]+)? \+([0-9]+)(?:,([0-9]+))? @@")
_HEADING = re.compile(r"^#{1,4} ")
_NUMBER = re.compile(r"^#{1,4} \**([0-9]+(?:\\?\.[0-9]+)*)")
_NAMED = re.compile(r"\b(?:spec|section|§)\s*([0-9]+\.[0-9]+)", re.IGNORECASE)


def changed_lines(diff: str) -> dict[str, set[int]]:
    """For each file of a unified diff, the lines of the new file that were added (1-based). A
    hunk that only removes lines gives the line after the removal, so a deletion is near something
    too."""
    out: dict[str, set[int]] = {}
    lines: set[int] | None = None
    new = removed = 0
    added = False

    def flush() -> None:  # the hunk that ends here removed lines only
        if lines is not None and removed and not added:
            lines.add(removed)

    for row in diff.splitlines():
        if row.startswith("diff --git "):
            flush()
            lines, new, removed = None, 0, 0
            continue
        if row.startswith("+++ ") and not new:
            name = row[4:].strip()
            lines = None if name == "/dev/null" else out.setdefault(name.removeprefix("b/"), set())
            continue
        hunk = _HUNK.match(row)
        if hunk:
            flush()
            new = int(hunk[1])
            removed, added = 0, False
            continue
        if lines is None or not new:
            continue
        if row.startswith("+"):
            lines.add(new)
            added = True
            new += 1
        elif row.startswith("-"):
            removed = removed or max(new, 1)
        elif row.startswith(" "):
            new += 1
    flush()
    return out


def slice_code(text: str, changed: set[int], top: int = TOP, window: int = WINDOW) -> str:
    """The file's first `top` lines and `window` lines either side of each changed line, each with
    its line number, and a marker where lines are left out."""
    rows = text.splitlines()
    keep = set(range(min(top, len(rows))))
    for n in changed:
        keep |= set(range(max(0, n - 1 - window), min(len(rows), n + window)))
    out: list[str] = []
    last = -1
    for i in sorted(keep):
        if i != last + 1:
            out.append(f"[... lines {last + 2}-{i} left out ...]")
        out.append(f"{i + 1:5}| {rows[i]}")
        last = i
    if last < len(rows) - 1:
        out.append(f"[... lines {last + 2}-{len(rows)} left out ...]")
    return "\n".join(out)


def slice_spec(text: str, changed: set[int], diff: str) -> str:
    """The spec's headings, the sections the diff names by number, and the sections it changes."""
    rows = text.splitlines()
    heads = [i for i, row in enumerate(rows) if _HEADING.match(row)]
    named = set(_NAMED.findall(diff))
    touched = {n - 1 for n in changed}
    parts = ["[The spec, cut: the sections the diff names or changes. Its headings in full:]",
             "\n".join(rows[h] for h in heads)]
    for k, start in enumerate(heads):
        end = heads[k + 1] if k + 1 < len(heads) else len(rows)
        number = _NUMBER.match(rows[start])
        hit = sorted(t for t in touched if start <= t < end)
        if number and number[1].replace("\\", "") in named:
            parts.append("\n".join(rows[start:end]))
        elif hit and sum(len(r) + 1 for r in rows[start:end]) > SECTION_LONG:
            keep = sorted({start} | {i for t in hit for i in range(max(start, t - SECTION_WINDOW),
                                                                   min(end, t + SECTION_WINDOW + 1))})
            out, last = [], start - 1
            for i in keep:
                if i != last + 1:
                    out.append("[... part of this section left out ...]")
                out.append(rows[i])
                last = i
            parts.append("\n".join(out))
        elif hit:
            parts.append("\n".join(rows[start:end]))
    return "\n\n".join(parts)


def slice_files(files: dict[str, str], diff: str) -> dict[str, str]:
    """Each changed file as it goes in the request: whole when short, cut when long."""
    changed = changed_lines(diff)
    out = {}
    for name, text in files.items():
        if len(text) <= LONG:
            out[name] = text
        elif name == SPEC:
            out[name] = slice_spec(text, changed.get(name, set()), diff)
        else:
            out[name] = slice_code(text, changed.get(name, set()))
    return out
