"""The changed files of a review, cut to what is near the diff (`run.py --slice`).

No model: plain text work. The diff always goes whole. A file over `LONG` characters is cut:
code to its first `TOP` lines and `WINDOW` lines either side of each changed line, with its line
numbers kept; the spec to its headings, the sections the diff names by number ("spec 6.14",
"sections 5.10 and 5.11", "§6.2.1") with their subsections, and the other sections the diff
changes, whole when short and a few lines around each change when long. A file the cut would not
make shorter goes whole. Measured on the first pushes of #95 and #96 (2026-12-29): about 184k
and 166k tokens in became 82k and 48k, and the findings were about what a full look's were
(docs/log/2026-12.md).
"""

from __future__ import annotations

import re

LONG = 30_000  # characters: a file longer than this is cut
TOP = 60  # lines kept at the top of a code file (its imports)
WINDOW = 40  # lines kept either side of a changed line in a code file
SECTION_LONG = 8_000  # characters: a changed spec section longer than this is cut too
SECTION_WINDOW = 3  # lines kept either side of a change in such a section
WORTH = 0.9  # a cut longer than this share of the file is not worth it: the file goes whole
SPEC = "docs/ARCHITECTURE_SPEC.md"

_HUNK = re.compile(r"^@@ -[0-9]+(?:,[0-9]+)? \+([0-9]+)(?:,([0-9]+))? @@")
_HEADING = re.compile(r"^(#{1,4}) ")
_NUMBER = re.compile(r"^#{1,4} \**([0-9]+(?:\\?\.[0-9]+)*)")
_DOTTED = r"[0-9]+(?:\.[0-9]+)+"
_NAMED = re.compile(rf"(?:\b(?:spec|sections?)\b|§)\s*({_DOTTED}(?:\s*(?:,\s*(?:and|or)?|and|or|&)\s*{_DOTTED})*)",
                    re.IGNORECASE)
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")


def lines_of(text: str) -> list[str]:
    """Lines as git counts them: split at "\\n" only (str.splitlines also splits at a form feed,
    U+2028 and others, which would move every line number after one)."""
    rows = text.split("\n")
    if rows and rows[-1] == "":
        rows.pop()
    return [r[:-1] if r.endswith("\r") else r for r in rows]


_ESCAPE = re.compile(r"\\([0-7]{3}|.)")
_C = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13}


def _path(name: str) -> str:
    """A `+++` header's path: git quotes a name with other than plain ASCII, with C escapes
    (octal bytes of its UTF-8, or the character itself where `core.quotePath` is false)."""
    if len(name) > 1 and name[0] == name[-1] == '"':
        out, last = bytearray(), 1
        for m in _ESCAPE.finditer(name, 1, len(name) - 1):
            out += name[last:m.start()].encode()
            e = m[1]  # an octal byte, a C letter, or the character itself (\" and \\)
            out += bytes([int(e, 8)]) if len(e) == 3 else bytes([_C[e]]) if e in _C else e.encode()
            last = m.end()
        name = (out + name[last:-1].encode()).decode("utf-8", "replace")
    return name.removeprefix("b/")


def changed_lines(diff: str) -> dict[str, set[int]]:
    """For each file of a unified diff, the lines of the new file that were added (1-based), and
    for each removed line the new file's lines either side of it, so a deletion is near something
    too, whichever section or function it ended."""
    out: dict[str, set[int]] = {}
    lines: set[int] | None = None
    new = 0
    for row in diff.split("\n"):
        if row.startswith("diff --git "):
            lines, new = None, 0
            continue
        if row.startswith("+++ ") and not new:
            name = row[4:].rstrip("\r").strip()
            lines = None if name == "/dev/null" else out.setdefault(_path(name), set())
            continue
        hunk = _HUNK.match(row)
        if hunk:
            # A new side of no lines starts at the line before the deletion (-U0, or a file emptied).
            new = int(hunk[1]) + (hunk[2] == "0")
            continue
        if lines is None or not new:
            continue
        if row.startswith("+"):
            lines.add(new)
            new += 1
        elif row.startswith("-"):
            lines.update(n for n in (new - 1, new) if n >= 1)
        elif row.startswith(" "):
            new += 1
    return out


