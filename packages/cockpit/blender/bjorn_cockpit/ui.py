"""The panel, its buttons and its settings: the part of the cockpit that needs ``bpy``.

Nothing here runs the bjorn command while Blender draws: a button queues a job on the
cockpit's thread, a timer sees it end and asks for a redraw, and the panel draws the
snapshot it left. Nothing here changes the scene; the one thing it may do to the file is
save it, when the artist picks "Save and send". A preview is opened outside Blender, in the
artist's own viewer, for the same reason.
"""

from __future__ import annotations

import os
import time

import bpy

from . import core

ADDON = __package__ or "bjorn_cockpit"
TICK_S = 1.0
# What make_zip.py packed: a fresh install's folder settings, so each new build need not be told.
DEFAULTS = core.read_defaults(os.path.join(os.path.dirname(os.path.abspath(__file__)), core.DEFAULTS_FILE))

_cockpit = core.Cockpit()
# Nothing is asked until the panel is drawn once: an add-on nobody looks at runs no command.
_state = {"drawn_at": -1.0, "asked_at": 0.0, "chars": 30}


def cockpit() -> core.Cockpit:
    return _cockpit


def _checkout_of_this_file() -> str:
    """The checkout the add-on runs from, when it was not copied out of one."""
    folder = os.path.dirname(os.path.abspath(__file__))
    for _ in range(4):
        folder = os.path.dirname(folder)
    return folder if os.path.isfile(os.path.join(folder, "packages", "cli", "src", "main.ts")) else ""


def preferences(context: bpy.types.Context | None = None):
    """The add-on's settings, or None where Blender holds none for it (enabled for a session only)."""
    addon = (context or bpy.context).preferences.addons.get(ADDON)
    return addon.preferences if addon is not None else None


def settings(context: bpy.types.Context | None = None) -> core.Settings:
    prefs = preferences(context)
    path = lambda value: bpy.path.abspath(value) if value else ""  # noqa: E731
    if prefs is None:
        return core.Settings(**{"repo": _checkout_of_this_file(), **DEFAULTS})
    return core.Settings(
        repo=path(prefs.repo) or _checkout_of_this_file(),
        node=path(prefs.node) if os.sep in prefs.node or "/" in prefs.node else (prefs.node or "node"),
        agents=path(prefs.agents),
        path_map=path(prefs.path_map),
        recipes=path(prefs.recipes),
        logs=path(prefs.logs),
    )


def _lines(context: bpy.types.Context | None = None) -> int:
    prefs = preferences(context)
    return prefs.activity_lines if prefs is not None else 12


def _interval(context: bpy.types.Context | None = None) -> float:
    prefs = preferences(context)
    return prefs.interval if prefs is not None else 10.0


def queue_refresh(context: bpy.types.Context | None = None) -> bool:
    """Queue a reading of everything the panel shows. The settings are read here, on Blender's thread."""
    now, file, limit = settings(context), bpy.data.filepath, _lines(context)
    _state["asked_at"] = time.monotonic()
    # The cockpit of now: a job outlives an add-on switched off and on, and is the old one's.
    mine = _cockpit
    return mine.submit("refresh", lambda: mine.refresh(now, file, limit) and None)


def _redraw() -> None:
    manager = bpy.context.window_manager
    for window in manager.windows if manager is not None else []:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def _tick() -> float:
    """Once a second: redraw when a job ended, and read again while the panel is looked at."""
    try:
        if _cockpit.take_changed():
            _redraw()
        now = time.monotonic()
        # Only a panel someone can see asks again: a draw since the last asking says so.
        seen = _state["drawn_at"] >= _state["asked_at"]
        stale = now - _state["asked_at"] >= _interval()
        moved = bpy.data.filepath != _cockpit.snapshot.file
        # Settings changed since the shot was found: a click on Refresh while a reading was
        # under way queued nothing, so the timer reads again with the settings of now.
        changed = _cockpit.snapshot.found_with != settings(None).discovery()
        if seen and not _cockpit.busy and (stale or moved or changed):
            queue_refresh()
    except Exception as error:  # noqa: BLE001 - a timer that raises is dropped by Blender
        print(f"bjorn cockpit: {error}")
    return TICK_S


