"""The cockpit add-on inside a real Blender (ADR-040): its zip installs, it enables, its buttons work.

Skipped where no Blender is found: ``VFX_BLENDER`` names one, else ``blender`` on the PATH;
``VFX_BLENDER_SMOKE`` names the newer one. Blender's user folders are pointed at a temporary
folder, so the install touches nothing of the machine's own Blender.
"""

from __future__ import annotations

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
    archive = make_zip(tmp_path / "dist")
    work = tmp_path / "work"
    work.mkdir()
    resources = tmp_path / "blender-user"
    resources.mkdir()
    done = subprocess.run(
        [blender, "--background", "--factory-startup", "--python", str(Path(__file__).with_name("blender_addon_check.py")), "--", str(archive), str(work)],
        env={**os.environ, "BLENDER_USER_RESOURCES": str(resources)},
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


def test_the_zip_holds_the_package_and_nothing_else(tmp_path: Path) -> None:
    import zipfile

    with zipfile.ZipFile(make_zip(tmp_path)) as archive:
        assert sorted(archive.namelist()) == ["bjorn_cockpit/__init__.py", "bjorn_cockpit/core.py", "bjorn_cockpit/ui.py"]
