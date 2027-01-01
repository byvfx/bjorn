"""The cockpit's logic (ADR-040) under plain Python: what it asks of the bjorn command, what it
makes of the answers and of the audit log, and what it hands the command's process.

The last tests run the real command with Node (skipped where there is none, or one older than
22); none needs the bus.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "packages" / "cockpit" / "blender"))

from bjorn_cockpit import core  # noqa: E402

SHOT = core.Shot("blender_agent", "SYNTH", "s000", "sh000", "pi_sess_blender_SYNTH_s000_sh000", "shows://x")
MATCH = {"agent": "blender_agent", "dcc": "blender", "show": "SYNTH", "sequence": "s000", "shot": "sh000", "workfile": "shows://x", "session_id": SHOT.session_id}
SWEEP = {"name": "sweep", "path": "/r/sweep.yaml", "target_agent": "blender_agent", "topic": "t", "description": "Check\nthe layout", "requires_approval": True, "parameters": [{"name": "collection", "type": "string", "required": False}]}
STAGE = {"name": "stage", "path": "/r/stage.yaml", "target_agent": "blender_agent", "topic": "t", "description": "d", "requires_approval": False, "parameters": [{"name": "artifact_uri", "type": "string", "required": True}]}
REQUEST = {"approval_id": "apr_1", "trace_id": "trc_1", "agent": "blender_agent", "show": "SYNTH", "sequence": "s000", "shot": "sh000", "action_summary": "export the layout", "expires_at": "2099-01-01T00:00:00Z", "content_flags": ["nda"]}


def checkout(tmp_path: Path) -> core.Settings:
    """A folder that passes for a checkout, for the tests that never start the command."""
    main = tmp_path / "repo" / "packages" / "cli" / "src" / "main.ts"
    main.parent.mkdir(parents=True)
    main.write_text("")
    return core.Settings(repo=str(tmp_path / "repo"))


class TestTheCommandsProcess:
    def test_the_command_is_node_on_the_source_with_json_and_via_and_no_shell(self) -> None:
        argv = core.bjorn_argv(core.Settings(repo="/b", node="/opt/node"), ["where", "a file & more.blend"])
        assert argv == ["/opt/node", "--import", "./tools/workspace-packages.mjs", "packages/cli/src/main.ts", "where", "a file & more.blend", "--json", "--via", "cockpit"]

    def test_nothing_named_like_a_secret_reaches_the_command_but_the_bus_address_does(self) -> None:
        environ = {
            "PATH": "/bin",
            "OPENROUTER_API_KEY": "sk-secret",
            "VFX_SIDECAR_AUTH_TOKEN": "t",
            "Github_Token": "g",
            "DB_PASSWORD": "p",
            "AWS_SECRET_ACCESS_KEY": "a",
            "NATS_URL": "nats://u:pw@host:4222",
            "NATS_PORT": "4223",
            "BJORN_USER": "maya",
            "INIT_CWD": "/elsewhere",
        }
        env = core.child_env(environ, core.Settings(repo="/b", agents="live/agents.json"))
        assert env == {
            "PATH": "/bin",
            "NATS_URL": "nats://u:pw@host:4222",
            "NATS_PORT": "4223",
            "BJORN_USER": "maya",
            "BJORN_AGENTS": os.path.abspath("live/agents.json"),
        }

    def test_a_run_reads_the_last_document_and_the_harness_line(self, tmp_path: Path) -> None:
        settings = checkout(tmp_path)
        seen = {}

        def run(argv, **kwargs):
            seen.update(kwargs, argv=argv)
            return subprocess.CompletedProcess(argv, 1, stdout='$ node x\n{"old": 1}\nnot json {\n{"replies": [], "malformed": 0}\n', stderr="(node:1) Warning: SQLite\nbjorn: no orchestrator is running: start one\n")

        answer = core.run_bjorn(settings, ["workers", "status"], 7.0, environ={"A_KEY": "x", "PATH": "p"}, run=run)
        assert answer == core.Answer(1, {"replies": [], "malformed": 0}, "no orchestrator is running: start one")
        assert seen["cwd"] == settings.repo and seen["timeout"] == 7.0 and seen["env"] == {"PATH": "p"}
        assert seen["stdin"] == subprocess.DEVNULL and "shell" not in seen

    def test_a_warning_never_stands_for_the_error(self, tmp_path: Path) -> None:
        settings = checkout(tmp_path)
        warning = "bjorn: warning: HARNESS_USER is no longer read: set BJORN_USER (ADR-047)"

        def answering(code: int, stderr: str):
            return lambda argv, **kwargs: subprocess.CompletedProcess(argv, code, stdout="{}\n", stderr=stderr)

        for stderr in (f"{warning}\nbjorn: /s/a.blend is no agent's workfile\n", f"bjorn: /s/a.blend is no agent's workfile\n{warning}\n"):
            assert core.run_bjorn(settings, ["where", "/s/a.blend"], run=answering(1, stderr)).error == "/s/a.blend is no agent's workfile"
        assert core.run_bjorn(settings, ["where", "x"], run=answering(1, f"{warning}\nTypeError: boom\n")).error == "TypeError: boom"
        assert core.run_bjorn(settings, ["recipes"], run=answering(0, f"{warning}\n")).error == ""
        assert core.run_bjorn(settings, ["recipes"], run=answering(2, f"{warning}\n")).error == warning[len("bjorn: ") :]

    def test_a_run_that_cannot_happen_is_an_answer_not_an_exception(self, tmp_path: Path) -> None:
        settings = checkout(tmp_path)

        def raising(error):
            def run(argv, **kwargs):
                raise error

            return run

        assert "is not set" in core.run_bjorn(core.Settings(), ["recipes"]).error
        assert "is not a Bjorn checkout" in core.run_bjorn(core.Settings(repo=str(tmp_path)), ["recipes"]).error
        assert "Node was not found (node)" in core.run_bjorn(settings, ["recipes"], run=raising(FileNotFoundError())).error
        assert "did not answer in 3 s" in core.run_bjorn(settings, ["recipes"], 3, run=raising(subprocess.TimeoutExpired("node", 3))).error
        assert "could not start" in core.run_bjorn(settings, ["recipes"], run=raising(PermissionError("denied"))).error
        # No harness line: the last thing it said, as one line; and silence is still an error.
        crashed = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 13, stdout="", stderr="Error: boom\n    at x\n")  # noqa: E731
        assert core.run_bjorn(settings, ["recipes"], run=crashed) == core.Answer(13, None, "at x")
        silent = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 9, stdout=None, stderr=None)  # noqa: E731
        assert core.run_bjorn(settings, ["recipes"], run=silent).error == "the bjorn command ended with code 9"


class TestReadingTheAnswers:
    def test_the_shot_is_the_blender_agents_match(self) -> None:
        usd = {**MATCH, "agent": "usd_agent", "dcc": "usd"}
        assert core.shot_of(core.Answer(0, {"matches": [usd, MATCH]})) == (SHOT, "")
        assert core.shot_of(core.Answer(0, {"matches": [usd]})) == (None, "this file is not a Blender workfile of a shot")
        assert core.shot_of(core.Answer(1, {"matches": []}, "x is no agent's workfile")) == (None, "this file is not a Blender workfile of a shot")
        assert core.shot_of(core.Answer(None, None, "Node was not found")) == (None, "Node was not found")
        # A match that does not say its shot is no match.
        assert core.shot_of(core.Answer(0, {"matches": [{**MATCH, "shot": ""}, "junk", {**MATCH, "show": 5}, {**MATCH, "workfile": ""}]}))[0] is None

    def test_recipes_say_what_they_need_and_whether_they_wait(self) -> None:
        recipes = core.recipes_of(core.Answer(0, {"recipes": [SWEEP, STAGE, {"name": "nameless"}, 7], "unreadable": []}))
        assert recipes == (
            core.Recipe("sweep", "/r/sweep.yaml", "Check the layout", True, ()),
            core.Recipe("stage", "/r/stage.yaml", "d", False, ("artifact_uri",)),
        )
        assert core.recipes_of(core.Answer(2, None, "x")) == ()

    def test_status_no_orchestrator_a_refusal_and_workers(self) -> None:
        assert core.status_of(core.Answer(1, {"replies": [], "malformed": 0}, "no orchestrator is running")) == core.Status(False, (), "no orchestrator is running", absent=True)
        # An answer nobody could read came from someone.
        garbled = core.status_of(core.Answer(1, {"replies": [], "malformed": 1}))
        assert not garbled.absent and not garbled.serving and "could not be read" in garbled.message
        # Beside answers that were read, it is said: the workers shown may not be all of them.
        part = core.status_of(core.Answer(0, {"replies": [{"workers": [{"dcc": "blender", "halted": False, "sidecar": {"status": "warm"}}]}], "malformed": 2}))
        assert part.workers == (core.Worker("blender", "warm", True),) and part.refused
        assert part.message == "2 answers could not be read: this may not be every worker" and core.status_note(part)[1] == "error"
        # No answer from the command is not an answer that nobody serves the shot.
        assert not core.status_of(core.Answer(2, None, "the bjorn command did not answer in 20 s")).absent
        assert core.status_of(core.Answer(2, None, "NATS is not reachable")).message == "NATS is not reachable"
        workers = [
            {"dcc": "blender", "halted": False, "sidecar": {"status": "warm"}},
            {"dcc": "usd", "halted": True, "sidecar": {"status": "warm"}},
            {"dcc": "nuke", "halted": False, "sidecar": {"status": "crashed"}},
        ]
        status = core.status_of(core.Answer(0, {"replies": [{"workers": workers}], "malformed": 0}))
        assert status == core.Status(True, (core.Worker("blender", "warm", True), core.Worker("usd", "halted", False), core.Worker("nuke", "crashed", False)), "")
        refused = core.status_of(core.Answer(1, {"replies": [{"error": {"code": -1, "message": "NOT_SERVED"}}], "malformed": 0}))
        assert refused == core.Status(True, (), "NOT_SERVED", refused=True)
        both = core.status_of(core.Answer(1, {"replies": [{"workers": workers[:1]}, {"error": {"code": -32603, "message": "INTERNAL_ERROR"}}], "malformed": 0}))
        assert both == core.Status(True, (core.Worker("blender", "warm", True),), "INTERNAL_ERROR", refused=True)
        closing = {"error": {"code": -32603, "message": "INTERNAL_ERROR", "data": {"detail": "SHUTTING_DOWN"}}}
        assert core.status_of(core.Answer(1, {"replies": [closing], "malformed": 0})).message == "INTERNAL_ERROR SHUTTING_DOWN"

    def test_what_the_panel_says_of_a_status_and_of_the_recipes(self) -> None:
        # Not asked yet is not an error, and an orchestrator's refusal is not a tick.
        assert core.status_note(core.Status()) == ("not checked yet", "info")
        assert core.status_note(core.Status(True, (), "NOT_SERVED", refused=True)) == ("NOT_SERVED", "error")
        assert core.status_note(core.Status(False, (), "no orchestrator is running")) == ("no orchestrator is running", "error")
        assert core.status_note(core.Status(True, (), "an orchestrator serves this shot, with no sidecars yet"))[1] == "ok"
        assert core.status_note(core.Status(True, (core.Worker("blender", "warm", True),), "")) == ("", "ok")
        # A list not read yet is not an empty list.
        reading = core.Snapshot(file="/s/a.blend", shot=SHOT)
        assert core.recipes_note(reading) == ("reading the recipes…", "info")
        assert core.recipes_note(dataclasses.replace(reading, recipes_listed=True)) == ("No recipes for blender_agent", "info")
        assert core.recipes_note(dataclasses.replace(reading, recipes_message="the recipes could not be listed: x")) == ("the recipes could not be listed: x", "error")
        listed = dataclasses.replace(reading, recipes_listed=True, recipes=(core.Recipe("sweep", "/r/sweep.yaml", "", False, ()),))
        assert core.recipes_note(listed) == ("", "info")
        assert core.status_of(core.Answer(0, {"replies": [{"workers": []}], "malformed": 0})).message.startswith("an orchestrator serves this shot")

    def test_approvals_are_this_shots_only(self) -> None:
        other = {**REQUEST, "approval_id": "apr_2", "shot": "sh010"}
        found = core.approvals_of(core.Answer(0, {"open": [REQUEST, other, {**REQUEST, "approval_id": ""}, None]}), SHOT)
        assert found == (core.Approval("apr_1", "trc_1", "blender_agent", "export the layout", "2099-01-01T00:00:00Z", ("nda",), "SYNTH/s000/sh000"),)
        assert core.approvals_of(core.Answer(2, None, "x"), SHOT) == ()

    def test_a_request_names_its_preview_by_this_machines_path_where_it_has_one(self) -> None:
        mapped = {**REQUEST, "preview_uri": "shows://a/p.mov", "preview_path": "Z:/shows/a/p.mov"}
        named = {**REQUEST, "approval_id": "apr_2", "preview_uri": "/tmp/scratch/p.mov"}
        none = {**REQUEST, "approval_id": "apr_3", "preview_uri": None}
        junk = {**REQUEST, "approval_id": "apr_4", "preview_uri": 7, "preview_path": ["x"]}
        found = core.approvals_of(core.Answer(0, {"open": [mapped, named, none, junk]}), SHOT)
        assert [item.preview and item.preview.named for item in found] == ["Z:/shows/a/p.mov", "/tmp/scratch/p.mov", None, None]
        # Nothing was looked at yet, so nothing may be opened.
        assert found[0].preview.file == ""

    def test_what_is_sent_and_decided(self) -> None:
        approval = core.approvals_of(core.Answer(0, {"open": [REQUEST]}), SHOT)[0]
        assert core.send_args("/r/sweep.yaml", SHOT) == ["run", "--recipe=/r/sweep.yaml", "--param=show=SYNTH", "--param=sequence=s000", "--param=shot=sh000", "--workfile=shows://x"]
        assert core.decide_args("approve", approval) == ["approve", "trc_1", "--approval=apr_1"]
        assert core.decide_args("reject", approval, " wrong camera ") == ["reject", "trc_1", "--approval=apr_1", "--reason=wrong camera"]
        # A reason that starts like a flag is still the reason.
        assert core.decide_args("reject", approval, "--json")[-1] == "--reason=--json"
        with pytest.raises(ValueError, match="needs a reason"):
            core.decide_args("reject", approval, "   ")
        with pytest.raises(ValueError, match="not a decision"):
            core.decide_args("delete", approval)

    def test_a_send_asks_only_when_there_is_something_unsaved(self) -> None:
        assert core.send_choice(has_file=True, dirty=False) == "send"
        assert core.send_choice(has_file=True, dirty=True) == "ask"
        assert core.send_choice(has_file=False, dirty=True) == "no_file"
        assert core.send_choice(has_file=False, dirty=False) == "no_file"


def shows_at(tmp_path: Path, roots: dict[str, Path]) -> core.Settings:
    """Settings whose path map mounts `roots` on every platform."""
    path_map = tmp_path / "path_map.json"
    mounts = {root: dict.fromkeys(("win32", "linux", "wsl2"), folder.as_posix()) for root, folder in roots.items()}
    path_map.write_text(json.dumps({"roots": mounts}), encoding="utf-8")
    return core.Settings(repo=str(tmp_path), path_map=str(path_map))


def made(file: Path) -> Path:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"x")
    return file


class TestThePreview:
    """A path named on the bus is handed to the operating system only once it has passed."""

    def look(self, named: object, *roots: Path) -> core.Preview:
        return core.look_at(core.Preview(str(named)), [str(root) for root in roots])

    def test_a_movie_in_a_root_may_be_opened(self, tmp_path: Path) -> None:
        shows = tmp_path / "shows"
        file = made(shows / "S" / "Preview.MOV")
        seen = self.look(file.as_posix(), tmp_path / "other", shows)
        assert seen == core.Preview(file.as_posix(), file=os.path.realpath(file))
        assert self.look(file, Path(f"{shows}/")).file, "a root written with a slash at its end"

    def test_a_sequence_opens_its_first_frame(self, tmp_path: Path) -> None:
        for name in ("out.1010.exr", "out.0998.exr", "out.1001.exr", "out.0001.exr.tmp", "other.0001.exr", "out.final.exr"):
            made(tmp_path / name)
        for named in ("out.%04d.exr", "out.####.exr"):
            seen = self.look(tmp_path / named, tmp_path)
            assert os.path.basename(seen.file) == "out.0998.exr" and seen.sequence, named
        assert self.look(tmp_path / "gone.%04d.exr", tmp_path).why == "the file is not there"
        assert self.look(tmp_path / "gone" / "out.%04d.exr", tmp_path).why == "the file is not there"
        # A file whose own name looks like a token is that file.
        made(tmp_path / "take#2.png")
        seen = self.look(tmp_path / "take#2.png", tmp_path)
        assert os.path.basename(seen.file) == "take#2.png" and not seen.sequence

    def test_a_frame_of_another_sequence_is_not_taken_for_the_first(self, tmp_path: Path) -> None:
        # Two sequences of one name in a folder, told apart by how their frames are padded.
        for name in ("out.1.exr", "out.00001.exr", "out.0998.exr", "out.12000.exr"):
            made(tmp_path / name)
        first = lambda named: os.path.basename(self.look(tmp_path / named, tmp_path).file)  # noqa: E731
        assert first("out.%04d.exr") == first("out.####.exr") == "out.0998.exr"
        assert first("out.%d.exr") == first("out.#.exr") == "out.1.exr"
        assert first("out.%05d.exr") == "out.00001.exr"
        # C writes a minus sign inside the padding.
        made(tmp_path / "pre.-005.exr")
        made(tmp_path / "pre.0001.exr")
        assert first("pre.%04d.exr") == "pre.-005.exr"
        # But no minus zero.
        made(tmp_path / "zero.-000.exr")
        made(tmp_path / "zero.0000.exr")
        assert first("zero.%04d.exr") == "zero.0000.exr"
        # A width no file name could have costs nothing, and raises nothing.
        for width in ("9" * 12, "9" * 5000):
            assert self.look(tmp_path / f"out.%0{width}d.exr", tmp_path).file == ""
        # Two tokens in a name are the same frame twice.
        made(tmp_path / "v.1.0002.exr")
        made(tmp_path / "v.3.0003.exr")
        assert first("v.%d.%04d.exr") == "v.3.0003.exr"

    def test_a_file_that_went_away_is_not_replaced_by_a_frame(self, tmp_path: Path) -> None:
        # "#" is a frame token too, and the artist was offered `take#2.png`, not a sequence.
        file = made(tmp_path / "take#2.png")
        made(tmp_path / "take12.png")
        seen = self.look(file, tmp_path)
        file.unlink()
        # At the click, and at a refresh, which starts from the name alone.
        for again in (core.look_at(seen, [str(tmp_path)]), self.look(file, tmp_path)):
            assert not again.file and again.why == "the file is not there"
        for name in ("take##2.png", "take#B.png"):
            assert not self.look(tmp_path / name, tmp_path).file, name
        # Where a name may be either, what was offered as a file is not opened as a sequence.
        file = made(tmp_path / "take#.png")
        made(tmp_path / "take7.png")
        seen = self.look(file, tmp_path)
        file.unlink()
        assert not core.look_at(seen, [str(tmp_path)]).file
        assert os.path.basename(self.look(file, tmp_path).file) == "take7.png"

    def test_a_path_is_cut_into_lines_with_nothing_left_out(self) -> None:
        for path in ("preview: /s/take  02.mov", "preview: /s/take 02.mov", "preview: " + "/s/a b" * 40):
            for width in (3, 18, 400):
                lines = core.cut(path, width)
                assert "".join(lines) == path and all(len(line) <= max(width, 12) for line in lines)
        assert core.cut("", 18) == ("",)

    def test_the_path_shown_is_the_path_opened(self) -> None:
        # Two spaces are two spaces: the file with one may be there too.
        assert core.Preview("/s/take  02.mov").shown() == "/s/take  02.mov"
        # What would break the line, or turn it around, is marked and not left out.
        assert core.Preview("/s/a\nb\u202evom.png").shown() == "/s/a\ufffdb\ufffdvom.png"
        assert len(core.Preview("/s/" + "x" * 5000).shown()) == 1000

    def test_a_folder_named_like_a_frame_does_not_hide_the_frames(self, tmp_path: Path) -> None:
        (tmp_path / "out.0001.exr").mkdir()
        made(tmp_path / "out.0002.exr")
        assert os.path.basename(self.look(tmp_path / "out.%04d.exr", tmp_path).file) == "out.0002.exr"

    def test_a_path_that_climbs_is_the_file_the_system_takes_it_for(self, tmp_path: Path) -> None:
        # A path map may write a mount with `..`, and the command puts it before the path.
        file = made(tmp_path / "shows" / "p.mov")
        (tmp_path / "repo").mkdir()
        mount = f"{tmp_path}/repo/../shows"
        seen = core.look_at(core.Preview(f"{mount}/p.mov"), [mount])
        assert seen.file == os.path.realpath(file)

    @pytest.mark.skipif(os.name == "nt", reason="Windows folds `..` by the text")
    def test_a_path_that_climbs_past_a_link_is_not_folded_by_its_text(self, tmp_path: Path) -> None:
        # `latest/..` is the folder that holds v002, not the one that holds `latest`.
        shows = tmp_path / "shows"
        (shows / "versions" / "v002").mkdir(parents=True)
        (shows / "latest").symlink_to(shows / "versions" / "v002", target_is_directory=True)
        made(shows / "p.mov")
        made(shows / "out.1001.exr")
        assert self.look(f"{shows}/latest/../p.mov", shows).why == "the file is not there"
        assert self.look(f"{shows}/latest/../out.%04d.exr", shows).why == "the file is not there"
        named = made(shows / "versions" / "p.mov")
        assert self.look(f"{shows}/latest/../p.mov", shows).file == os.path.realpath(named)
        # Climbing out of the roots past a link is still out of them.
        (shows / "away").symlink_to(tmp_path / "private" / "deep", target_is_directory=True)
        made(tmp_path / "private" / "deep" / "x.png")
        made(tmp_path / "private" / "p.png")
        assert "not in a folder of the path map" in self.look(f"{shows}/away/../p.png", shows).why

    def test_a_path_outside_the_roots_is_refused_before_it_is_looked_for(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        shows = tmp_path / "shows"
        shows.mkdir()
        made(tmp_path / "shows-old" / "p.png")
        made(tmp_path / "p.png")

        def touched(path, *rest, **more):
            raise AssertionError(f"{path} was looked for")

        # Asking a Windows machine for a file of a share logs the user in to that share's host.
        for name in ("isfile", "exists", "realpath"):
            monkeypatch.setattr(core.os.path, name, touched)
        monkeypatch.setattr(core.os, "listdir", touched)
        for named in ("//host/share/p.png", "\\\\host\\share\\p.png", f"{shows}/../p.png", tmp_path / "shows-old" / "p.png", "p.png", "", shows):
            seen = self.look(named, shows)
            assert seen.file == "" and "not in a folder of the path map" in seen.why, named
        # One the path map could not place is still a logical URI, which nothing opens.
        assert self.look("shows://S/p.png", shows).why == "the path map has no folder for it on this machine"

    def test_only_a_picture_or_a_movie_that_is_there_may_be_opened(self, tmp_path: Path) -> None:
        for name in ("run.bat", "run.exe", "page.html", "drawing.svg", "link.lnk", "p.png.cmd", "png", "p.png."):
            made(tmp_path / "shows" / name.rstrip("."))
            seen = self.look(tmp_path / "shows" / name, tmp_path)
            assert seen.file == "" and "not a picture or a movie" in seen.why, name
        assert self.look(tmp_path / "gone.png", tmp_path).why == "the file is not there"
        (tmp_path / "folder.png").mkdir()
        assert self.look(tmp_path / "folder.png", tmp_path).why == "the file is not there"
        assert self.look(f"{tmp_path}/a\0b.png", tmp_path).file == ""

    @pytest.mark.skipif(os.name != "nt", reason="streams are Windows's")
    def test_a_stream_of_another_file_is_not_a_picture(self, tmp_path: Path) -> None:
        made(tmp_path / "run.exe")
        (tmp_path / "run.exe:p.png").write_bytes(b"x")
        assert os.path.isfile(tmp_path / "run.exe:p.png"), "there is a stream to refuse"
        assert "not a picture" in self.look(f"{tmp_path}\\run.exe:p.png", tmp_path).why

    def test_a_root_that_does_not_hold_the_preview_is_left_alone(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        away, shows = tmp_path / "away", tmp_path / "shows"
        file = made(shows / "p.mov")
        resolve = os.path.realpath

        def realpath(path, **more):
            assert "away" not in str(path), "a share that may be offline was asked for"
            return resolve(path, **more)

        monkeypatch.setattr(core.os.path, "realpath", realpath)
        assert self.look(file, away, shows).file == resolve(file)

    def test_a_linked_folder_is_judged_by_what_it_leads_to(self, tmp_path: Path) -> None:
        def link(at: Path, to: Path) -> None:
            if os.name == "nt":
                import _winapi

                _winapi.CreateJunction(str(to), str(at))  # needs no privilege, as a symlink does
            else:
                at.symlink_to(to, target_is_directory=True)

        shows = tmp_path / "shows"
        file = made(shows / "v002" / "p.png")
        made(tmp_path / "private" / "p.png")
        made(tmp_path / "private" / "out.1001.exr")
        link(shows / "out", tmp_path / "private")
        for name in ("p.png", "out.%04d.exr"):
            seen = self.look(shows / "out" / name, shows)
            assert seen.file == "" and "not in a folder of the path map" in seen.why, name
        link(shows / "latest", shows / "v002")
        assert self.look(shows / "latest" / "p.png", shows).file == os.path.realpath(file)
        # A root that is itself a link still holds its files.
        link(tmp_path / "mount", shows)
        assert self.look(tmp_path / "mount" / "v002" / "p.png", tmp_path / "mount").file == os.path.realpath(file)

    def test_a_linked_file_is_judged_by_what_it_leads_to(self, tmp_path: Path) -> None:
        shows = tmp_path / "shows"
        try:
            shows.mkdir()
            (shows / "out.png").symlink_to(made(tmp_path / "private" / "p.png"))
            (shows / "run.png").symlink_to(made(shows / "run.bat"))
            (shows / "fine.png").symlink_to(made(shows / "v002" / "p.png"))
        except OSError:
            pytest.skip("this user may not make links here")
        assert "not in a folder of the path map" in self.look(shows / "out.png", shows).why
        assert "not a picture or a movie" in self.look(shows / "run.png", shows).why
        assert self.look(shows / "fine.png", shows).file == os.path.realpath(shows / "v002" / "p.png")

    def test_the_roots_are_the_path_maps_and_the_scratch_folder(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        shows, scratch = tmp_path / "shows", tmp_path / "scratch"
        here = "win32" if os.name == "nt" else "linux"
        monkeypatch.setattr(core, "_platform", lambda environ: here)
        assert core.preview_roots(shows_at(tmp_path, {"shows": shows, "scratch": scratch}), {}) == ((shows.as_posix(), scratch.as_posix()), "")
        # A map with no scratch folder leaves the orchestrator its own, in the temp folder.
        monkeypatch.setattr(core.tempfile, "gettempdir", lambda: str(tmp_path))
        mapped = shows_at(tmp_path, {"shows": shows})
        own = str(tmp_path / "vfx-harness-scratch")
        assert core.preview_roots(mapped, {}) == ((shows.as_posix(), own), "")
        # The setting, else the variable the command reads too, else the checkout's own file.
        assert core.preview_roots(core.Settings(repo=str(tmp_path)), {"BJORN_PATH_MAP": mapped.path_map})[0] == (shows.as_posix(), own)
        assert core.preview_roots(core.Settings(repo=str(REPO)), {})[0]
        # A root with no mount on this machine, or a mount that is no path, is no folder.
        (tmp_path / "path_map.json").write_text(json.dumps({"roots": {"shows": {"remote_serverless": "/mnt"}, "x": {here: 5}, "scratch": {here: "relative"}}}))
        assert core.preview_roots(mapped, {}) == ((), "")
        for broken in ("{", "[]", '{"roots": []}', '{"roots": {"shows": 5}}'):
            (tmp_path / "path_map.json").write_text(broken)
            roots, problem = core.preview_roots(mapped, {})
            assert roots == () and "could not be read" in problem, broken

    @pytest.mark.skipif(os.name != "nt", reason="drives are Windows's")
    def test_a_root_mounted_as_a_bare_drive_is_the_top_of_that_drive(self, tmp_path: Path) -> None:
        file = made(tmp_path / "shows" / "p.mov")
        settings = shows_at(tmp_path, {"scratch": tmp_path / "scratch"})
        (tmp_path / "path_map.json").write_text(json.dumps({"roots": {"shows": {"win32": file.drive}}}))
        roots, problem = core.preview_roots(settings, {})
        assert roots[0] == f"{file.drive}/" and problem == ""
        assert self.look(file, *map(Path, roots)).file == os.path.realpath(file)

    def test_the_platform_is_the_path_maps_column(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(core.platform, "release", lambda: "6.1.0")
        for system, environ, column in (("win32", {}, "win32"), ("linux", {}, "linux"), ("linux", {"WSL_DISTRO_NAME": "U"}, "wsl2"), ("darwin", {}, "")):
            monkeypatch.setattr(core.sys, "platform", system)
            assert core._platform(environ) == column

    def test_a_click_looks_again_and_opens_that_file_alone(self, tmp_path: Path) -> None:
        shows = tmp_path / "shows"
        file = made(shows / "p.mov")
        settings = shows_at(tmp_path, {"shows": shows, "scratch": tmp_path / "scratch"})
        request = {**REQUEST, "preview_uri": "shows://p.mov", "preview_path": file.as_posix()}
        (approval,) = core.with_previews(core.approvals_of(core.Answer(0, {"open": [request]}), SHOT), settings)
        assert approval.preview.file == os.path.realpath(file)
        opened: list[str] = []
        assert core.open_preview(approval, settings, opened.append) == "" and opened == [os.path.realpath(file)]

        def no_viewer(path: str) -> None:
            raise OSError(1155, "No application is associated with the specified file")

        assert core.open_preview(approval, settings, no_viewer) == "No application is associated with the specified file"
        # Gone since the panel was drawn; a map that no longer holds it; a request with none.
        file.unlink()
        assert core.open_preview(approval, settings, opened.append) == "the file is not there"
        made(file)
        moved = shows_at(tmp_path, {"shows": tmp_path / "elsewhere", "scratch": tmp_path / "scratch"})
        assert "not in a folder of the path map" in core.open_preview(approval, moved, opened.append)
        assert core.open_preview(dataclasses.replace(approval, preview=None), settings, opened.append) == "the request names no preview"
        assert len(opened) == 1

    def test_a_viewer_is_started_with_the_path_as_one_argument_and_no_secret(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        started: list[tuple[list[str], dict]] = []
        answer: list[object] = []

        class Started:
            def __init__(self, argv, **kwargs) -> None:
                started.append((argv, kwargs))

            def wait(self, timeout: float) -> int:
                if isinstance(answer[0], Exception):
                    raise answer[0]
                return answer[0]

        monkeypatch.setattr(core.subprocess, "Popen", Started)
        monkeypatch.setenv("OPENROUTER_API_KEY", "not-a-real-one")
        monkeypatch.setenv("NATS_URL", "nats://user:not-a-real-one@127.0.0.1")
        path = "/shows/a b; rm -rf/p.mov"
        for system, command in (("linux", "xdg-open"), ("darwin", "open")):
            monkeypatch.setattr(core.sys, "platform", system)
            # A viewer that holds the command until it is closed was opened all the same.
            for code in (0, subprocess.TimeoutExpired(command, 1)):
                answer[:] = [code]
                core.start_file(path)
                argv, kwargs = started[-1]
                assert argv == [command, path] and not kwargs.get("shell")
                assert not {"OPENROUTER_API_KEY", "NATS_URL"} & set(kwargs["env"]) and "PATH" in kwargs["env"]
            answer[:] = [3]
            with pytest.raises(OSError, match=f"{command} ended with code 3"):
                core.start_file(path)
        if os.name == "nt":
            files: list[str] = []
            monkeypatch.setattr(core.sys, "platform", "win32")
            monkeypatch.setattr(core.os, "startfile", files.append)
            core.start_file(path)
            assert files == [path]


def audit(tmp_path: Path, lines: list[object]) -> str:
    logs = tmp_path / "logs"
    logs.mkdir(exist_ok=True)
    (logs / "audit.jsonl").write_text("".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines), encoding="utf-8")
    return str(logs)


class TestActivity:
    SESSION = "pi_sess_blender_SYNTH_s000_sh000"

    def test_the_shots_lines_newest_first_without_pings_or_other_shots(self, tmp_path: Path) -> None:
        logs = audit(
            tmp_path,
            [
                {"ts": "2026-12-12T03:54:37Z", "level": "info", "kind": "rpc_call", "session_id": self.SESSION, "dcc": "blender", "method": "worker.ping", "outcome": "ok"},
                {"ts": "2026-12-12T03:54:43Z", "level": "info", "kind": "event_received", "trace_id": "trc_sweep_SYNTH_s000_sh000_2026_b8", "session_id": self.SESSION, "data": {"topic": "schedule.blender.layout_sweep"}},
                {"ts": "2026-12-12T03:54:44Z", "level": "info", "kind": "rpc_call", "session_id": "pi_sess_blender_SYNTH_s000_sh0001", "dcc": "blender", "method": "scene.open", "outcome": "ok"},
                "not json at all",
                "[1, 2]",
                {"ts": "2026-12-12T03:54:45Z", "level": "error", "kind": "rpc_call", "session_id": self.SESSION, "dcc": "blender", "method": "scene.open", "outcome": "error", "error_code": -32010, "data": {"detail": "WORKFILE_UNREADABLE", "reason": "saved by Blender 5.2,\nwhich is newer"}},
                {"ts": "2026-12-12T03:54:46Z", "level": "info", "kind": "rpc_call", "session_id": "pi_sess_usd_SYNTH_s000_sh000", "dcc": "usd", "method": "scene.mutate", "outcome": "ok"},
                # Show "SYNTH" is not the end of show "OLD_SYNTH", and a session named by hand is not the shot's own.
                {"ts": "2026-12-12T03:54:46Z", "level": "info", "kind": "rpc_call", "session_id": "pi_sess_usd_OLD_SYNTH_s000_sh000", "dcc": "usd", "method": "scene.open", "outcome": "ok"},
                {"ts": "2026-12-12T03:54:46Z", "level": "info", "kind": "rpc_call", "session_id": "other_SYNTH_s000_sh000", "dcc": "usd", "method": "scene.open", "outcome": "ok"},
                {"ts": "2026-12-12T03:54:47Z", "level": "info", "kind": "approval_decision", "session_id": self.SESSION, "data": {"decision": "approved", "decision_by": "cockpit:maya", "action": "export"}},
                {"ts": "2026-12-12T03:54:48Z", "level": "error", "kind": "dlq_routed", "trace_id": "trc_sweep_SYNTH_s000_sh000_2026_b8", "session_id": self.SESSION, "data": {"reason": "max_attempts"}},
                # A line with no session is not put down to the shot by its trace: another show's trace reads the same.
                {"ts": "2026-12-12T03:54:48Z", "level": "error", "kind": "dlq_routed", "trace_id": "trc_sweep_OLD_SYNTH_s000_sh000_2026_c1", "data": {"reason": "another show's"}},
                {"ts": "bad", "level": "loud", "kind": "something_new", "session_id": self.SESSION},
            ],
        )
        lines = core.read_activity(logs, SHOT)
        assert [(line.text, line.level) for line in lines] == [
            ("something new", "info"),
            ("given up: max_attempts", "error"),
            ("approval approved by cockpit:maya: export", "info"),
            ("usd: scene.mutate ok", "info"),
            ("blender: scene.open failed: WORKFILE_UNREADABLE saved by Blender 5.2, which is newer", "error"),
            ("event received: schedule.blender.layout_sweep", "info"),
        ]
        assert lines[0].time == "" and len(lines[1].time) == 8
        assert [line.text for line in core.read_activity(logs, SHOT, limit=2)] == ["something new", "given up: max_attempts"]

    def test_the_routine_calls_that_went_well_are_left_out(self, tmp_path: Path) -> None:
        line = {"ts": "2026-12-12T23:29:13Z", "level": "info", "session_id": self.SESSION, "dcc": "blender", "kind": "rpc_call", "outcome": "ok"}
        failed = {"level": "error", "outcome": "error", "data": {"detail": "CHECKPOINT_NOT_FOUND"}}
        logs = audit(
            tmp_path,
            [
                {**line, "method": "scene.open"},
                {**line, "method": "scene.checkpoint"},
                {**line, "method": "scene.inspect"},
                {**line, "method": "scene.validate"},
                {**line, "method": "scene.mutate"},
                {**line, "method": "scene.checkpoint", "checkpoint_ref": "chk_1"},
                # One that failed is news, whatever its method; with no reason, the error's name says why.
                {**line, "method": "scene.mutate", "level": "error", "outcome": "error", "error_code": -32003, "data": {"error": "TIMEOUT"}},
                {**line, "method": "scene.checkpoint", **failed},
                {**line, "method": "scene.inspect", **failed},
            ],
        )
        assert [entry.text for entry in reversed(core.read_activity(logs, SHOT))] == [
            "blender: scene.open ok",
            "blender: scene.validate ok",
            "blender: scene.mutate ok",
            "blender: scene.mutate failed: TIMEOUT",
            "blender: scene.checkpoint failed: CHECKPOINT_NOT_FOUND",
            "blender: scene.inspect failed: CHECKPOINT_NOT_FOUND",
        ]
        # The limit counts the lines shown, not the ones passed over.
        assert [entry.text for entry in core.read_activity(logs, SHOT, limit=3)][-1] == "blender: scene.mutate failed: TIMEOUT"

    def test_a_logs_folder_without_an_audit_log_is_said_not_shown_as_a_quiet_day(self, tmp_path: Path) -> None:
        harness = Harness()
        cockpit = core.Cockpit(harness)
        empty = tmp_path / "wrong"
        empty.mkdir()
        wrong = core.Settings(repo="/b", logs=str(empty))
        shown = cockpit.refresh(wrong, "/s/a.blend")
        assert shown.activity == () and shown.activity_message == f"No audit log in {empty}: nothing ran today, or the Logs folder setting names another folder"
        # A log with nothing of this shot in it is a quiet day.
        right = core.Settings(repo="/b", logs=audit(tmp_path, []))
        assert cockpit.refresh(right, "/s/a.blend").activity_message == ""
        cockpit.read_activity(wrong)
        assert cockpit.snapshot.activity_message.startswith("No audit log in")

    def test_a_log_that_cannot_be_read_keeps_the_lines_last_read_and_says_so(self, tmp_path: Path) -> None:
        line = {"ts": "2026-12-12T23:29:13Z", "level": "info", "session_id": self.SESSION, "dcc": "blender", "kind": "rpc_call", "outcome": "ok", "method": "scene.open"}
        settings = core.Settings(repo="/b", logs=audit(tmp_path, [line]))
        cockpit = core.Cockpit(Harness())
        read = cockpit.refresh(settings, "/s/a.blend").activity
        assert [entry.text for entry in read] == ["blender: scene.open ok"]
        # A folder where the file should be: it is there, and it cannot be opened.
        os.remove(os.path.join(settings.logs_dir(), core.AUDIT_FILE))
        os.mkdir(os.path.join(settings.logs_dir(), core.AUDIT_FILE))
        for shown in (cockpit.refresh(settings, "/s/a.blend"), (cockpit.read_activity(settings), cockpit.snapshot)[1]):
            assert shown.activity == read and shown.activity_message.startswith(f"The audit log in {settings.logs_dir()} could not be read")
        assert core.read_activity(settings.logs_dir(), SHOT) == ()

    def test_an_approval_line_says_what_became_of_the_held_call(self, tmp_path: Path) -> None:
        line = {"ts": "2026-12-12T03:54:48Z", "session_id": self.SESSION, "kind": "approval_decision"}
        said = {"decision": "approved", "decision_by": "cockpit:maya"}
        logs = audit(
            tmp_path,
            [
                {**line, "level": "info", "data": {**said, "action": "export", "ran": True}},
                {**line, "level": "warn", "data": {**said, "action": "export", "ran": False, "expired": True}},
                {**line, "level": "warn", "data": {**said, "action": "export", "ran": False}},
                {**line, "level": "warn", "data": {**said, "held": False}},
                {**line, "level": "info", "data": {"decision": "rejected", "decision_by": "cockpit:maya", "action": "export", "ran": False}},
            ],
        )
        assert [entry.text for entry in reversed(core.read_activity(logs, SHOT))] == [
            "approval approved by cockpit:maya: export",
            "approval approved by cockpit:maya, too late (it had expired), not run: export",
            "approval approved by cockpit:maya, but it failed: export",
            "approval approved by cockpit:maya: nothing was waiting for it",
            "approval rejected by cockpit:maya: export",
        ]

    def test_a_line_says_what_happened_not_what_was_hoped(self, tmp_path: Path) -> None:
        line = {"ts": "2026-12-12T03:54:48Z", "session_id": self.SESSION, "dcc": "blender"}
        logs = audit(
            tmp_path,
            [
                # An event behind another of its session, as it is taken up, as it arrives again, and a turn that failed and will be tried again.
                {**line, "level": "info", "kind": "event_received", "data": {"topic": "schedule.blender.layout_sweep", "delivery": 1, "waits": True}},
                {**line, "level": "info", "kind": "event_received", "data": {"topic": "schedule.blender.layout_sweep", "attempt": 1, "delivery": 1}},
                {**line, "level": "info", "kind": "event_received", "data": {"topic": "schedule.blender.layout_sweep", "attempt": 2, "delivery": 2}},
                {**line, "level": "warn", "kind": "event_received", "outcome": "error", "data": {"topic": "schedule.blender.layout_sweep", "attempt": 2, "retry_in_ms": 10000, "error": "the turn limit\nwas reached"}},
                {**line, "level": "warn", "kind": "event_received", "outcome": "error", "data": {"topic": "t"}},
                # The supervisor's three lines of a crash: it will try again, it gave up, it gave up at once.
                {**line, "level": "warn", "kind": "sidecar_respawn", "data": {"reason": "exit 70", "attempt": 2, "backoff_ms": 2000}},
                {**line, "level": "error", "kind": "sidecar_respawn", "outcome": "error", "data": {"reason": "exit 70", "circuit_open": True, "crashes": 3, "window_ms": 60000}},
                {**line, "level": "error", "kind": "sidecar_respawn", "outcome": "error", "error_code": -32004, "data": {"reason": "exit 70", "halted": True, "crashes": 1}},
                # A rollback that was made, a takeover with no checkpoint to go back to, and one that failed.
                {**line, "level": "info", "kind": "checkpoint_rollback", "outcome": "ok", "checkpoint_ref": "ckpt_1", "data": {"reason": "respawn"}},
                {**line, "level": "warn", "kind": "checkpoint_rollback", "data": {"reason": "lease_expired", "rolled_back": False}},
                {**line, "level": "error", "kind": "checkpoint_rollback", "outcome": "error", "data": {"reason": "respawn"}},
            ],
        )
        assert [entry.text for entry in reversed(core.read_activity(logs, SHOT))] == [
            "blender: event waits, its session is busy: schedule.blender.layout_sweep",
            "blender: event received: schedule.blender.layout_sweep",
            "blender: event received again (attempt 2): schedule.blender.layout_sweep",
            "blender: event failed (attempt 2), retry in 10 s: the turn limit was reached",
            "blender: event failed: t",
            "blender: sidecar crashed (exit 70), restart 2 to come",
            "blender: sidecar halted after 3 crashes (exit 70): not restarted",
            "blender: sidecar halted after 1 crash (exit 70): not restarted",
            "blender: rolled back to the last checkpoint",
            "blender: session taken over, with no checkpoint to roll back to",
            "blender: the rollback to the last checkpoint failed",
        ]

    def test_only_the_end_of_a_long_log_is_read_and_a_missing_one_is_no_activity(self, tmp_path: Path) -> None:
        entry = {"ts": "2026-12-12T03:54:43Z", "level": "info", "kind": "rpc_call", "session_id": self.SESSION, "dcc": "blender", "method": "scene.inspect", "outcome": "ok"}
        logs = audit(tmp_path, [{**entry, "method": f"m{n}"} for n in range(200)])
        tail = core.read_activity(logs, SHOT, limit=500, max_bytes=1000)
        # The cut falls inside a line: that line is dropped, not read as a broken one.
        assert 0 < len(tail) < 10 and tail[0].text == "blender: m199 ok"
        assert core.read_activity(str(tmp_path / "nowhere"), SHOT) == ()

    def test_a_long_or_many_lined_text_is_one_short_line(self, tmp_path: Path) -> None:
        logs = audit(tmp_path, [{"ts": "2026-12-12T03:54:48Z", "level": "error", "kind": "dlq_routed", "session_id": self.SESSION, "data": {"reason": "x\n" * 500}}])
        (line,) = core.read_activity(logs, SHOT)
        assert len(line.text) == core.TEXT_MAX and "\n" not in line.text and line.text.endswith("…")


class Harness:
    """The command as a function: what it was asked, and canned answers by first word."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.open = [REQUEST]
        self.matches = [MATCH]
        self.fail: set[str] = set()
        self.nobody = False

    def __call__(self, settings: core.Settings, args, timeout: float) -> core.Answer:
        self.calls.append(list(args))
        word = args[0]
        if word in self.fail:
            return core.Answer(2, None, "the bus refused it")
        if word == "where":
            return core.Answer(0 if self.matches else 1, {"file": args[1], "matches": self.matches})
        if word == "recipes":
            return core.Answer(0, {"recipes": [SWEEP, STAGE], "unreadable": []})
        if word == "workers" and self.nobody:
            return core.Answer(1, {"replies": [], "malformed": 0}, "no orchestrator is running")
        if word == "workers":
            return core.Answer(0, {"replies": [{"workers": [{"dcc": "blender", "halted": False, "sidecar": {"status": "warm"}}]}], "malformed": 0})
        if word == "run":
            return core.Answer(0, {"event_id": "evt_1", "requires_approval": True})
        if len(args) == 1:
            return core.Answer(0, {"open": self.open})
        self.open = []
        return core.Answer(0, {"decision": word})


