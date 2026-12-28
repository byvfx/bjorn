"""Shot creation from the facts BjornIO writes (``tools/shot/shot_create.py``, ADR-036, ADR-048).

The tests with a ``.blend`` in the template are skipped where no Blender is found (``VFX_BLENDER``,
else ``blender`` on the PATH); the rest needs none.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from vfx_contracts.schemas import validate_with_schema

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "shot"))

import ending  # noqa: E402
import plates  # noqa: E402
import shot_create  # noqa: E402
from rate import blender_rate  # noqa: E402

BLENDER = os.environ.get("VFX_BLENDER") or shutil.which("blender")
FACTS = {
    "show": "SHOW", "sequence": "s010", "shot": "sh010", "frames": [1001, 1040], "handles": 8,
    "fps": 23.976, "size": [1920, 1080], "content_flags": ["talent_nda"],
    "camera": {"lens_mm": 35, "sensor_width_mm": 36.0, "source": "person"},
}  # fmt: skip
STAGE = '#usda 1.0\n(\n    defaultPrim = "World"\n    metersPerUnit = 1\n)\n\ndef Xform "World"\n{\n}\n'
TYPED = ["--sequence", "s010", "--frames", "1001-1040", "--size", "1920x1080"]


@pytest.fixture
def show(tmp_path: Path) -> Path:
    root = tmp_path / "SHOW"
    (root / "_template" / "usd").mkdir(parents=True)
    (root / "_template" / "folders.txt").write_text("in/plate\ntrack\nusd\nrender/lighting\n")
    (root / "_template" / "usd" / "template.usda").write_text(STAGE)
    (root / "config.ocio").write_text("ocio_profile_version: 2\n")
    return root


def say(show: Path, facts: object = FACTS, shot: str = "sh010") -> Path:
    path = show / "bjornio" / "facts" / f"{shot}.facts.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(facts if isinstance(facts, str) else json.dumps(facts), "utf-8")
    return path


def create(show: Path, *more: str, shot: str = "sh010") -> dict:
    assert shot_create.main(["--show-root", str(show), "--shot", shot, *more]) == 0
    record = json.loads((show / "s010" / shot / "shot.json").read_text("utf-8"))
    assert validate_with_schema("shot_record.v1.json", "ShotRecord", record)
    return record


def everything(root: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
        for p in sorted(root.rglob("*"))
    }


def test_a_shot_is_made_from_its_facts(show: Path) -> None:
    from pxr import Sdf

    say(show)
    assert create(show) == {**FACTS, "colour_config": "../../config.ocio"}
    shot = show / "s010" / "sh010"
    assert sorted(everything(shot)) == [
        "in", "in/plate", "render", "render/lighting", "shot.json", "track", "usd", "usd/sh010.usda",
    ]  # fmt: skip
    assert [p.name for p in (show / "s010").iterdir()] == ["sh010"]
    stage = Sdf.Layer.FindOrOpen(str(shot / "usd" / "sh010.usda"))
    assert (stage.startTimeCode, stage.endTimeCode) == (1001, 1040)
    assert (stage.framesPerSecond, stage.timeCodesPerSecond) == (23.976, 23.976)


def test_what_nobody_has_said_is_not_in_the_record(show: Path, capsys) -> None:
    (show / "config.ocio").unlink()
    facts = {k: v for k, v in FACTS.items() if k not in ("content_flags", "handles", "camera")}
    say(show, facts)
    assert create(show) == facts
    assert "nobody has said, so Bjorn keeps the shot on local models" in capsys.readouterr().out


@pytest.mark.parametrize(
    "typed, more",
    [
        ([], {}),
        (["--flags", "none"], {"content_flags": []}),
        (["--flags", "gore,talent_nda"], {"content_flags": ["gore", "talent_nda"]}),
        (["--handles", "0", "--fps", "25"], {"handles": 0, "fps": 25}),
        (["--fps", "23.976"], {"fps": 23.976}),
        (["--lens", "35"], {"camera": {"lens_mm": 35, "source": "person"}}),
    ],
)
def test_a_shot_with_no_facts_is_typed(show: Path, typed: list[str], more: dict) -> None:
    (show / "config.ocio").unlink()
    want = {"show": "SHOW", "sequence": "s010", "shot": "sh010", "frames": [1001, 1040], "fps": 24}
    assert create(show, *TYPED, *typed) == {**want, "size": [1920, 1080], **more}


@pytest.mark.parametrize(
    "typed, why",
    [
        ([], "--sequence, --frames, --size missing"),
        ([*TYPED, "--flags", "Gore"], "content_flags"),
        ([*TYPED, "--flags", "none,gore"], "none alone"),
        ([*TYPED, "--flags", ""], "content_flags"),
        ([*TYPED, "--frames", "1040-1001"], "the first comes after the last"),
        ([*TYPED, "--handles", "20"], "no frame between its handles"),
        ([*TYPED, "--lens", "0"], "lens_mm"),
        ([*TYPED, "--sequence", ".."], "sequence"),
    ],
)
def test_what_is_typed_wrong_makes_nothing(show: Path, typed: list[str], why: str) -> None:
    before = everything(show)
    with pytest.raises(SystemExit, match=why):
        create(show, *typed)
    assert everything(show) == before


@pytest.mark.parametrize(
    "facts, why",
    [
        ("{", "is not JSON"),
        ("[]", "holds no shot record"),
        ({**FACTS, "shot": "sh020"}, "is of sh020, not sh010"),
        ({**FACTS, "show": "OTHER"}, "is of the show OTHER"),
        ({**FACTS, "sequence": "../s010"}, "sequence"),
        ({**FACTS, "sequence": "C:"}, "in files' names"),
        ({**FACTS, "sequence": "s010."}, "in files' names"),
        ({**FACTS, "content_flags": None}, "content_flags"),
        ({**FACTS, "handles": 20}, "no frame between its handles"),
        ({**FACTS, "suggested": {"by": "a", "at": "2026-12-28T00:00:00Z", "shot_type": "2_5d"}},
         "set in Bjorn, by a person"),
        ({k: v for k, v in FACTS.items() if k != "frames"}, "frames"),
    ],
)  # fmt: skip
def test_facts_that_are_not_the_shots_make_nothing(show: Path, facts: object, why: str) -> None:
    say(show, facts)
    before = everything(show)
    with pytest.raises(SystemExit, match=why):
        create(show)
    assert everything(show) == before


def test_facts_are_not_typed_over(show: Path) -> None:
    say(show)
    with pytest.raises(SystemExit, match="--flags cannot be typed as well"):
        create(show, "--flags", "none")
    assert not (show / "s010").exists()


def test_the_clients_files_stay_and_a_shot_is_made_once(show: Path) -> None:
    say(show)
    plate = show / "s010" / "sh010" / "in" / "plate" / "sh010_pl01_v001" / "sh010_pl01_v001.1001.exr"
    plate.parent.mkdir(parents=True)
    plate.write_bytes(b"the client's")
    create(show)
    assert plate.read_bytes() == b"the client's"

    say(show, {**{k: v for k, v in FACTS.items() if k != "handles"}, "content_flags": ["gore"]})
    before = everything(show)
    with pytest.raises(SystemExit) as stopped:
        create(show)
    assert str(stopped.value).splitlines()[1:] == [
        '  content_flags: its shot.json has ["talent_nda"], the facts ["gore"]',
        "  handles: its shot.json has 8, the facts not said",
    ]
    assert everything(show) == before


def test_a_dry_run_makes_nothing(show: Path) -> None:
    say(show)
    before = everything(show)
    assert shot_create.main(["--show-root", str(show), "--shot", "sh010", "--dry-run"]) == 0
    assert everything(show) == before


@pytest.mark.parametrize("ingested", [False, True])
def test_a_failure_leaves_no_half_a_shot(show: Path, ingested: bool) -> None:
    say(show)
    (show / "_template" / "layout").mkdir()
    (show / "_template" / "layout" / "template_layout.blend").write_bytes(b"no scene")
    (show / "s010").mkdir()
    if ingested:
        (show / "s010" / "sh010" / "in").mkdir(parents=True)
    before = everything(show)
    with pytest.raises(SystemExit, match="no shot was made"):
        create(show, "--blender", sys.executable)  # it is there, and sets nothing
    assert everything(show) == before


@pytest.mark.parametrize("now", [{**FACTS, "content_flags": ["gore"]}, None])
def test_facts_that_change_meanwhile_stop_it(show: Path, monkeypatch, now: dict | None) -> None:
    path, build = say(show), shot_create.build

    def changed(*args: object) -> None:
        build(*args)
        say(show, now) if now else path.rename(path.with_name(path.name + ".before"))

    monkeypatch.setattr(shot_create, "build", changed)
    with pytest.raises(SystemExit):
        create(show)
    assert not list((show / "s010").iterdir())


def test_a_template_puts_nothing_among_the_clients_files(show: Path) -> None:
    say(show)
    (show / "_template" / "in").mkdir()
    (show / "_template" / "in" / "note.txt").write_text("x")
    with pytest.raises(SystemExit, match="is the client's"):
        create(show)


@pytest.mark.parametrize(
    "fps, kept",
    [
        (24, (24, 1.0)), (25.0, (25, 1.0)), (23.976, (24, 1.001)), (24000 / 1001, (24, 1.001)),
        (29.97, (30, 1.001)), (59.94, (60, 1.001)), (12.5, (12, 0.96)), (0.4, (1, 2.5)),
    ],
)  # fmt: skip
def test_a_rate_as_blender_keeps_it(fps: float, kept: tuple[int, float]) -> None:
    assert blender_rate(fps) == pytest.approx(kept)


def test_a_show_named_in_other_letters_prints_on_any_console(show: Path) -> None:
    root = show.rename(show.with_name("\u6620\u753b"))
    done = subprocess.run(
        [sys.executable, shot_create.__file__, "--show-root", str(root), "--shot", "sh010", *TYPED],
        env={**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"},
        capture_output=True, timeout=60, check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    record = json.loads((root / "s010" / "sh010" / "shot.json").read_text("utf-8"))
    assert record["show"] == "\u6620\u753b"


def test_a_folder_that_cannot_be_made_is_told(show: Path) -> None:
    (show / "s010").write_text("a file")
    with pytest.raises(SystemExit, match="could not be made|is a file, where"):
        create(show, *TYPED)


def test_the_plate_to_track_is_the_newest_and_never_a_guess(tmp_path: Path) -> None:
    def came(name: str, kind: str = "plate") -> None:
        (tmp_path / "in" / kind / name).mkdir(parents=True)
        for frame in (1002, 1001):
            (tmp_path / "in" / kind / name / f"{name}.{frame}.exr").touch()

    shot = tmp_path.name
    with pytest.raises(SystemExit, match="approve the delivery first"):
        plates.newest(tmp_path)
    came(f"{shot}_pl02_v009")
    came(f"{shot}_pl02_v010")
    assert plates.newest(tmp_path).name == f"{shot}_pl02_v010.1001.exr"
    came(f"{shot}_pl01_v001")
    with pytest.raises(SystemExit, match="which is the hero"):
        plates.newest(tmp_path)
    came(f"{shot}_el02_v002", "element")
    assert plates.roto(tmp_path) is None
    came(f"{shot}_el01_v001", "element")
    assert plates.roto(tmp_path).name == f"{shot}_el01_v001.1001.exr"
    (tmp_path / "in" / "element" / f"{shot}_el01_v002").mkdir()
    with pytest.raises(SystemExit, match="has no numbered EXR"):
        plates.roto(tmp_path)


@pytest.mark.parametrize(
    ("first", "frame", "name"),
    [("a.0001.exr", 2, "a.0002.exr"), ("a.0999.exr", 1000, "a.1000.exr"), ("a_v001_1001.exr", 1002, "a_v001_1002.exr")],
)
def test_the_next_frame_keeps_its_digits(tmp_path: Path, first: str, frame: int, name: str) -> None:
    assert plates.frame_of(tmp_path / first, frame) == tmp_path / name


@pytest.mark.parametrize(
    ("error", "said"), [(SystemExit("no plate"), "STOPPED: no plate"), (KeyError("layout"), "STOPPED: KeyError: 'layout'")]
)
def test_a_tracking_script_that_stops_says_so(monkeypatch, capsys, error: BaseException, said: str) -> None:
    def main(argv: list[str]) -> int:
        assert argv == ["shot"]
        raise error

    monkeypatch.setattr(sys, "argv", ["blender", "--python", "x.py", "--", "shot"])
    with pytest.raises(SystemExit) as left:
        ending.end(main)
    assert left.value.code == 1
    assert capsys.readouterr().err.splitlines()[-1] == said


def test_a_plate_with_a_gap_is_not_tracked(tmp_path: Path) -> None:
    for frame in (1000, 1001, 1002, 1004):
        (tmp_path / f"a.{frame}.exr").touch()
    first = tmp_path / "a.1000.exr"
    assert plates.whole(first, [1001, 1002]).name == "a.1001.exr"
    with pytest.raises(SystemExit, match=r"lacks frames of the shot \(1001-1010\): 1003, 1005, 1006, 1007, 1008 and 2 more"):
        plates.whole(first, [1001, 1010])
    with pytest.raises(SystemExit, match="no frame number"):
        plates.whole(tmp_path / "a.exr", [1001, 1002])


def test_the_first_frame_is_the_lowest_number(tmp_path: Path) -> None:
    folder = tmp_path / "in" / "plate" / f"{tmp_path.name}_pl01_v001"
    folder.mkdir(parents=True)
    for frame in ("9999.EXR", "10000.EXR"):
        (folder / f"a.{frame}").touch()
    assert plates.newest(tmp_path).name == "a.9999.EXR"
    assert plates.frame_of(folder / "a.9999.EXR", 10000).name == "a.10000.EXR"


def test_folders_are_one_a_line(show: Path) -> None:
    folders = show / "_template" / "folders.txt"
    folders.write_bytes("in/plate\r\nrender\\final comp\r\n\r\n".encode("utf-8-sig"))
    create(show, *TYPED)
    made = show / "s010" / "sh010"
    assert (made / "in" / "plate").is_dir() and (made / "render" / "final comp").is_dir()
    assert sorted(p.name for p in made.iterdir()) == ["in", "render", "shot.json", "usd"]


def test_a_clients_file_where_a_folder_goes_makes_nothing(show: Path) -> None:
    there = show / "s010" / "sh010" / "in"
    there.mkdir(parents=True)
    (there / "plate").write_text("a file")
    with pytest.raises(SystemExit, match="is a file, where the shot has a folder"):
        create(show, *TYPED)
    assert [p.name for p in there.parent.iterdir()] == ["in"]


def test_a_shot_that_is_being_made_is_left_to_the_other_run(show: Path) -> None:
    other = show / "s010" / ".sh010.creating"
    other.mkdir(parents=True)
    (other / "half.usda").touch()
    with pytest.raises(SystemExit, match="is being made now"):
        create(show, *TYPED)
    assert (other / "half.usda").exists() and not (show / "s010" / "sh010").exists()


@pytest.mark.parametrize("name", ["usd/sh010.usda", "shot.json"])
def test_two_template_files_of_one_name_make_nothing(show: Path, name: str) -> None:
    (show / "_template" / name).write_text(STAGE)
    with pytest.raises(SystemExit, match="and so would"):
        create(show, *TYPED)
    assert not (show / "s010").exists()


def test_whole_numbers_are_written_whole(show: Path) -> None:
    say(show, {**FACTS, "frames": [1001.0, 1040.0]})
    create(show)
    assert "1001.0" not in (show / "s010" / "sh010" / "shot.json").read_text("utf-8")


@pytest.mark.parametrize("folder", ["../../out", "/out", "C:/out", "a/../../out"])
def test_a_folder_outside_the_shot_makes_nothing(show: Path, folder: str) -> None:
    (show / "_template" / "folders.txt").write_text(f"in\n{folder}\n")
    with pytest.raises(SystemExit, match="not inside a shot"):
        create(show, *TYPED)
    assert not (show / "s010").exists()


def blender(*args: str) -> str:
    done = subprocess.run(
        [str(BLENDER), "--background", "--factory-startup", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
    )  # fmt: skip
    return done.stdout + done.stderr


@pytest.mark.skipif(not BLENDER, reason="no Blender: set VFX_BLENDER")
def test_blender_sets_the_layout_to_the_facts(show: Path) -> None:
    say(show)
    layout = show / "_template" / "layout" / "template_layout.blend"
    layout.parent.mkdir()
    save = f"import bpy; bpy.ops.wm.save_as_mainfile(filepath={str(layout)!r})"
    blender("--python-expr", save)
    create(show, "--blender", str(BLENDER))
    made = show / "s010" / "sh010" / "layout" / "sh010_layout.blend"
    assert [p.name for p in made.parent.iterdir()] == [made.name]
    read = (
        "import bpy; s = bpy.context.scene; r = s.render; print('HAS', s.frame_start, s.frame_end, "
        "r.fps, round(r.fps_base, 6), r.resolution_x, r.resolution_y, r.resolution_percentage)"
    )
    assert "HAS 1001 1040 24 1.001 1920 1080 100" in blender(str(made), "--python-expr", read)


@pytest.mark.skipif(not BLENDER, reason="no Blender: set VFX_BLENDER")
def test_frames_that_blender_cannot_hold_make_no_shot(show: Path) -> None:
    say(show, {**FACTS, "frames": [1001, 2_000_000]})
    layout = show / "_template" / "layout" / "template_layout.blend"
    layout.parent.mkdir()
    save = f"import bpy; bpy.ops.wm.save_as_mainfile(filepath={str(layout)!r})"
    blender("--python-expr", save)
    with pytest.raises(SystemExit, match="FACTS_REFUSED Blender holds frames"):
        create(show, "--blender", str(BLENDER))
    assert not list((show / "s010").iterdir())
