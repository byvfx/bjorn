"""Run inside Blender by test_cockpit_blender.py: install the cockpit's extension, enable it, press its buttons.

    blender --background --factory-startup --python blender_addon_check.py -- <zip> <next build's zip> <work dir> <defaults JSON>

The bjorn command is replaced by a function that records what it was asked, so this checks
the add-on in Blender (registration, settings, operators, the snapshot they leave), not the
command. Prints COCKPIT_OK at the end; any failure is a traceback and exit code 1.
"""

import json
import os
import sys
import time
import traceback

MODULE = "bl_ext.user_default.bjorn_cockpit"


class Drawn:
    """Stands in for a layout: a background Blender draws no panel. Keeps what was put in it."""

    def __init__(self, labels=None, buttons=None) -> None:
        self.labels = [] if labels is None else labels
        self.buttons = [] if buttons is None else buttons

    def column(self, **_):
        return Drawn(self.labels, self.buttons)

    row = column

    def label(self, *, text="", icon="NONE"):
        self.labels.append((text, icon))

    def operator(self, name, *, text="", icon="NONE"):
        import types

        self.buttons.append((name, text, icon))
        return types.SimpleNamespace()


def main() -> None:  # noqa: C901 - one check, read from top to bottom
    import importlib

    import addon_utils
    import bpy

    archive, following, work, packed = sys.argv[sys.argv.index("--") + 1 :]
    # An extension: installed into the user's own repository, and enabled as Blender's package.
    assert bpy.ops.extensions.package_install_files(filepath=archive, repo="user_default", enable_on_install=True) == {"FINISHED"}
    assert MODULE in bpy.context.preferences.addons, ("not enabled", list(bpy.context.preferences.addons.keys()))

    core = importlib.import_module(MODULE + ".core")
    ui = importlib.import_module(MODULE + ".ui")
    assert ui.ADDON == MODULE, ui.ADDON

    assert os.path.realpath(os.path.dirname(ui.__file__)).startswith(os.path.realpath(os.environ["BLENDER_USER_RESOURCES"])), ui.__file__
    for name in ("BJORN_PT_cockpit",):
        assert hasattr(bpy.types, name), name
    assert bpy.app.timers.is_registered(ui._tick)
    # What the panel's own buttons call, and the stock operators it leans on.
    for op in ("cockpit_refresh", "cockpit_send", "cockpit_open_preview", "cockpit_approve", "cockpit_reject"):
        assert hasattr(bpy.ops.bjorn, op), op
    assert hasattr(bpy.ops.preferences, "addon_show")
    assert callable(bpy.types.WindowManager.popup_menu)

    # Installed from a zip there is no checkout around it: the panel has what make_zip.py
    # packed and nothing more, here a recipes folder and no Bjorn folder.
    assert ui.DEFAULTS == json.loads(packed), ui.DEFAULTS
    prefs = ui.preferences()
    assert (prefs.repo, prefs.node, prefs.recipes) == ("", "node", json.loads(packed)["recipes"]), (prefs.repo, prefs.recipes)
    assert ui.settings().repo == ""
    # The next build installed over it: its modules are the ones loaded, a setting never typed
    # in has the new build's default, and the one typed in is kept.
    prefs.agents = os.path.join(work, "agents.json")
    old_ui = ui
    assert bpy.ops.extensions.package_install_files(filepath=following, repo="user_default", enable_on_install=True) == {"FINISHED"}
    core = importlib.import_module(MODULE + ".core")
    ui = importlib.import_module(MODULE + ".ui")
    assert ui is not old_ui and ui.DEFAULTS == {"recipes": os.path.join(work, "next-recipes")}, ui.DEFAULTS
    prefs = ui.preferences()
    assert prefs.recipes == os.path.join(work, "next-recipes"), prefs.recipes
    assert prefs.agents == os.path.join(work, "agents.json"), prefs.agents
    prefs.agents = ""
    prefs.repo = work
    prefs.logs = os.path.join(work, "logs")
    now = ui.settings()
    assert (now.repo, now.node, now.agents) == (work, "node", ""), now
    assert now.logs_dir() == os.path.join(work, "logs")

    calls = []
    shot = {"agent": "blender_agent", "dcc": "blender", "show": "S", "sequence": "q", "shot": "h", "workfile": "x", "session_id": "pi_sess_blender_S_q_h"}
    recipe = {"name": "sweep", "path": os.path.join(work, "sweep.yaml"), "target_agent": "blender_agent", "topic": "t", "description": "d", "requires_approval": False, "parameters": []}
    request = {"approval_id": "apr_1", "trace_id": "trc_1", "agent": "blender_agent", "show": "S", "sequence": "q", "shot": "h", "action_summary": "export", "expires_at": "2099-01-01T00:00:00Z", "content_flags": []}
    state = {"open": [request]}

    def fake(settings, args, timeout):
        calls.append(list(args))
        if args[0] == "where":
            return core.Answer(0, {"file": args[1], "matches": [shot]})
        if args[0] == "recipes":
            return core.Answer(0, {"recipes": [recipe], "unreadable": []})
        if args[0] == "workers":
            return core.Answer(0, {"replies": [{"workers": [{"dcc": "blender", "halted": False, "sidecar": {"status": "warm"}}]}], "malformed": 0})
        if args[0] == "approve" and len(args) == 1:
            return core.Answer(0, {"open": state["open"]})
        if args[0] in ("approve", "reject"):
            state["open"] = []
            return core.Answer(0, {"decision": args[0]})
        if args[0] == "run":
            return core.Answer(0, {"event_id": "evt_1", "requires_approval": False})
        raise AssertionError(args)

    cockpit = ui.cockpit()
    cockpit._run = fake

    def settle() -> None:
        # No event loop in background mode, so no timer: wait for the cockpit's thread here.
        import time

        deadline = time.monotonic() + 20
        while cockpit.busy:
            assert time.monotonic() < deadline, "the cockpit's thread did not finish"
            time.sleep(0.02)

    # A scene never saved is no shot's, and nothing is asked of the harness about it.
    assert bpy.ops.bjorn.cockpit_refresh() == {"FINISHED"}
    settle()
    assert cockpit.snapshot.shot is None and calls == [], calls

    scene = os.path.join(work, "h_layout.blend")
    bpy.ops.wm.save_as_mainfile(filepath=scene)
    bpy.ops.bjorn.cockpit_refresh()
    settle()
    shown = cockpit.snapshot
    assert shown.shot is not None and shown.shot.target == "S/q/h", shown
    assert [r.name for r in shown.recipes] == ["sweep"] and [a.approval_id for a in shown.approvals] == ["apr_1"]
    assert shown.status.serving and shown.status.workers[0].ok
    assert calls[0] == ["where", bpy.data.filepath] and calls[1] == ["recipes", "--agent", "blender_agent"], calls

    # Send. Background Blender's is_dirty is not the real one (always set in 4.2, never in
    # 5.2), so both answers are right here: with it set, the unasked send is refused and the
    # two answers to the question each send; without it, it sends.
    del calls[:]
    asked = "FINISHED"
    try:
        bpy.ops.bjorn.cockpit_send(recipe=recipe["path"])
    except RuntimeError as error:
        asked = str(error)
    settle()
    sent = [call for call in calls if call[0] == "run"]
    if bpy.data.is_dirty:
        assert "unsaved changes" in asked and sent == [], (asked, calls)
    else:
        assert asked == "FINISHED" and len(sent) == 1, (asked, calls)
    for mode in ("SAVE", "AS_IS"):
        del calls[:]
        assert bpy.ops.bjorn.cockpit_send(recipe=recipe["path"], mode=mode) == {"FINISHED"}
        settle()
        sent = [call for call in calls if call[0] == "run"]
        assert sent == [["run", f"--recipe={recipe['path']}", "--param=show=S", "--param=sequence=q", "--param=shot=h", "--workfile=x"]], calls
        assert cockpit.snapshot.message == "sent sweep for S/q/h", cockpit.snapshot.message
    assert os.path.isfile(scene)

    # Settings the shot was not found with: nothing is sent until the panel has read again.
    prefs.recipes = os.path.join(work, "other-recipes")
    del calls[:]
    try:
        bpy.ops.bjorn.cockpit_send(recipe=recipe["path"], mode="AS_IS")
        raise AssertionError("sent with settings the shot was not found with")
    except RuntimeError as error:
        assert "settings changed" in str(error)
    assert calls == []
    bpy.ops.bjorn.cockpit_refresh()
    settle()
    assert [call[0] for call in calls] == ["where", "recipes", "workers", "approve"], calls
    assert bpy.ops.bjorn.cockpit_send(recipe=recipe["path"], mode="AS_IS") == {"FINISHED"}
    settle()

    # A recipe that is not listed is not sent, whatever a script passes.
    try:
        bpy.ops.bjorn.cockpit_send(recipe=os.path.join(work, "other.yaml"), mode="AS_IS")
        raise AssertionError("an unlisted recipe was sent")
    except RuntimeError as error:
        assert "no longer listed" in str(error)

    # A request without a preview lists none; one with a preview lists it, with a button where
    # it may be opened and the reason where not.
    def approvals_drawn() -> Drawn:
        bpy.ops.bjorn.cockpit_refresh()
        settle()
        drawn = Drawn()
        ui._draw_approvals(drawn, cockpit.snapshot)
        icons = {item.identifier for item in bpy.types.UILayout.bl_rna.functions["label"].parameters["icon"].enum_items}
        used = {icon for _, icon in drawn.labels} | {icon for _, _, icon in drawn.buttons}
        assert used <= icons, used - icons
        return drawn

    ui._state["chars"] = 1000  # one line a label
    drawn = approvals_drawn()
    assert not any("preview" in text for text, _ in drawn.labels), drawn.labels
    assert [name for name, _, _ in drawn.buttons] == ["bjorn.cockpit_approve", "bjorn.cockpit_reject"], drawn.buttons

    shows = os.path.join(work, "shows")
    os.makedirs(shows)
    prefs.path_map = os.path.join(work, "path_map.json")
    with open(prefs.path_map, "w", encoding="utf-8") as file:
        json.dump({"roots": {"shows": {name: shows for name in ("win32", "linux", "wsl2")}}}, file)
    movie = os.path.join(shows, "preview.mov")
    with open(movie, "wb") as file:
        file.write(b"x")
    state["open"] = [{**request, "content_flags": ["nda"], "preview_uri": "shows://preview.mov", "preview_path": movie}]
    drawn = approvals_drawn()
    texts = [text for text, _ in drawn.labels]
    assert f"preview: {movie}" in texts and "content: nda" in texts, texts
    assert ("bjorn.cockpit_open_preview", "Open the preview", "HIDE_OFF") in drawn.buttons, drawn.buttons

    # The button hands that file over, and nothing once it may not be opened any more.
    opened = []
    start, core.start_file = core.start_file, opened.append
    try:
        assert bpy.ops.bjorn.cockpit_open_preview(approval="apr_1") == {"FINISHED"}
        assert opened == [os.path.realpath(movie)], opened
        os.remove(movie)
        for approval, why in (("apr_1", "the file is not there"), ("apr_9", "no longer open")):
            try:
                bpy.ops.bjorn.cockpit_open_preview(approval=approval)
                raise AssertionError(f"opened {approval}")
            except RuntimeError as error:
                assert why in str(error), error
        assert len(opened) == 1, opened
    finally:
        core.start_file = start
    drawn = approvals_drawn()
    assert "cannot be opened from here: the file is not there" in [text for text, _ in drawn.labels], drawn.labels
    assert "bjorn.cockpit_open_preview" not in [name for name, _, _ in drawn.buttons]

    # Reject needs a reason; approve answers the one request it names.
    del calls[:]
    try:
        bpy.ops.bjorn.cockpit_reject(approval="apr_1", reason="  ")
        raise AssertionError("a rejection without a reason went out")
    except RuntimeError as error:
        assert "needs a reason" in str(error)
    assert calls == []
    assert bpy.ops.bjorn.cockpit_approve(approval="apr_1") == {"FINISHED"}
    settle()
    assert ["approve", "trc_1", "--approval=apr_1"] in calls, calls
    assert cockpit.snapshot.approvals == () and cockpit.snapshot.message == "approved for S/q/h: export"
    try:
        bpy.ops.bjorn.cockpit_approve(approval="apr_1")
        raise AssertionError("a request no longer open was approved")
    except RuntimeError as error:
        assert "no longer open" in str(error)

    # The timer's own step runs without raising and asks nothing while no panel was drawn.
    del calls[:]
    assert ui._tick() == ui.TICK_S
    settle()
    assert calls == [], calls

    # Settings changed under a panel that is looked at: the timer reads again, without a click
    # and without waiting for the interval (a click while a reading is under way is not queued).
    prefs.recipes = os.path.join(work, "more-recipes")
    ui._state["asked_at"] = ui._state["drawn_at"] = time.monotonic()
    assert ui._tick() == ui.TICK_S
    settle()
    assert [call[0] for call in calls][:1] == ["where"], calls
    assert cockpit.snapshot.found_with == ui.settings(None).discovery()

    addon_utils.disable(MODULE, default_set=True)
    assert not hasattr(bpy.types, "BJORN_PT_cockpit") and not bpy.app.timers.is_registered(ui._tick)
    assert not cockpit.submit("refresh", lambda: None), "a closed cockpit took a job"
    # A job still running when the add-on is switched off and on again belongs to the cockpit
    # it was queued on: it must leave the new one's state alone.
    import threading

    addon_utils.enable(MODULE, default_set=True)
    old = ui.cockpit()
    gate, started = threading.Event(), threading.Event()

    def slow(settings, args, timeout):
        # Held open while a recipe goes out: the job's next step is a reading of the panel.
        if args[0] == "run":
            started.set()
            gate.wait(20)
        return fake(settings, args, timeout)

    old._run = slow
    bpy.ops.bjorn.cockpit_refresh()
    settle_of = lambda one: [__import__("time").sleep(0.02) for _ in range(1000) if one.busy]  # noqa: E731
    settle_of(old)
    assert bpy.ops.bjorn.cockpit_send(recipe=recipe["path"], mode="AS_IS") == {"FINISHED"} and started.wait(20)
    addon_utils.disable(MODULE, default_set=True)
    addon_utils.enable(MODULE, default_set=True)
    new = ui.cockpit()
    assert new is not old
    gate.set()
    old.join(20)
    assert new.snapshot.file == "" and new.snapshot.shot is None, new.snapshot
    addon_utils.disable(MODULE, default_set=True)
    print("COCKPIT_OK", bpy.app.version_string)


try:
    main()
except BaseException:  # noqa: BLE001 - Blender exits 0 on a script that raised
    traceback.print_exc()
    sys.stdout.flush()
    os._exit(1)