class TestTheCockpit:
    def test_a_refresh_asks_the_shot_once_per_file_and_the_rest_each_time(self, tmp_path: Path) -> None:
        harness = Harness()
        cockpit = core.Cockpit(harness)
        settings = core.Settings(repo="/b", logs=audit(tmp_path, []))
        assert cockpit.refresh(settings, "").shot is None and harness.calls == []

        shown = cockpit.refresh(settings, "/s/a.blend")
        assert harness.calls == [["where", "/s/a.blend"], ["recipes", "--agent", "blender_agent"], ["workers", "status", "--target", "SYNTH/s000/sh000"], ["approve"]]
        assert shown.shot == SHOT and len(shown.recipes) == 2 and len(shown.approvals) == 1 and shown.status.serving
        assert cockpit.take_changed() and not cockpit.take_changed()

        del harness.calls[:]
        cockpit.refresh(settings, "/s/a.blend")
        assert [call[0] for call in harness.calls] == ["workers", "approve"]

        # Another file: asked again, and what was shown of the first shot is gone at once.
        del harness.calls[:]
        harness.matches = []
        shown = cockpit.refresh(settings, "/s/notes.blend")
        assert harness.calls == [["where", "/s/notes.blend"]]
        assert shown.shot is None and shown.recipes == () and shown.approvals == () and shown.shot_message == "this file is not a Blender workfile of a shot"

    def test_a_send_says_what_became_of_it(self, tmp_path: Path) -> None:
        harness = Harness()
        cockpit = core.Cockpit(harness)
        settings = core.Settings(repo="/b", logs=audit(tmp_path, []))
        sweep, stage = core.recipes_of(core.Answer(0, {"recipes": [SWEEP, STAGE]}))
        assert not cockpit.send(settings, sweep, None) and cockpit.snapshot.message == "there is no shot to send for"
        cockpit.refresh(settings, "/s/a.blend")
        del harness.calls[:]
        assert cockpit.send(settings, sweep, SHOT)
        assert harness.calls == [core.send_args("/r/sweep.yaml", SHOT)]
        assert cockpit.snapshot.message == "sent sweep for SYNTH/s000/sh000, an export in it will wait for approval" and not cockpit.snapshot.message_is_error
        # A recipe that needs what the panel cannot give is not sent.
        del harness.calls[:]
        assert not cockpit.send(settings, stage, SHOT) and harness.calls == []
        assert cockpit.snapshot.message == "stage needs artifact_uri: run it with bjorn run"
        harness.fail.add("run")
        assert not cockpit.send(settings, sweep, SHOT)
        assert cockpit.snapshot.message == "sweep was not sent for SYNTH/s000/sh000: the bus refused it" and cockpit.snapshot.message_is_error

    def test_a_send_with_nobody_serving_the_shot_says_that_it_waits(self, tmp_path: Path) -> None:
        harness = Harness()
        cockpit = core.Cockpit(harness)
        settings = core.Settings(repo="/b", logs=audit(tmp_path, []))
        sweep = core.recipes_of(core.Answer(0, {"recipes": [SWEEP]}))[0]
        # A status that could not be read says nothing of who serves the shot.
        harness.fail.add("workers")
        assert not cockpit.refresh(settings, "/s/a.blend").status.serving
        assert cockpit.send(settings, sweep, SHOT)
        assert cockpit.snapshot.message == "sent sweep for SYNTH/s000/sh000, an export in it will wait for approval"
        harness.fail.clear()
        harness.nobody = True
        assert cockpit.refresh(settings, "/s/a.blend").status.absent
        assert cockpit.send(settings, sweep, SHOT)
        assert cockpit.snapshot.message == (
            "sent sweep for SYNTH/s000/sh000, an export in it will wait for approval. No orchestrator serves this shot: it waits until one does"
        )

    def test_a_long_line_is_wrapped_to_the_panel_not_cut(self) -> None:
        line = "no orchestrator is running: start one with `pnpm orchestrator --target show/sequence/shot`"
        lines = core.wrapped(line, 30)
        assert len(lines) > 1 and all(len(part) <= 30 for part in lines) and " ".join(lines) == line
        assert core.wrapped("short", 30) == ("short",) and core.wrapped("", 30) == ("",)
        # A word longer than the panel is broken, and a panel too narrow to say is given 12.
        assert all(len(part) <= 12 for part in core.wrapped("C:\\BjornLive\\shows\\SYNTH\\s000\\sh000", 3))

    def test_a_send_goes_to_the_shot_shown_at_the_click_whatever_a_refresh_brings_meanwhile(self, tmp_path: Path) -> None:
        harness = Harness()
        cockpit = core.Cockpit(harness)
        settings = core.Settings(repo="/b", logs=audit(tmp_path, []))
        shown = cockpit.refresh(settings, "/s/a.blend")
        clicked_for, recipe = shown.shot, shown.recipes[0]
        # A refresh for another file, already on its way, ends before the queued send runs.
        harness.matches = [{**MATCH, "shot": "sh999", "session_id": "pi_sess_blender_SYNTH_s000_sh999"}]
        assert cockpit.refresh(settings, "/s/b.blend").shot != clicked_for
        assert cockpit.send(settings, recipe, clicked_for)
        assert harness.calls[-1] == core.send_args(recipe.path, SHOT)
        # The panel shows the other shot by now: the message says which shot the send was for.
        assert cockpit.snapshot.shot.shot == "sh999" and cockpit.snapshot.message.startswith("sent sweep for SYNTH/s000/sh000")
        # It is kept across files: the job that sent it reads the panel again afterwards, and a
        # send that left no word would be worse than a word about another shot that names it.
        assert cockpit.refresh(settings, "/s/c.blend").message.startswith("sent sweep for SYNTH/s000/sh000")

    def test_a_change_of_the_settings_a_shot_was_found_with_asks_again(self, tmp_path: Path) -> None:
        harness = Harness()
        cockpit = core.Cockpit(harness)
        logs = audit(tmp_path, [])
        first = core.Settings(repo="/b", logs=logs)
        assert cockpit.refresh(first, "/s/a.blend").found_with == first.discovery()
        for changed in (
            core.Settings(repo="/c", logs=logs),
            core.Settings(repo="/c", logs=logs, node="/opt/node"),
            core.Settings(repo="/c", logs=logs, node="/opt/node", agents="/live/agents.json"),
            core.Settings(repo="/c", logs=logs, node="/opt/node", agents="/live/agents.json", path_map="/live/path_map.json"),
            core.Settings(repo="/c", logs=logs, node="/opt/node", agents="/live/agents.json", path_map="/live/path_map.json", recipes="/live/recipes"),
        ):
            del harness.calls[:]
            assert cockpit.refresh(changed, "/s/a.blend").found_with == changed.discovery()
            assert [call[0] for call in harness.calls] == ["where", "recipes", "workers", "approve"], changed
            # The same settings again, or only the logs folder: the shot is not asked again.
            del harness.calls[:]
            cockpit.refresh(dataclasses.replace(changed, logs=str(tmp_path / "other")), "/s/a.blend")
            assert [call[0] for call in harness.calls] == ["workers", "approve"]

    def test_recipes_that_could_not_be_listed_are_asked_for_again_and_a_list_with_gaps_is_kept(self, tmp_path: Path) -> None:
        harness = Harness()
        cockpit = core.Cockpit(harness)
        settings = core.Settings(repo="/b", logs=audit(tmp_path, []))
        harness.fail.add("recipes")
        shown = cockpit.refresh(settings, "/s/a.blend")
        assert shown.shot == SHOT and shown.recipes == () and shown.recipes_message == "the recipes could not be listed: the bus refused it"
        # The next refresh asks for the recipes again, and not for the shot it already has.
        del harness.calls[:]
        harness.fail.clear()
        shown = cockpit.refresh(settings, "/s/a.blend")
        assert [call[0] for call in harness.calls] == ["recipes", "workers", "approve"]
        assert len(shown.recipes) == 2 and shown.recipes_message == ""
        del harness.calls[:]
        cockpit.refresh(settings, "/s/a.blend")
        assert [call[0] for call in harness.calls] == ["workers", "approve"]

        # A list the command gave with a file it could not read (exit 1) is a list: kept, with the note.
        partial = core.Cockpit(lambda s, args, timeout: core.Answer(1, {"recipes": [SWEEP], "unreadable": [{"path": "/r/b.yml", "message": "bad"}]}, "bad") if args[0] == "recipes" else harness(s, args, timeout))
        shown = partial.refresh(settings, "/s/a.blend")
        assert [recipe.name for recipe in shown.recipes] == ["sweep"] and shown.recipes_message == "1 file of the recipes folder is not a recipe"
        del harness.calls[:]
        partial.refresh(settings, "/s/a.blend")
        assert [call[0] for call in harness.calls] == ["workers", "approve"]

    def test_approvals_that_could_not_be_read_are_not_taken_for_none(self, tmp_path: Path) -> None:
        harness = Harness()
        cockpit = core.Cockpit(harness)
        settings = core.Settings(repo="/b", logs=audit(tmp_path, []))
        assert len(cockpit.refresh(settings, "/s/a.blend").approvals) == 1
        # The listing fails (a timeout, the bus away): what was shown stays, marked as not current.
        harness.fail.add("approve")
        shown = cockpit.refresh(settings, "/s/a.blend")
        assert len(shown.approvals) == 1, "a listing that failed was read as no open requests"
        assert shown.approvals_message == "the approvals could not be read: the bus refused it"
        # It answers again, with none open: now there are none, and nothing to say.
        harness.fail.clear()
        harness.open = []
        shown = cockpit.refresh(settings, "/s/a.blend")
        assert shown.approvals == () and shown.approvals_message == ""
        # Another file's failed listing shows nothing of the first file's requests.
        harness.open = [REQUEST]
        cockpit.refresh(settings, "/s/a.blend")
        harness.fail.add("approve")
        shown = cockpit.refresh(settings, "/s/b.blend")
        assert shown.approvals == () and shown.approvals_message.startswith("the approvals could not be read")

    def test_a_request_with_a_preview_lists_it_and_one_without_lists_none(self, tmp_path: Path) -> None:
        harness = Harness()
        cockpit = core.Cockpit(harness)
        file = made(tmp_path / "shows" / "p.mov")
        settings = dataclasses.replace(shows_at(tmp_path, {"shows": tmp_path / "shows"}), logs=audit(tmp_path, []))
        harness.open = [
            {**REQUEST, "preview_uri": "shows://p.mov", "preview_path": file.as_posix()},
            {**REQUEST, "approval_id": "apr_2", "preview_uri": None},
            {**REQUEST, "approval_id": "apr_3", "preview_uri": "//host/share/p.mov"},
        ]
        shown, none, outside = cockpit.refresh(settings, "/s/a.blend").approvals
        # Flagged, and shown all the same: this is the local review the flags ask for.
        assert shown.content_flags == ("nda",)
        assert shown.preview == core.Preview(file.as_posix(), file=os.path.realpath(file))
        assert none.preview is None
        assert outside.preview.named == "//host/share/p.mov" and not outside.preview.file and outside.preview.why
        # A listing that failed keeps the requests, not what was known of their files.
        file.unlink()
        harness.fail.add("approve")
        kept = cockpit.refresh(settings, "/s/a.blend")
        assert kept.approvals_message and kept.approvals[0].preview.why == "the file is not there" and not kept.approvals[0].preview.file
        harness.fail.clear()
        made(file)
        # A path map that cannot be read takes the button away, not the request.
        (tmp_path / "path_map.json").write_text("{")
        shown = cockpit.refresh(settings, "/s/a.blend").approvals[0]
        assert shown.preview.named == file.as_posix() and not shown.preview.file and "path map" in shown.preview.why

    def test_a_decision_answers_the_named_request_and_takes_it_off_the_list(self, tmp_path: Path) -> None:
        harness = Harness()
        cockpit = core.Cockpit(harness)
        settings = core.Settings(repo="/b", logs=audit(tmp_path, []))
        (approval,) = cockpit.refresh(settings, "/s/a.blend").approvals
        del harness.calls[:]
        assert not cockpit.decide(settings, "reject", approval, " ") and harness.calls == []
        assert cockpit.snapshot.message == "a rejection needs a reason" and len(cockpit.snapshot.approvals) == 1
        harness.fail.add("reject")
        assert not cockpit.decide(settings, "reject", approval, "wrong camera")
        assert cockpit.snapshot.message == "not decided for SYNTH/s000/sh000: the bus refused it" and len(cockpit.snapshot.approvals) == 1
        harness.fail.clear()
        assert cockpit.decide(settings, "reject", approval, "wrong camera")
        assert harness.calls[-1] == ["reject", "trc_1", "--approval=apr_1", "--reason=wrong camera"]
        assert cockpit.snapshot.approvals == () and cockpit.snapshot.message == "rejected for SYNTH/s000/sh000: export the layout"

    def test_the_log_alone_is_read_without_the_command(self, tmp_path: Path) -> None:
        harness = Harness()
        cockpit = core.Cockpit(harness)
        settings = core.Settings(repo="/b", logs=audit(tmp_path, []))
        cockpit.refresh(settings, "/s/a.blend")
        cockpit.take_changed()
        del harness.calls[:]
        cockpit.read_activity(settings)
        assert not cockpit.take_changed()
        audit(tmp_path, [{"ts": "2026-12-12T03:54:48Z", "level": "info", "kind": "event_received", "session_id": SHOT.session_id, "data": {"topic": "t"}}])
        cockpit.read_activity(settings)
        assert cockpit.take_changed() and cockpit.snapshot.activity[0].text == "event received: t" and harness.calls == []

    def test_a_send_for_another_shot_is_another_job_while_the_first_is_going_out(self) -> None:
        cockpit = core.Cockpit(Harness())
        (sweep,) = core.recipes_of(core.Answer(0, {"recipes": [SWEEP]}))
        other = dataclasses.replace(SHOT, shot="sh010", session_id="pi_sess_blender_SYNTH_s000_sh010")
        assert core.send_job(sweep, SHOT) != core.send_job(sweep, other)
        gate, started, ran = threading.Event(), threading.Event(), []
        assert cockpit.submit(core.send_job(sweep, SHOT), lambda: (started.set(), gate.wait(10), ran.append("sh000")))
        assert started.wait(10)
        # The same recipe for the same shot again is the double click; for the other shot it is a send.
        assert not cockpit.submit(core.send_job(sweep, SHOT), lambda: ran.append("twice"))
        assert cockpit.submit(core.send_job(sweep, other), lambda: ran.append("sh010"))
        gate.set()
        for _ in range(500):
            if not cockpit.busy:
                break
            threading.Event().wait(0.01)
        assert ran == ["sh000", "sh010"]
        cockpit.close()

    def test_jobs_run_one_at_a_time_on_its_thread_and_a_broken_one_does_not_end_it(self) -> None:
        cockpit = core.Cockpit(Harness())
        gate, ran = threading.Event(), []
        started = threading.Event()
        assert cockpit.submit("first", lambda: (started.set(), gate.wait(10), ran.append("first")))
        # A second click while the first is going out is not a second send.
        assert started.wait(10) and not cockpit.submit("first", lambda: ran.append("twice"))
        assert cockpit.submit("refresh", lambda: ran.append("refresh"))
        # The same job waiting twice is once.
        assert not cockpit.submit("refresh", lambda: ran.append("again"))
        assert cockpit.busy and ran == []

        def broken() -> None:
            raise RuntimeError("boom")

        assert cockpit.submit("broken", broken)
        assert cockpit.submit("last", lambda: ran.append("last"))
        gate.set()
        for _ in range(500):
            if not cockpit.busy:
                break
            threading.Event().wait(0.01)
        assert ran == ["first", "refresh", "last"] and not cockpit.busy
        assert cockpit.snapshot.message == "the panel failed: boom" and cockpit.take_changed()
        cockpit.close()
        cockpit.join()
        assert not cockpit.submit("late", lambda: ran.append("late"))


