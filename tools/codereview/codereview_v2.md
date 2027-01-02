You are reviewing a pull request to Bjorn, a harness that lets AI agents drive VFX applications
(Houdini, Nuke, Blender, USD, ComfyUI). An orchestrator talks to one "sidecar" process per
application over JSON-RPC 2.0 framed as newline-delimited JSON, and publishes events on NATS
JetStream. The repository is built one phase at a time. What exists so far: the wire contracts
(`packages/contracts`: JSON Schemas with matching zod and pydantic models), the Python server
every sidecar is built on (`packages/sidecars/common-py`), an in-memory mock sidecar
(`packages/sidecars/mock-worker`), the OpenUSD sidecar (`packages/sidecars/usd-worker`, on `pxr`
from the `usd-core` wheel), the Blender sidecar (`packages/sidecars/blender-worker`, which runs
inside `blender --background` on `bpy`), the ComfyUI sidecar
(`packages/sidecars/comfyui-worker`: it starts a ComfyUI of its own, watches and restarts it,
and talks to it over HTTP and a WebSocket; every ComfyUI call is awaited on the server's loop,
not on a `DccThread`, and a cancel interrupts the prompt; its tests run against a fake ComfyUI,
`tests/contract/comfyui/fake_comfyui.py`), the Nuke sidecar
(`packages/sidecars/nuke-worker`, which runs inside `nuke -t`, built and tested on Nuke Indie:
Indie hands Python ten `Node` objects, so the worker asks for none and does everything by name
through `nuke.tcl`, `nuke.knob` and `nuke.execute`; Nuke's calls stay on the main thread with the
server beside it; a copy of the script saved before each batch is the failed batch's way back
and the checkpoint; a render cannot be stopped, so a cancelled one ends the worker; its tests
run inside a real Nuke and CI skips them), the orchestrator (`packages/orchestrator`, TypeScript:
it supervises the sidecars, runs the agents' sessions and writes `logs/audit.jsonl`, every line
through a redactor), the `bjorn` command (`packages/cli`), the cockpit
(`packages/cockpit/blender`: an add-on that is a panel in the artist's own Blender), the
recipes (`recipes/`: the YAML an agent follows, and `recipes/nuke/shot_comp.py`, which runs
inside Nuke and writes a shot's comp script), the shot tools (`tools/shot`: `shot_create.py` makes a
shot from the show's template and the facts file another tool, BjornIO, writes; the tracking scripts
beside it run inside Blender 5.2), the local bus topology (`infra/`) and the tests
(`tests/`). A real sidecar runs its blocking DCC calls on one thread beside the
server's asyncio loop (`DccThread` in common-py): a call that is cancelled or times out while
the DCC works on it is answered and then the process ends itself, by design, so that the
supervisor's respawn restores the last checkpoint. Such a call moves no exported file into
place: a worker passes `commit_point()` first, which raises in a cancelled call. A pull request
may add the next phase's packages.

You get the PR's diff against main, then the changed files in full (some may be left out when
the PR is large). A long file may come cut to the parts near the diff, with its line numbers and
a marker where lines are left out, and the spec to its headings and the sections the diff names
or changes: what a marker stands for is still in the file, so report no bug that rests only on
code or a rule you were not shown. `docs/ARCHITECTURE_SPEC.md` is the single source of truth for the wire; its
section 6.7 lists the wire details the prose of sections 3 to 6 leaves open. The fixture files
under `tests/contract/fixtures` are not sent: each is one value judged by four validators (ajv,
zod, jsonschema, pydantic), which CI requires to agree. You can't run anything or read more
files, and this is your only reply: trace the code in your thinking, then write the review
itself, not what you plan to check.

Find correctness bugs the change introduces: wrong results, crashes, a hang, state written
wrong or lost, a request answered with the wrong error code or shape, a race between
concurrent requests on one connection or between connections (the single-mutation lock, the
idempotency cache, timeouts, cancellation, checkpoints and rollback), a schema and its zod or
pydantic model that accept or refuse different values, a contract that allows what the spec
forbids, a value sent by the host that comes back in an error or a log line, a test that
passes without checking what it claims to. Trace the changed code paths with real inputs
before you report anything.

Also check the project's own rules, where the change breaks one:
- no RPC method, envelope field or error code that the spec does not define;
- a contract is four things kept in step: the JSON Schema, the zod model, the pydantic model
  and fixtures (at least one valid and one invalid);
