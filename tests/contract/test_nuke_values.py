"""The parts of the Nuke sidecar that have no ``nuke`` in them (spec 6.13, ADR-044): a frame
token in a file name, and a JSON value for a knob. They run without a Nuke, CI included; the
worker itself is tested in ``test_nuke_worker.py``, inside one."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import pytest

WORKER = Path(__file__).resolve().parents[2] / "packages" / "sidecars" / "nuke-worker"
sys.path.insert(0, str(WORKER))

from vfx_nuke_worker import frames, knobs  # noqa: E402 - the worker is no installed package


def test_a_frame_token_is_a_run_of_hashes_or_a_printf_one_in_the_files_name() -> None:
    assert frames.has_token("C:/shot/plate.####.exr")
    assert frames.has_token("/shot/plate.%04d.exr")
    assert frames.has_token("/shot/plate.%d.exr")
    assert not frames.has_token("/shot/plate.exr")
    assert not frames.has_token("/sh##/plate.exr")  # a folder's name is left alone
    assert frames.printf("/sh##/plate.####.exr") == "/sh##/plate.%04d.exr"
    assert frames.printf("C:\\shot\\plate.#.exr") == "C:\\shot\\plate.%01d.exr"
    assert frames.expand("/shot/plate.####.exr", 7) == "/shot/plate.0007.exr"
    assert frames.expand("/shot/plate.%04d.exr", 1001) == "/shot/plate.1001.exr"
    assert frames.expand("/shot/plate.%d.exr", 12) == "/shot/plate.12.exr"
    assert frames.expand("/shot/plate.##.exr", 1001) == "/shot/plate.1001.exr"
    assert frames.expand("/shot/plate.####.exr", -5) == "/shot/plate.-005.exr"  # as C pads it
    assert frames.expand("/shot/still.exr", 9) == "/shot/still.exr"
    # As Nuke reads it (measured): a %d that starts a word is a token.
    assert frames.expand("/shot/plate_%depth.exr", 7) == "/shot/plate_7epth.exr"
    assert frames.suffix("/shot/plate.%04d.EXR") == "exr"
    assert frames.suffix("/shot.v1/plate") == ""


@pytest.mark.parametrize(
    ("knob_class", "value", "text"),
    [
        ("Array_Knob", 2, "2"),
        ("Array_Knob", 2.0, "2"),  # an integral float is an integer
        ("Array_Knob", 0.25, "0.25"),
        ("Array_Knob", 1e-05, "1e-05"),
        ("WH_Knob", [3, 4.5], "3 4.5"),
        ("AColor_Knob", [1, 2, 3, 4], "1 2 3 4"),
        ("Int_Knob", 1001, "1001"),
        ("Boolean_Knob", True, "true"),
        ("Disable_Knob", False, "false"),
        ("String_Knob", "a {b} \\ c", "a {b} \\ c"),
        ("Multiline_Eval_String_Knob", "two\nlines", "two\nlines"),
        ("File_Knob", "C:\\shows\\plate.####.exr", "C:/shows/plate.####.exr"),
        ("File_Knob", "", ""),
        ("Enumeration_Knob", "box", "box"),
        ("ChannelMask_Knob", "rgb", "rgb"),
    ],
)
def test_a_value_becomes_the_text_nuke_sets_a_knob_from(
    knob_class: str, value: Any, text: str
) -> None:
    assert knobs.to_text(knob_class, value) == text


@pytest.mark.parametrize(
    ("knob_class", "value"),
    [
        ("Array_Knob", "abc"),  # Nuke would keep it as the expression {abc}
        ("Array_Knob", "frame*2"),
        ("Array_Knob", True),
        ("Array_Knob", []),
        ("Array_Knob", [1, "2"]),
        ("Array_Knob", None),
        ("Int_Knob", 1001.7),
        ("Boolean_Knob", "maybe"),  # Nuke would make it false
        ("Boolean_Knob", 1),
        ("String_Knob", 3),
        ("String_Knob", "[python {1+1}]"),
        ("Multiline_Eval_String_Knob", "frame [frame]"),
        ("File_Knob", "[python {'x'}].exr"),
        ("File_Knob", "$env(HOME)/x.exr"),
        ("File_Knob", "C:/shows/100$/x.exr"),
        # A Text node's message is evaluated when it renders: the environment in a frame.
        ("Multiline_Eval_String_Knob", "$env(VFX_SIDECAR_AUTH_TOKEN)"),
        ("String_Knob", "${home}"),
        ("EvalString_Knob", "$::env(HOME)"),
        ("Enumeration_Knob", 2),
        ("Enumeration_Knob", " "),
        ("ChannelMask_Knob", ["rgb"]),
    ],
)
def test_a_value_of_the_wrong_kind_is_refused(knob_class: str, value: Any) -> None:
    with pytest.raises(knobs.BadValue):
        knobs.to_text(knob_class, value)


@pytest.mark.parametrize("knob_class", ["PythonKnob", "PyScript_Knob", "RotoKnob", "Tab_Knob"])
def test_a_knob_of_code_or_of_no_plain_value_is_not_set(knob_class: str) -> None:
    with pytest.raises(knobs.Unsupported):
        knobs.to_text(knob_class, "import os")


def test_a_dollar_sign_that_names_no_variable_is_text() -> None:
    assert knobs.to_text("String_Knob", "100 $") == "100 $"
    assert knobs.to_text("Multiline_Eval_String_Knob", "$ 5, or 5$.") == "$ 5, or 5$."


def test_what_nuke_holds_after_a_set_is_compared_with_what_was_sent() -> None:
    assert knobs.same("Array_Knob", "0.30000000000000004", "0.3")  # ten digits come back
    assert knobs.same("WH_Knob", "3 3", "3")  # one number for a row that is all the same
    assert knobs.same("XY_Knob", "10 20", "10 20")
    assert not knobs.same("XY_Knob", "5", "5 0")  # Nuke filled in the rest
    assert not knobs.same("Array_Knob", "2", "{curve x1 2}")
    assert not knobs.same("ChannelMask_Knob", "nosuchlayer", "none")
    assert knobs.same("Format_Knob", "HD_1080", "1920 1080 0 0 1920 1080 1 HD_1080")
    assert not knobs.same("Format_Knob", "nosuch", "1920 1080 0 0 1920 1080 1 HD_1080")
    assert knobs.same("String_Knob", "", "")


def test_a_knobs_text_comes_back_as_a_json_value() -> None:
    assert knobs.from_text("Array_Knob", "2") == 2
    assert knobs.from_text("Array_Knob", "0.5") == 0.5
    assert knobs.from_text("WH_Knob", "3 4.5") == [3, 4.5]
    assert knobs.from_text("Array_Knob", "{frame*2}") == "{frame*2}"
    assert knobs.from_text("Boolean_Knob", "true") is True
    assert knobs.from_text("Disable_Knob", "false") is False
    assert knobs.from_text("String_Knob", "12") == "12"
    assert knobs.from_text("File_Knob", "C:/a.####.exr") == "C:/a.####.exr"


def test_the_worker_asks_nuke_for_no_node_object() -> None:
    """Nuke Indie hands Python ten ``Node`` objects and then ``None`` (ADR-044): everything is
    by name. These are the calls that return one."""
    handed_out = re.compile(
        r"nuke\.(toNode|nodes\b|allNodes|root\(|createNode|selectedNodes?|thisNode|thisGroup"
        r"|thisParent|activeViewer|clone|Root\(|Node\b|Group\b)"
    )
    sources = sorted((WORKER / "vfx_nuke_worker").glob("*.py"))
    assert len(sources) >= 6
    for source in sources:
        for number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            assert not handed_out.search(code), f"{source.name}:{number}: {line.strip()}"