def node() -> str | None:
    found = shutil.which("node")
    if found is None:
        return None
    try:
        version = subprocess.run([found, "--version"], capture_output=True, text=True, timeout=30, check=False).stdout
        return found if int(version.lstrip("v").split(".")[0]) >= 22 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


NODE = node()


@pytest.mark.skipif(NODE is None, reason="no Node 22 or newer on the PATH")
class TestWithTheRealCommand:
    def settings(self, tmp_path: Path) -> core.Settings:
        llm = {"provider": "ollama", "model": "m"}
        agent = {"primary_llm": llm, "local_fallback_llm": llm, "escalation_llm": llm, "escalate_on": [], "max_tokens_per_turn": 1024, "max_turns_per_event": 4, "sidecar_cmd": ["x"]}
        agents = {
            "blender_agent": {**agent, "dcc": "blender", "workfile": "shows://{{show}}/{{sequence}}/{{shot}}/layout/{{shot}}_layout.blend"},
            "usd_agent": {**agent, "dcc": "usd", "workfile": "shows://{{show}}/{{sequence}}/{{shot}}/usd/{{shot}}.usda"},
        }
        shows = str(tmp_path / "shows")
        (tmp_path / "agents.json").write_text(json.dumps({"agents": agents}))
        (tmp_path / "path_map.json").write_text(json.dumps({"roots": {"shows": {"win32": shows, "linux": shows, "wsl2": shows}}}))
        return core.Settings(repo=str(REPO), node=NODE, agents=str(tmp_path / "agents.json"), path_map=str(tmp_path / "path_map.json"), logs=str(tmp_path / "logs"))

    def test_the_open_file_names_its_shot_and_the_shipped_recipes_for_its_agent(self, tmp_path: Path) -> None:
        settings = self.settings(tmp_path)
        scene = tmp_path / "shows" / "SYNTH" / "s000" / "sh000" / "layout" / "sh000_layout.blend"
        # No orchestrator and no bus: the panel still knows the shot and what it could send.
        environ = {**os.environ, "NATS_URL": "nats://127.0.0.1:1", "OPENROUTER_API_KEY": "not-for-the-command"}
        cockpit = core.Cockpit(lambda s, args, timeout: core.run_bjorn(s, args, timeout, environ=environ))
        shown = cockpit.refresh(settings, str(scene))
        assert shown.shot == dataclasses.replace(SHOT, workfile="shows://SYNTH/s000/sh000/layout/sh000_layout.blend"), shown
        assert [(recipe.name, recipe.needs) for recipe in shown.recipes] == [("blender_layout_sweep", ())]
        assert not shown.status.serving and "NATS is not reachable" in shown.status.message
        assert shown.approvals == ()
        assert not cockpit.send(settings, shown.recipes[0], shown.shot)
        assert "blender_layout_sweep was not sent for SYNTH/s000/sh000: NATS is not reachable" in cockpit.snapshot.message

        stage = cockpit.refresh(settings, str(scene.parents[1] / "usd" / "sh000.usda"))
        assert stage.shot is None and stage.shot_message == "this file is not a Blender workfile of a shot"

    def test_a_send_names_the_open_file_as_the_runs_workfile(self, tmp_path: Path) -> None:
        # No bus here, so nothing is published: this checks that the real command takes the
        # flag as the panel writes it. The refusal is the bus's, not the command line's.
        settings = self.settings(tmp_path)
        scene = tmp_path / "shows" / "SYNTH" / "s000" / "sh000" / "layout" / "sh000_layout.blend"
        environ = {**os.environ, "NATS_URL": "nats://127.0.0.1:1"}
        cockpit = core.Cockpit(lambda s, args, timeout: core.run_bjorn(s, args, timeout, environ=environ))
        shown = cockpit.refresh(settings, str(scene))
        args = core.send_args(shown.recipes[0].path, shown.shot)
        assert args[-1] == "--workfile=shows://SYNTH/s000/sh000/layout/sh000_layout.blend"
        answer = core.run_bjorn(settings, args, 60.0, environ=environ)
        assert answer.code == 2 and answer.error.startswith("NATS is not reachable"), answer

    def test_a_path_with_a_shells_characters_is_one_argument(self, tmp_path: Path) -> None:
        settings = self.settings(tmp_path)
        odd = tmp_path / "shows" / "S&echo pwned" / "q" / 'sh"1' / "layout" / 'sh"1_layout.blend'
        answer = core.run_bjorn(settings, ["where", str(odd)], 60.0)
        assert answer.document is not None and answer.document["file"] == str(odd)
        assert "pwned" not in (answer.error or "") or "is no agent's workfile" in answer.error
