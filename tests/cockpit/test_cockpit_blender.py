"""The cockpit inside a real Blender (ADR-040): its extension validates, installs and enables, its buttons work.

Skipped where no Blender is found: ``VFX_BLENDER`` names one, else ``blender`` on the PATH;
``VFX_BLENDER_SMOKE`` names the newer one. Blender's user folders are pointed at a temporary
folder, so the install touches nothing of the machine's own Blender.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "packages" / "cockpit" / "blender"))

from make_zip import make_zip  # noqa: E402

BLENDER = os.environ.get("VFX_BLENDER") or shutil.which("blender")
SMOKE = os.environ.get("VFX_BLENDER_SMOKE")


def check(blender: str, tmp_path: Path) -> str:
    work = tmp_path / "work"
    work.mkdir()
    packed = {"recipes": str(work / "recipes")}
    archive = make_zip(tmp_path / "dist", packed)
    # The next build, packed with another recipes folder.
    following = make_zip(tmp_path / "dist2", {"recipes": str(work / "next-recipes")})
    resources = tmp_path / "blender-user"
    resources.mkdir()
    # Every other BLENDER_USER_* folder (BLENDER_USER_EXTENSIONS above all) wins over
    # BLENDER_USER_RESOURCES: one left set would have the install land in the machine's own.
    env = {name: value for name, value in os.environ.items() if not name.startswith("BLENDER_USER_")}
    env["BLENDER_USER_RESOURCES"] = str(resources)
    # Blender's own check of the manifest and the zip's layout, as its extensions site runs it.
    valid = subprocess.run(
        [blender, "--factory-startup", "--command", "extension", "validate", str(archive)],
        env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
    )
    assert valid.returncode == 0 and "FATAL" not in valid.stdout + valid.stderr, valid.stdout[-2000:] + valid.stderr[-2000:]
    done = subprocess.run(
        [blender, "--background", "--factory-startup", "--python", str(Path(__file__).with_name("blender_addon_check.py")), "--", str(archive), str(following), str(work), json.dumps(packed)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    assert done.returncode == 0 and "COCKPIT_OK" in done.stdout, done.stdout[-4000:] + done.stderr[-4000:]
    return done.stdout


@pytest.mark.skipif(BLENDER is None, reason="no Blender (set VFX_BLENDER)")
def test_the_zip_installs_and_its_buttons_work_in_the_blender_it_is_built_against(tmp_path: Path) -> None:
    check(BLENDER, tmp_path)


@pytest.mark.skipif(SMOKE is None, reason="no newer Blender (set VFX_BLENDER_SMOKE)")
def test_the_zip_installs_and_its_buttons_work_in_the_newer_blender(tmp_path: Path) -> None:
    check(SMOKE, tmp_path)


def test_the_zip_is_an_extension_with_the_manifest_at_its_top(tmp_path: Path) -> None:
    import tomllib
    import zipfile

    with zipfile.ZipFile(make_zip(tmp_path)) as archive:
        assert sorted(archive.namelist()) == ["__init__.py", "blender_manifest.toml", "core.py", "defaults.json", "ui.py"]
        manifest = tomllib.loads(archive.read("blender_manifest.toml").decode("utf-8"))
        assert json.loads(archive.read("defaults.json")) == {}
    assert (manifest["id"], manifest["type"], manifest["blender_version_min"]) == ("bjorn_cockpit", "add-on", "4.2.0")
    assert len(manifest["tagline"]) <= 64 and not manifest["tagline"].endswith(".")


def test_the_packed_defaults_are_the_settings_the_add_on_reads(tmp_path: Path) -> None:
    import zipfile

    from bjorn_cockpit import core
    from make_zip import FIELDS, main

    assert FIELDS == core.DEFAULT_FIELDS
    with pytest.raises(ValueError, match="no such setting: shot"):
        make_zip(tmp_path, {"shot": "x"})
    # From the command line the Bjorn folder is this checkout, and the paths are made whole.
    archive = main(["--out", str(tmp_path / "cli"), "--agents", "agents.json", "--node", "node22"])
    with zipfile.ZipFile(archive) as packed:
        defaults = json.loads(packed.read("defaults.json"))
    assert defaults == {"repo": str(REPO), "agents": os.path.abspath("agents.json"), "node": "node22"}
    # A Node given as a path is made whole: the command runs in the Bjorn folder, not here.
    with zipfile.ZipFile(main(["--out", str(tmp_path / "path"), "--node", "./bin/node"])) as packed:
        assert json.loads(packed.read("defaults.json"))["node"] == os.path.abspath("bin/node")
    (tmp_path / "defaults.json").write_text(json.dumps(defaults), encoding="utf-8")
    assert core.read_defaults(str(tmp_path / "defaults.json")) == defaults


@pytest.mark.parametrize(
    "text",
    ["", "not json", "[1]", '{"repo": 5, "logs": ""}', '{"shot": "x"}', '{"shot":' + "[" * 10000 + "0" + "]" * 10000 + "}"],
)
def test_a_bad_defaults_file_gives_no_defaults(tmp_path: Path, text: str) -> None:
    from bjorn_cockpit import core

    (tmp_path / "defaults.json").write_text(text, encoding="utf-8")
    assert core.read_defaults(str(tmp_path / "defaults.json")) == {}
    assert core.read_defaults(str(tmp_path / "missing.json")) == {}
