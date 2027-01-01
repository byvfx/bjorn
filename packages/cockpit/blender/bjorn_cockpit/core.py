"""The cockpit's logic (ADR-040), with no ``bpy`` in it.

The panel reaches the harness in two ways only: it runs the ``bjorn`` command with ``--json``
and ``--via cockpit`` and reads the one document it prints, and it reads the audit log's file.
One thing it hands to the machine: a click opens an approval's preview in the artist's own
viewer, and only a file `look_at` found to be a picture or a movie in the harness's folders.
It holds no API key, asks no model and changes no scene. Everything here runs under plain
Python 3.11, so it is tested without a Blender; ``ui.py`` is the part that draws.
"""

from __future__ import annotations

import dataclasses
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

VIA = "cockpit"
#: The panel is Blender's: of a file's matches it takes the Blender agent's.
DCC = "blender"
AUDIT_FILE = "audit.jsonl"
#: How much of the end of the audit log one read looks at.
AUDIT_TAIL_BYTES = 256_000
TEXT_MAX = 200

# A variable whose name says it is a secret is not handed to the command: it needs none.
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)
# Where the bus is may carry a password, and the command needs it.
_KEPT = {"NATS_URL"}

#: What a preview may be to be opened: pictures and movies. Nothing a viewer would run
#: something from (an SVG opens in a browser, a script runs) is one.
PREVIEW_TYPES = frozenset(
    ".avi .bmp .cin .dpx .exr .gif .hdr .jpeg .jpg .m4v .mkv .mov .mp4 .mxf .png .tif .tiff .webm .webp".split()
)
# The frame token of an image sequence's name, as the Nuke worker's frames.py has it, but for a
# "#" with a digit or a letter after it: that is a number, as in `take#2.png`, not a frame.
_FRAME = re.compile(r"(#+(?![#0-9A-Za-z])|%0?[0-9]*d)")
# As the orchestrator's path_map.ts: a root's name, then "://".
_LOGICAL = re.compile(r"[a-z0-9_]+://")


@dataclass(frozen=True)
class Settings:
    """Where the harness is. Only ``repo`` is needed; the rest default as the command's do."""

    repo: str = ""
    node: str = "node"
    agents: str = ""
    path_map: str = ""
    recipes: str = ""
    logs: str = ""

    def logs_dir(self) -> str:
        return self.logs or os.path.join(self.repo, "logs")

    def discovery(self) -> tuple[str, ...]:
        """What the shot of a file and its recipes were found with: another value, another answer."""
        return (self.repo, self.node, self.agents, self.path_map, self.recipes)


DEFAULTS_FILE = "defaults.json"
DEFAULT_FIELDS = ("repo", "node", "agents", "path_map", "recipes", "logs")


def read_defaults(path: str) -> dict[str, str]:
    """The folder settings a fresh install starts with, from the ``defaults.json`` packed beside
    the add-on. A missing or unreadable file, an unknown name or a value that is not text gives
    no default for it, never an error: the settings can still be typed in."""
    try:
        with open(path, encoding="utf-8") as file:
            loaded = json.load(file)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {name: value for name, value in loaded.items() if name in DEFAULT_FIELDS and isinstance(value, str) and value}


@dataclass(frozen=True)
class Answer:
    """One run of the command: its exit code (None when it did not run), document and error."""

    code: int | None
    document: dict | None = None
    error: str = ""


Runner = Callable[[Sequence[str], float], Answer]


