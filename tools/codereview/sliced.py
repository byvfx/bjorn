"""clippa's `codereview` with the changed files cut by `slicing.py` (`run.py --slice`).

Run by clippa's own Python, not Bjorn's (clippa is no dependency of this repository):

    <clippa's python> tools/codereview/sliced.py codereview --base B --head H [--pr N --repo R]

Everything but the request's files is clippa's: the diff, the prompt, the call, and posting the
one comment on the pull request with the digest that keeps a merge of main from being reviewed
again. Only `codereview.gather`'s message is rebuilt.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import slicing
from clippa import cli, codereview

_gather = codereview.gather


def gather(cfg: dict, base: str, head: str, root: Path) -> dict:
    g = _gather(cfg, base, head, root)
    if not g:
        return g
    rc = cfg["codereview"]
    diff = codereview.git(root, "diff", "--no-color", f"{base}...{head}", "--", *rc["paths"])
    files, unreadable = codereview.read_files(root, head, g["names"])
    cut = slicing.slice_files(files, diff)
    user, left_out = codereview.message(diff, cut, rc["max_chars"], unreadable)
    shown = [n for n in cut if cut[n] != files[n] and n not in left_out]
    # clippa's heading says "whole file". Only after the diff, which could hold the same words.
    head_len = len(codereview.message(diff, {}, rc["max_chars"])[0])
    rest = user[head_len:]
    for name in shown:
        rest = rest.replace(f"## {name} (whole file, after the change)",
                            f"## {name} (after the change, cut to the parts near the diff; "
                            "the rest is left out, not removed)", 1)
    user = user[:head_len] + rest
    print(f"codereview: sliced {len(g['user']):,} characters to {len(user):,} "
          f"({len(shown)} files cut)", file=sys.stderr, flush=True)
    # A digest of its own: a full look at the same code is not "already reviewed" after a sliced
    # one, nor the reverse.
    return {**g, "user": user, "left_out": left_out, "sliced": shown, "digest": g["digest"] + "-sliced"}


_call = codereview.call


def call(cfg: dict, g: dict, dry_run: bool = False) -> tuple[str, dict]:
    """clippa's call, and a last line saying the review was of a cut request: the comment on the
    pull request would read the same as a full look's otherwise."""
    text, info = _call(cfg, g, dry_run)
    if text and g.get("sliced"):
        text += (f"\n\n_A sliced look (`run.py --slice`): {', '.join(g['sliced'])} sent cut to the "
                 "parts near the diff._")
    return text, info


if __name__ == "__main__":
    codereview.gather = gather
    codereview.call = call
    sys.argv = ["clippa", *sys.argv[1:]]
    cli.main()