class BJORN_AP_cockpit(bpy.types.AddonPreferences):
    bl_idname = ADDON

    repo: bpy.props.StringProperty(
        name="Bjorn folder",
        description="The Bjorn checkout, where the bjorn command is run",
        default=DEFAULTS.get("repo", ""),
        subtype="DIR_PATH",
    )
    node: bpy.props.StringProperty(
        name="Node",
        description="The Node (22 or newer) that runs the bjorn command: a name on the PATH, or a path",
        default=DEFAULTS.get("node", "node"),
    )
    agents: bpy.props.StringProperty(
        name="agents.json",
        description="The agents file the orchestrator was started with. Empty: the checkout's own",
        default=DEFAULTS.get("agents", ""),
        subtype="FILE_PATH",
    )
    path_map: bpy.props.StringProperty(
        name="path_map.json",
        description="The path map the orchestrator was started with. Empty: the checkout's own",
        default=DEFAULTS.get("path_map", ""),
        subtype="FILE_PATH",
    )
    recipes: bpy.props.StringProperty(
        name="Recipes folder",
        description="The folder of recipes to offer. Empty: the checkout's recipes folder",
        default=DEFAULTS.get("recipes", ""),
        subtype="DIR_PATH",
    )
    logs: bpy.props.StringProperty(
        name="Logs folder",
        description="The folder of the orchestrator's audit.jsonl. Empty: the checkout's logs folder",
        default=DEFAULTS.get("logs", ""),
        subtype="DIR_PATH",
    )
    interval: bpy.props.FloatProperty(
        name="Refresh every (s)",
        description="How often the panel asks the harness again while it is open",
        default=10.0,
        min=3.0,
        max=600.0,
    )
    activity_lines: bpy.props.IntProperty(name="Activity lines", default=12, min=1, max=50)

    def draw(self, context):
        layout = self.layout
        layout.label(text="The panel runs the bjorn command and reads its audit log. It holds no API key.")
        for name in ("repo", "node", "agents", "path_map", "recipes", "logs", "interval", "activity_lines"):
            layout.prop(self, name)


def _approval(approval_id: str) -> core.Approval | None:
    return next((item for item in _cockpit.snapshot.approvals if item.approval_id == approval_id), None)


class BJORN_OT_cockpit_refresh(bpy.types.Operator):
    bl_idname = "bjorn.cockpit_refresh"
    bl_label = "Refresh"
    bl_description = "Ask the harness again: the shot's workers, its open approvals and its activity"

    def execute(self, context):
        queue_refresh(context)
        return {"FINISHED"}


class BJORN_OT_cockpit_send(bpy.types.Operator):
    bl_idname = "bjorn.cockpit_send"
    bl_label = "Send to the agents"
    bl_description = "Send this recipe for the open shot. The agent works on the file on disk, in its own Blender"

    recipe: bpy.props.StringProperty(options={"SKIP_SAVE"})
    mode: bpy.props.EnumProperty(
        items=(
            ("ASK", "Ask", "Ask when the scene has unsaved changes"),
            ("SAVE", "Save and send", "Save the scene, then send"),
            ("AS_IS", "Send without saving", "Send: the agent sees the file as last saved"),
        ),
        default="ASK",
        options={"SKIP_SAVE"},
    )

    def invoke(self, context, event):
        if self.mode != "ASK" or core.send_choice(bool(bpy.data.filepath), bpy.data.is_dirty) != "ask":
            return self.execute(context)
        recipe = self.recipe

        def draw(menu, _context):
            layout = menu.layout
            layout.label(text="The agent reads the saved file, not what is on screen.")
            for mode, text, icon in (("SAVE", "Save and send", "FILE_TICK"), ("AS_IS", "Send without saving", "PLAY")):
                button = layout.operator(BJORN_OT_cockpit_send.bl_idname, text=text, icon=icon)
                button.recipe = recipe
                button.mode = mode
            layout.label(text="Click away to cancel.")

        context.window_manager.popup_menu(draw, title="The scene has unsaved changes", icon="QUESTION")
        return {"CANCELLED"}

    def execute(self, context):
        # One reading of the panel's state: what is checked here is what is sent.
        mine = _cockpit
        shown = mine.snapshot
        recipe = next((item for item in shown.recipes if item.path == self.recipe), None)
        if recipe is None:
            self.report({"ERROR"}, "That recipe is no longer listed: refresh the panel")
            return {"CANCELLED"}
        choice = core.send_choice(bool(bpy.data.filepath), bpy.data.is_dirty)
        if choice == "no_file":
            self.report({"ERROR"}, "Save the scene first: the agent works on the file")
            return {"CANCELLED"}
        if self.mode == "ASK" and choice == "ask":
            # Reached without the question (a script, a key binding): do not choose for the artist.
            self.report({"ERROR"}, "The scene has unsaved changes: save and send, or send without saving")
            return {"CANCELLED"}
        if self.mode == "SAVE" and bpy.ops.wm.save_mainfile() != {"FINISHED"}:
            self.report({"ERROR"}, "The scene was not saved, so nothing was sent")
            return {"CANCELLED"}
        now, file, limit = settings(context), bpy.data.filepath, _lines(context)
        shot = shown.shot
        if file != shown.file or shot is None:
            self.report({"ERROR"}, "The open file changed: refresh the panel")
            return {"CANCELLED"}
        if shown.found_with != now.discovery():
            self.report({"ERROR"}, "The add-on's settings changed: refresh the panel")
            return {"CANCELLED"}

        def job() -> None:
            # The shot read at the click: a refresh for another file may end before this runs.
            mine.send(now, recipe, shot)
            mine.refresh(now, file, limit)

        if not mine.submit(core.send_job(recipe, shot), job):
            # Not queued: say so, so a click that sent nothing is not taken for a send.
            self.report({"WARNING"}, f"{recipe.name} is already being sent for {shot.target}")
            return {"CANCELLED"}
        return {"FINISHED"}