def one_line(text: object, limit: int = TEXT_MAX) -> str:
    """Text from outside (a log, the command) as one line a label can show."""
    line = " ".join(str(text).split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def wrapped(text: str, width: int) -> tuple[str, ...]:
    """`text` as the lines of a panel `width` characters wide: Blender cuts a label that
    does not fit out of its middle, which loses the words that say what went wrong."""
    return tuple(textwrap.wrap(text, max(width, 12), break_long_words=True, break_on_hyphens=False)) or ("",)


def cut(text: str, width: int) -> tuple[str, ...]:
    """`text` as such lines with nothing left out, for a path: `wrapped` drops the blanks it
    breaks a line at, and how many there are is part of a file's name."""
    width = max(width, 12)
    return tuple(text[at : at + width] for at in range(0, len(text), width)) or ("",)


def child_env(environ: Mapping[str, str], settings: Settings) -> dict[str, str]:
    """The command's environment: ours without what is named like a secret, plus the paths."""
    env = {name: value for name, value in environ.items() if name in _KEPT or not _SECRET_NAME.search(name)}
    # pnpm's word for the folder a command was typed in: ours are absolute paths, run in the repo.
    env.pop("INIT_CWD", None)
    for name, value in (
        ("BJORN_AGENTS", settings.agents),
        ("BJORN_PATH_MAP", settings.path_map),
        ("BJORN_RECIPES", settings.recipes),
    ):
        if value:
            env[name] = os.path.abspath(value)
    return env


def bjorn_argv(settings: Settings, args: Sequence[str]) -> list[str]:
    """The command as ``pnpm bjorn`` runs it, but with no shell and no ``.cmd`` between."""
    return [
        settings.node or "node",
        "--import",
        "./tools/workspace-packages.mjs",
        "packages/cli/src/main.ts",
        *args,
        "--json",
        "--via",
        VIA,
    ]


def _document(stdout: str) -> dict | None:
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


#: How the command starts a line that is no error, such as an old variable still set (ADR-047).
_WARNING = "bjorn: warning: "


def _error(stderr: str, code: int) -> str:
    """Why the command failed: its own error line, never a warning printed before it."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    errors = [line for line in lines if not line.startswith(_WARNING)]
    for line in errors:
        if line.startswith("bjorn: "):
            return one_line(line[len("bjorn: ") :], 300)
    if code == 0:
        return ""
    if errors:
        return one_line(errors[-1], 300)
    return one_line(lines[-1][len("bjorn: ") :], 300) if lines else f"the bjorn command ended with code {code}"


def run_bjorn(
    settings: Settings,
    args: Sequence[str],
    timeout: float = 30.0,
    *,
    environ: Mapping[str, str] | None = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> Answer:
    """Run the command and read its document. Never raises: a failure is the answer's error."""
    if not settings.repo:
        return Answer(None, error="the Bjorn folder is not set: see the add-on's settings")
    if not os.path.isfile(os.path.join(settings.repo, "packages", "cli", "src", "main.ts")):
        return Answer(None, error=f"{settings.repo} is not a Bjorn checkout: see the add-on's settings")
    try:
        done = run(
            bjorn_argv(settings, args),
            cwd=settings.repo,
            env=child_env(os.environ if environ is None else environ, settings),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            # No console window flashing over the artist's work.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError:
        return Answer(None, error=f"Node was not found ({settings.node or 'node'}): name it in the add-on's settings")
    except subprocess.TimeoutExpired:
        return Answer(None, error=f"the bjorn command did not answer in {timeout:g} s")
    except OSError as error:
        return Answer(None, error=one_line(f"the bjorn command could not start: {error}", 300))
    return Answer(done.returncode, _document(done.stdout or ""), _error(done.stderr or "", done.returncode))


@dataclass(frozen=True)
class Shot:
    agent: str
    show: str
    sequence: str
    shot: str
    session_id: str
    #: The open file as the agent's template names it (a logical URI or a host path): what a
    #: send names as the run's workfile.
    workfile: str

    @property
    def target(self) -> str:
        return f"{self.show}/{self.sequence}/{self.shot}"


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def shot_of(answer: Answer) -> tuple[Shot | None, str]:
    """The shot ``bjorn where`` names for the open file, or why there is none."""
    matches = (answer.document or {}).get("matches")
    if not isinstance(matches, list):
        return None, answer.error or "the bjorn command gave no answer"
    for match in matches:
        if isinstance(match, dict) and match.get("dcc") == DCC:
            names = [_text(match.get(key)) for key in ("agent", "show", "sequence", "shot", "session_id", "workfile")]
            if all(names):
                return Shot(*names), ""
    return None, "this file is not a Blender workfile of a shot"


@dataclass(frozen=True)
class Recipe:
    name: str
    path: str
    description: str
    requires_approval: bool
    #: Parameters a run must give that the panel cannot: such a recipe is listed, not sent.
    needs: tuple[str, ...]


def recipes_of(answer: Answer) -> tuple[Recipe, ...]:
    listed = (answer.document or {}).get("recipes")
    found = []
    for item in listed if isinstance(listed, list) else []:
        if not isinstance(item, dict) or not _text(item.get("name")) or not _text(item.get("path")):
            continue
        parameters = item.get("parameters")
        needs = tuple(
            _text(parameter.get("name"))
            for parameter in (parameters if isinstance(parameters, list) else [])
            if isinstance(parameter, dict) and parameter.get("required") is True
        )
        found.append(
            Recipe(
                name=item["name"],
                path=item["path"],
                description=one_line(_text(item.get("description"))),
                requires_approval=item.get("requires_approval") is True,
                needs=needs,
            )
        )
    return tuple(found)


@dataclass(frozen=True)
class Worker:
    dcc: str
    state: str
    ok: bool


@dataclass(frozen=True)
class Status:
    """Whether an orchestrator serves the shot, and its sidecars."""

    serving: bool = False
    workers: tuple[Worker, ...] = ()
    message: str = "not checked yet"
    #: An orchestrator of the shot answered with an error (it is shutting down, say), or
    #: with something that could not be read.
    refused: bool = False
    #: The command answered, and no orchestrator did: known, where a timeout or a bus that
    #: is not reachable leaves it unknown.
    absent: bool = False


def status_of(answer: Answer) -> Status:
    replies = (answer.document or {}).get("replies")
    if not isinstance(replies, list):
        return Status(message=answer.error or "the bjorn command gave no answer")
    workers: list[Worker] = []
    refusal = ""
    for reply in replies:
        if not isinstance(reply, dict):
            continue
        error = reply.get("error")
        if isinstance(error, dict):
            data = error.get("data") if isinstance(error.get("data"), dict) else {}
            named = f"{_text(error.get('message'))} {_text(data.get('detail'))}".strip()
            refusal = one_line(named or "an orchestrator answered with an error")
            continue
        for worker in reply.get("workers") or []:
            if not isinstance(worker, dict):
                continue
            sidecar = worker.get("sidecar") if isinstance(worker.get("sidecar"), dict) else {}
            halted = worker.get("halted") is True
            state = "halted" if halted else _text(sidecar.get("status")) or "unknown"
            workers.append(Worker(_text(worker.get("dcc")) or "?", state, not halted and state in ("warm", "busy")))
    # An answer that could not be read came from someone: that is not nobody, and beside
    # answers that were read it means the workers listed may not be all of them.
    unread = (answer.document or {}).get("malformed")
    garbled = isinstance(unread, int) and not isinstance(unread, bool) and unread > 0
    if replies and garbled:
        note = f"{unread} answer{'' if unread == 1 else 's'} could not be read: this may not be every worker"
        refusal = f"{refusal}; {note}" if refusal else note
    if not replies:
        if garbled:
            return Status(message=answer.error or "an orchestrator answered, and its answer could not be read")
        return Status(message=answer.error or "no orchestrator serves this shot", absent=True)
    if refusal:
        # Beside another orchestrator's workers too: one of the answers was an error.
        return Status(serving=True, workers=tuple(workers), message=refusal, refused=True)
    return Status(serving=True, workers=tuple(workers), message="" if workers else "an orchestrator serves this shot, with no sidecars yet")


def status_note(status: Status) -> tuple[str, str]:
    """The status line of the panel and its kind: ``ok``, ``error`` or ``info``. A status
    nobody has asked for yet is not an error, and a refusal is not good news."""
    if status == Status():
        return status.message, "info"
    return status.message, "ok" if status.serving and not status.refused else "error"


@dataclass(frozen=True)
class Preview:
    """The picture or movie an approval request names, and whether it can be opened here."""

    #: As the request has it: this machine's path where the path map gives one.
    named: str
    #: The file a click opens; empty where none may be, and `why` says why not.
    file: str = ""
    why: str = ""
    #: `named` is an image sequence, and `file` its first frame.
    sequence: bool = False

    def shown(self, limit: int = 1000) -> str:
        """`named` on one line, and otherwise as it is: `one_line` would fold two spaces into
        one, which is another file's name."""
        line = "".join(mark if mark.isprintable() else "\ufffd" for mark in self.named)
        return line if len(line) <= limit else line[: limit - 1] + "…"


@dataclass(frozen=True)
class Approval:
    approval_id: str
    trace_id: str
    agent: str
    summary: str
    expires_at: str
    content_flags: tuple[str, ...]
    #: The shot it is of, `show/sequence/shot`: what a decision's message names.
    target: str = ""
    #: None where the event rendered none, or its scene was undone since (`approvals.md`).
    preview: Preview | None = None


def approvals_of(answer: Answer, shot: Shot) -> tuple[Approval, ...]:
    """The open requests of this shot: another shot's are not this panel's to decide."""
    listed = (answer.document or {}).get("open")
    found = []
    for item in listed if isinstance(listed, list) else []:
        if not isinstance(item, dict):
            continue
        if (item.get("show"), item.get("sequence"), item.get("shot")) != (shot.show, shot.sequence, shot.shot):
            continue
        approval_id, trace_id = _text(item.get("approval_id")), _text(item.get("trace_id"))
        if not approval_id or not trace_id:
            continue
        flags = item.get("content_flags")
        preview = _text(item.get("preview_path")) or _text(item.get("preview_uri"))
        found.append(
            Approval(
                approval_id=approval_id,
                trace_id=trace_id,
                agent=one_line(_text(item.get("agent")), 60),
                summary=one_line(_text(item.get("action_summary"))),
                expires_at=_text(item.get("expires_at")),
                content_flags=tuple(one_line(flag, 40) for flag in (flags if isinstance(flags, list) else [])),
                target=shot.target,
                preview=Preview(preview) if preview else None,
            )
        )
    return tuple(found)


def _platform(environ: Mapping[str, str]) -> str:
    """This machine's column of the path map, as the harness picks it; "" where it has none."""
    if sys.platform == "win32":
        return "win32"
    if sys.platform.startswith("linux"):
        return "wsl2" if environ.get("WSL_DISTRO_NAME") or "microsoft" in platform.release().lower() else "linux"
    return ""


def preview_roots(settings: Settings, environ: Mapping[str, str] | None = None) -> tuple[tuple[str, ...], str]:
    """The folders a preview may be opened from, and why there are none: the path map's roots on
    this machine, and the orchestrator's scratch folder where the map names none."""
    env = child_env(os.environ if environ is None else environ, settings)
    path = os.path.join(settings.repo, env.get("BJORN_PATH_MAP") or os.path.join("packages", "orchestrator", "config", "path_map.json"))
    try:
        with open(path, encoding="utf-8") as file:
            listed = json.load(file)["roots"]
        mounts = {root: places.get(_platform(env)) for root, places in listed.items()}
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as error:
        return (), one_line(f"the path map {path} could not be read ({type(error).__name__})")
    if not mounts.get("scratch"):
        mounts["scratch"] = os.path.join(tempfile.gettempdir(), "vfx-harness-scratch")
    # A bare drive is its top folder, as path_map.ts reads it; to Windows it is a relative path.
    folders = [f"{mount}/" if re.fullmatch("[A-Za-z]:", str(mount)) else mount for mount in mounts.values()]
    return tuple(folder for folder in folders if isinstance(folder, str) and os.path.isabs(folder)), ""


def _under(path: str, roots: Sequence[str]) -> bool:
    """Whether `path` is inside one of `roots`, by their names alone: nothing is looked up."""
    inside = os.path.normcase(os.path.normpath(path))
    return any(inside.startswith(os.path.normcase(os.path.normpath(root)).rstrip(os.sep) + os.sep) for root in roots)


def _is_viewable(path: str) -> bool:
    name = os.path.basename(path)
    # On Windows "a.exe:b.png" is a stream of a.exe.
    return os.path.splitext(name)[1].lower() in PREVIEW_TYPES and not (os.name == "nt" and ":" in name)


def _first_frame(path: str) -> str:
    """The lowest frame on disk of the sequence `path` names, "" where there is none."""
    folder, name = os.path.split(path)
    parts = _FRAME.split(os.path.normcase(name))
    if len(parts) == 1:
        return ""
    # Every other part is a token, and each stands for the same frame.
    frame = re.compile("".join("(-?[0-9]+)" if at % 2 else re.escape(part) for at, part in enumerate(parts)))
    widths = [len(token) if token.startswith("#") else int(token[1:-1] or 0) for token in parts[1::2]]
    found = []
    for item in os.listdir(folder):
        match = frame.fullmatch(os.path.normcase(item))
        if not match:
            continue
        number = int(match[1])
        if number == 0 and "-" in match[1]:
            continue  # C writes no minus zero
        # As wide as C writes it: `out.1.exr` is no frame of `out.%04d.exr`, but of another sequence.
        if all(int(text) == number and len(text) == max(width, len(str(number))) for text, width in zip(match.groups(), widths, strict=True)):
            found.append((number, os.path.join(folder, item)))
    return next((file for _, file in sorted(found) if os.path.isfile(file)), "")


def look_at(preview: Preview, roots: Sequence[str], problem: str = "") -> Preview:
    """`preview` with the file a click may open, or why none may be.

    The path came over the bus and opening hands it to the operating system, so it is opened
    only if it is a picture or a movie, is there, and lies in one of `roots`. Its name is judged
    first: a path outside them (`//host/share/x.png`) is not so much as looked for. Then what it
    leads to is judged again, since a link inside a root can point anywhere, and it is that
    file which is opened."""
    named = preview.named
    if problem:
        return Preview(named, why=problem)
    if _LOGICAL.match(named):
        return Preview(named, why="the path map has no folder for it on this machine")
    outside = "it is not in a folder of the path map or the scratch folder"
    if not _under(named, roots):
        return Preview(named, why=outside)
    unknown = "it is not a picture or a movie the panel knows"
    if not _is_viewable(named):
        return Preview(named, why=unknown)
    try:
        # Looked up as it was named, not as its text folds: past a link, `latest/..` is not the
        # folder that holds `latest`.
        there = os.path.isfile(named)
        # A "#" may be part of a name: a file that was there and is gone is not a sequence now.
        was_a_file = bool(preview.file) and not preview.sequence
        file = named if there else "" if was_a_file else _first_frame(named)
        if not file:
            return Preview(named, why="the file is not there")
        real = os.path.realpath(file)
        # The root that holds the name comes first: another may be a share that is away, and
        # resolving it would hold the click until the network gives up.
        nearest = sorted(roots, key=lambda root: not _under(named, [root]))
        if not any(_under(real, [os.path.realpath(root)]) for root in nearest):
            return Preview(named, why=outside)
    except FileNotFoundError:
        return Preview(named, why="the file is not there")
    except (OSError, ValueError) as error:
        return Preview(named, why=one_line(f"it could not be looked at: {getattr(error, 'strerror', None) or error}"))
    if not _is_viewable(real):
        return Preview(named, why=unknown)
    return Preview(named, file=real, sequence=not there)


def with_previews(approvals: tuple[Approval, ...], settings: Settings) -> tuple[Approval, ...]:
    """The requests with their previews looked at: file reads, so never while Blender draws."""
    if not any(approval.preview for approval in approvals):
        return approvals
    roots, problem = preview_roots(settings)
    return tuple(
        dataclasses.replace(approval, preview=look_at(approval.preview, roots, problem)) if approval.preview else approval
        for approval in approvals
    )


def start_file(path: str) -> None:
    """Open a file in what this machine opens its type with. Raises OSError where it cannot."""
    if sys.platform == "win32":
        os.startfile(path)
        return
    # The path is absolute, so it cannot be taken for a flag.
    command = ["open" if sys.platform == "darwin" else "xdg-open", path]
    quiet = subprocess.DEVNULL
    env = {name: value for name, value in child_env(os.environ, Settings()).items() if name not in _KEPT}
    started = subprocess.Popen(command, env=env, stdin=quiet, stdout=quiet, stderr=quiet)
    try:
        code = started.wait(1.0)
    except subprocess.TimeoutExpired:
        return  # some viewers hold the command until they are closed
    if code != 0:
        raise OSError(f"{command[0]} ended with code {code}")


def open_preview(approval: Approval, settings: Settings, start: Callable[[str], None] | None = None) -> str:
    """Open the request's preview, and say why where it was not. It is looked at again here: the
    panel's answer is from its last refresh, and the file or the settings may have changed."""
    if approval.preview is None:
        return "the request names no preview"
    preview = look_at(approval.preview, *preview_roots(settings))
    if not preview.file:
        return preview.why
    try:
        (start or start_file)(preview.file)
    except OSError as error:
        return one_line(error.strerror or error)
    return ""


def recipes_note(shown: Snapshot) -> tuple[str, str]:
    """What the panel says above the recipes, and its kind. A list not read yet is not an
    empty list."""
    if shown.recipes_message:
        return shown.recipes_message, "error"
    if not shown.recipes_listed:
        return "reading the recipes…", "info"
    if not shown.recipes and shown.shot is not None:
        return f"No recipes for {shown.shot.agent}", "info"
    return "", "info"


def send_args(recipe_path: str, shot: Shot) -> list[str]:
    """A run of the recipe for the shot, in the file that is open. The run names its workfile:
    a session keeps the last file an event named (5.12), and an earlier `bjorn run
    --workfile` of another file would otherwise have the agent work there, not in the scene
    the artist has just saved."""
    return [
        "run",
        f"--recipe={recipe_path}",
        f"--param=show={shot.show}",
        f"--param=sequence={shot.sequence}",
        f"--param=shot={shot.shot}",
        f"--workfile={shot.workfile}",
    ]


def send_job(recipe: Recipe, shot: Shot) -> str:
    """The queue's name for one send: the same recipe for the same shot, pressed twice, is one
    send; the same recipe for another shot is another."""
    return f"send:{shot.session_id}:{recipe.path}"


def decide_args(decision: str, approval: Approval, reason: str = "") -> list[str]:
    """``approve`` or ``reject`` of one request, named by its id so no other is answered."""
    if decision not in ("approve", "reject"):
        raise ValueError(f"not a decision: {decision}")
    reason = reason.strip()
    if decision == "reject" and not reason:
        raise ValueError("a rejection needs a reason")
    # Each value rides on its flag: one that starts with a dash is still a value, not a flag.
    args = [decision, approval.trace_id, f"--approval={approval.approval_id}"]
    return [*args, f"--reason={reason}"] if reason else args


def send_choice(has_file: bool, dirty: bool) -> str:
    """What a click on a recipe does: the agent reads the file on disk, not the open scene."""
    if not has_file:
        return "no_file"
    return "ask" if dirty else "send"


@dataclass(frozen=True)
class ActivityLine:
    time: str
    text: str
    level: str


def _belongs(entry: dict, shot: Shot) -> bool:
    """A line of one of the shot's own sessions (`pi_sess_<dcc>_<show>_<sequence>_<shot>`).

    A line that names no session is nobody's here: a trace id holds the shot's names too, but
    between other words, where show "SYNTH" cannot be told from the end of show "OLD_SYNTH".
    Every line the orchestrator writes for an event names its session."""
    names = f"_{shot.show}_{shot.sequence}_{shot.shot}"
    # A DCC's name has no underscore, so show "B" is not taken for the end of show "A_B".
    return re.fullmatch(r"pi_sess_[a-z0-9]+" + re.escape(names), _text(entry.get("session_id"))) is not None


def _clock(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%H:%M:%S")
    except ValueError:
        return ""


def _decision_text(data: dict) -> str:
    """A decision, and what became of the held call (the host's words: held, expired, ran)."""
    decision = _text(data.get("decision")) or "decision"
    by = _text(data.get("decision_by"))
    said = f"approval {decision}{' by ' + by if by else ''}"
    if data.get("held") is False:
        return f"{said}: nothing was waiting for it"
    action = _text(data.get("action"))
    if data.get("expired") is True:
        return f"{said}, too late (it had expired), not run: {action}"
    if decision == "approved" and data.get("ran") is False:
        return f"{said}, but it failed: {action}"
    return f"{said}: {action}"


def _activity_text(entry: dict) -> str:
    kind = _text(entry.get("kind"))
    data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
    dcc = _text(entry.get("dcc"))
    who = f"{dcc}: " if dcc else ""
    if kind == "event_received":
        topic = _text(data.get("topic")) or "?"
        attempt = data.get("attempt")
        again = isinstance(attempt, int) and not isinstance(attempt, bool) and attempt > 1
        if entry.get("outcome") == "error":
            # The same kind, written when the turn failed: why, and when it is tried again.
            retry = data.get("retry_in_ms")
            wait = f", retry in {retry / 1000:g} s" if isinstance(retry, (int, float)) and not isinstance(retry, bool) else ""
            return f"{who}event failed{f' (attempt {attempt})' if isinstance(attempt, int) else ''}{wait}: {_text(data.get('error')) or topic}"
        if data.get("waits") is True:
            return f"{who}event waits, its session is busy: {topic}"
        return f"{who}event received{f' again (attempt {attempt})' if again else ''}: {topic}"
    if kind == "rpc_call":
        method = _text(entry.get("method")) or "call"
        if entry.get("outcome") != "error":
            return f"{who}{method} ok"
        # The reason's token and its words; a call that failed without them still has the
        # error's name (a timeout, a worker that went away).
        why = " ".join(part for part in (_text(data.get("detail")), _text(data.get("reason"))) if part) or _text(data.get("error"))
        return f"{who}{method} failed{': ' + why if why else ''}"
    if kind == "approval_decision":
        return _decision_text(data)
    if kind == "dlq_routed":
        return f"given up: {_text(data.get('reason')) or 'see the audit log'}"
    if kind == "sidecar_respawn":
        # The line is written at the crash: a restart is still to come, or will not come.
        why = f" ({_text(data.get('reason'))})" if _text(data.get("reason")) else ""
        if data.get("halted") is True or data.get("circuit_open") is True or entry.get("outcome") == "error":
            crashes = data.get("crashes")
            count = f" after {crashes} crash{'' if crashes == 1 else 'es'}" if isinstance(crashes, int) else ""
            return f"{who}sidecar halted{count}{why}: not restarted"
        attempt = data.get("attempt")
        return f"{who}sidecar crashed{why}, restart{f' {attempt}' if isinstance(attempt, int) else ''} to come"
    if kind == "checkpoint_rollback":
        if entry.get("outcome") == "error":
            return f"{who}the rollback to the last checkpoint failed"
        if data.get("rolled_back") is False:
            return f"{who}session taken over, with no checkpoint to roll back to"
        return f"{who}rolled back to the last checkpoint"
    if kind == "llm_escalation":
        return f"escalated to {_text(data.get('model')) or 'another model'}"
    if kind == "cloud_escalation_blocked":
        return "a cloud model was asked for and refused"
    return kind.replace("_", " ") or "?"


#: Calls the host makes around every step of an agent's work. One that went well says
#: nothing an artist asks about, and a run has more of them than of everything else.
ROUTINE = frozenset({"worker.ping", "scene.checkpoint", "scene.inspect"})


def _routine(entry: dict) -> bool:
    return entry.get("kind") == "rpc_call" and entry.get("method") in ROUTINE and entry.get("outcome") != "error"


def read_activity(logs_dir: str, shot: Shot, limit: int = 12, max_bytes: int = AUDIT_TAIL_BYTES) -> tuple[ActivityLine, ...]:
    """The lines of `read_audit`, or none where the log could not be read."""
    return read_audit(logs_dir, shot, limit, max_bytes)[0] or ()


def read_audit(logs_dir: str, shot: Shot, limit: int = 12, max_bytes: int = AUDIT_TAIL_BYTES) -> tuple[tuple[ActivityLine, ...] | None, str]:
    """The shot's latest audit lines, newest first: events, the calls that change or check a
    scene, and whatever failed. The routine calls that went well are left out.

    Reads the end of today's file only; a line it cannot read is passed over. With the
    lines comes why there may be none: a folder with no audit log is not a quiet day, and a
    log that could not be read gives no lines at all (None), where a quiet day gives ().
    """
    path = os.path.join(logs_dir, AUDIT_FILE)
    try:
        with open(path, "rb") as file:
            size = file.seek(0, os.SEEK_END)
            start = max(0, size - max_bytes)
            file.seek(start)
            raw = file.read()
    except FileNotFoundError:
        return (), f"No audit log in {logs_dir}: nothing ran today, or the Logs folder setting names another folder"
    except OSError as error:
        return None, one_line(f"The audit log in {logs_dir} could not be read: {error.strerror or error}")
    lines = raw.split(b"\n")
    if start > 0:
        lines = lines[1:]  # the first is the end of a line
    found: list[ActivityLine] = []
    for line in reversed(lines):
        if len(found) >= limit:
            break
        try:
            entry = json.loads(line.decode("utf-8"))
        except ValueError:
            continue
        if not isinstance(entry, dict) or _routine(entry) or not _belongs(entry, shot):
            continue
        level = _text(entry.get("level"))
        found.append(ActivityLine(_clock(_text(entry.get("ts"))), one_line(_activity_text(entry)), level if level in ("warn", "error") else "info"))
    return tuple(found), ""


@dataclass(frozen=True)
class Snapshot:
    """What the panel draws. Replaced whole, never changed in place."""

    file: str = ""
    shot: Shot | None = None
    shot_message: str = "save the scene as a shot's layout file to begin"
    recipes: tuple[Recipe, ...] = ()
    #: Why there are no recipes, or fewer than the folder has files.
    recipes_message: str = ""
    #: Whether the command gave a list of recipes: until it has, a refresh asks again.
    recipes_listed: bool = False
    status: Status = Status()
    approvals: tuple[Approval, ...] = ()
    #: Why the approvals shown may not be the open ones: the last listing failed.
    approvals_message: str = ""
    activity: tuple[ActivityLine, ...] = ()
    activity_message: str = ""
    #: What the last send or decision came to.
    message: str = ""
    message_is_error: bool = False
    refreshed_at: float | None = None
    #: The settings the shot and the recipes were found with (`Settings.discovery`).
    found_with: tuple[str, ...] = ()


class Cockpit:
    """The panel's state, and the one thread that runs the command so the UI never waits.

    ``refresh``, ``send`` and ``decide`` do the work where they are called; ``submit`` runs one
    of them on the worker thread. The panel reads ``snapshot`` and asks ``take_changed``.
    """

    def __init__(self, run: Callable[[Settings, Sequence[str], float], Answer] = run_bjorn) -> None:
        self._run = run
        self._lock = threading.Lock()
        self._snapshot = Snapshot()
        self._changed = False
        self._jobs: list[tuple[str, Callable[[], None]]] = []
        self._wake = threading.Condition(self._lock)
        self._thread: threading.Thread | None = None
        self._working = ""
        self._closed = False

    @property
    def snapshot(self) -> Snapshot:
        with self._lock:
            return self._snapshot

    @property
    def busy(self) -> bool:
        with self._lock:
            return bool(self._working) or bool(self._jobs)

    def take_changed(self) -> bool:
        """True once after the snapshot changed or a job ended: the panel redraws."""
        with self._lock:
            changed, self._changed = self._changed, False
            return changed

    def _set(self, **changes: object) -> Snapshot:
        with self._lock:
            self._snapshot = dataclasses.replace(self._snapshot, **changes)
            self._changed = True
            return self._snapshot

    def refresh(self, settings: Settings, file: str, limit: int = 12) -> Snapshot:
        """Everything the panel shows, read again. The shot is asked once per file and settings."""
        now = self.snapshot
        if file != now.file or now.shot is None or now.found_with != settings.discovery():
            if not file:
                self._set(file="", shot=None, shot_message=Snapshot.shot_message, recipes=(), recipes_message="", recipes_listed=False, status=Status(), approvals=(), approvals_message="", activity=(), activity_message="", found_with=settings.discovery())
            else:
                shot, message = shot_of(self._run(settings, ["where", file], 20.0))
                self._set(file=file, shot=shot, shot_message=message, recipes=(), recipes_message="", recipes_listed=False, status=Status(), approvals=(), approvals_message="", activity=(), activity_message="", found_with=settings.discovery())
        shot = self.snapshot.shot
        if shot is not None and not self.snapshot.recipes_listed:
            # A run that gave no list (a timeout, a folder it could not read) is not an empty
            # list: it is asked again by the next refresh.
            answer = self._run(settings, ["recipes", "--agent", shot.agent], 20.0)
            document = answer.document or {}
            listed = isinstance(document.get("recipes"), list)
            unreadable = document.get("unreadable")
            gaps = len(unreadable) if isinstance(unreadable, list) else 0
            note = f"{gaps} file{'' if gaps == 1 else 's'} of the recipes folder {'is' if gaps == 1 else 'are'} not a recipe" if gaps else ""
            self._set(
                recipes=recipes_of(answer),
                recipes_listed=listed,
                recipes_message=note if listed else f"the recipes could not be listed: {answer.error or 'no answer'}",
            )
        if shot is None:
            return self._set(refreshed_at=time.time())
        status = status_of(self._run(settings, ["workers", "status", "--target", shot.target], 20.0))
        listing = self._run(settings, ["approve"], 30.0)
        if isinstance((listing.document or {}).get("open"), list):
            approvals, approvals_message = with_previews(approvals_of(listing, shot), settings), ""
        else:
            # No list is not an empty list: the requests last read stay, and the panel says so.
            # Their files are looked at again all the same.
            approvals = with_previews(self.snapshot.approvals, settings)
            approvals_message = f"the approvals could not be read: {listing.error or 'no answer'}"
        # A log that could not be read is not an empty one: the lines last read stay.
        activity, note = read_audit(settings.logs_dir(), shot, limit)
        return self._set(
            status=status,
            approvals=approvals,
            approvals_message=approvals_message,
            activity=self.snapshot.activity if activity is None else activity,
            activity_message=note,
            refreshed_at=time.time(),
        )

    def read_activity(self, settings: Settings, limit: int = 12) -> None:
        """The audit log alone, which costs no run of the command."""
        shot = self.snapshot.shot
        if shot is None:
            return
        activity, note = read_audit(settings.logs_dir(), shot, limit)
        if activity is None:
            activity = self.snapshot.activity
        if activity != self.snapshot.activity or note != self.snapshot.activity_message:
            self._set(activity=activity, activity_message=note)

    def send(self, settings: Settings, recipe: Recipe, shot: Shot | None) -> bool:
        """Send `recipe` for `shot`: the shot the panel showed when the button was pressed, which
        the caller read then. The snapshot may be another file's by the time this runs."""
        if shot is None:
            self._set(message="there is no shot to send for", message_is_error=True)
            return False
        if recipe.needs:
            self._set(message=f"{recipe.name} needs {', '.join(recipe.needs)}: run it with bjorn run", message_is_error=True)
            return False
        answer = self._run(settings, send_args(recipe.path, shot), 30.0)
        if answer.code != 0 or answer.document is None:
            self._set(message=f"{recipe.name} was not sent for {shot.target}: {answer.error or 'no answer'}", message_is_error=True)
            return False
        gate = ", an export in it will wait for approval" if answer.document.get("requires_approval") is True else ""
        # Sent is on the bus, not at work: with nobody serving the shot it waits there.
        now = self.snapshot
        if now.shot == shot and now.status.absent:
            gate += ". No orchestrator serves this shot: it waits until one does"
        # The message names its shot: by now the panel may show another file's.
        self._set(message=f"sent {recipe.name} for {shot.target}{gate}", message_is_error=False)
        return True

    def decide(self, settings: Settings, decision: str, approval: Approval, reason: str = "") -> bool:
        try:
            args = decide_args(decision, approval, reason)
        except ValueError as error:
            self._set(message=str(error), message_is_error=True)
            return False
        of = f" for {approval.target}" if approval.target else ""
        answer = self._run(settings, args, 30.0)
        if answer.code != 0:
            self._set(message=f"not decided{of}: {answer.error or 'no answer'}", message_is_error=True)
            return False
        word = "approved" if decision == "approve" else "rejected"
        left = tuple(item for item in self.snapshot.approvals if item.approval_id != approval.approval_id)
        self._set(message=f"{word}{of}: {approval.summary}", message_is_error=False, approvals=left)
        return True

    def submit(self, name: str, job: Callable[[], None]) -> bool:
        """Queue a job for the worker thread. A job of a name already waiting or running is not
        queued again: a second click on Send while the first is going out is one send."""
        with self._wake:
            if self._closed or name == self._working or any(queued == name for queued, _ in self._jobs):
                return False
            self._jobs.append((name, job))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._work, name="bjorn-cockpit", daemon=True)
                self._thread.start()
            self._wake.notify()
            return True

    def _work(self) -> None:
        while True:
            with self._wake:
                while not self._jobs and not self._closed:
                    self._wake.wait()
                if self._closed:
                    return
                name, job = self._jobs.pop(0)
                self._working = name
            try:
                job()
            except Exception as error:  # noqa: BLE001 - a job that breaks must not end the thread
                self._set(message=one_line(f"the panel failed: {error}"), message_is_error=True)
            finally:
                with self._lock:
                    self._working = ""
                    self._changed = True

    def close(self) -> None:
        """Stop taking jobs; the thread ends after the one it is on."""
        with self._wake:
            self._closed = True
            self._jobs.clear()
            self._wake.notify_all()

    def join(self, timeout: float = 5.0) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
