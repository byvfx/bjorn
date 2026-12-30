"""The outside review of a branch (AGENTS.md, Checks): clippa's `codereview` with this
project's prompt and paths. One model call on the diff against the base plus the changed files.

    uv run python tools/codereview/run.py --dry-run        what would be sent, and its cost
    uv run python tools/codereview/run.py --pr 1           Astra, posted on the pull request
    uv run python tools/codereview/run.py --model qwen     Qwen, printed (a second opinion)
    uv run python tools/codereview/run.py --slice --pr 1   the long files cut to what is near
                                                           the diff (slicing.py): about half the cost
                                                           where long files change in places

Needs the `clippa` command and its OpenRouter key (clippa's own config). clippa keeps one review
comment on a pull request and edits it in place, so only the default model is posted.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

# abspath, not resolve(): on a mapped network drive resolve() gives the UNC path, which
# neither cmd.exe nor git on Windows takes as a working directory.
HERE = Path(os.path.abspath(__file__)).parent
ROOT = HERE.parents[1]

MODELS = {
    "astra": "openrouter:openai/gpt-6.3-astra",  # the posted review (AGENTS.md, Checks)
    "grok": "openrouter:x-ai/grok-4.7",
    "deepseek": "openrouter:deepseek/deepseek-v4.1-flash-1017",
    "qwen": "openrouter:qwen/qwen4-max",
}
POSTED = "astra"  # the user, 2026-12-18
PROMPT_VERSION = "v2"  # codereview_v2.md, beside this file

# What is sent: the code, and the spec to judge it by (a pull request that changes the spec and
# no code gets no review: AGENTS.md, Checks). The fixtures are left out: with them the files no longer fit in one
# call and clippa sends the diff alone, without the spec in full.
PATHS = [
    "packages/",
    "tests/",
    "infra/",
    "tools/",
    "recipes/",
    ".github/",
    ".claude/workflows/",
    ".oxlintrc.json",
    "pyproject.toml",
    "package.json",
    "pnpm-workspace.yaml",
    "tsconfig.json",
    "vitest.config.ts",
    "docs/ARCHITECTURE_SPEC.md",
    ":(exclude)tests/contract/fixtures",
]


def output(*command: str) -> str:
    return subprocess.run(
        command, cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.strip()


def clippa_python(clippa: str) -> str:
    """The Python clippa runs on, for `sliced.py`: $CLIPPA_PYTHON, else the one beside the
    clippa.exe that the command (an exe, or a .cmd or shell shim naming one) starts."""
    if found := os.environ.get("CLIPPA_PYTHON"):
        return found
    exe = Path(clippa)
    if exe.suffix.lower() != ".exe":
        shim = exe.read_text(encoding="utf-8", errors="replace") if exe.is_file() else ""
        named = re.search(r"""["']([^"']*clippa(?:\.exe)?)["']""", shim)
        exe = Path(named[1]) if named else exe
    # Git Bash shims name /c/... paths
    if re.match(r"^/[a-zA-Z]/", str(exe.as_posix())) and os.name == "nt":
        exe = Path(f"{exe.as_posix()[1]}:{exe.as_posix()[2:]}")
    for name in ("python.exe", "python"):
        if (exe.parent / name).is_file():
            return str(exe.parent / name)
    raise FileNotFoundError(f"no Python beside {exe}: set CLIPPA_PYTHON to clippa's own Python")


def repository() -> str:
    """owner/name of the origin remote."""
    url = output("git", "remote", "get-url", "origin").rstrip("/").removesuffix(".git")
    return "/".join(url.replace(":", "/").split("/")[-2:])


def main() -> int:
    parser = argparse.ArgumentParser(
        description="The outside review of this branch: clippa's codereview with Bjorn's prompt."
    )
    parser.add_argument("--model", choices=sorted(MODELS), default=POSTED)
    parser.add_argument("--pr", type=int, metavar="N", help="post the review on pull request N")
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--head", default="HEAD", help="the commit reviewed (not with --pr)")
    parser.add_argument("--slice", action="store_true",
                        help="cut the long changed files to what is near the diff (slicing.py)")
    parser.add_argument("--dry-run", action="store_true", help="no model call: size and cost")
    args = parser.parse_args()

    if args.pr is not None and args.model != POSTED:
        parser.error(f"only {POSTED}'s review is posted (one comment per pull request)")
    if args.pr is not None and args.head != "HEAD":
        parser.error("--pr posts a review of what was pushed: leave --head out")
    clippa = shutil.which("clippa")  # the full path: on Windows it may be a script, not an exe
    if clippa is None:
        parser.error("the clippa command is not on PATH")
    if not (HERE / f"codereview_{PROMPT_VERSION}.md").is_file():
        parser.error(f"codereview_{PROMPT_VERSION}.md is not beside this script")

    env = {
        **os.environ,
        "CLIPPA_PATHS_PROMPTS": str(HERE),
        "CLIPPA_CODEREVIEW_PATHS": json.dumps(PATHS),
        "CLIPPA_CODEREVIEW_REVIEWER": MODELS[args.model],
        "CLIPPA_CODEREVIEW_EFFORT": "high",
        # Pinned: with another version clippa would not find the file here and would fall back
        # to its own prompt, which describes another project.
        "CLIPPA_CODEREVIEW_PROMPT_VERSION": PROMPT_VERSION,
        # clippa's default (600,000) is already passed by a phase-sized branch, and a file over
        # the limit goes as its diff alone. Astra, DeepSeek and Qwen take a million tokens,
        # Grok half that: 1,200,000 characters is about 300,000 tokens.
        "CLIPPA_CODEREVIEW_MAX_CHARS": "1200000",
        "PYTHONIOENCODING": "utf-8",
    }
    subprocess.run(["git", "fetch", "--quiet", "origin"], cwd=ROOT, check=False)
    command = [clippa]
    if args.slice:
        try:
            command = [clippa_python(clippa), str(HERE / "sliced.py")]
        except (OSError, FileNotFoundError) as e:
            parser.error(str(e))
    command += ["codereview", "--base", args.base, "--head", args.head]
    if args.dry_run:
        command.append("--dry-run")
    elif args.pr is not None:
        # What is posted must be a review of what the pull request holds.
        try:
            pushed = output("git", "rev-parse", "@{upstream}")
        except subprocess.CalledProcessError:
            parser.error("this branch has no upstream: push it before posting a review")
        if pushed != output("git", "rev-parse", "HEAD"):
            parser.error("HEAD is not what was pushed: push (or pull) before posting a review")
        command += ["--pr", str(args.pr), "--repo", repository()]
        if not (env.get("GITHUB_TOKEN") or env.get("GH_TOKEN")):
            try:
                env["GH_TOKEN"] = output("gh", "auth", "token")
            except (OSError, subprocess.CalledProcessError):
                parser.error("no GitHub token: set GH_TOKEN or sign in with `gh auth login`")

    started = time.monotonic()
    status = subprocess.run(command, cwd=ROOT, env=env, check=False).returncode
    minutes, seconds = divmod(round(time.monotonic() - started), 60)
    sliced = ", sliced" if args.slice else ""
    print(f"codereview: {MODELS[args.model]}{sliced} took {minutes} min {seconds} s", file=sys.stderr)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