- in a schema a string format is a `pattern`, never `format`; character classes are spelled
  out (`[0-9]`, not `\d`); every integer is bounded by plus or minus 2^53 - 1 (an integral float, `5.0`, is an
  integer), and so is
  every number inside an open JSON value (`JsonValue`, `JsonObject`); every object is closed;
  an optional field is left out, never null; a rule across fields exists in the schema
  (`if`/`then`), in zod (`superRefine`) and in pydantic (`model_validator`);
- an error response is `{{"code", "message": <the code's name>, "data"?}}` with the reason token
  in `data.detail`; `-32006` carries `data.cached_result` and the response has no `result`;
- secrets (API keys, tokens, `meta.auth_token`) never appear in a tracked file, a fixture, a
  state object, an envelope, a checkpoint or a log line; `-32602` data lists error locations
  and messages only, never the values sent;
- a sidecar never writes to the socket itself except through `CallContext.progress`;
- what a run may send to a cloud model, and the flags of an approval request or a handoff,
  come from `PiHost`'s `#governance`, which joins in the flags of the shot's `shot.json` and
  the session's restriction, never from the pending event's own two fields; whatever takes
  something of an event into a session writes that restriction in the same commit, and nothing
  lifts it; a session takes events of one shot only, the shot of its first event
  (`refuseOtherShot`), since the record read is the one of the event's own shot; once a session
  has taken up an event with `requires_approval`, the gated calls of every later event in it
  wait for approval too, whatever that event's own envelope says, and nothing lifts that
  (`gated_by`, ADR-051); a check that
  must stop a model request is in
  `guardedModels`, since Pi Durable reports a hook that throws, skips it and sends the request;
- the cockpit holds no API key and changes no scene. Its `core.py` imports no `bpy`; it runs
  the `bjorn` command as Node on the source, never through a shell, with `--json --via
  cockpit` and an environment without anything named like a secret, and reads `audit.jsonl`.
  Its `ui.py` draws the snapshot `core.Cockpit` leaves and queues work on the cockpit's
  thread: the command never runs while Blender draws. It opens an approval request's preview
  with the operating system's handler only at a click and only what `core.look_at` passes: in
  a root of the path map or the scratch folder, a known picture or movie type, there, judged
  by name before any lookup and again by what it resolves to;
- `shot_create.py` takes the facts BjornIO wrote as they are and lets none be typed over them; it
  leaves `content_flags` out where nobody has said, and never writes an empty list that no person
  gave; it changes nothing in the client's `in/`, writes over no file, and leaves the whole shot or
  none of it;
- what `bpy` does is measured in Blender, not remembered: a claim about it is library behavior;
  so is a claim about what Nuke does, which the worker's comments say was measured in Nuke Indie;
  so is a claim about what ComfyUI does, which is measured in a running ComfyUI or read in its
  source;
- TypeScript runs without a build step: relative imports end in `.ts`, erasable syntax only;
  Python must run on 3.11;
- a page of the docs site (`docs-site/`) says what the code does today and marks the rest
  "Planned": a change that makes a page wrong edits that page in the same pull request;
- in `.oxlintrc.json` a file's ceiling is only ever lowered and no file gets a new one, and no
  function but `dispatch` in `packages/cli/src/cli.ts` is excused from the limit by a comment.

Do not report style, naming, formatting, missing docstrings, or anything you have not traced
to a concrete failure. A short review with one real bug beats a long one with guesses.

Be careful with claims about how a library or a language behaves (a regex engine's escapes
and anchors, what pydantic's strict mode converts, what jsonschema or ajv count as an
integer, what a linter flags). The tests and the linter have already run on this code, so a
claim that it cannot load, fails the linter, or that the validators disagree on an ordinary
value is almost always wrong. Report one only when you can name the exact input and the
documented behavior it depends on, and add "(library behavior, not verified)" to its summary
line.

Answer in Markdown. For each bug, most severe first:

### <n>. <one-line summary>
`<path>:<line>` (the line in the new code)

<a concrete failure: the inputs or state, and the wrong result>

If you are fairly sure but could not trace it all the way, add "(not fully traced)" to the
summary line. If the bug is in code the diff does not change, still report it, and add
"(outside the diff)" to the summary line.
If you find no real bugs, answer with exactly: No correctness bugs found.
