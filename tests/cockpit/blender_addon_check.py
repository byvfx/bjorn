"""Run inside Blender by test_cockpit_blender.py: install the cockpit's zip, enable it, press its buttons.

    blender --background --factory-startup --python blender_addon_check.py -- <zip> <work dir>

The harness command is replaced by a function that records what it was asked, so this checks
the add-on in Blender (registration, settings, operators, the snapshot they leave), not the
command. Prints COCKPIT_OK at the end; any failure is a traceback and exit code 1.
"""

import os
import sys
import time
import traceback


def main() -> None:  # noqa: C901 - one check, read from top to bottom
    import addon_utils
    import bpy

    archive, work = sys.argv[sys.argv.index("--") + 1 :]
    bpy.ops.preferences.addon_install(filepath=archive, overwrite=True)
    addon_utils.enable("bjorn_cockpit", default_set=True)
    assert "bjorn_cockpit" in bpy.context.preferences.addons, "not enabled"

    from bjorn_cockpit import core, ui

    assert os.path.realpath(os.path.dirname(ui.__file__)).startswith(os.path.realpath(os.environ["BLENDER_USER_RESOURCES"])), ui.__file__
    for name in ("BJORN_PT_cockpit",):
        assert hasattr(bpy.types, name), name
    assert bpy.app.timers.is_registered(ui._tick)
    # What the panel's own buttons call, and the stock operators it leans on.
    for op in ("cockpit_refresh", "cockpit_send", "cockpit_approve", "cockpit_reject"):
        assert hasattr(bpy.ops.bjorn, op), op
    assert hasattr(bpy.ops.preferences, "addon_show")
    assert callable(bpy.types.WindowManager.popup_menu)

    # Installed from a zip there is no checkout around it: the panel has no folder until told.
    assert ui.settings().repo == ""
    prefs = ui.preferences()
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

    addon_utils.disable("bjorn_cockpit", default_set=True)
    assert not hasattr(bpy.types, "BJORN_PT_cockpit") and not bpy.app.timers.is_registered(ui._tick)
    assert not cockpit.submit("refresh", lambda: None), "a closed cockpit took a job"
    # A job still running when the add-on is switched off and on again belongs to the cockpit
    # it was queued on: it must leave the new one's state alone.
    import threading

    addon_utils.enable("bjorn_cockpit", default_set=True)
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
    addon_utils.disable("bjorn_cockpit", default_set=True)
    addon_utils.enable("bjorn_cockpit", default_set=True)
    new = ui.cockpit()
    assert new is not old
    gate.set()
    old.join(20)
    assert new.snapshot.file == "" and new.snapshot.shot is None, new.snapshot
    addon_utils.disable("bjorn_cockpit", default_set=True)
    print("COCKPIT_OK", bpy.app.version_string)


try:
    main()
except BaseException:  # noqa: BLE001 - Blender exits 0 on a script that raised
    traceback.print_exc()
    sys.stdout.flush()
    os._exit(1)