class BJORN_OT_cockpit_open_preview(bpy.types.Operator):
    bl_idname = "bjorn.cockpit_open_preview"
    bl_label = "Open the preview"
    bl_description = "Open what the agent rendered for this request in your own viewer, outside Blender"

    approval: bpy.props.StringProperty(options={"SKIP_SAVE"})

    def execute(self, context):
        approval = _approval(self.approval)
        if approval is None:
            self.report({"ERROR"}, "That request is no longer open: refresh the panel")
            return {"CANCELLED"}
        why = core.open_preview(approval, settings(context))
        if why:
            self.report({"ERROR"}, f"The preview was not opened: {why}")
            return {"CANCELLED"}
        return {"FINISHED"}


class BJORN_OT_cockpit_approve(bpy.types.Operator):
    bl_idname = "bjorn.cockpit_approve"
    bl_label = "Approve this?"
    bl_description = "Let the held export or render run"

    approval: bpy.props.StringProperty(options={"SKIP_SAVE"})

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        return _decide(self, context, "approve", self.approval, "")


class BJORN_OT_cockpit_reject(bpy.types.Operator):
    bl_idname = "bjorn.cockpit_reject"
    bl_label = "Reject"
    bl_description = "Refuse the held export or render, with a reason the agent is told"

    approval: bpy.props.StringProperty(options={"SKIP_SAVE"})
    reason: bpy.props.StringProperty(name="Reason", options={"SKIP_SAVE"})

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop(self, "reason")

    def execute(self, context):
        if not self.reason.strip():
            self.report({"ERROR"}, "A rejection needs a reason")
            return {"CANCELLED"}
        return _decide(self, context, "reject", self.approval, self.reason)


def _decide(operator, context, decision: str, approval_id: str, reason: str):
    approval = _approval(approval_id)
    if approval is None:
        operator.report({"ERROR"}, "That request is no longer open: refresh the panel")
        return {"CANCELLED"}
    now, file, limit = settings(context), bpy.data.filepath, _lines(context)

    def job() -> None:
        mine.decide(now, decision, approval, reason)
        mine.refresh(now, file, limit)

    mine = _cockpit
    if not mine.submit(f"decide:{approval.approval_id}", job):
        operator.report({"WARNING"}, "That request is already being decided")
        return {"CANCELLED"}
    return {"FINISHED"}


class BJORN_PT_cockpit(bpy.types.Panel):
    bl_idname = "BJORN_PT_cockpit"
    bl_label = "Bjorn"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Bjorn"

    def draw(self, context):
        _state["drawn_at"] = time.monotonic()
        _state["chars"] = _width(context)
        layout = self.layout
        shown = _cockpit.snapshot
        now = settings(context)

        if not now.repo:
            layout.label(text="Set the Bjorn folder first.", icon="ERROR")
            layout.operator("preferences.addon_show", text="Open the settings").module = ADDON
            return

        header = layout.row()
        header.label(text=shown.shot.target if shown.shot else "No shot", icon="FILE_BLEND")
        header.operator(BJORN_OT_cockpit_refresh.bl_idname, text="", icon="FILE_REFRESH")
        if _cockpit.busy:
            layout.label(text="Asking the harness…", icon="SORTTIME")
        if shown.shot is None:
            _say(layout, shown.shot_message if bpy.data.filepath else core.Snapshot.shot_message, "INFO")
            return
        if bpy.data.filepath != shown.file:
            layout.label(text="Another file is open: reading…", icon="INFO")
            return

        _draw_status(layout.box(), shown)
        _draw_send(layout.box(), shown)
        _draw_approvals(layout.box(), shown)
        _draw_activity(layout.box(), shown)