def slice_code(text: str, changed: set[int], top: int = TOP, window: int = WINDOW) -> str:
    """The file's first `top` lines and `window` lines either side of each changed line, each with
    its line number, and a marker where lines are left out."""
    rows = lines_of(text)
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


def _headings(rows: list[str]) -> list[tuple[int, int, str]]:
    """(line, level, number) of each heading outside a code fence."""
    out, fence = [], ""
    for i, row in enumerate(rows):
        f = _FENCE.match(row)
        if f and not fence:
            fence = f[1]
            continue
        # A fence ends at a run of its own character, at least as long, with nothing after it.
        if f and f[1][0] == fence[0] and len(f[1]) >= len(fence) and not f[2].strip():
            fence = ""
            continue
        head = _HEADING.match(row)
        if head and not fence:
            number = _NUMBER.match(row)
            out.append((i, len(head[1]), number[1].replace("\\", "") if number else ""))
    return out


def named_sections(diff: str, numbers: set[str]) -> set[str]:
    """The section numbers the diff names that the spec has. One it has not is taken to its
    nearest parent with a dot ("6.6.4" is 6.6), never to a whole chapter ("6.15" is nothing)."""
    out = set()
    for group in _NAMED.findall(diff):
        for n in re.findall(_DOTTED, group):
            while n not in numbers and n.count(".") > 1:
                n = n.rsplit(".", 1)[0]
            if n in numbers:
                out.add(n)
    return out


def slice_spec(text: str, changed: set[int], diff: str) -> str:
    """The spec's headings, the sections the diff names by number, and the sections it changes."""
    rows = lines_of(text)
    heads = _headings(rows)
    named = named_sections(diff, {n for _, _, n in heads if n})
    touched = {n - 1 for n in changed}
    parts = ["[The spec, cut: the sections the diff names or changes. Its headings in full:]",
             "\n".join(rows[h] for h, _, _ in heads)]
    whole_until = -1  # the end of a named section taken with its subsections
    for k, (start, level, number) in enumerate(heads):
        end = heads[k + 1][0] if k + 1 < len(heads) else len(rows)
        if start < whole_until:
            continue
        if number and number in named:
            # with its subsections, by number: the spec writes 6.2.1 at 6.2's own level
            stop = next((h for h, lv, n in heads[k + 1:]
                         if lv <= level and not n.startswith(number + ".")), len(rows))
            parts.append("\n".join(rows[start:stop]))
            whole_until = stop
            continue
        hit = sorted(t for t in touched if start <= t < end)
        if hit and sum(len(r) + 1 for r in rows[start:end]) > SECTION_LONG:
            keep = sorted({start} | {i for t in hit for i in range(max(start, t - SECTION_WINDOW),
                                                                   min(end, t + SECTION_WINDOW + 1))})
            out, last = [], start - 1
            for i in keep:
                if i != last + 1:
                    out.append("[... part of this section left out ...]")
                out.append(rows[i])
                last = i
            if last < end - 1:
                out.append("[... the rest of this section left out ...]")
            parts.append("\n".join(out))
        elif hit:
            parts.append("\n".join(rows[start:end]))
    return "\n\n".join(parts)


def slice_files(files: dict[str, str], diff: str) -> dict[str, str]:
    """Each changed file as it goes in the request: whole when short or when the cut would keep
    most of it (a new or rewritten file), cut otherwise."""
    changed = changed_lines(diff)
    out = {}
    for name, text in files.items():
        out[name] = text
        if len(text) > LONG:
            cut = (slice_spec(text, changed.get(name, set()), diff) if name == SPEC
                   else slice_code(text, changed.get(name, set())))
            if len(cut) < WORTH * len(text):
                out[name] = cut
    return out