ICONS = {"ok": "CHECKMARK", "error": "ERROR", "info": "INFO"}


def _width(context) -> int:
    """About how many characters fit on a line of the panel."""
    region = getattr(context, "region", None)
    scale = context.preferences.system.ui_scale or 1.0
    return int((region.width if region else 300) / (8 * scale)) - 6


def _say(layout, text: str, icon: str = "NONE", lines_of=core.wrapped) -> None:
    """A label that keeps all its words: a long one goes over several lines."""
    lines = lines_of(text, _state["chars"])
    column = layout.column(align=True) if len(lines) > 1 else layout
    for at, line in enumerate(lines):
        column.label(text=line, icon=icon if at == 0 else ("BLANK1" if icon != "NONE" else "NONE"))


def _draw_status(box, shown: core.Snapshot) -> None:
    box.label(text="Status")
    text, kind = core.status_note(shown.status)
    if text:
        _say(box, text, ICONS[kind])
    for worker in shown.status.workers:
        box.label(text=f"{worker.dcc}: {worker.state}", icon="CHECKMARK" if worker.ok else "ERROR")


def _draw_send(box, shown: core.Snapshot) -> None:
    box.label(text="Send work")
    text, kind = core.recipes_note(shown)
    if text:
        _say(box, text, ICONS[kind])
    for recipe in shown.recipes:
        row = box.row()
        if recipe.needs:
            row.enabled = False
            row.label(text=f"{recipe.name} (needs {', '.join(recipe.needs)})")
            continue
        button = row.operator(BJORN_OT_cockpit_send.bl_idname, text=recipe.name, icon="PLAY")
        button.recipe = recipe.path
        button.mode = "ASK"
        if recipe.requires_approval:
            row.label(text="", icon="LOCKED")
    if bpy.data.is_dirty:
        _say(box, "Unsaved changes: the agent reads the saved file", "INFO")
    if shown.message:
        _say(box, shown.message, "ERROR" if shown.message_is_error else "CHECKMARK")


def _draw_approvals(box, shown: core.Snapshot) -> None:
    box.label(text=f"Approvals ({len(shown.approvals)})" if not shown.approvals_message else "Approvals")
    if shown.approvals_message:
        _say(box, shown.approvals_message, "ERROR")
    for approval in shown.approvals:
        item = box.column(align=True)
        _say(item, f"{approval.agent}: {approval.summary}", "LOCKED")
        if approval.content_flags:
            _say(item, f"content: {', '.join(approval.content_flags)}")
        if approval.preview is not None:
            _draw_preview(item, approval)
        row = item.row(align=True)
        row.operator(BJORN_OT_cockpit_approve.bl_idname, text="Approve", icon="CHECKMARK").approval = approval.approval_id
        row.operator(BJORN_OT_cockpit_reject.bl_idname, text="Reject", icon="X").approval = approval.approval_id


def _draw_preview(item, approval: core.Approval) -> None:
    preview = approval.preview
    # The whole path, not a cut one: where there is no button it is what the artist goes by.
    _say(item, f"preview: {preview.shown()}", "FILE_IMAGE", core.cut)
    if preview.file:
        text = "Open the preview's first frame" if preview.sequence else "Open the preview"
        item.operator(BJORN_OT_cockpit_open_preview.bl_idname, text=text, icon="HIDE_OFF").approval = approval.approval_id
    else:
        _say(item, f"cannot be opened from here: {preview.why}", "INFO")


def _draw_activity(box, shown: core.Snapshot) -> None:
    box.label(text="Activity")
    if shown.activity_message:
        _say(box, shown.activity_message, "ERROR")
    if not shown.activity and not shown.activity_message:
        box.label(text="Nothing yet today")
    for line in shown.activity:
        icon = {"error": "ERROR", "warn": "INFO"}.get(line.level, "DOT")
        _say(box, f"{line.time}  {line.text}", icon)


CLASSES = (
    BJORN_AP_cockpit,
    BJORN_OT_cockpit_refresh,
    BJORN_OT_cockpit_send,
    BJORN_OT_cockpit_open_preview,
    BJORN_OT_cockpit_approve,
    BJORN_OT_cockpit_reject,
    BJORN_PT_cockpit,
)


def register() -> None:
    global _cockpit
    _cockpit = core.Cockpit()
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=TICK_S, persistent=True)


def unregister() -> None:
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    _cockpit.close()
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
