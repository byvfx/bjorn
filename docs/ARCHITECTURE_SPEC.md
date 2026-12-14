# **VFX AI Agent Harness — Living Architecture & Coding Spec**

# **Document Metadata**

* **Spec Version:** 1.0-draft  
* **Status:** Living Architecture & Implementation Blueprint  
* **Last Updated:** 2026-12-06  
* **Supported DCC Workers (5):** Houdini, Blender, Nuke, OpenUSD, ComfyUI  
* **Core Runtime:** Pi Durable (per-DCC persistent sessions \+ SQLite/JSONL atomic state)  
* **Control Plane:** Stateless Cron-to-Bus Bridge (TypeScript) \+ NATS JetStream Event Bus \+ JSON-RPC 2.0 Sidecars \+ A2A Inter-Agent Delegation \+ Goose-Style YAML Recipes & Unified harness CLI (run/schedule/workers/approve \+ Webhook Adapters)

# **1\. Coding Agent Operating Instructions**

Any coding agent working from this specification MUST follow these rules:

1. **Treat this document as the single source of truth.** Never invent undocumented RPC methods, event envelope fields, or error codes without first adding them to the relevant section and logging an entry in Section 10 (Architecture Decision Log).  
2. **Preserve core invariants across all phases:**  
   * Single-owner session locking per `session_id` (Pi Durable SQLite has no cross-process locking).  
   * Every mutating RPC and bus event MUST be idempotent via `idempotency_key`.  
   * Every agent-to-agent dispatch MUST increment `trace.hop_count` and halt if `hop_count > max_hops`.  
   * Every DCC mutation MUST be backed by a verifiable rollback checkpoint (`checkpoint_ref`) before touching scene or workflow state.  
   * No DCC agent may directly touch another DCC's sidecar socket; cross-DCC collaboration happens strictly through the Event Bus (pub/sub) or A2A tasks.  
   * Filesystem & secret safety: enforce `allowed_roots` path jailing, write-once `/publish/` immutability, 0600 Unix socket permissions (or bearer token on 127.0.0.1 TCP fallback), and never serialize API keys or secrets into `PiDccAppState`, NATS envelopes, or checkpoints.  
   * Observability: every RPC call, rollback, approval decision, and dead-lettered event MUST append a structured JSONL record to the audit log.  
   * Content-restricted & NDA shot routing: any event carrying non-empty `governance.content_flags` (e.g., `"nudity"`, `"gore"`, `"talent_nda"`) or `governance.routing_policy === "local_only"` MUST hard-block cloud LLM/VLM escalation (staying strictly on local/private open-weight models or pausing at the human approval gate) and MUST strip preview media attachments from external webhooks (e.g., Discord).  
3. **Update living sections on every completed milestone:** Check off completed items in Section 9 (Phased Build Plan), record deviations in Section 10 (ADR Log), and close resolved items in Section 11 (Open Questions).  
4. **Build contract-first:** Implement shared schemas/validators and mock sidecars in Phase 0 before wiring real DCC binaries.

# **2\. System Topology & Two-Tier Communication**

The harness separates **vertical DCC control** from **horizontal agent coordination** so each specialist agent stays small, deterministic, and isolated to a single tool's schema and memory.

## **2.1 Architectural Layers**

* **Stateless Cron-to-Bus Bridge:** Evaluates `schedules.json` using scheduled `fire_time` (never wall-clock `now()`), wraps targets in `EventEnvelope v1`, and publishes to the bus with deterministic deduplication IDs.  
* **Event Bus & Governance Router (NATS JetStream):** Durable pub/sub transport enforcing native `Nats-Msg-Id` publish-side deduplication, hierarchical subject routing (`schedule.>`, `blender.layout.*`, `comfyui.plate.*`), schema validation, retry backoff, dead-lettering, and `hop_count <= max_hops` circuit breaking.  
* **Pi Durable Host & Session Dispatcher:** Single-process host managing five dedicated specialist agent sessions per shot (`houdini_agent`, `blender_agent`, `nuke_agent`, `usd_agent`, `comfyui_agent`). Enforces per-session in-process mutexes and commits typed `PiDccAppState` atomically alongside conversation turns.  
* **Persistent DCC Sidecar Workers:** Long-lived local or remote workers exposing a uniform JSON-RPC 2.0 contract (`scene.inspect`, `scene.mutate`, `scene.validate`, `scene.checkpoint`, `worker.ping`, `worker.cancel`, `worker.progress`).  
* **Human Review & Publish Gate:** Pausable workflow state governed by a bus-backed approval contract (`workflow.approval_requested` \-\> `workflow.approved` or `workflow.rejected`), surfaced via a local CLI/TUI first and optional Discord/Kitsu webhook adapters second whenever `governance.requires_approval === true` or an escalated validation/A2A failure occurs.

## **2.2 Communication Patterns**

| Plane | Direction | Protocol | Use Case |
| :---- | :---- | :---- | :---- |
| **Vertical** | Specialist Agent \<-\> Own Sidecar | JSON-RPC 2.0 over NDJSON (Unix socket / TCP) | Bounded scene reads, atomic batch mutations, rule validation, checkpoint/rollback. |
| **Horizontal (Async)** | Agent \-\> Bus \-\> Subscriber Agents | Event Envelope v1 over NATS JetStream | Pipeline handoffs (e.g., `blender.layout.published` \-\> `usd_agent`; `comfyui.plate.ready` \-\> `nuke_agent`). |
| **Horizontal (Stateful)** | Agent \<-\> Agent | A2A Task Envelope (`mode: "a2a_task"`) | Targeted negotiation (e.g., Nuke Agent requesting a missing AOV from Houdini Agent, or requesting an inpaint/upscale pass from ComfyUI Agent). |

# **3\. Event Envelope v1 & Loop-Prevention Guardrails**

Every message crossing the bus—scheduled triggers, pub/sub domain events, and A2A delegations—MUST conform to this envelope. Only `payload` varies by `topic`.

```
{
  "spec_version": "1.0",
  "event_id": "evt_01JFX9K2M8N7Q4R5T6V8W9X0Y1",
  "topic": "comfyui.plate.upscaled",
  "timestamp": "2026-12-06T08:12:40Z",

  "routing": {
    "source_agent": "comfyui_agent",
    "target_agent": "nuke_agent",
    "reply_to": "nuke_agent",
    "mode": "pubsub"
  },

  "trace": {
    "trace_id": "trc_nightly_sh010_20261206",
    "parent_event_id": "evt_01JFX9A0B1C2D3E4F5G6H7J8K9",
    "hop_count": 3,
    "max_hops": 5
  },

  "durability": {
    "idempotency_key": "sh010:comp:comfyui:v004:upscale_4k",
    "session_id": "pi_sess_nuke_sh010",
    "attempt": 1,
    "max_attempts": 3,
    "backoff_ms": 5000,
    "ttl_sec": 3600
  },

  "pipeline": {
    "show": "TEST_SHOW",
    "sequence": "sq010",
    "shot": "sh010",
    "department": "comp",
    "workfile": "/shows/TEST_SHOW/sq010/sh010/comfy/sh010_upscale_v004.api.json",
    "checkpoint_ref": "chk_comfy_v004_seed847291"
  },

  "governance": {
    "initiator": "a2a:nuke_agent",
    "auth_scope": ["nuke:read_update", "nuke:preview_render"],
    "requires_approval": false,
    "routing_policy": "allow_cloud_escalation",
    "content_flags": []
  },

  "payload": {
    "artifact_uri": "/shows/TEST_SHOW/sq010/sh010/publish/plates/sh010_upscale_v004.%04d.exr",
    "frame_range": [1001, 1120],
    "colorspace": "ACEScg",
    "seed": 847291,
    "validation_passed": true
  }
}
```

## **3.1 A2A Task Payload Schema (mode: "a2a\_task")**

```
{
  "task_id": "a2a_01JFX9P7Q8R9S0T1U2V3W4X5Y6",
  "state": "submitted",
  "goal": "Add missing crypto_object AOV to Karma ROP and re-render frames 1001-1120",
  "constraints": {
    "frame_range": [1001, 1120],
    "required_aovs": ["rgba", "crypto_object", "Z"],
    "max_vram_mb": 12000
  },
  "reply_subject": "a2a.reply.nuke_agent.sh010",
  "result_artifact_uri": null
}
```

Valid `state` enum values: `"submitted" | "working" | "input_required" | "completed" | "failed"`.

## **3.2 Approval Gate Payload Schemas**

Used on `workflow.approval_requested`, `workflow.approved`, and `workflow.rejected`:

```
{
  "approval_id": "apr_01JFX9T2U3V4W5X6Y7Z8A9B0C1",
  "trace_id": "trc_nightly_sh010_20261206",
  "session_id": "pi_sess_nuke_sh010",
  "action_summary": "Publish dailies slapcomp v004 and submit full-res comp render (1001-1120)",
  "preview_uri": "/shows/TEST_SHOW/sq010/sh010/preview/sh010_slapcomp_v004.mp4",
  "content_flags": [],
  "expires_at": "2026-12-06T16:00:00Z",
  "decision_by": null,
  "reason": null
}
```

On `workflow.approved` or `workflow.rejected`, `decision_by` (e.g., `"cli:brandon"` or `"discord:user_id"`) and optional `reason` MUST be populated.  
When `content_flags` is non-empty, external webhook adapters (e.g., Discord) MUST suppress `preview_uri` media uploads and post text metadata \+ local/private review paths only (e.g., "Content-restricted shot: review locally in Nuke/RV/Kitsu").

## **Mandatory Guardrail Rules**

1. **Hop Ceiling:** Router MUST increment `trace.hop_count` on every agent-to-agent dispatch and route to dead-letter \+ alert TD if `hop_count > max_hops` (default 5).  
2. **Idempotency:** Format `idempotency_key` deterministically as `{shot}:{department}:{dcc}:{version_or_fire_bucket}:{action}`. Replays MUST no-op and return cached results.  
3. **Scoped Permissions:** Downstream delegated tasks MUST inherit the intersection of the caller's `auth_scope` and the target agent's allowed capabilities—never privilege-escalate.  
4. **Human Approval Gate:** Any event with `governance.requires_approval === true` MUST pause before final publish, farm submission, or high-cost remote GPU batch runs until an explicit `workflow.approved` event resumes the session.  
5. **Content-Restricted & Local-Only Routing:** Any shot or event carrying non-empty `governance.content_flags` (such as "nudity", "gore", or "talent\_nda") automatically forces `governance.routing_policy = "local_only"`. The orchestrator MUST never transmit prompts, scene descriptions, or frames for these shots to third-party cloud APIs (e.g., OpenRouter), routing exclusively to local/private open-weight models and suppressing external webhook media previews.

# **4\. Pi Durable Typed Application-State Schema (v1)**

Each specialist session commits one `PiDccAppState` JSON object atomically with every Pi Durable turn. This separates durable pipeline truth from conversational history.

```
export type DccKind = "houdini" | "blender" | "nuke" | "usd" | "comfyui";

export interface PiDccAppState {
  schema_version: "1.0";
  session_id: string;                 // e.g. "pi_sess_comfyui_sh010"
  dcc: DccKind;

  // Single-owner lease around Pi Durable SQLite store
  lease: {
    owner_id: string;                 // hostname:pid of active harness worker
    acquired_at: string;              // ISO-8601
    heartbeat_at: string;
    ttl_sec: number;
  };

  // Active shot scope (re-injected after compaction)
  pipeline_target: {
    show: string;
    sequence: string;
    shot: string;
    department: string;
    workfile: string;
    frame_range: [number, number];
  };

  // Persistent DCC sidecar connection
  sidecar: {
    endpoint: string;                 // unix:///tmp/pi-{session}_{hash}.sock or tcp://127.0.0.1:port
    pid: number | null;
    status: "warm" | "busy" | "crashed" | "stopped";
    last_ping_at: string;
  };

  // Ordered rollback stack (newest last, capped at 10)
  checkpoints: Array<{
    checkpoint_id: string;            // matches event envelope checkpoint_ref
    kind: "hip" | "blend" | "nk" | "usd_anon_layer" | "comfy_workflow_json";
    ref: string;                      // file path or in-memory layer identifier
    created_at: string;
    verified: boolean;
  }>;

  // Long-running cooks, renders, generations, or A2A tasks tracked across compaction
  in_flight: Array<{
    task_id: string;
    trace_id: string;
    kind: "cook" | "render" | "export" | "generate" | "a2a_delegation";
    started_at: string;
    timeout_sec: number;
    status: "running" | "awaiting_approval" | "stalled";
  }>;

  // Bounded replay-safety ledger (FIFO cap: 200 entries)
  processed_keys: Record<
    string,
    {
      status: "completed" | "failed" | "skipped";
      artifact_uri?: string;
      completed_at: string;
    }
  >;

  dcc_context:
    | HoudiniContext
    | BlenderContext
    | NukeContext
    | UsdContext
    | ComfyUiContext;
}

export interface HoudiniContext {
  kind: "houdini";
  hip_dirty: boolean;
  active_rop_nodes: string[];
  manual_cook_mode: boolean;
  last_cache_uri?: string;
}

export interface BlenderContext {
  kind: "blender";
  blend_dirty: boolean;
  active_scene: string;
  view_layer: string;
  export_collections: string[];
  camera_obj: string;
}

export interface NukeContext {
  kind: "nuke";
  nk_dirty: boolean;
  read_node_versions: Record<string, string>;
  expected_aovs: string[];
  write_node: string;
  slapcomp_uri?: string;
}

export interface UsdContext {
  kind: "usd";
  root_layer_uri: string;
  anon_edit_layer_id?: string;
  sublayer_stack: string[];
  dirty_prims: string[];
  validation_report_uri?: string;
}

export interface ComfyUiContext {
  kind: "comfyui";
  backend_mode: "local" | "remote_serverless"; // local 127.0.0.1:8188 or remote endpoint (e.g. Modal)
  server_url: string;
  workflow_template_uri: string;
  active_prompt_id?: string;
  loaded_models: string[];
  vram_free_mb?: number;
  last_seed?: number;
  last_output_uris: string[];

  ocio_config_uri?: string;
  ocio_config_hash?: string;
  input_colorspace?: string;
  output_colorspace?: string;
  auto_free_vram: boolean; // call POST /free after job if sharing local GPU with Houdini/Blender/Nuke
}
```

# **5\. Cron-to-Bus Bridge & Session Dispatcher**

## **5.1 Declarative Schedule Registry (`schedules.json`)**

```
{
  "schedules": [
    {
      "id": "nightly_blender_layout_check",
      "cron": "0 1 * * *",
      "timezone": "America/Los_Angeles",
      "overlap_policy": "skip",
      "topic": "schedule.blender.layout_sweep",
      "target_agent": "blender_agent",
      "session_template": "pi_sess_blender_{{show}}_{{sequence}}_{{shot}}",
      "idempotency_template": "{{shot}}:layout_sweep:{{fire_iso_hour}}",
      "auth_scope": ["blender:read", "usd:export"],
      "requires_approval": false,
      "targets": [{ "show": "TEST_SHOW", "sequence": "sq010", "shot": "sh010" }]
    },
    {
      "id": "nightly_houdini_fx_cache",
      "cron": "0 2 * * *",
      "timezone": "America/Los_Angeles",
      "overlap_policy": "skip",
      "topic": "schedule.houdini.fx_cook",
      "target_agent": "houdini_agent",
      "session_template": "pi_sess_houdini_{{show}}_{{sequence}}_{{shot}}",
      "idempotency_template": "{{shot}}:fx_cook:{{fire_iso_day}}",
      "auth_scope": ["houdini:cook", "usd:cache_publish"],
      "requires_approval": false,
      "targets": [{ "show": "TEST_SHOW", "sequence": "sq010", "shot": "sh010" }]
    },
    {
      "id": "hourly_usd_compliance",
      "cron": "15 * * * *",
      "timezone": "America/Los_Angeles",
      "overlap_policy": "skip",
      "topic": "schedule.usd.asset_validate",
      "target_agent": "usd_agent",
      "session_template": "pi_sess_usd_{{show}}_{{sequence}}_{{shot}}",
      "idempotency_template": "{{shot}}:usd_validate:{{fire_iso_hour}}",
      "auth_scope": ["usd:stage_read", "usd:validate"],
      "requires_approval": false,
      "targets": [{ "show": "TEST_SHOW", "sequence": "sq010", "shot": "sh010" }]
    },
    {
      "id": "nightly_comfyui_lookdev_plates",
      "cron": "30 3 * * *",
      "timezone": "America/Los_Angeles",
      "overlap_policy": "queue",
      "topic": "schedule.comfyui.batch_generate",
      "target_agent": "comfyui_agent",
      "session_template": "pi_sess_comfyui_{{show}}_{{sequence}}_{{shot}}",
      "idempotency_template": "{{shot}}:comfy_lookdev:{{fire_iso_day}}",
      "auth_scope": ["comfyui:queue", "comfyui:free_vram", "plates:write"],
      "requires_approval": false,
      "targets": [{ "show": "TEST_SHOW", "sequence": "sq010", "shot": "sh010" }]
    },
    {
      "id": "morning_nuke_slapcomp",
      "cron": "30 7 * * 1-5",
      "timezone": "America/Los_Angeles",
      "overlap_policy": "queue",
      "topic": "schedule.nuke.dailies_slapcomp",
      "target_agent": "nuke_agent",
      "session_template": "pi_sess_nuke_{{show}}_{{sequence}}_{{shot}}",
      "idempotency_template": "{{shot}}:slapcomp:{{fire_iso_day}}",
      "auth_scope": ["nuke:read_update", "nuke:preview_render"],
      "requires_approval": true,
      "targets": [{ "show": "TEST_SHOW", "sequence": "sq010", "shot": "sh010" }]
    }
  ]
}
```

Note: Individual entries in `targets[]` may optionally specify `"routing_policy": "local_only"` and `"content_flags": ["nudity" | "gore" | "talent_nda"]` to override defaults at the shot level.

## **5.2 Dispatcher Execution Algorithm**

1. Reject and dead-letter any envelope where `trace.hop_count > trace.max_hops`.  
2. Acquire in-process mutex for `durability.session_id`. If locked, hand the message back (`nakWithDelay` of `backoff_ms` times the delivery count, 1 s to 60 s: 5.11) so other DCC sessions are never blocked.  
3. Load Pi Durable session and `PiDccAppState`. If `idempotency_key` exists in `state.processed_keys`, `ack()` immediately (no-op).  
4. If `topic` starts with `schedule.` and `state.in_flight.length > 0`, apply `overlap_policy` (`skip` records a skipped key and `ack`s; `queue` calls `nakWithDelay(15000)`).  
5. Refresh `lease.heartbeat_at`, execute agent turn via Pi Durable, commit updated `PiDccAppState`, and `ack()`. During active turns, incoming `worker.progress` RPC notifications MUST call `msg.working()` on the JetStream message to extend `ack_wait`.  
6. On failure, `nakWithDelay(backoff_ms * attempt)` until `attempt >= max_attempts`, then route to dead-letter queue. `attempt` counts the event's failed tries, not the bus's deliveries: a hand-back (the session busy, its lease held elsewhere, a queued tick) is not one (5.11, ADR-028).

## **5.3 Crash Recovery Matrix**

| Failure Mode | Recovery Behavior |
| :---- | :---- |
| **Cron bridge restarts** | Evaluates missed ticks within a 5-minute lookback window using `fire_time`; bus dedup header \+ `processed_keys` silently drop duplicates. |
| **Pi Durable host crashes mid-turn** | Unacked bus message redelivers after ack timeout; host detects expired `lease`, calls `scene.inspect` / `worker.ping` to reconcile `in_flight` work, and either resumes or rolls back to latest verified `checkpoint_ref`. |
| **DCC sidecar hangs or crashes** | RPC timeout triggers `worker.cancel`; if unresponsive, supervisor kills/respawns sidecar, reloads latest verified `checkpoint_ref`, and lets bus retry with backoff. |
| **ComfyUI GPU OOM (`-32007`)** | Sidecar calls `POST /free` to flush VRAM, logs OOM details, and either retries with reduced batch/tile size or escalates to remote serverless endpoint / TD. |

## **5.4 NATS JetStream Stream & Consumer Configuration**

* **Streams:**  
  * **`VFX_EVENTS`** — subjects: `["schedule.>", "houdini.>", "blender.>", "nuke.>", "usd.>", "comfyui.>", "a2a.>"]`, retention: `limits`, `max_age: "7d"`, storage: `file`, **`duplicate_window: "15m"`** (MUST exceed the 5-minute cron lookback window; overrides JetStream's 2-minute default).  
  * **`VFX_APPROVALS`** — subjects: `["workflow.approval_requested", "workflow.approved", "workflow.rejected"]`, retention: `limits`, `max_age: "7d"`, storage: `file`, `duplicate_window: "15m"`.  
  * **`VFX_DLQ`** — subjects: `["dlq.>"]`, retention: `limits`, `max_age: "30d"`, storage: `file`.  
* **Durable Pull Consumers:** `ack_policy: "explicit"`, `ack_wait: "120s"`, `max_deliver: 250`, the bus's backstop and not the retry budget (5.11, ADR-028).  
* **In-Flight Heartbeat Rule:** Whenever a sidecar emits `worker.progress`, the dispatcher MUST invoke `msg.working()` so long Houdini cooks, Nuke renders, or ComfyUI generations never trigger premature redelivery.

## **5.5 Sidecar Supervisor Lifecycle (SidecarSupervisor)**

Owned by `packages/orchestrator`, `SidecarSupervisor` manages all persistent sidecar child processes:

* **Spawning & Registration:** Launches each sidecar using the Section 6.1 CLI flags, records `sidecar.pid` and `sidecar.endpoint` in `PiDccAppState`, and runs an initial `worker.ping` \+ `scene.open` handshake before marking `sidecar.status = "warm"`. The orchestrator starts a shot's sidecars before any event names a workfile, so its handshake is the ping alone; the host opens the session's workfile when the session attaches (`SidecarSupervisor.attach`: `scene.open`, then a rollback to the newest verified checkpoint), before any recovery or turn. The workfile is the latest an event named in `pipeline.workfile` (`PiDccAppState.pipeline_target`), as a host path through `path_map.json`; an event that names none, a recipe's or a schedule's, keeps the session's, and a session no event has given one opens its agent's own workfile of the shot (5.12, ADR-033). A workfile the sidecar refuses fails the event, and the sidecar and the session keep the ones they had; one it cannot open for now (busy, a checkpoint that cannot be restored) stays the session's, and the event is retried. From then on every respawn's handshake opens that workfile. **A workfile saved under a session (ADR-037).** A sidecar reads its workfile when it opens it and not again, so an artist's save in a DCC of their own would not reach the agent. With every open the host records the file's time of change and its size in the session, and before each event it reads them again: when either differs, the workfile is opened again with `reset_checkpoints` and no checkpoint is restored, since each holds the scene of a file that is no longer the one on disk. The file wins: what earlier events staged and did not publish is gone, an unfinished event that had changed the scene redoes its changes, and the event's agent is told, in its prompt and in the pinned block (Section 7). The record is the session's, so a save made while no orchestrator ran is found at its next start. The record is what vouches that a sidecar's scene is the file's: it is written only with an open, as the file was read before it, and a file the session has no record of (its first open, a record that was lost, a record of another file) is opened the same way, nothing restored. A file that cannot be read at that moment says nothing, and the record of it stays. Only the workfile itself is watched: a file it refers to (a stage's other layers, a linked library) is read when the DCC reads it. Each session has a sidecar of its own (5.11, ADR-027; a second session of a shot comes from `harness run --session`): an agent's own session of the shot gets it at the orchestrator's start, any other at its first event that needs a scene, so no session waits for, or works in, another's. A turn the next owner finishes after a crash goes on in the workfile its event was admitted with. Opening a workfile drops what no checkpoint holds, so an unfinished event that changed the scene is told, as after a respawn, and redoes its changes.  
* **Health Watchdog:** Polls `worker.ping` every 15s (configurable) when idle; active tasks rely on `worker.progress` heartbeats. Marks `sidecar.status = "crashed"` on process exit or 3 consecutive missed pings.  
* **Crash-Backoff & Reload:** Respawns crashed sidecars with exponential backoff (1s, 2s, 4s, 8s, capped at 30s). After respawn, calls `scene.open` and restores the latest verified `checkpoint_ref` before releasing the session lock. Circuit-breaks after 5 crashes within 10 minutes, halting the session and alerting a TD.  
* **Graceful Shutdown & Orphan Reaping:** Traps `SIGINT` and `SIGTERM` on the orchestrator, issues `worker.cancel` to any active task, sends `SIGTERM` (followed by `SIGKILL` after 5s) to all managed child PIDs, and removes stale Unix socket files so no orphaned headless DCC processes survive exit.

## **5.6 Multi-Tier LLM Routing (agents.json) & Worker Extensibility**

Define per-department model routing, cost/turn ceilings, and worker launch commands in `packages/orchestrator/config/agents.json` so routine checks run on fast local models (e.g., Ollama SLMs) while complex failure recovery or A2A negotiation escalates to higher-capability providers (e.g., OpenRouter):

* 

```
{
  "agents": {
    "usd_agent": {
      "dcc": "usd",
      "primary_llm": { "provider": "ollama", "model": "qwen2.5-coder:14b" },
      "local_fallback_llm": { "provider": "ollama", "model": "qwen2.5-coder:32b" },
      "escalation_llm": { "provider": "openrouter", "model": "anthropic/claude-sonnet-4" },
      "escalate_on": ["validation_retry_exceeded", "a2a_negotiation"],
      "max_tokens_per_turn": 8192,
      "max_turns_per_event": 12,
      "sidecar_cmd": ["uv", "run", "usd-worker"],
      "workfile": "shows://{{show}}/{{sequence}}/{{shot}}/usd/{{shot}}.usda"
    },
    "houdini_agent": {
      "dcc": "houdini",
      "primary_llm": { "provider": "ollama", "model": "qwen2.5-coder:14b" },
      "local_fallback_llm": { "provider": "ollama", "model": "qwen2.5-coder:32b" },
      "escalation_llm": { "provider": "openrouter", "model": "anthropic/claude-sonnet-4" },
      "escalate_on": ["dcc_scene_error_twice", "a2a_negotiation"],
      "max_tokens_per_turn": 8192,
      "max_turns_per_event": 10,
      "sidecar_cmd": ["hython", "packages/sidecars/houdini-worker/worker.py"]
    },
    "blender_agent": {
      "dcc": "blender",
      "primary_llm": { "provider": "ollama", "model": "qwen2.5-coder:14b" },
      "local_fallback_llm": { "provider": "ollama", "model": "qwen2.5-coder:32b" },
      "escalation_llm": { "provider": "openrouter", "model": "anthropic/claude-sonnet-4" },
      "escalate_on": ["dcc_scene_error_twice", "a2a_negotiation"],
      "max_tokens_per_turn": 8192,
      "max_turns_per_event": 10,
      "sidecar_cmd": ["blender", "--background", "--python", "packages/sidecars/blender-worker/worker.py", "--"],
      "workfile": "shows://{{show}}/{{sequence}}/{{shot}}/layout/{{shot}}_layout.blend",
      "handoffs": [{ "recipe": { "path": "../../../recipes/usd_stage_layout.yaml" } }]
    },
    "nuke_agent": {
      "dcc": "nuke",
      "primary_llm": { "provider": "ollama", "model": "qwen2.5-coder:14b" },
      "local_fallback_llm": { "provider": "ollama", "model": "qwen2.5-coder:32b" },
      "local_vlm": { "provider": "ollama", "model": "qwen2.5-vl:7b" },
      "escalation_llm": { "provider": "openrouter", "model": "anthropic/claude-sonnet-4" },
      "escalate_on": ["missing_aov_a2a", "dcc_scene_error_twice"],
      "max_tokens_per_turn": 8192,
      "max_turns_per_event": 10,
      "sidecar_cmd": ["nuke", "-t", "packages/sidecars/nuke-worker/worker.py"]
    },
    "comfyui_agent": {
      "dcc": "comfyui",
      "primary_llm": { "provider": "ollama", "model": "qwen2.5-coder:14b" },
      "local_fallback_llm": { "provider": "ollama", "model": "qwen2.5-coder:32b" },
      "local_vlm": { "provider": "ollama", "model": "qwen2.5-vl:7b" },
      "escalation_llm": { "provider": "openrouter", "model": "anthropic/claude-sonnet-4" },
      "escalate_on": ["vram_oom", "dependency_missing"],
      "max_tokens_per_turn": 8192,
      "max_turns_per_event": 10,
      "sidecar_cmd": ["uv", "run", "comfyui-worker"],
      "workfile": "shows://{{show}}/{{sequence}}/{{shot}}/comfyui/{{shot}}_plate.json",
      "handoffs": [{ "recipe": { "path": "../../../recipes/nuke_plate_comp.yaml" } }]
    }
  }
}
```

* **local\_only Routing Lock & Local VLM Rule:** When `governance.routing_policy === "local_only"` or `governance.content_flags.length > 0`, `orchestrator` MUST hard-block `escalation_llm` (cloud providers such as OpenRouter), log a `cloud_escalation_blocked` audit event, and fall back to `local_fallback_llm`—or pause at the human approval gate if local retries exhaust. All visual frame checks (slapcomp QC, artifact detection) on flagged shots MUST run exclusively on `local_vlm` (local/private open-weight vision model) and NEVER on hosted cloud APIs.  
* **Worker Extensibility Rule:** Adding a custom 6th+ worker (such as a custom OpenUSD/Vulkan assembly tool like BIF) requires only: (1) adding its `dcc` discriminator and context schema in `packages/contracts`, (2) registering an entry in `agents.json`, and (3) implementing the Section 6 JSON-RPC contract. No changes to the dispatcher, JetStream streams, or approval gate are required. (As built in Phases 0–1 a new kind also touches the `VFX_EVENTS` subject list and four schema enums: see Section 6.8, which also says how BIF and Floki are meant to fit.)

## **5.7 Structured Audit Log & Observability**

`packages/orchestrator` writes an append-only JSONL audit log (`logs/audit.jsonl`, rotated daily) so multi-agent runs are debuggable without parsing SQLite session transcripts. Every RPC dispatch, checkpoint/rollback, approval decision, escalation, and DLQ event emits one JSON line:

```
{
  "ts": "2026-12-06T08:12:41Z",
  "level": "info",
  "kind": "rpc_call",
  "trace_id": "trc_nightly_sh010_20261206",
  "session_id": "pi_sess_nuke_sh010",
  "event_id": "evt_01JFX9K2M8N7Q4R5T6V8W9X0Y1",
  "dcc": "nuke",
  "method": "scene.mutate",
  "idempotency_key": "sh010:comp:update_read_fx_v014",
  "checkpoint_ref": "chk_nuke_20261206_080512",
  "duration_ms": 418,
  "outcome": "ok"
}
```

Valid `kind` values: `"event_received" | "rpc_call" | "checkpoint_rollback" | "llm_escalation" | "approval_decision" | "sidecar_respawn" | "dlq_routed" | "cloud_escalation_blocked"`.

## **5.8 Declarative Workflow Recipes (recipes/\*.yaml) & Task-First CLI (harness)**

To keep daily VFX operation workflow-first rather than Git/PR-centric, repeatable department tasks are stored as versioned YAML recipes in `recipes/*.yaml` and driven through a single `harness` CLI (`packages/cli`). Both ad-hoc CLI runs and `schedules.json` entries execute the exact same recipe definitions by compiling them into `EventEnvelope v1` messages on `VFX_EVENTS`.  
Example `recipes/nightly_slapcomp.yaml` (`recipe.v1`):

```
schema_version: "1.0"
name: "nightly_slapcomp"
description: "Update Nuke Read nodes from latest published FX/ComfyUI plates, validate AOVs, and queue dailies slapcomp."
target_agent: "nuke_agent"
topic: "schedule.nuke.dailies_slapcomp"
parameters:
  show: { type: "string", required: true }
  sequence: { type: "string", required: true }
  shot: { type: "string", required: true }
  frame_range: { type: "int_pair", default: [1001, 1120] }
instructions: |
  Inspect current Read nodes for {{show}}/{{sequence}}/{{shot}}, update paths to the latest published plates without overwriting /publish/, validate expected AOVs, and render a preview slapcomp.
validation_rules:
  - "expected_aovs"
  - "missing_frames"
  - "frame_range_match"
governance:
  auth_scope: ["nuke:read_update", "nuke:preview_render"]
  requires_approval: true
  routing_policy: "allow_cloud_escalation"
  content_flags: []
```

**Unified `harness` CLI Surface (`packages/cli`):**

* `harness run --recipe <path> [--param key=value ...] [--workfile <uri>]`: Validates recipe parameters, compiles `EventEnvelope v1`, and publishes to `VFX_EVENTS`. `--workfile` names the file the session works in from this run on (5.12).  
* `harness schedule list | add <recipe> --cron "<expr>" | run-now <schedule_id>`: Manages and triggers `schedules.json` entries cleanly.  
* `harness workers status | ping | restart <dcc>`: Inspects or restarts supervised DCC sidecars via `SidecarSupervisor`.  
* `harness sessions list | inspect <session_id>`: Displays active `PiDccAppState` (`pipeline_target`, `in_flight`, latest `checkpoint_ref`).  
* `harness where <file>` / `harness recipes`, and `--json` and `--via <name>` on the commands a program runs (ADR-040): which agent's workfile of which shot a file is, the recipes of a folder, the answer as one JSON document, and what the command was run through.  
* `harness approve <trace_id> [--reason "..."]` / `harness reject <trace_id> --reason "..."`: Consumes `workflow.approval_requested` from `VFX_APPROVALS` and emits `workflow.approved` or `workflow.rejected`. External webhook adapters (Discord/Kitsu) remain decoupled and MUST redact `preview_uri` media uploads whenever `content_flags` is non-empty.

## **5.9 Config & Log Shapes Fixed in Phase 1 (Proposed, ADR-023)**

Sections 5.6–5.8 and 6.6 show one example of each file. The Phase 1 contracts (`agents_config.v1`, `path_map.v1`, `audit_entry.v1`, `recipe.v1`) had to settle what the examples leave open. Every item is **proposed** until ADR-023 is accepted; the schemas, both model sets, and the contract tests already follow it.

* **`agents_config.v1` (5.6):** `agents` maps an agent name (`^[a-z0-9_]+$`) to its entry, and holds at least one. `dcc`, `primary_llm`, `local_fallback_llm`, `escalation_llm`, `escalate_on`, `max_tokens_per_turn`, `max_turns_per_event`, and `sidecar_cmd` are required; `local_vlm` is optional, and so are `handoffs` (ADR-029, Section 6.9) and `workfile` (ADR-033, Section 5.12), a `WorkfileTemplate`: a non-empty string in which a brace appears only in `{{show}}`, `{{sequence}}`, or `{{shot}}`. An LLM reference is `{ provider, model }`, both open strings (the routing is provider-agnostic). `dcc` is one of the five DCC kinds. `escalate_on` holds open lowercase tokens, like `content_flags`. `sidecar_cmd` has at least one element; the supervisor appends the Section 6.1 flags to it. Each `dcc` belongs to one agent (ADR-001); a schema cannot compare entries, so the loader checks it.  
* **`path_map.v1` (6.6):** `roots` maps a root name (`^[a-z0-9_]+$`) to its mount on each platform; the platforms are `linux`, `wsl2`, `win32`, and `remote_serverless`, and a root names at least one. A logical URI is `<root>://<relative path>` (`shows://TEST_SHOW/sq010/sh010`), with `/` between segments and no segment that is `..`, empty, or holds a backslash, so a URI never leaves its root. Two optional keys carry what Section 8 says this file also holds: `allowed_roots`, a list of logical URIs (absent: every root in `roots`), and `immutable_publish_prefixes`, a list of globs (absent: `["*/publish/*"]`). The supervisor resolves both for its own platform and passes them to each sidecar as `--allowed-root` and `--publish-prefix`.  
* **`audit_entry.v1` (5.7):** `ts`, `level` (`info` \| `warn` \| `error`), and `kind` are required. Every other field is optional and is left out when it does not apply, never `null` (so a successful call has no `error_code`); a line with an `error_code` has `outcome: "error"`. `kind: "rpc_call"` requires `trace_id`, `session_id`, `dcc`, `method`, `idempotency_key`, `duration_ms`, and `outcome` (`ok` \| `error`). What is specific to one kind (the model a blocked escalation asked for, who decided an approval, a respawn's attempt and backoff, why an event was dead-lettered, and for a refused sidecar call the code's name, the detail token and the first line of the worker's `reason`, cut to 300 characters) goes in one open `data` object, redacted like the rest of the line.  
* **`recipe.v1` (5.8):** Every top-level key of the example is required. `name` is a lowercase token (`^[a-z0-9_]+$`). A parameter is `{ type, required?, default? }` with `type` `string` \| `int_pair`, a `default` must be of its `type`, and a parameter with a default is not `required: true`. `governance` holds the four fields a recipe can set; `initiator` is set by whoever runs it (`cli:<user>`, `schedule:<id>`).  
* **`schedules.json` (5.1)** gets no contract of its own: only the cron bridge reads it, and its model lives in `packages/cron-bridge`.

## **5.10 The Approval Gate, the `harness` CLI, and Scheduled Recipes (ADR-025)**

Sections 3.2, 5.2 (guardrail 4), and 5.8 name the approval subjects and the CLI commands but not where a run stops, how the CLI reaches the orchestrator, or how a schedule runs a recipe. The user decided these on 2026-12-08. No method, envelope field, or error code is added.

* **Where the gate holds.** An event with `governance.requires_approval: true` runs as any other until the agent calls a gated mutation: a `scene.mutate` whose ops include `export`, `queue_workflow`, or a `cook_or_render` without `preview: true` (a `dry_run` holds nothing). The Pi host does not send that call. It stores the call in the session with an `in_flight` entry of status `awaiting_approval`, then publishes `workflow.approval_requested` to `VFX_APPROVALS` (3.2's payload; `approval_id` is `apr_` and 26 hex digits of a hash of the call's idempotency key and task id, so a replayed turn asks once; `expires_at` is 24 hours on). Stored first, a decision always finds its call; a request that cannot be sent is taken back, and a replayed turn that finds its call stored sends the request again (a duplicate on the bus if it went out). The model gets "held for approval" as the call's result. A host with no approval publisher refuses a gated call as a tool error rather than run it.  
* **Approved.** A `workflow.approved` for the held call (consumed from `VFX_APPROVALS`, `workflow.approved` and `workflow.rejected` only) runs it once, with the idempotency key it would have had, and the session resumes with a turn that tells the model which approval was given, by whom, and what the call returned. **Rejected**, or decided after `expires_at` (by the decision's `timestamp`, so a timely decision that reaches a busy host late still counts): the call is dropped unrun and its `in_flight` entry goes. A decision whose payload has no `decision_by` fails the envelope contract (3.2) and is dead-lettered as `invalid_envelope` before it reaches the session, so its key stays free for the real one. A request nobody decides is dropped at the session's next event after `expires_at`. Each step is an `approval_decision` audit line (`requested`, `approved`, `rejected`, `expired`).  
* **`harness approve` / `reject`.** The CLI reads `VFX_APPROVALS` (an ordered consumer, gone when it is done), finds the trace's open request (not decided, not expired), and publishes the decision with `decision_by: "cli:<user>"` and the reason; a rejection needs `--reason`. A trace with several open requests needs `--approval <id>`. `harness approve` with no trace lists the open requests. The decision's `Nats-Msg-Id` is `<approval_id>:<decision>`, so a second approve of one request is a duplicate on the bus.  
* **Webhook redaction.** A message built for an external adapter carries `preview_uri` only when `content_flags` is empty and the envelope's `routing_policy` is not `local_only` (Section 1); otherwise it has none, and its text names the flags (or says the shot is local-only) and says to review locally (3.2).  
* **`harness run`.** The recipe's parameters are checked (`int_pair` as `1001-1120`, `1001,1120`, or two integers, not running backwards), `show`, `sequence`, and `shot` must be among them, and the run is one envelope on `VFX_EVENTS`: `source_agent` `harness_cli`, `initiator` `cli:<user>`, the recipe's governance, `session_id` `pi_sess_<dcc>_<show>_<sequence>_<shot>` unless `--session` names one (the session the shipped schedules' and `schedule add`'s template gives the same shot, so sh010 of two shows are two sessions; an id with anything but letters, digits, `_`, `.` and `-` cannot name the session's files and is refused, here and by the schedules loader), and `idempotency_key` `<shot>:<recipe>:<dcc>:<run id>:run` with a random run id, so running a recipe again runs it again. The payload is `{recipe, instructions, parameters, validation_rules}`, the instructions with each `{{parameter}}` filled in. Recipes are read as YAML's core schema (no custom tags, aliases capped).  
* **Scheduled recipes.** A `schedules.json` entry may carry `recipe: {path, parameters?}`, the path relative to the file. The loader reads the recipe and refuses the entry when its `topic`, `target_agent`, `requires_approval`, or `auth_scope` disagree with the recipe's, or when a target's parameters do not resolve; `show`, `sequence`, and `shot` come from each target, never from `parameters`. Each tick carries the same payload `harness run` would. A target's routing and flags join the recipe's: `local_only` from either wins, and the flags are the two lists together. `harness schedule add` writes such an entry (session `pi_sess_<dcc>_{{show}}_{{sequence}}_{{shot}}`, a key per shot, schedule and minute, `{{shot}}:{{show}}_{{sequence}}:{{schedule_id}}:{{fire_iso_minute}}`), checking the whole file as the bridge loads it before one atomic rename, and puts it into the file's own text so the other entries keep their layout; `run-now` publishes the current minute's envelopes, the same keys as the bridge's own tick of that minute.  
* **`harness sessions`** opens the orchestrator's Pi Durable stores read-only from disk and shows `pipeline_target`, `in_flight`, and the latest checkpoint; it needs no running orchestrator.  
* **`harness workers` and the orchestrator's entry point (ADR-026).** NATS request/reply (core NATS, no stream) on `harness.control.workers.<verb>`, `<verb>` being `status`, `ping`, or `restart`, answered by the orchestrator that owns the `SidecarSupervisor`. The request and the reply are `harness_control.v1`: a `WorkersRequest` names its `verb` (the same as the subject's), a `request_id` (`ctl_` and 26 hex digits), the `initiator` (`cli:<user>`), and optionally a `dcc`, a `session_id`, and a `target` (`show`, `sequence`, `shot`); `restart` needs the `dcc` and the `target`, and the `session_id` too where the DCC has several sidecars (5.11). Every orchestrator that serves the target (any, when none is named) answers with one `WorkersReply`: its own id and target, and either `workers` (per sidecar: its DCC and its session, the app state's `Sidecar` block, whether its circuit is open, its crashes in the current window, and for `ping` how `worker.ping` answered) or an `error` with JSON-RPC's own `-32602` `INVALID_PARAMS` or `-32603` `INTERNAL_ERROR` and the reason in `data.detail` (`VERB_MISMATCH`, `NO_SUCH_WORKER`, `AMBIGUOUS_WORKER`, `RESTART_FAILED`, `SHUTTING_DOWN`). An orchestrator that does not serve the named target stays silent, so the CLI collects replies for a short quiet spell and prints one line per worker per orchestrator; `restart` without `--target` is refused by the CLI, which first asks for the target's `status`, so a target no orchestrator serves is refused at once instead of after a restart's long wait. A failed `ping` names why in a token (`NOT_RUNNING`, `TIMEOUT`, `DISCONNECTED`, or the sidecar's own error name), which the contract holds to the pattern of `data.detail`. The orchestrator is one process per shot: `pnpm orchestrator --target <show>/<sequence>/<shot>` starts the sidecars of `agents.json` for that shot (one that cannot start is reported and started again at its session's next event, since `restart` acts only on a supervised sidecar; none starting is an error; their scratch dirs and sockets are named `<session_id>_<hash>`, the hash of the show, sequence, shot, and session id, so neither two sessions, two shots of one name, nor `a_b/c/d` and `a/b_c/d` share one), consumes `VFX_EVENTS` and the decisions on `VFX_APPROVALS` with durable consumers of its own, acks an event for another shot without running or recording it, and shuts down cleanly on `SIGINT`/`SIGTERM`. One process for a whole sequence is later work.

## **5.11 One Sidecar per Session; Deliveries and Failures Counted Apart (ADR-027, ADR-028)**

The user decided the direction on 2026-12-08: a sidecar for each session in place of one per DCC shared by its sessions, and a larger `max_deliver` with failures counted apart from busy redeliveries. The user accepted ADR-027 and ADR-028 on 2026-12-09. This section is the detail, built as written; Sections 5.2, 5.4, 5.5, 5.10, and 6.1 are amended to match. No RPC method, envelope field, or error code is added. `harness_control.v1` gains two fields and one `data.detail` token.

**One sidecar per session (ADR-027)**

* **Whose it is.** The supervisor keeps one sidecar per session id. A sidecar serves that one session for as long as it runs: no other session calls it, opens a workfile in it, or waits for it.  
* **When it starts.** At the orchestrator's start for each agent's own session of the shot (`pi_sess_<dcc>_<show>_<sequence>_<shot>`). For any other session (one named by `harness run --session`), at that session's first event that needs a scene; a rejection, a request, or an approval that finds nothing to run starts none. A session whose sidecar is not running, because it failed at the orchestrator's start or never started, has it started at its next event, and a start that fails fails that event as a counted try.  
* **When it stops.** With the orchestrator. An idle session's sidecar is not stopped, and nothing caps how many sessions a shot may have (OQ-011).  
* **Its files.** The scratch dir is `<scratchRoot>/<session_id>_<hash>` and the Unix socket `pi-<session_id>_<hash>.sock`, the hash being 8 hex digits of a hash of the show, sequence, shot, and session id (the socket falls back to a hash alone where the path would not fit `sun_path`). The 6.1 flags are unchanged: `--dcc` and `--shot` say what they said.  
* **The workfile.** A session's sidecar has the session's workfile open, the latest one of its events named (5.5), and only that session's events can change which. An event that names another workfile opens it, and the session's unfinished events redo what no checkpoint held. No session is handed back because another has another workfile open. Two sessions that name the same workfile each work on their own copy in memory, with their own checkpoints: neither sees what the other changed until it is exported or published. A session no event has given a workfile opens its agent's own (5.12, ADR-033); where the agent has none it has no scene (`NO_SCENE_OPEN`), never another session's.  
* **Crashes.** Respawn, the rollback to the session's latest verified checkpoint, and the circuit breaker are per sidecar, so five crashes in ten minutes halt one session, as 5.5's "halting the session" says.  
* **What it costs.** Every session with a sidecar is one more DCC process: its memory, its GPU share, and with a licensed DCC its licence. A shot with only its agents' own sessions runs one process per agent.  
* **`harness workers` (amends 5.10 and `harness_control.v1`).** A `Worker` in a reply names its `session_id` (required). A `WorkersRequest` may name a `session_id` (optional), which narrows any verb to that session's sidecar; `dcc` narrows too, and the two together must agree. `restart` still needs `dcc` and `target`. A `restart` whose `dcc` has more than one sidecar and that names no `session_id` is refused with `-32602`, `data.detail: "AMBIGUOUS_WORKER"`, since a restart drops what no checkpoint holds; a session or DCC with no sidecar is `NO_SUCH_WORKER`. The CLI takes `--session <id>` and prints the session on each line. The schema stays `v1`: the CLI and the orchestrator are the only two readers and ship from this repository together.

**Deliveries and failures counted apart (ADR-028)**

* **What is counted.** An event's `attempt` is `durability.attempt` plus the tries of its key that failed in this orchestrator process: a `prepare` or a turn that threw anything but "lease held" or "busy". It is no longer derived from the bus's delivery count. The dispatcher keeps the count in memory and forgets it when the message is acked or dead-lettered; an orchestrator that restarts gives a waiting event its tries again. Step 6 of 5.2 is otherwise as written: `nakWithDelay(backoff_ms * attempt)` until `attempt >= max_attempts`, then the dead-letter queue.  
* **What is not.** A hand-back because the session is busy with another event, because another process holds its lease, or because a schedule tick is queued behind work in flight; and a redelivery after `ack_wait` ran out on a host that died. A `scene.open` that still meets the sidecar's `-32005` lock when its 120 s wait is over (a cook of the session's that outlived its turn) is a busy hand-back too (6.5: a `-32005` is not counted), not a failed try.  
* **How long a hand-back waits.** Busy and lease-held: `backoff_ms` times the delivery count, at least 1 s and at most 60 s. A queued tick: 15 s, as 5.2 says.  
* **`max_deliver: 250`** (was 3), as the bus's backstop and no longer the retry budget. With the waits above that is about four hours behind a busy session and about an hour for a queued tick. On its 250th delivery a message the dispatcher would hand back once more is dead-lettered instead, reason `max_deliveries_exceeded`, and its key recorded as failed (not where another process holds the session's lease: the session is that process's to write), so the bus never drops an event the dispatcher saw without a dead letter and its `dlq_routed` audit line. The one message never dead-lettered this way is a redelivery of the event whose turn is still running (its ack wait ran out): that turn answers for it, and if it fails once the bus has made its last delivery, the failure is dead-lettered then.  
* **What stays open.** A message whose last delivery ends with the host dying, or with the dead-letter queue out of reach, is dropped by the bus with only JetStream's own advisory. Events are still not expired by `ttl_sec`. Both are later work.  
* **The working signal.** `prepare` extends the message's `ack_wait` while it waits (for a lock, for a recovery), as a turn does. The dispatcher also extends it on a timer for as long as `prepare` runs, four times within the consumer's `ack_wait`: a sidecar's start, its `scene.open`, and a recovery each end within the wait, and together need not (measured on a live bus: the event was delivered a second time under its own preparation, handed back as busy, and nothing else came of it). The timer is `prepare`'s alone; a turn has `worker.progress` (5.4).

## **5.12 Where a Session's Workfile Comes From (ADR-033)**

The user decided it on 2026-12-09. 5.5 has a session's workfile be the latest an event named in `pipeline.workfile`, and nothing that publishes events named one: not `harness run`, not the cron bridge, not a handoff. So a real agent's session had no scene, and its first call answered `NO_SCENE_OPEN`. One contract changes (`agents_config.v1` gets an optional key, `workfile`); no RPC method, envelope field, or error code is added. Sections 5.5, 5.6, 5.8, 5.9, 5.11, and 6.9 are amended to match.

* **The agent's own workfile.** An agent's entry in `agents.json` may carry `workfile`: a template for the file its department keeps of a shot, as a logical URI (`shows://{{show}}/{{sequence}}/{{shot}}/usd/{{shot}}.usda`) or a host path. Its placeholders are `{{show}}`, `{{sequence}}`, and `{{shot}}`, each as often as the path needs; the contract refuses any other placeholder, a single brace, and an empty string. It is the TD's convention, written once, like a handoff.
* **The order.** A session works in (1) the workfile its event names in `pipeline.workfile`, which becomes the session's; else (2) the session's own, the latest an event named; else (3) its agent's template, filled with the event's show, sequence, and shot, which then is the session's as if an event had named it; else (4) none, and a scene call answers `NO_SCENE_OPEN` as before. The template fills in only where the session has no workfile: it never replaces one an event named, and a template changed in `agents.json` reaches the sessions that have no workfile yet. An event that runs nothing (a rejection, or an approval that finds nothing held) gives a new session no workfile, as it starts no sidecar (5.11). `unset` is what the session's state holds while it has none, so an event whose `pipeline.workfile` is that word names none, and `harness run` refuses it. A template that is that word does not load, and one that fills in to it for a shot fails that event's try.
* **Naming one for a run.** `harness run --workfile <uri>` sets `pipeline.workfile` in that run's event, the field the envelope has had since v1. By the order above the session works in that file from then on, which is also how a session is moved off its agent's template. A schedule's ticks and a handoff's events still name none.
* **A workfile that is refused.** The filled template is a workfile like any other: it goes through `path_map.json` and the sidecar's path jail. One the sidecar refuses (outside its roots, not there, not a file the DCC opens) fails the event's try as 5.5 has it, and the session is left without a workfile, so the next try fills the template again.
* **What it does not do.** A template names one file per shot. It has no version and no "latest": a department whose workfiles are versioned names the file per run, until a later phase gives the harness a way to ask the pipeline (Phase 4's Houdini and Nuke scenes will want it).

# **6\. Uniform JSON-RPC 2.0 Sidecar Protocol**

## **6.1 Transport & Framing**

* **Transport:** Unix domain sockets created with 0600 permissions (`unix:///tmp/pi-{session}_{hash}.sock`) on Linux/macOS; `127.0.0.1` TCP fallback on Windows requiring a per-process bearer auth\_token passed in `meta.auth_token` (loaded from env var). The supervisor generates a random token for each sidecar process and passes it in the child's `VFX_SIDECAR_AUTH_TOKEN`; a sidecar on TCP does not start without that variable, and answers a request whose `meta.auth_token` is missing or different with `-32600` (`INVALID_REQUEST`), `data.detail: "UNAUTHORIZED"` (ADR-021).  
* **Framing:** NDJSON (one JSON-RPC 2.0 object per newline).  
* **Concurrency:** Single mutating call in flight per sidecar; concurrent mutation calls fail fast with `-32005` (`BUSY_LOCKED`).  
* **Common `meta` Parameter:** Every request includes `{ "trace_id", "session_id", "idempotency_key", "timeout_ms" }`.  
* **Startup CLI Flags:** Every sidecar binary/script MUST support `--socket <path>` (or `--tcp-host 127.0.0.1 --tcp-port <port>` on Windows), `--dcc <houdini|blender|nuke|usd|comfyui|mock>`, `--shot <shot_id>`, `--scratch-dir <path>`, and optional `--workfile <path>`, plus the two jail flags of Section 6.6, both repeatable and optional: `--allowed-root <path>` and `--publish-prefix <glob>` (ADR-022).

## **6.2 Method Surface**

1. **`scene.open`**: Opens or reloads a workfile, USD stage, or ComfyUI workflow template (`{ workfile, read_only?, reset_checkpoints? }`) returning `{ workfile, loaded: true, dcc, active_checkpoint_ref }`. Used on initial session attach and after sidecar crash/respawn.  
2. **`scene.inspect`**: Read-only bounded query (`target`, `query`, `depth`, `limit`, `fields`) returning `{ workfile, dirty, truncated, total_matched, items }`.  
3. **`scene.mutate`**: Atomic batch edit (`auto_checkpoint`, `dry_run`, `ops[]`) supporting uniform primitives: `set_param`, `create_node`, `delete_node`, `connect`, `add_sublayer`, `replace_sublayer` (ADR-038), `export`, `cook_or_render`, `queue_workflow`, `free_vram`. Returns `{ applied_ops, checkpoint_ref, diff_summary, outputs }`.  
4. **`scene.validate`**: Deterministic rule evaluation (`rules[]`, `expected{}`) returning `{ passed, issues: [{ rule, severity, target, code, detail }] }`.  
5. **`scene.checkpoint`**: Explicit snapshot management (`action: "create" | "rollback" | "list"`, `checkpoint_ref`) returning `{ checkpoint_ref, restored, workfile }`.  
6. **`worker.ping`**: Health, version, PID, active task ID, and (for ComfyUI) free/total VRAM MB.  
7. **`worker.cancel`**: Cooperative abort by `task_id` (or `POST /interrupt` \+ queue delete in ComfyUI).  
8. **`worker.progress` (Notification, no `id`)**: Streams `{ task_id, percent, frame_or_step, message }` so the Pi Durable host extends `in_flight` heartbeats during long cooks, renders, or diffusion steps.

## **6.2.1 Standardized scene.mutate Operation Schemas (ops\[\])**

```
[
  { "op": "set_param", "target": "Read_FX_Smoke", "param": "file", "value": "/shows/.../fx_v014.%04d.exr" },
  { "op": "create_node", "parent": "/obj/geo1", "node_type": "usdexport", "name": "export_fx", "params": {} },
  { "op": "delete_node", "target": "/obj/geo1/temp_null" },
  { "op": "connect", "from": "Read_FX_Smoke", "from_output": 0, "to": "Merge1", "to_input": 1 },
  { "op": "add_sublayer", "layer_uri": "/shows/.../sh010_layout_v004.usd", "position": "strongest" },
  { "op": "replace_sublayer", "layer_uri": "/shows/.../sh010_layout_v004.usd", "with_layer_uri": "/shows/.../sh010_layout_v005.usd" },
  { "op": "export", "target": "/World/Layout", "output_uri": "/shows/.../sh010_layout_v004.usd", "frame_range": [1001, 1120] },
  { "op": "cook_or_render", "target": "/out/karma_fx", "frame_range": [1001, 1120], "preview": true },
  { "op": "queue_workflow", "workflow_uri": "/shows/.../upscale.api.json", "patches": [{ "node_id": "3", "input": "seed", "value": 847291 }], "input_plates": { "plate_a": "/shows/.../in.exr" } },
  { "op": "free_vram", "unload_models": true, "free_memory": true }
]
```

## **6.3 Five-DCC Adapter Mapping**

| Method | Houdini (hython / hou) | Blender (blender \-b / bpy) | Nuke (nuke \-t / nuke) | OpenUSD (pxr.Usd / Sdf) | ComfyUI (HTTP/WS Adapter Daemon) |
| :---- | :---- | :---- | :---- | :---- | :---- |
| **`inspect`** | `hou.node()`, `parms()`, `children()`, ROP dependencies | `bpy.data.objects`, collections, scene range, camera | `nuke.allNodes()`, `knobs()`, `channels()` for AOVs | `stage.Traverse()`, `prim.GetMetadata()`, `GetLayerStack()` | `GET /system_stats`, `/queue`, `/object_info/{class}`, plus loaded API workflow JSON node/param query |
| **`mutate`** | `with hou.undos.group():` edits, `rop.render()` | `bpy.ops.ed.undo_push()`, edits, `wm.usd_export()` | `nuke.Undo.begin()/end()`, knob edits, `nuke.execute()` | Edits isolated on anonymous `Sdf.Layer` sublayered over root | Patch API workflow JSON inputs/seed/ControlNet plates, `POST /upload/image`, `POST /prompt`, stream `/ws` progress, optional `POST /free` |
| **`validate`** | Cook errors, missing `$HIP` caches, Karma AOV list | Unapplied transforms, missing textures, camera/range | Offline `Read` nodes, missing EXR AOVs, range mismatch | `pxr.UsdValidation` (6.9), unresolved asset paths, broken arcs | Verify required custom nodes & models via `/object_info`, check VRAM headroom via `/system_stats`, verify input/output resolution, colorspace, and non-blank pixels |
| **`checkpoint`** | Temp `.hip` save/load in scratch dir | Incremental `.blend` copy (`save_as_mainfile(copy=True)`) | Temp `.nk` snapshot (`scriptSaveAs` / `scriptOpen`) | In-memory `Sdf.Layer.ExportToString()`; disk flush only on commit | Immutable JSON snapshot of exact API workflow graph \+ seed \+ resolved model/LoRA hashes \+ input plate URIs \+ ocio\_config\_hash \+ input/output colorspaces (`comfy_workflow_json`) |
| **`cancel`** | `InterruptableOperation` flag or kill/respawn | Abort modal/subprocess kill & reload checkpoint | Abort render thread or kill/respawn | Cancel async stage export | `POST /interrupt` \+ `POST /queue` delete for `active_prompt_id` |

## **6.4 ComfyUI-Specific Operational Notes**

* **Adapter Architecture:** Unlike Houdini, Blender, and Nuke (which embed Python inside the DCC process), the ComfyUI sidecar is a standalone Python/Go/Rust JSON-RPC daemon bridging to ComfyUI's native HTTP REST (`:8188`) and WebSocket (`/ws?clientId=...`) APIs. This allows transparent switching between a local GPU instance and remote serverless GPUs (such as Modal) purely via `ComfyUiContext.server_url`.  
* **Shared GPU Arbitration:** On workstations sharing a single GPU across Houdini/Blender/Nuke and ComfyUI, the ComfyUI sidecar MUST call `POST /free` (`{"unload_models": true, "free_memory": true}`) when `auto_free_vram` is enabled immediately after artifact validation so VRAM is released cleanly for downstream DCC renders.  
* **Boundary OCIO & Deterministic Plate Handoff:** Run boundary OCIO color transforms inside `comfyui-worker` (using PyOpenColorIO with OpenEXR enabled or float-preserving OCIO nodes) so scene-linear ACEScg EXRs convert cleanly to model input space and write back as float32 EXRs without clamping HDR headroom or out-of-gamut values. Keep `nuke-worker` as the final comp color authority. Pass plates via shared storage URIs or `/upload/image`, record `ocio_config_hash`, `input_colorspace`, and `output_colorspace` inside every `comfy_workflow_json` checkpoint, and verify bit depth, dimensions, and non-blank pixels in `scene.validate` before emitting `comfyui.plate.ready`.  
* **NSFW / Mature VFX Workflow Hygiene & Black-Frame Guard:** Because TV and film VFX routinely involve mature content (blood/gore simulations, practical wound extensions, modesty patches, nudity cleanup), `comfyui-worker` MUST use pinned open-weight checkpoints and clean `comfy_workflow_json` templates free of hidden upstream NSFW safety-checker nodes. `scene.validate` MUST run non-blank and near-zero-variance pixel checks on every generated frame and fail with `-32002` (`VALIDATION_FAILED`, detail: `SOLID_BLACK_OR_CENSORED_FRAME`) before any plate ever reaches Nuke.

## **6.5 Structured JSON-RPC Error Codes**

| Code | Name | Meaning | Harness Action |
| :---- | :---- | :---- | :---- |
| **`-32001`** | `DCC_SCENE_ERROR` | Invalid node/prim path, bad param type, or native DCC exception | Return error to agent to self-correct |
| **`-32002`** | `VALIDATION_FAILED` | Pre-publish or post-mutation rule failed | Roll back to `checkpoint_ref` or open A2A task |
| **`-32003`** | `COOK_TIMEOUT` | Cook, export, render, or generation exceeded `timeout_ms` | Send `worker.cancel`; if hung, respawn sidecar |
| **`-32004`** | `ROLLBACK_FAILED` | Checkpoint missing or corrupt during restore | Mark `sidecar.status = "crashed"`, halt session, alert TD |
| **`-32005`** | `BUSY_LOCKED` | Sidecar busy with another mutating call | Back off and retry without incrementing failure count |
| **`-32006`** | `IDEMPOTENCY_HIT` | `idempotency_key` already applied on worker (JSON-RPC 2.0 compliant: returns error object only, never both result and error) | Treat as idempotent no-op and read cached response from `error.data.cached_result` |
| **`-32007`** | `VRAM_OOM` | GPU out-of-memory during ComfyUI generation or GPU render | Trigger `POST /free` (ComfyUI), retry lower batch/tile or route remote |
| **`-32008`** | `DEPENDENCY_MISSING` | Missing ComfyUI custom node/model/LoRA, Houdini HDA, or Nuke gizmo | Halt retries (non-transient); escalate to TD or fallback workflow |

Exact wire shape for `-32006` (`IDEMPOTENCY_HIT`):

```
{
  "jsonrpc": "2.0",
  "id": "req_02",
  "error": {
    "code": -32006,
    "message": "IDEMPOTENCY_HIT",
    "data": {
      "idempotency_key": "sh010:comp:update_read_fx_v014",
      "cached_result": { "applied_ops": 2, "checkpoint_ref": "chk_nuke_20261206_080512" }
    }
  }
}
```

## **6.6 Security, Path Sandboxing & Cross-OS Path Mapping**

* **Path Jail (allowed\_roots):** Every sidecar MUST canonicalize (`realpath`) file paths on `scene.open`, `scene.mutate`, and `export` and reject any path outside configured `allowed_roots` (show root \+ scratch dir) with `-32001` (`DCC_SCENE_ERROR`, detail: `PATH_OUTSIDE_SANDBOX`). A sidecar's allowed roots are its `--allowed-root` flags plus its `--scratch-dir`; with no `--allowed-root` only the scratch dir is inside the jail. The jail sees host paths: the orchestrator translates a logical URI through `path_map.json` before sending it (every string in a call's params that is a URI of a root `path_map.json` names, at any depth, and the session's workfile; a call held for approval keeps the URI, so the person reads it), so a sidecar refuses a path with a scheme (`shows://`), a relative path, or one holding a NUL byte as outside the jail.  
* **Write-Once Publish Protection:** Paths matching configured immutable publish prefixes (the `--publish-prefix` flags, default `*/publish/*`) MUST reject in-place overwrites of existing files or version folders with `-32001` (`DCC_SCENE_ERROR`, detail: `PUBLISH_IMMUTABLE`): a write whose target matches a prefix, judged both as the jail canonicalizes it and as sent (made absolute, `..` folded, no symlink followed: a glob with a drive letter only matches that form, and a published name that is a symlink is not written through even where it points outside the prefix), and already exists or was already written by this sidecar, or lies inside a version folder (`v` and digits) under a prefix that already exists or already holds a file this sidecar wrote. (A glob that names files, `*/publish/*.usd`, guards the version folders its folder part matches: `*/publish/*`.) One export may write many files into a new version folder; a second export into it is refused. The rule holds between sidecars too: the check is made when the request names the path and the file is moved into place when its batch commits, so the commit takes the version folder by making it and a published file by creating it, both atomic in the file system, and a sidecar that finds either made since its check answers `PUBLISH_IMMUTABLE` and undoes its batch. Agents must write to a new versioned path (`v005` instead of overwriting `v004`).  
* **Secret Hygiene:** Provider API keys (OpenRouter, Modal, Discord/Kitsu webhooks, TCP auth tokens) MUST load exclusively from environment variables or OS keychain and MUST be redacted before writing to `PiDccAppState`, NATS event envelopes, `comfy_workflow_json` checkpoints, or `logs/audit.jsonl`.  
* **Cross-OS & Remote Path Translation (path\_map.json):** Store logical root-prefixed URIs (e.g., `shows://TEST_SHOW/sq010/sh010/...` or canonical POSIX roots) and resolve host-specific mounts via `packages/orchestrator/config/path_map.json` when crossing Windows, WSL2, Docker, and remote serverless ComfyUI workers:

```
{
  "roots": {
    "shows": {
      "linux": "/shows",
      "wsl2": "/mnt/z/shows",
      "win32": "Z:/shows",
      "remote_serverless": "/mnt/shows"
    },
    "scratch": {
      "linux": "/tmp/vfx-harness-scratch",
      "wsl2": "/tmp/vfx-harness-scratch",
      "win32": "C:/Temp/vfx-harness-scratch",
      "remote_serverless": "/tmp/scratch"
    }
  }
}
```

## **6.7 Wire-Shape Details Fixed in Phase 0 (Proposed, ADR-019)**

Sections 6.1–6.5 name the methods, fields, and codes. The JSON Schemas in `packages/contracts` had to settle details the prose leaves open. Nothing here adds a method, an envelope field, or an error code. Every item is **proposed** until ADR-019 is accepted; the schemas, both model sets, and the contract tests already follow it, so rejecting an item means changing them.

* **Error objects:** `error.message` is the code's name (`BUSY_LOCKED`). The machine-readable reason is an uppercase token in `error.data.detail` (as `MISSING_AOV` and `PATH_OUTSIDE_SANDBOX` already are); other `error.data` keys are free per code. Protocol-level failures use the JSON-RPC 2.0 standard codes (`-32700`, `-32600`, `-32601`, `-32602`, `-32603`). `-32602` carries `data.errors: [{ loc, msg }]` and never echoes the values sent, since params may hold `meta.auth_token`.  
* **Results:** Every field named in 6.2 is required. `active_checkpoint_ref` (`scene.open`) and `checkpoint_ref` (`scene.mutate`, `scene.checkpoint`) are `null` when there is none. `items` and `outputs` are arrays of open objects (DCC-specific).  
* **`scene.validate`:** Any failed rule answers `-32002` with `data.detail` set to the first issue's `code` and all issues in `data.issues` (the 6.4 black-frame rule already reads this way). A result is therefore always `{ passed: true, issues: [] }`. `severity` and `code` are open strings.  
* **`scene.checkpoint`:** `list` adds `checkpoints: [{ checkpoint_ref, created_at, verified }]`, newest last. `rollback` without `checkpoint_ref` restores the newest; an unknown ref answers `-32004` (detail `CHECKPOINT_NOT_FOUND`). Rolling back drops the checkpoints made after the restored one.  
* **`worker.ping`:** `{ status, version, pid, active_task_id }` with `status` one of `warm` \| `busy` (the two `sidecar.status` values a live worker can report); `vram_free_mb` and `vram_total_mb` only from a worker that has a GPU to report.  
* **Tasks and `worker.cancel`:** The sidecar assigns a `task_id` to each locking call and reports it in `worker.ping` and `worker.progress`. `worker.cancel` answers `{ task_id, cancelled }`, where `cancelled: false` means no such task is running. The cancelled call itself answers `-32001` with detail `CANCELLED`, because no code exists for cancellation.  
* **`worker.progress`:** All four fields are required; `percent` is 0–100.  
* **Locking and idempotency:** `scene.open`, `scene.mutate`, and `scene.checkpoint` `create`/`rollback` take the single-mutation lock; everything else is read-only and is answered while a mutation runs. The lock is checked before the cache: a replay sent while a locking call is in flight answers `-32005`, not `-32006`, because that call may be about to drop keys (a reload, a rollback). Only a successful `scene.mutate` (not `dry_run`) and a `scene.checkpoint` `create` are cached for `-32006`. A failed call is not cached, so its key can be retried. The cache is keyed by method and `idempotency_key`, and it follows the scene: a rollback brings back exactly the keys the restored checkpoint holds, the key of the `create` that made it among them (those applied later are forgotten, so the reverted work can be replayed), and `scene.open` forgets all of them until a rollback restores a checkpoint. The server keeps it in memory, beside each checkpoint's copy of it. A sidecar that writes its checkpoints to disk keeps those copies with them (the mock does, OQ-009), so after a respawn the checkpoint it restores answers `-32006` again for the keys it holds; anything else is gone with the process, and the host's `processed_keys` ledger is the guard.  
* **Framing:** `NaN`, `Infinity`, and `-Infinity` are not JSON and answer `-32700`. A request `id` is a string or an integer within ±(2^53 − 1). `--tcp-host` takes a loopback address (`127.0.0.1` or `::1`), not a name.  
* **`timeout_ms`:** Enforced by the sidecar itself: the call is cancelled and answers `-32003` with `data.timeout_ms`.  
* **`add_sublayer.position`:** `"strongest"` \| `"weakest"`.  
* **Envelope and state:** All five `governance` fields are required. `content_flags` are open lowercase tokens (`^[a-z0-9_]+$`), not a fixed list. An envelope with content flags and `allow_cloud_escalation` is schema-valid; the lock is applied by `effectiveRoutingPolicy` / `effective_routing_policy` in `packages/contracts`, which returns `local_only` whenever any flag is set. `hop_count > max_hops` is schema-valid too, so the dispatcher can read such an event and dead-letter it. An optional field is absent, never `null`. Timestamps are RFC 3339 with an explicit offset. Every integer is bounded by ±(2^53 − 1) so TypeScript and Python read the same number (see OQ-005). The bound holds for every number inside an open JSON value too, at any depth (an op's `value` or `params`, a `queue_workflow` patch value, a result, an error's `data`, a `payload`, `constraints`): a request that carries one past it answers `-32602`.

## **6.8 First-Party Tools: BIF, Ivar and Floki (Proposed, ADR-024)**

The harness also orchestrates the user's own tools. This section records the intent and the shape. It adds no method, envelope field, error code, or `dcc` value: each new worker kind is its own contract change when it is built. Every item is **proposed** until ADR-024 is accepted. What it says about the two apps was read from their repositories on 2026-12-08 (source layout and doc comments, not a running build) and will drift.

* **The names:** "BIF" is Bjorn, Ivar, Floki. Bjorn is this harness. BIF the tool (`byvfx/bif`) is a USD scene assembler: layer-aware USD editing, a procedural node graph, and integrated rendering (Rust, a Qt UI, USD through a C++ bridge). Ivar is BIF's path tracer and lives inside BIF (`crates/bif_renderer`), not in a repository of its own. Floki (`byvfx/floki`) is an EXR viewer and sequence player that is growing into a review player (Rust, egui, wgpu).  
* **BIF is a sixth worker kind, `bif`, beside `usd`.** It holds state a bare USD stage does not (a node graph, render settings), so it gets its own discriminator and context schema and does not replace the `usd` worker. The Phase 2 `usd-worker` stays the headless reference, since CI can run it without a GPU. Ivar is not a worker: rendering is the existing `cook_or_render` op on the `bif` worker, with `worker.progress` and `worker.cancel` as for any long call.  
* **Floki has two roles, in this order.**  
  1. *Review surface for the approval gate.* An adapter like the Discord/Kitsu ones (ADR-008) consumes `workflow.approval_requested`, opens `preview_uri` in Floki, and publishes `workflow.approved` or `workflow.rejected` with `decision_by` set, as `harness approve` / `reject` does (5.8). This needs no `dcc` and no new subject. Floki is a local review path in the sense of Section 3.2: it uploads nothing, so a content-flagged shot can be reviewed in it.  
  2. *A worker kind `floki` for image checks, later.* Parts, channels, and AOVs of an EXR (the `MISSING_AOV` case without a Nuke licence), missing frames, resolution, black frames. Its EXR loader and its `inspect_exr` binary already run without a window.  
* **Adapters follow the ComfyUI pattern (6.4).** Each app exposes a small control port of its own, in its own terms, on loopback and guarded as 6.1 guards a sidecar (a 0600 socket or a per-process token). A Python adapter in this repo (`packages/sidecars/bif-worker`, `packages/sidecars/floki-worker`), built on `vfx_sidecar_common`, speaks Section 6 to the orchestrator and translates. The single-mutation lock, the idempotency cache, the path jail, and the token check stay in the one reviewed server, and the two public repositories do not depend on this wire. The cost is a second hop. The alternative, the app speaking Section 6 itself, is OQ-010.  
* **What an app offers to be driven (the agent-first rule).** The GUI and the agent are two clients of one command and query surface. These are rules for the apps' own repositories; they are recorded here because they are what Section 6 assumes of any DCC.  
  * State lives below the window, and the core runs headless (no GUI, and a GPU only where the work needs one).  
  * Every change is a command: serialisable, applied at one site, and undoable, so `scene.mutate` and `scene.checkpoint` have something to map to.  
  * A command carries its arguments ("open this path", not "show the open dialog") and names things by path or name, not by row index.  
  * Reads are bounded and structured, as `scene.inspect`'s `depth`, `limit`, and `fields` are.  
  * Long work is a task with an id, progress, and cancel.  
  * A failure is a code and a token, not a string or a dialog.  
  * Output does not depend on what the viewport is showing.  
* **Where BIF stands.** About half of the surface exists:

| Section 6 | BIF today | Gap |
| :---- | :---- | :---- |
| `scene.open` | `ProjectOpen`, stage load | The event shows a file dialog; the `--usd` flag is not wired |
| `scene.inspect` | `scene_query`, the scene browser, the layer stack | Nothing reaches outside the process |
| `scene.mutate` | The `AppEvent` enum (node graph events, variants, layer mute, export of the edit layer) and `SceneCmd` with a single `Renderer::execute` site | Events are UI intents, and some address a row by index |
| `cook_or_render` | Batch render through Ivar to EXR with AOVs | None found |
| `worker.progress`, `worker.cancel` | `BatchMessage::Progress`, `CancelBatchRender` | An error is a string |
| `scene.checkpoint` | Undo, project save | No checkpoint by reference |
| `scene.validate` | None found | To build |

BIF has no headless entry: scene state sits with GPU state in `bif_viewport`'s `Renderer`, and the binary is the Qt app. BIF's own roadmap has this work as v0.22.0 (API and framework extraction), after scene authoring (v0.18.0).  
* **Where Floki stands.** One crate, with its state in the egui viewer; hotkeys are its only command surface. Its review-player plan lists a command line, macro binding, and an HTTP server, and one command enum would serve those three and this harness.  
* **What a new kind costs here, as built.** The 5.6 rule names a discriminator and context schema, an `agents.json` entry, and the Section 6 contract. As the repo stands there are two more: the kind's subject prefix (`bif.>`) in `infra/nats/streams/VFX_EVENTS.json`, which lists one prefix per DCC, and its name in the four enums that close the list of kinds (`DccKind` in `agents_config.v1`, `app_state.v1`, and `audit_entry.v1`; `SidecarDcc` in `rpc_protocol.v1`), each with its zod model, pydantic model, and fixtures, plus the `--dcc` list of 6.1.  
* **When.** Nothing is built for this before Phase 5, and no phase is added to Section 9 until ADR-024 is accepted. BIF's notes keep AI work in its backlog until the app is solid, and Floki's hold its Qt port until the review features ship: an adapter written against a moving app is written twice. What can start now, in the apps' own repositories, is the command rule above for each new feature.

## **6.9 Phase 2: the Handoff Between Agents, and the OpenUSD and Blender Workers (ADR-029 to ADR-032)**

Accepted by the user on 2026-12-09. ADR-029 changes one contract (`agents_config.v1` gets an optional key, `handoffs`). The other three add no method, envelope field, or error code: they fix how two real workers use what the wire leaves open (targets, rule names, issue codes, `data.detail` tokens), as 6.7 did for the mock. **Built so far:** the `handoffs` key in the contract (the schema, both model sets, fixtures), and the handoff itself in the host (`packages/orchestrator/src/handoffs.ts` and `PiHost`), tested on the mock worker and on a live bus; the `usd-worker` (`packages/sidecars/usd-worker`) and the `blender-worker` (`packages/sidecars/blender-worker`), as the paragraphs below have them; and, for both, the blocking calls beside the server's loop that ADR-032 asks for (`DccThread` in `packages/sidecars/common-py`). The host reads `dcc_context` as ADR-032 asks (`PiHost`, tested on the real `usd-worker`), and Phase 2's acceptance criterion passes on the assembled system with both real workers (`tests/e2e/phase2.bus.test.ts`), with the agents' workfiles of 5.12 (ADR-033).

**The handoff (ADR-029).** Section 2.2 has one agent's work reach the next over the bus (`blender.layout.published` -> `usd_agent`). Phase 1 built no way for it to: the host publishes approval requests and nothing else. Phase 2's acceptance needs it.

* **Where it is set.** An agent's entry in `agents.json` may carry `handoffs: [{ recipe: { path, parameters? } }]`, the shape a schedule's `recipe` has. `path` is relative to the file; the recipe is read and checked when the orchestrator starts, as a schedule's recipe is (5.10). A handoff is a standing rule of the pipeline, written by the TD, not something the model decides.
* **When it fires.** When an event of that agent completes and one of its `scene.mutate` calls exported an artifact (the `artifact_uri` the host already records for the event). Not for an event that failed, not while a gated call waits for approval, and not when a `scene.validate` of the event failed after that export (a later export of the event counts again). An event that exported more than once hands on its last export. When a held export is approved, the decision's event is the one that completes with it, and it hands the file on.
* **What is published.** One event per handoff, compiled from the recipe as `harness run` compiles one: the recipe names the topic and the target agent. Its parameters are `show`, `sequence`, and `shot` from the finished event, `artifact_uri` (the logical URI), then the entry's own `parameters`, a string or a pair of integers each, which may not name those four (the contract refuses it).
* **The envelope.** `routing.source_agent` is the finishing agent and `mode` is `pubsub`. `trace.trace_id` is kept, `parent_event_id` is the finished event, and `hop_count` is one more, so guardrail 1 holds for a chain of handoffs as for any event. `durability.session_id` is the target agent's own session of the shot. `idempotency_key` is `{shot}:{recipe name}:{target dcc}:{finished event}:handoff`, the form `harness run` gives a recipe's key (the recipe's name where guardrail 2 has the department, which an event may not carry), and it is also the `Nats-Msg-Id`. `{finished event}` is the first 16 hex digits of the SHA-256 of the finishing session's id and the finished event's own key. The key names the event, not the file: one finished event hands on once per recipe however often it is published; a later event that writes a file of the same name hands it on again; and `sh010` of two sequences or shows cannot share a key, which the bus would drop as a duplicate inside its window. (Amended 2026-12-09 while building it: the text first had the artifact's file name in that place, and a test on a live bus lost its second run's handoff to exactly that.) The retry settings (`max_attempts`, `backoff_ms`, `ttl_sec`) are the defaults `harness run` uses, and the event names no workfile: the target's session keeps its own, or opens its agent's (5.12).
* **Governance never loosens.** `governance.initiator` is the finished event's: whoever started the chain stays its initiator down the chain (user, 2026-12-09). For an export that ran on an approval, that is the initiator of the event that asked, not the person who approved. `content_flags` are the finished event's and the recipe's together, and `routing_policy` is `local_only` when either says so (guardrail 5 follows the shot across agents). `auth_scope` and `requires_approval` are the recipe's: a handoff is the TD's rule, not a task one agent delegates to another, so guardrail 3's intersection is for `a2a_task`.
* **Not lost, not doubled.** The handoff is published before the event's key is recorded completed. A host that dies in between publishes it again and the bus drops the duplicate; past the duplicate window the target's `processed_keys` answers. A handoff that cannot be published fails the event's try, and the retry publishes it without running the turn again. It fails that event's try only: when the next event of the session finishes a crashed event's turn first (5.3) and the handoff fails there, the next event runs all the same and the crashed event's own redelivery publishes. So does one that cannot be built (a shot whose name could not be in a session id): it ends in the dead-letter queue, not in silence. What can be checked before any event is checked when the orchestrator starts, which refuses to start on a fault: the recipe file, its `target_agent` being in `agents.json`, a string parameter `artifact_uri`, the entry's parameters being the recipe's, no two handoffs of one agent naming the same recipe (their keys would be one), and the recipe's topic being one `VFX_EVENTS` takes (the bus is asked).
* **In the record.** The event's cycle record gets `emitted_topic` (Section 7 already names the field).

**The `usd-worker` (ADR-030).** `pxr` from the `usd-core` wheel, no GPU, so CI runs it on both platforms. `usd-core` is pinned to one release (26.11), because the validation framework below is new and has changed between releases.

* **Open and staging.** `scene.open` opens the root layer named by `workfile`. Every edit goes to an anonymous layer stronger than the root layer (the stage's session layer); a sublayer added by `add_sublayer` is held in memory too. The root layer's file is never written by an edit. Opening the open workfile again reads the file again and drops what was staged; opening another takes the staged sublayers off the root layer that is left, so a stage that refers to that file sees what the file says. A workfile that is not there answers `-32001` `WORKFILE_NOT_FOUND`, one that is not a USD layer `WORKFILE_UNREADABLE`, and either leaves the stage that was open as it was, as the supervisor reads a `-32001` from `scene.open`.
* **Targets** are prim paths (`/World/Layout/chair_01`), and `/` is the stage. A target that is not a prim path, or `/` where an op needs a prim, answers `-32001` `INVALID_PATH`; a prim that is not there, `NODE_NOT_FOUND`.
* **Ops.** `set_param` sets an attribute (`param` its name; the value takes the attribute's type, or one inferred from the JSON value for a new attribute). A value that does not fit the type answers `-32001` `PARAM_TYPE_MISMATCH`: a boolean is not a number, though USD itself would store `true` as `1.0`. A list of numbers is a vector or, row by row or flat, a matrix; quaternions and the types with no JSON form answer `UNSUPPORTED_PARAM_TYPE`. A new attribute is a `bool`, a `double`, a `string`, or an array of one of them: a number is a `double` whether it was sent as `2` or `2.0`, since the wire does not keep the two apart. A file an asset-typed attribute names goes through the path jail, so it is an absolute host path. `create_node` defines a prim (`node_type` its schema type, such as `Xform`, and a type USD has no concrete schema for answers `UNSUPPORTED_NODE_TYPE`; `params` its attributes). `delete_node` removes a prim the edit layer defined and deactivates one a weaker layer defined, since a stronger layer cannot delete it; `diff_summary` says which. A deactivated prim is still listed by `scene.inspect` (`active: false`) and its path is still taken. `add_sublayer` adds `layer_uri` to the root layer's sublayers, first for `strongest`, last for `weakest`; a layer that is not there or cannot be read answers `LAYER_NOT_FOUND` or `LAYER_UNREADABLE`, and the open workfile itself `SUBLAYER_CYCLE`. `replace_sublayer` (ADR-038) puts `with_layer_uri` where `layer_uri` is in the root layer's sublayers, at the same place in the order and with the time offset the root layer gives that place: a newer version of a layer takes the older one's place, plays at the frames the older one did, and what the older one alone said is gone from the stage. `layer_uri` is the sublayer as `dcc_context.sublayer_stack` lists it (a root layer names its own sublayers relative to itself, and an agent is shown them so), or a path, found by the file it names however the request or the root layer spells it; the file need not be readable any more (a sublayer whose file is gone can be replaced). One that is not among the sublayers answers `SUBLAYER_NOT_FOUND`, and a path that is not an entry of the list goes through the path jail as any path does. `with_layer_uri` is judged as `add_sublayer` judges its layer (`LAYER_NOT_FOUND`, `LAYER_UNREADABLE`, `SUBLAYER_CYCLE`, and `SUBLAYER_EXISTS` when it is a sublayer already, which a layer replaced by itself is). Like every staged sublayer the change is in memory, in the checkpoint, and in the file an `export` of `/` writes. `connect`, `cook_or_render`, `queue_workflow`, and `free_vram` answer `-32001` `UNSUPPORTED_OP` (ADR-032). A `pxr` error an op runs into answers `-32001` `USD_ERROR`.
* **Commit is `export`.** With target `/` it writes the root layer with the staged edits merged in to `output_uri`, a new file, in the root layer's order with what the edits added after it; the root layer's sublayers stay sublayers. Where an edit set a value on an animated attribute, the file holds the value and not the samples, as the stage showed. With a prim path it writes that subtree, flattened, with the prims above it as bare definitions so that it keeps its path, and with the prototypes its instances refer to. `output_uri` naming the open workfile, or any layer the open stage is made of, answers `-32001` `EXPORT_OVER_WORKFILE`: a commit is a new version, never a save in place. `output_uri` ends in `.usd`, `.usda`, or `.usdc` (else `UNSUPPORTED_EXPORT_FORMAT`). The path jail and write-once publish (6.6) apply as to any write; outside the publish prefixes a file already at `output_uri` is replaced. A file is written under a temporary name in the nearest folder that is already there, and moved to its place, in folders made at that moment, only when the whole batch went through: a reader never sees half of one, a failed batch leaves no file and no folder it made and puts back a file it had replaced, and a worker killed while it writes leaves no version folder behind for write-once publishing to count as taken. In the written file, an asset path that names a file is relative to the new file where both are on one drive, so a show tree can be moved or read from another operating system. `frame_range` sets the file's `startTimeCode` and `endTimeCode`.
* **Rules and codes.** Three rules, each with its own ground, so a problem is reported once however many are asked. `composition_arcs`: a reference, payload, or sublayer that cannot be loaded, as USD reports its composition errors (`BROKEN_ARC`; `target` is the prim, or `/` for a sublayer). `asset_paths`: an asset-typed attribute whose path does not resolve to a file, at any of its time samples (`UNRESOLVED_ASSET_PATH`; `target` is the attribute; a path the instances of one asset share is reported at the first of them). `compliance`: every other validator of USD's validation framework, `pxr.UsdValidation`: stage metadata, schema and encapsulation rules, and what later releases add (`COMPLIANCE_FAILED`; `target` is the prim, property, or layer, `detail` the validator's error name and message). A validator's warning is listed beside the errors (`severity: "warning"`) but does not fail the call by itself. `error.data.issues` holds at most 100 issues, the errors first, and `error.data.issues_total` the count when there were more. (Amended 2026-12-09 while building it: the text first named `UsdUtils.ComplianceChecker`, which the `usd-core` release this worker is pinned to no longer ships; `pxr.UsdValidation` is what OpenUSD has in its place. The rule's name and code are unchanged. Accepted by the user the same day.)
* **Checkpoints** are kind `usd_anon_layer`: the edit layer's text and the root layer's sublayer list, with each sublayer's time offset (USD keeps the offsets beside the paths and drops one when the path at its place is written again, so the paths alone would not restore a stage a sublayer was replaced in; a checkpoint written before the offsets were kept is restored as it was then, by its paths). A commit keeps the offsets too. They are written under `--scratch-dir` (`usd-checkpoints.json`) when a call commits, as the mock's are and by the same code (`vfx_sidecar_common.CheckpointStack`), so a respawned worker restores the one the supervisor names (5.5). They belong to the file, however a request spells its path. This amends the 6.3 table, which keeps them in memory: in memory they would die with the process.
* **Inspect.** An item is `{ path, type, active }`; `fields` picks what it carries besides `path` among `type`, `active`, and `attributes` (the authored attributes, an array longer than 16 as `{ array, count }`, its type and length, and an animated attribute as `{ time_samples }`, their count). Every defined prim under the target is listed, a deactivated one too. `query` filters by schema type: a prim matches when it is one (`Xformable` matches a mesh). `dcc_context` (ADR-032) is the `UsdContext` of Section 4; its `dirty_prims` are the prims the edit layer says something about, the first hundred.

**The `blender-worker` (ADR-031).** Runs inside `blender --background --python worker.py -- <the 6.1 flags>`, as the 5.6 example has it.

* **Blender and its Python.** Built against Blender 4.2 LTS, whose Python is 3.11, with a smoke test on 5.2 (Python 3.13). What the sidecar library needs and Blender's Python lacks (`pydantic` and `jsonschema`, at the versions `uv.lock` pins, with what they depend on) is installed by `install_deps.py` into a folder of its own per Python version beside the worker (`.deps/py311`), which `worker.py` puts on its path with the project's own packages from the checkout. Nothing in the Blender install is changed. A worker started without that folder exits with code 1 and says how to fill it.
* **A file a newer Blender saved.** Blender does not say that a file is too new for it: 4.2 calls a scene saved by 5.x "not a blend file", the start of the file having changed in 5.0 (`BLENDER-v402` until 4.x, `BLENDER17-01v0502` since, inside one zstd stream when the file was saved compressed). So when Blender has refused a workfile the worker reads those bytes, and where they name a Blender newer than its own the `WORKFILE_UNREADABLE` it answers carries the `reason` "saved by Blender 5.1, which is newer than this worker's Blender 4.2". The token is the same; a file Blender opens is not looked at, since it opens many a file a newer one saved.
* **Targets** name a datablock by kind and name: `objects/<name>`, `collections/<name>`, `cameras/<name>`, `scenes/<name>`. `/` is the file. A target of another shape answers `-32001` `INVALID_PATH`, a datablock that is not there `NODE_NOT_FOUND`. `images/<name>` appears only as the target of a `missing_textures` issue.
* **Inspect.** An item is `{ path, type }`; `fields` picks what it carries besides `path` among `type` and `properties` (a few of each kind: an object's transform, parent, camera data, and collections; a collection's children and objects; a camera's lens, sensor width, and clipping; a scene's frame range, frame rate, and camera). `type` is `FILE`, `SCENE`, `COLLECTION`, `CAMERA_DATA`, or an object's own type (`MESH`, `CAMERA`, `EMPTY`), and `query` filters by it. Under `/` every datablock of the four kinds is listed, under a scene or a collection its collections and objects, under an object its children. `dcc_context` (ADR-032) is the `BlenderContext` of Section 4: `export_collections` are the collections of the active scene, the ones an `export` can name (the first hundred by name, as the `usd-worker` bounds `dirty_prims`; a listing of `scenes/<name>` with `query` `COLLECTION` and a `limit` names the rest and says when it is cut short), and `camera_obj` is empty where the scene has no camera.
* **Ops.** `set_param` sets a property (`param` is its path from the datablock, such as `location`, `data.lens`, or `frame_start`; the value is a number, a boolean, a string, or a list of numbers). The value must fit the property as Blender declares it: a number inside its hard limits, a list of the property's length, one of an enum's names, or, for a property that points at a datablock, its target (`objects/shotcam` for a scene's `camera`). Anything else answers `-32001` `PARAM_TYPE_MISMATCH`, since Blender itself would clamp the number or turn a boolean into one without a word. A property that is not there answers `PARAM_NOT_FOUND`, one Blender does not let be set `PARAM_READ_ONLY`, a matrix or a set of flags `UNSUPPORTED_PARAM_TYPE`. A file a property names goes through the path jail, so it is an absolute host path, and a datablock's new `name` must be one Blender would keep as sent (one that is taken answers `NODE_EXISTS`). `create_node` adds an object to a collection or to a scene's own collection (`parent`; another kind of datablock answers `UNSUPPORTED_TARGET`); `node_type` is `EMPTY` or `CAMERA` in Phase 2, anything else answers `-32001` `UNSUPPORTED_NODE_TYPE`. A name that is taken answers `NODE_EXISTS`, one Blender would change (over 63 bytes, or with a `/`) `INVALID_PATH`; `params` are set as `set_param` sets them. `delete_node` removes an object (a camera's data goes with the last object that used it), or a collection, whose objects and collections move to the collections above it, as Blender's own delete has it (a collection in no scene's collections has none above it and answers `UNSUPPORTED_TARGET`); a scene or a camera's data answers `UNSUPPORTED_TARGET`. `export` writes a collection or the active scene (`/`) with `wm.usd_export`, under a temporary name that is moved into place when the whole batch went through (the `usd-worker`'s code, now in the library); `output_uri` ends in `.usd`, `.usda`, or `.usdc` (else `-32001` `UNSUPPORTED_EXPORT_FORMAT`). `frame_range` makes it an animated export of those frames and leaves the scene's own range as it was; a range Blender would clamp answers `EXPORT_FAILED`. The file names its textures by absolute path and copies none; an export whose layer would name a file that is not there (a missing texture, or one packed into the `.blend` or never saved, for which Blender writes a path all the same) answers `EXPORT_FAILED` with the files in `reason`, so no version is published with a broken path. The scene's world is left out (Blender would write it as a dome light with a texture file beside the export, named by a relative path that the move into place breaks). Blender exports what a render of the active scene shows, so an export that wrote none of the target's objects (another scene's, excluded from the view layer, hidden from renders) answers `EXPORT_FAILED` and no empty file is published. `connect`, `add_sublayer`, `cook_or_render`, `queue_workflow`, and `free_vram` answer `UNSUPPORTED_OP`.
* **A batch is atomic by a copy.** Blender in the background has no undo to lean on, so every mutation first saves the scene to a copy under `--scratch-dir`. A batch that fails, or a dry run, opens that copy again if it had changed the scene; a batch that succeeds keeps it as its automatic checkpoint. A copy that cannot be saved answers `-32001` `CHECKPOINT_FAILED` before anything is changed. Should the copy not open again, the worker answers the call and ends its process, as for a call it cannot stop (ADR-032).
* **Rules and codes.** Each looks at the active scene. `unapplied_transforms` (a mesh object whose scale is not 1; `UNAPPLIED_TRANSFORM`), `camera` (the scene has no active camera; `NO_CAMERA`), `frame_range` (the scene's range is not `expected.frame_range`; `FRAME_RANGE_MISMATCH`; without an `expected.frame_range` of `[start, end]` the rule cannot run and answers `-32001` `EXPECTED_MISSING`, since it must not pass unrun), `missing_textures` (an image the active scene uses, directly or through what it uses, whose file is not there, a packed one aside; `MISSING_TEXTURE`, on `images/<name>`).
* **Checkpoints** are kind `blend`: a copy saved under `--scratch-dir` (`save_as_mainfile(copy=True)`, which rewrites the copy's relative paths so they lead to the same files), listed with the idempotency keys each holds in `blender-checkpoints.json` there. A rollback opens the copy. Blender then names the copy as its file, and nothing in `bpy` gives an open file another name, so it is the worker that keeps the session's workfile and goes on answering it. The workfile itself is never written. A copy no checkpoint names any more is removed.
* **In CI.** The tests need a Blender; they are skipped where none is found (`VFX_BLENDER` names one, `VFX_BLENDER_SMOKE` the newer one of the smoke test). Ubuntu CI downloads 4.2 LTS and 5.2, checks each against the checksum Blender publishes, and caches them; Windows CI skips them, as it skips the live-bus tests.

**Both workers (ADR-032).**

* **A rule or an op the worker does not have fails.** An unknown rule answers `-32001` `UNKNOWN_RULE`, an op the DCC has no meaning for `-32001` `UNSUPPORTED_OP`. The mock passes a rule it does not know, which is right for a stand-in and wrong for a real check: a misspelt rule would pass.
* **`dcc_context`.** The host reads it with `scene.inspect` on `/` with `fields: ["dcc_context"]`: the worker answers one item, `{ dcc_context }`, in the shape Section 4 gives for its kind. The host reads it after `scene.open` and after each mutation or rollback and stores it in the session's state. A worker that answers no such item (the mock) leaves the stored one as it is. The read is an ordinary one (ADR-034): it follows every mutation, so a worker answers it without cooking, rendering, or evaluating anything, from lists it bounds, and has a test that holds it under 3 s on a crowded scene, a tenth of the 30 s the host gives it. A read that fails leaves the stored context as it is. One that outlives its timeout while the DCC works ends the worker like any call (ADR-032): the respawn restores the checkpoint before the mutation, and the host tells the model that its changes were rolled back, as after any respawn (5.3). Where the respawned worker is up before the model has answered, that is in the same try; where it is not, the try fails and it is on the next: the host asks for no redo while the session has no worker that is up, since one that is started and not yet through its handshake takes no call. The host notes which worker answered a mutation before it reads, so that this does not depend on the order in which the read's failure and the worker's exit are seen.
* **A call the DCC cannot interrupt.** `bpy` and `pxr` calls block. The worker runs them where the server can still answer `worker.ping` and `worker.cancel`, and sends `worker.progress` at least every ten seconds while one runs, so the watchdog (5.5) and the ack wait (5.4) hold. When `worker.cancel` or `timeout_ms` reaches a call that cannot be stopped, the worker answers it (`-32001` `CANCELLED`, or `-32003`) and then ends its own process; the supervisor's respawn restores the checkpoint. That is the 6.3 row for Blender ("subprocess kill & reload checkpoint") and the 6.5 action for `-32003` ("if hung, respawn sidecar"), and it keeps the server's promise that a cancelled call leaves the scene as it was. Such an exit counts as a crash toward the supervisor's limit. As built: the library's `DccThread` runs a worker's DCC calls one at a time on one thread (the `usd-worker`'s own; Blender's main thread, which `bpy` belongs to) while the server's loop runs beside it, and sends `worker.progress` every five seconds while one runs. A read waits for the call that is running. A call cancelled or timed out before its turn is dropped and the worker goes on; one whose DCC work has started ends the process with exit code 70 once it is answered, a read too. What the respawn restores is the newest checkpoint, as after any crash (5.5): the scene before the last mutation that succeeded, so nothing of the cancelled call stays, and that last mutation is undone with it and its key forgotten (whether a respawn should restore the scene after it instead is open, with the replayed publish of 6.6). Between that answer and the exit the DCC work goes on, so a worker passes a commit point (`DccThread.commit_point`) before it moves its exported files into place: a call that was cancelled stops there and publishes nothing, and a cancel or timeout that arrives past the point waits for the call (30 seconds at most) and is answered with its result. One limit is `pxr`'s own: `Layer.Export`, `Flatten`, and their like hold Python's lock for the whole call (measured: 0.3 to 1 second per 100,000 prims), so the loop cannot answer during one, and a single such call longer than the watchdog waits would get the worker killed. Only a process of its own would lift that. Blender's operators release the lock.


## **6.10 DaVinci Resolve as a Worker Kind (ADR-035)**

The user asked on 2026-12-10 for DaVinci Resolve in the stack: a Studio licence is on the development machine, and Resolve brings the edit, Fusion compositing, and delivery. Accepted by the user on 2026-12-10 ("adr is good, resolve only"). This section records the shape and what was measured. It changes nothing on the wire by itself: the contract change it describes is made when the worker is built. What it says of Resolve was measured on 2026-12-10 in Resolve Studio 21.2.0.6 on Windows, from a Python 3.12 outside Resolve, on a synthetic shot (24 multilayer EXR frames, 640 x 360); nothing here is from memory of the API.

* **One kind, `resolve`.** One worker covers the project, its timelines, the Fusion compositions on timeline items, and the render queue: they are one application and one project. Fusion Studio, the separate application, is not this kind and gets none: the user decided on `resolve` only (OQ-012, closed).
* **The worker is a process of its own that attaches** (`packages/sidecars/resolve-worker`, on `vfx_sidecar_common`, run by `uv run resolve-worker`). Unlike Blender, Resolve does not run the worker: an outside Python loads Resolve's scripting module (`DaVinciResolveScript`, with `fusionscript.dll`) and reaches a running Resolve. Measured: Python 3.12 attaches; Resolve started with `-nogui` shows no window and creates a project, edits a Fusion composition, undoes, and renders as it does with its interface; the attach succeeded 27 s after the launch.
* **Resolve runs headless, started by the worker, and is never the artist's.** The worker starts its own `Resolve -nogui` and refuses to start when a Resolve is already running. Two measurements are behind this. With its interface, a dialog at start (a software update notice over the Project Manager) made the API answer nothing, with no error: `GetCurrentDatabase()` was `None` and `CreateProject()` returned `None` until the dialog was closed. And loading a project replaces the one that is open, so a worker attached to the Resolve a person is using would change the project under their hands.
* **One Resolve per machine.** A second `Resolve -nogui` exits with code 0 while the first runs. So there is one `resolve` session per machine at a time, where ADR-027 gives every session a sidecar: a second session's sidecar does not start, and its events fail as for any sidecar that is down. Whether such sessions should wait their turn behind one Resolve instead is OQ-013.
* **The workfile is an exported project (`.drp`).** Resolve keeps projects in its database, not in files. `scene.open` imports the workfile into the database under a name of the session's own and loads it; the workfile itself is never written, as in the other workers. A workfile that is not there is refused, as everywhere: a shot's first `.drp` is made by a person or by the script that sets the shot up. Measured: `ExportProject` wrote the probe's project in 0.17 s (42 KB), and answers `True` again for a file that is already there, so write-once is the worker's check and never Resolve's.
* **A batch is made atomic by a copy, and a checkpoint is that copy** (as Blender's, ADR-031): the project, exported to the scratch dir before the batch. Restoring is close, delete, import, load: 2.8 s measured, and the timeline, its Fusion composition with its tools, and the media's paths came back. A Fusion composition has an undo of its own that reverts a batch (`StartUndo`, `EndUndo(True)`, `Undo(1)`: four tools back to two), but nothing found undoes a media import or a timeline edit, so the copy is the one mechanism. `EndUndo(False)` does not drop the batch's changes.
* **Targets and ops (fixed when built).** Targets are `kind/name`, as Blender's: `timelines/<name>`, `clips/<name>` (the media pool), `comps/<timeline>/<item>/<composition>`, and a tool inside one. `set_param` sets a project or timeline setting or a Fusion tool's input; `create_node` adds a Fusion tool, a timeline from clips, or a clip from a file sequence; `delete_node` removes one; `connect` joins two Fusion tools; `cook_or_render` renders a range to the scratch dir; `export` renders through the render queue to its `output_uri`, written under temporary names and moved into place together (`FileBatch`). `add_sublayer`, `queue_workflow`, and `free_vram` have no meaning here and are refused (ADR-032).
* **Frames.** A new timeline starts at frame 86400 (`01:00:00:00`), a clip's composition counts from 0, and a render names its files by timeline frame (`sh000_probe00086400.exr`). `SetStartTimecode("00:00:41:17")` at 24 fps makes the timeline's first frame 1001. The worker keeps a timeline's frames the shot's, and answers frames in the shot's numbers.
* **Rules it can offer.** `media_online`: every clip's file exists (measured: importing a path with no file behind it makes a one-frame still and reports nothing). `frame_range`, against `expected.frame_range`. `expected_aovs`: a clip's layers hold the expected names (measured: a Fusion `MediaIn` lists the EXR's layers, `ViewLayer.Combined`, `ViewLayer.hero_mask.X`, and the rest). `timeline_fps`.
* **`dcc_context`.** A `ResolveContext` (`kind: "resolve"`): the project's name, the current timeline with its first frame, last frame and frame rate, and the names of the timelines. Read without rendering anything, with a test of its cost (ADR-034).
* **Security.** Resolve's scripting accepts any process of the machine without a credential (the attach needed none), and Resolve reads and writes wherever it is told. So the token, the path jail, and write-once stay in the worker's server, and every path is checked there before Resolve is handed it. Resolve's preference "External scripting using" allowed the attach on this machine; its "Network" value opens port 1144 to the LAN and is never used. The Resolve MCP server an assistant can use on this machine is not part of the worker: its `run_script` runs arbitrary Python against the same API, with no jail, no idempotency, and no approval gate. It serves to read the API's stubs and documents while the worker is written.
* **What the kind costs on the wire** (6.8 has the list): `resolve` in the four enums that close the list of kinds, `resolve.>` in `VFX_EVENTS`, a `ResolveContext` in `app_state.v1`, the `--dcc` list of 6.1, and a column in 6.3, each with its zod model, pydantic model, and fixtures.
* **Tests.** As Blender's on Windows: against a real Resolve named by `VFX_RESOLVE`, skipped where there is none. CI has no Resolve and no licence, so they run on the development machine only.
* **Not measured yet.** A project of a real size (the times above are a 42 KB project's); a cancel during a render; what a crash of Resolve leaves in the database (a session's project that nobody deleted); two outside processes attached at once; Linux and macOS.
* **When.** In Phase 4, with the other licensed DCCs (the user, 2026-12-14: "resolve put into phase 4"; ADR-042), after the Nuke and Houdini workers. OQ-013 is decided before it is built.

## **6.11 Before the Shot: Shot Creation, Ingest, and Show Setup (ADR-036)**

The user, on 2026-12-10, speaking as a user of the harness: it should "not just only do shots", it should also help with "the ingestion and pipeline creation, shot creation, that sort of thing", with "I'm not asking now. Right now we're getting down the foundations". This section records that direction and a first shape for it, so that the foundations are not built in a way that closes it. The user accepted the shape on 2026-12-10 ("accept the shape and the file first"), with a note that it may change with testing and hardening: it is the direction to keep open, and each part is looked at again when it is built. It adds no method, envelope field, error code, or `dcc` value, and no phase to Section 9: each part is its own contract change when it is built, and nothing of it is built before the phases Section 9 has.

* **What the harness assumes today.** Every piece starts from a shot that already exists. The orchestrator is one process per shot (ADR-026) and an event names a show, a sequence, and a shot. A session's workfile must already be on disk: one that is not there is refused (5.12). Nothing the harness reads holds a shot's own facts: an event that names no frame range gives its session `[1001, 1001]`, and the frame rate, the resolution, and the content flags of a shot are in no file of the harness's. The synthetic shot of the first live run (`SYNTH/s000/sh000`) was made by a script written for it: its folders, its layout scene, its stage with the shot's frames, its plates.
* **Three things, in the order they would be built.** They differ in how much judgement they need, which decides how much of each is an agent's work.
  1. **Shot creation.** Given a show, a sequence, a shot, and the shot's facts (frame range, frame rate, resolution), make the shot's folders and each department's first workfile. This is a template filled in, with no judgement in it: a command (`harness shot create`), not an agent. What it needs is a place for the show's template: the folders, which agents keep a workfile, and an empty workfile for each DCC (a `.blend`, a stage, a Resolve project, a Nuke script). The command copies each of those files into the shot, and the shot's facts (the frame range, the time codes) are then set in the copy by the ops the workers already have, so nothing on the wire changes. That is the user's answer to OQ-015 (2026-12-10), open to change like the rest of this section. Its cost is a template file to keep for each DCC version, and what the template of a Resolve project is (ADR-035's workfile is an exported project) is settled when this is built.
  2. **Ingest.** Something arrives from outside: plates, a client's delivery, an edit, scans. Reading it has judgement in it (which files are one sequence, which shot a clip belongs to, what its frames, resolution and colour space are, what is missing or named wrongly), and that is an agent's work. Acting on it is not: the agent's result is a manifest (this file becomes that plate of that shot, these shots are new, these frames are missing), a person approves it at the gate the harness has (ADR-008), and a step with no model in it applies it. An ingest copies and never moves or deletes what arrived, writes nothing twice (as a published version, 6.9), and applying the same manifest again changes nothing.
  3. **Show setup ("pipeline creation").** A new show's `path_map.json`, its `agents.json`, its recipes and schedules, its shot template. Here an agent proposes and never applies: these files are what bounds every agent (an entry's `sidecar_cmd` is a command the orchestrator runs, a recipe's `governance` is what an agent may do without approval), so an agent that could write them could widen its own limits. Its result is a set of files for a person to read, checked by the contracts' validators and a dry run (`harness workers ping`), and put in place by that person.
* **A shot's facts get a home.** A shot record: its frame range, frame rate, resolution, colour space, and content flags, in one place the host reads when it builds an event's state. It is what shot creation writes, what ingest fills from what it measured, and what `expected.frame_range` and an export's frames would come from, where today a recipe's author types them. That home is a file in the show's tree first, with an adapter to a production tracker (Kitsu, ShotGrid) later: the user's answer to OQ-014, which they expect may change with testing.
* **Content flags start at ingest.** Section 5.6 keeps a flagged shot's work off cloud models. Ingest is where restricted material first reaches the harness, before any shot carries a flag, so an ingest runs on local models unless the person starting it says the delivery is clear, and the flags it is given go into the shot record.
* **A target above the shot.** Ingest and show setup have no shot: a delivery belongs to a show, and its shots may not exist yet. So they need a session and an orchestrator whose target is a show (or a sequence), where ADR-026 has one process per shot. That is the one change here that reaches the dispatcher, and it is the reason to record this now.
* **Workers it would use.** Reading media (the parts, channels, frames, and resolution of an EXR sequence; a movie's length and rate) and copying files inside the jail is a worker's job. Two already planned can read: the `floki` kind's image checks (6.8) and the `resolve` kind's media pool and conform from an edit (6.10). Whether ingest needs a kind of its own beside them is decided when it is built, by what those two cannot do.
* **What it is not.** Not a production tracker, an asset manager, or a render farm manager: where a studio has those, the harness reads and writes them through an adapter. And not a reason to change what is being built now: Phases 3 to 5 stay as Section 9 has them.
* **What the foundations should keep open** (the reason this is written down before it is built): a target is not assumed to be a shot in new contracts where a show would do; a shot's facts are read from one place by the host and not typed into each recipe; a worker's refusal of a missing workfile stays a distinct, named reason, so that a later "make it" has somewhere to go.

## **6.12 Phase 3: the ComfyUI Worker (ADR-041)**

The user chose Phase 3 on 2026-12-12. This section is the worker's shape, drawn from measurements and put to the user before any code; the user accepted it on 2026-12-12 (ADR-041). It changes nothing on the wire: the kind `comfyui`, `ComfyUiContext`, the ops `queue_workflow` and `free_vram`, the codes `-32007` and `-32008`, and `comfyui.>` in `VFX_EVENTS` are all in the contracts since Phase 0. What it says of ComfyUI was measured on 2026-12-12 against ComfyUI 0.44.0 (PyTorch 2.14.1, CUDA 13.0, Python 3.12) on Windows, on an RTX 4000 Ada laptop GPU with 12 GB of which other applications held 9.5 GB, with the probe scripts in `C:\BjornLive\tools\comfy_probe1.py` to `3`. Nothing here is from memory of the API.

* **The worker is a process of its own on `vfx_sidecar_common`** (`packages/sidecars/comfyui-worker`, `uv run comfyui-worker`), as 6.4 says: ComfyUI is a server that is spoken to over HTTP and a WebSocket, so nothing runs inside it. The lock, the idempotency cache, the jail, and the token stay in the one reviewed server. Measured: every endpoint 6.4 names answers (`/system_stats` in 49 ms, `/object_info` 2.1 MB for 1,044 node classes in 112 ms, `/object_info/<class>` 3 KB in 24 ms, `/prompt`, `/history/<id>`, `/queue`, `/interrupt`, `/free`, `/upload/image`, `/ws?clientId=`).
* **The worker starts its own ComfyUI, headless, and never uses the artist's** (local mode). `python main.py --listen 127.0.0.1 --port <free port> --input-directory --output-directory --temp-directory --user-directory` (all four under the session's scratch dir), `--extra-model-paths-config` for the show's models, `--disable-metadata`, `--disable-auto-launch`, and `--disable-all-custom-nodes` with `--whitelist-custom-nodes` for the packs reviewed for the show (both flags are in 0.44's `cli_args.py`). Three measurements are behind owning it: the queue, `/interrupt` without a prompt id, `/free`, and the node cache are the server's, shared by every client, so a worker that attached to the artist's ComfyUI would cancel and unload under their hands; ComfyUI forgets its whole history on a restart (19 entries before, none after; the output files stay); and a worker's own ComfyUI loads only the custom nodes it is told to (the measured one loaded the core alone, where the artist's Comfy Desktop has ten packs). A start took 40 s cold and 10 s warm. Remote mode (`backend_mode: "remote_serverless"`) attaches to `server_url` and starts nothing; it is not measured and not part of Phase 3's acceptance. Two `comfyui` sessions of one machine each get a ComfyUI of their own, as two Blender sessions each get a Blender (OQ-016, the user, 2026-12-12): each loads its own models, and ComfyUI offloads where the GPU is short.
* **That ComfyUI is the harness's own install, pinned, not the artist's application** (added on the user's word, 2026-12-12, after the section was accepted, with four more bullets: the watched ComfyUI, the template's list of what an agent may change, cloud nodes, and derived seeds). A ComfyUI checkout at one commit and a Python environment of its own, both named in the worker's config, as `usd-core` is pinned to one release; never the checkout of Comfy Desktop or another app a person updates. Measured: Comfy Desktop's checkout here is 22 commits past v0.44.0 and moves when the app updates it (its own updater is on), so a worker on it would change under the harness, and a seed's reproducible image (below) would stop being so without a word. Custom node packs are arbitrary Python with the GPU and the show's files: the worker's ComfyUI loads only the packs on a list reviewed for the show, each at a commit, and the snapshot records them. The models come from the show's model folders through `--extra-model-paths-config`, as measured.
* **The worker watches its ComfyUI as the supervisor watches a worker.** ComfyUI is a second process behind the worker, so a crash of it is the worker's to see, not the supervisor's. The worker starts it as a child, reaps its whole process tree when it stops (a Windows venv's `python.exe` is a launcher, as for the workers themselves), and ties it to its own life so that a worker killed outright takes its ComfyUI with it, which would otherwise keep its VRAM and its port (built: on Windows the worker joins a job object that kills what is in it when its last handle closes, so every child is in it from its start; on Linux the child asks for `SIGKILL` at its parent's death; a test kills the worker and finds its ComfyUI gone), and notices its exit or a WebSocket that closes: the call under way then fails with `-32001` detail `COMFYUI_EXITED`, and the worker starts ComfyUI again, which needs nothing back from it (the snapshot is the worker's, and ComfyUI's history is lost anyway). Like every sidecar error that answer reaches the agent as a tool error (the host turns every failed call into one, and none fails the event's try), so the agent runs the workflow again once ComfyUI is back; an agent that ends its turn instead completes the event without a plate, which is the gap every worker has today (an event counts as done when the model answers). A ComfyUI start took 40 s cold and 10 s warm: the worker answers `worker.ping` (`warm`, as the closed `WorkerPingResult` allows) as soon as its own server is up, and a scene call made before ComfyUI is ready waits for it within the call's own `timeout_ms` and answers `-32003` if it is not ready in time (and `-32001` `COMFYUI_WONT_START`, with the exit code, once three starts in a row have exited before answering: a wrong Python or a missing package, which waiting would not mend; the worker keeps trying), so the supervisor's handshake is never held by ComfyUI's start and nothing on the wire changes (Qwen's review of #61: an earlier text had the ping say whether ComfyUI was ready, which the closed result cannot).
* **The workfile is an API-format workflow JSON** (`comfy_workflow_json`): the graph as `/prompt` takes it, `{node_id: {class_type, inputs}}`, where an input is a value or a link `[node_id, output_index]`. It is a file a person or a TD made, never written by the worker. `scene.open` reads it and checks every `class_type` against `/object_info` and every model name against its list (a missing one answers `-32008` `DEPENDENCY_MISSING`, see below). The open graph is the worker's in memory, like the USD worker's edit layer.
* **The template says what an agent may change, in a file beside it.** Next to a workfile `<name>.json` may sit `<name>.bjorn.json`: `editable`, the inputs an agent may set (`"6.text"`, `"3.seed"`, `"3.denoise"`, `"1.image"`), `seeds`, the inputs that are seeds (below), `allow_graph_edits` (false when left out), and `plates`, for each `LoadImage` node a plate reaches through `input_plates`: the layer to take from a multilayer EXR (`"layer": "ViewLayer.Combined"`, left out for a file with plain R, G, B), the colour space the workflow wants at that input (`"workflow_colourspace"`), and the plate's OCIO role (`"plate_role"`, `scene_linear` when left out; only beside `workflow_colourspace`). With `output_colourspace` at the top, the space the workflow writes, its outputs are converted back (the colour bullet below). The plate's own colour space comes from the show (its OCIO config and the plate's role), never from an agent: the list names a role and the show's config says what space it is. `input_plates` names a node and a file and nothing more, so this is where a plate's layer is said, with no change to the op (Copilot's review of #61). With it, `set_param` on an input not listed, a `queue_workflow` patch on one (judged by the same test, so a patch is no way round the list), and `create_node`, `delete_node`, and `connect` where edits are not allowed, answer `-32001` `NOT_EDITABLE`, and `scene.inspect` shows the agent the editable inputs with their types and bounds from `/object_info` (a bound past 2^53 − 1, a seed's `max` of 2^64 − 1, is shown as 2^53 − 1: the result could not carry it, and no larger value can be sent), not the graph's every node: the 2.1 MB of `/object_info` never reaches a model. A workfile without the file beside it runs as it is: every `set_param`, patch, and graph edit answers `NOT_EDITABLE`, since nothing on the wire tells the worker which recipe a call came from, so a recipe's patch and any other cannot be told apart (Copilot's review of #61). Why a file of its own and not a key in the workflow, measured in ComfyUI 0.44's own interface (`app.loadApiJson`, the loader a dropped file goes through): a workflow with a top-level key that is not a node made the loader throw, and the graph came up with its nodes and none of its links; a key added to a node's `_meta` loaded, but the interface's export (`graphToPrompt`) wrote `_meta` back with the title alone, so a TD who edits the template and saves it would lose the list without a word. The workfile stays a plain workflow that ComfyUI opens, and node ids survived a load and an export unchanged. The first live run is why there is a list at all: told too little of what an op takes, the model sent one call thirty times; an agent shown only the inputs it may set, with their bounds, has less to get wrong. The file is in the show's tree, not on the wire.
* **Ops.** Targets are `/`, the open workflow (what `scene.inspect` with `fields: ["dcc_context"]` reads, the host's read after every open, mutation, and rollback, as for the other workers in 6.9), and node ids, `nodes/<id>`. `set_param` sets one input of a node (`param` the input's name; a dynamic input is its dotted name as ComfyUI spells it, measured: `format`, `format.bit_depth`), checked against the node's `/object_info` entry (type, `min`, `max`, the list of choices): a value outside it answers `-32001` `PARAM_TYPE_MISMATCH` or `PARAM_OUT_OF_RANGE`, before ComfyUI sees it. `create_node` adds a node (`node_type` its `class_type`), `delete_node` removes one and the links to it, `connect` links an output to an input. `queue_workflow` runs a graph: the open one when `workflow_uri` is the workfile, with `patches` applied first, as one batch, and `input_plates` (`{node_id: plate_uri}`) copied into the session's input folder under a name of the worker's and set on each `LoadImage`. It streams progress, and leaves the outputs in the scratch dir: the result's `outputs` lists them under `files` and `ComfyUiContext.last_output_uris` holds them. Not under `artifact_uri`: the host takes the first output named so as the event's artifact (`artifactOf` in `pi_host.ts`), and a run's files are the session's until an export publishes them. `export` publishes the last run's outputs to `output_uri` (`FileBatch`, write-once, as Blender's and the USD worker's), and beside them, in the same batch, the run's checkpoint snapshot (`<name>.comfy.json`, `<name>` the output's name without its suffix and frame padding, `snapshot` where nothing is left; a run of several images needs `####` in `output_uri`, filled from 0001): the images are the client's, clean, and the JSON is how they were made. `free_vram` is `POST /free`. `add_sublayer`, `replace_sublayer`, and `cook_or_render` answer `UNSUPPORTED_OP`.
* **A run is reproducible here, and ComfyUI's cache is the reason a rerun is cheap.** Measured: the same graph with the same seed gave a byte-identical PNG, run again with another seed in between, and again after `/free` had unloaded and reloaded the model; seeds above 2^53 gave other pictures, so they are real seeds (2^53 + 1 and 2^64 − 1 both ran). ComfyUI keeps each node's last output: a graph sent again unchanged runs nothing and writes no file (its history names the earlier file), and one whose only change is the save node's `filename_prefix` reruns the save alone (0.06 s, a new file). So the worker never takes a file from a run that wrote none for a new one: what a run produced is what its history's `outputs` name, read once the run ends and kept in the worker's own record, since ComfyUI's history does not outlive it.
* **A checkpoint is a whole JSON snapshot, and a rollback restores it** (6.3; the user, 2026-12-12: "a true snapshot with all the JSON needed"). The checkpoint holds everything a rerun needs (the stack is kept in one file in the scratch dir, `comfyui-checkpoints.json`, as the other workers keep theirs) and nothing it has to look up elsewhere: the API graph as it was sent, every seed in it, each model it loads by name with the model's sha256 (`null` where the file cannot be told: a model's name is unique only within its category, so it is looked for in the categories of its loader's input, and elsewhere only when one file has the name), each input plate's URI with its sha256 and the layer taken from it, the OCIO config's URI and hash and the input and output colour spaces, ComfyUI's version and those of its node packs, the idempotency keys it holds, and the run's output files with their sha256. ComfyUI's history and the files themselves are not a record of a run: the history does not outlive a restart, and the worker has ComfyUI write no graph into its files (below), so the snapshot is the one record, and a published version carries its own. It cannot hold the models or the plates themselves, so a rerun needs those files where the snapshot says, and their hashes say whether they are still the same. A model's hash is taken once per file and kept with its size and time of change (measured: 5.4 s for a 6.6 GB checkpoint, read warm). Rolling back is the graph restored, with no ComfyUI call; a batch is made atomic by a copy of the graph taken before it.
* **Progress and cancel.** ComfyUI's WebSocket sends `progress` `{value, max, node, prompt_id}` once per sampler step (4 for 4 steps, 8 for 8), and `executing`, `executed`, `execution_cached`, `execution_success`, `execution_error`, and `execution_interrupted`; the worker sends each `progress` on as `worker.progress`, which keeps the dispatcher's delivery alive (5.11). The prompt id is the worker's: ComfyUI 0.44's `/prompt` takes a canonical UUID in `prompt_id` (`server.py`), so the worker listens for a run's messages before it queues it; with the id ComfyUI answers, a fast run's progress and end came before the worker knew the id they were filed under (seen in the tests). `POST /interrupt {"prompt_id"}` ended a 60-step run 0.05 s after it was sent, at step 10 (its history: `completed: false`), and `POST /queue {"delete": [id]}` took a pending prompt off the queue. ComfyUI runs outside the worker's process, so a cancel needs no exit of the worker (ADR-032's exit is for a DCC call that cannot be stopped): the worker interrupts its prompt, answers `CANCELLED`, and stays up.
* **Errors, read off what ComfyUI answers.** A refused prompt is HTTP 400 with `error.type` and `node_errors`, before anything runs. Measured: an unknown `class_type` is `missing_node_type`, and a model not in the list is `value_not_in_list` on the loader's input: both are `-32008` `DEPENDENCY_MISSING`, with the node and the name in `data`. A missing input is `required_input_missing`, a value out of range `value_bigger_than_max`, a file not in the input folder `custom_validation_failed`: `-32001`. A run that fails sends `execution_error` with `exception_type`; a GPU out of memory is `torch.OutOfMemoryError` (or a CUDA error that says "out of memory": ComfyUI's own `is_oom`), after which ComfyUI has unloaded every model by itself: `-32007` `VRAM_OOM`. No out-of-memory happened in the measurements, though the other applications held 9.5 GB: ComfyUI offloaded and ran (512 px in 1.6 s, 1024 px at 8 steps in 3.8 s). So `-32007` is tested with a fake ComfyUI that answers it.
* **Colour: what ComfyUI does, and what is left to the worker.** ComfyUI 0.44 reads and writes float EXR in its core nodes. Measured: a float32 EXR with values of 16.0 and −0.1 went through `LoadImage` and `SaveImageAdvanced` (`format: exr`, `32-bit float`) with every value exact; a half-float one came back as float32 with its values; `input_color_space: linear ACEScg` writes ACEScg chromaticities into the header. It has a node of fixed conversions too (`ImageColorSpace`: sRGB, linear Rec.709, linear ACEScg, ACEScct, LogC3, HLG, PQ, with its own matrices and Bradford adaptation). Two things it does not do, measured: it cannot read a Blender multilayer EXR (`LoadImage` failed in ffmpeg: the file has no plain `R`, `G`, `B`, only `ViewLayer.Combined` and the like), and it drops every channel but RGB of a file it can read, without a word. So, as ADR-009 has it, the worker does the boundary: it takes the layer `<name>.bjorn.json` names for that node out of a multilayer EXR into a plain float EXR, converts it with PyOpenColorIO from the show's colour space to the workflow's input space (the show's OCIO config is the colour authority, not ComfyUI's matrices), and converts the workflow's float EXR back. PyOpenColorIO 2.6 installs from a wheel on Python 3.11 and has the ACES studio config built in (`studio-config-latest`). **Built (Phase 3's third pull request), as the user decided on 2026-12-13** (no shot record exists yet, ADR-036, so nothing on a shot says its colour today): the show's config is the worker's `--ocio-config` (a `.ocio` file or a built-in `ocio://` config; `$OCIO` when left out), and a plate's own space is its `plate_role` resolved in that config; the outputs go back into the plates' space (`scene_linear` when no plate is converted), and a workflow whose converted plates resolve to different spaces is refused at open (`OUTPUT_COLOURSPACE_AMBIGUOUS`). Every space and role is checked against the config at `scene.open`. The run's record holds the config's URI and sha256 (of its file, or of a built-in config's text), `input_colorspace` the plates' space and `output_colorspace` the outputs' as kept and published (the shot's side of the boundary, both), the workflow's own output space, and each plate's layer and spaces; `ComfyUiContext` carries the config and the two spaces. A node that converts is never run without a plate (`PLATE_REQUIRED`: its `LoadImage` would run the workfile's own image unconverted), and a plate kept from an earlier run is run again only if it was prepared under the open list and config (a rollback past a reopen can bring back one that was not); the run's `input_colorspace` comes from the plates it ran, not from the list. The converted outputs are files of the worker's own (`comfyui/converted` in the scratch dir), and ComfyUI's are left as written: a prompt it answers from its cache names the same files again, which converted in place would be converted twice. A data layer (normals as X, Y, Z; depth as one channel) goes in as R, G, B and is never converted (`NOT_A_COLOUR_LAYER` if asked); alpha is carried unconverted. Measured on ComfyUI 0.44 (`test_comfyui_real.py`): a half-float multilayer plate, its Combined layer converted from ACEScg to linear Rec.709, through `LoadImage` and `SaveImageAdvanced` and converted back, came out as the layer within float precision, a value of 16.0 and one of −0.1 kept. Measured too: the OpenEXR binding keeps a file open as long as its `File` object lives, whatever its context manager does, so on Windows a file it read or wrote cannot be replaced until the object is gone. When a shot record exists, the config and the plate's space can come from it.
* **Rules it can offer** (`scene.validate`, `-32002` with the failed rules). `dependencies`: every node class and model of the graph is there; it runs before every run as well as at `scene.open`, so a model name an agent set or patched is checked against the list before ComfyUI loads it. `output_resolution`, against `expected`. `output_float`: the output is a 32-bit float EXR. `not_blank`: no output frame is solid or of near-zero variance (`SOLID_BLACK_OR_CENSORED_FRAME`, ADR-017). `colour_metadata`: the last run's record has the OCIO hash and both colour spaces (`COLOUR_METADATA_MISSING`: no plate was converted in, or the outputs were not converted back). `vram_headroom` (from `/system_stats`) is a warning, not a failure: ComfyUI offloads.
* **`dcc_context`** (`ComfyUiContext`, as in Section 4): read from the worker's own record and `/system_stats`, never by running anything, with a test of its cost (ADR-034).
* **Security.** ComfyUI asks for no credential, and its custom nodes are arbitrary Python. So it listens on 127.0.0.1 only, on a port the worker picks; its folders are the session's; a plate reaches it as a copy the worker made after the jail allowed the path, and an output reaches `/publish/` only through `FileBatch`. Unless told not to, ComfyUI writes the graph it ran into every file it saves (measured: a PNG's `prompt` text chunk, an EXR header's `prompt` attribute), and with it the text of every node, which on an NDA shot may itself be what must not leave (ADR-017). So the worker starts it with `--disable-metadata`: its files are clean as written, and the published images are the client's as they are (the user, 2026-12-12: "a cleaned image", "client ready"). Taking the graph out afterwards was measured too and is not needed (`comfy_probe4.py`: an EXR rewritten without it kept every pixel and attribute).
* **No node that sends work off the machine.** ComfyUI's core ships nodes for paid outside services (measured: 331 of the 1,044 node classes have `api_node: true`, all in the categories `partner` and `comfy cloud`: Luma, Pika, Recraft, Tripo, Bria, and more). One of them in a workflow sends a plate, or a prompt, to that service, which `local_only` (ADR-017) forbids for a flagged shot and nothing here allows for any shot. So the worker refuses a graph with a node whose `api_node` is true or whose category is under `partner/` or `comfy cloud` (some helper nodes there have no flag, and some older classes have no `api_node` key at all), at `scene.open` and before every run, with `-32001` detail `CLOUD_NODE_REFUSED` and the nodes in `data`. **A cloud-free copy for the person** (the user, 2026-12-12: "an option to open a cloud free version of the file"): with the refusal the worker writes `<name>.cloud_free.json` to the session's scratch dir, the workflow with every such node removed and the inputs they fed left unset, and names it in `data` (`cloud_free_uri`, and `removed`: each node's id and class and the inputs it fed), which the audit line's reason and the cockpit carry (ADR-039). A person opens it in their own ComfyUI, puts local nodes where the removed ones were, and saves it as the template. Measured: such a copy loads in ComfyUI's interface without an error and shows the inputs that lost their link as unconnected (a link left pointing at the removed node loaded the same). The harness never runs the copy itself: a graph with nodes taken out is not the workflow a person made, and what it would publish nobody chose; opening it in a session is a later choice, and a change to `scene.open` (an ADR). Allowing them for a show is a later choice, and an ADR of its own: the worker would need to be told the event's content flags, which nothing on the wire carries to a sidecar today.
* **A seed the agent did not choose comes from what the run is.** For each input `<name>.bjorn.json` lists in `seeds` whose value is still the workfile's own when a run starts (no `set_param` and no patch of the session changed it), the worker sets the first 53 bits of the sha256 of the run's content: the graph as it will be sent with every listed seed left out, the sha256 of each input plate, and the input's name. The same inputs then give the same seed, so a redelivered or retried event makes the same image again through whatever call it is made by, which is what write-once publishing and at-least-once delivery need of each other, and every seed stays inside the bound (OQ-005). It is not the call's idempotency key: the host builds that from the event's key and the tool call's id (`pi_host.ts`), so a retry that sends a new call has a new key, and a seed drawn from it would differ (Copilot's review of #61). The cost: two events with the same inputs make the same image, so variation is asked for, by an agent setting a seed. A seed the agent set, by either way, is never replaced, and a TD who wants a template's seed to stay as it is leaves it out of `seeds`. The run's result and the snapshot say which seeds were derived (Qwen's review of #61: an earlier text exempted patches only, so a seed set with `set_param` would have been overwritten).
* **Seeds and the integer bound (OQ-005).** ComfyUI takes seeds up to 2^64 − 1 (`KSampler`'s `max`; 2^64 is refused with `value_bigger_than_max`), and the contracts bound every integer at 2^53 − 1. Decided (the user, 2026-12-12): keep the bound, and the worker refuses to open a workfile that holds an integer past it (`-32001`, detail `INTEGER_OUT_OF_RANGE`, the node and input in `data`), so that no seed of a session ever needs more than the wire carries; a template with a larger seed is fixed once by whoever made it. Seeds as strings, the other way, would have been a contract change to `last_seed`, to a patch's value, and to every result that shows a node's inputs.
* **Tests.** A fake ComfyUI in the tests (a small `aiohttp` server that answers the shapes measured here, its faults included: a refused prompt, an `execution_error`, an out-of-memory, a slow run to cancel, an exit in the middle of a run, and an `/object_info` with a cloud node), on which the contract tests and the orchestrator's run in CI. A real ComfyUI, named by `VFX_COMFYUI` (its `main.py`) and `VFX_COMFYUI_PYTHON`, on this machine only: CI has no GPU and no models. Its acceptance test runs on the SDXL turbo checkpoint here.
* **Phase 3's acceptance** (Section 9) as it would run: an event gives the ComfyUI agent a plate of the synthetic shot (a layer of its multilayer EXRs) and a workflow; the agent sets the seed and the prompt, runs it (progress seen), validates (resolution, float EXR, colour metadata in the checkpoint, not blank), publishes, frees the GPU, and the host hands `comfyui.plate.ready` on; an injected black frame fails validation before anything is published. Nothing reads `comfyui.plate.ready` until Phase 4's Nuke agent: the handoff is shown on the bus, as Phase 2's was before its USD agent did anything with it. **Built (Phase 3's fourth pull request), as the user chose on 2026-12-13:** the event is a recipe (`recipes/comfyui_plate_generate.yaml`, topic `schedule.comfyui.plate_generate`, parameters the shot, `plate_uri`, `prompt` and `resolution`), run by `harness run` or a schedule; the handoff names a recipe of the Nuke agent's (`recipes/nuke_plate_comp.yaml`, topic `comfyui.plate.ready`) whose instructions Phase 4 writes; the synthetic shot's OCIO config is a show file (`SYNTH/config.ocio`: the ACES studio config with `scene_linear` set to linear Rec.709, the space Blender renders in), named by `$OCIO` on the machine. The template a shot's workflow starts from ships as `recipes/comfyui/plate_img2img.json` with its list: SDXL img2img, the render's Combined layer converted to sRGB-encoded Rec.709 for the model and the output back (measured: `SaveImageAdvanced` with `input_color_space: linear` writes the tensor through unchanged, so the conversion back is the worker's alone). The acceptance test (`tests/e2e/phase3.bus.test.ts`) runs it on a live bus with the fake ComfyUI and a scripted model, the Nuke agent the mock worker; the template ran on the real ComfyUI with an SDXL turbo checkpoint too (`test_comfyui_real.py`). Found in review and measured: where the Nuke agent's sidecar cannot start, the orchestrator takes the handoff all the same, fails to spawn the sidecar, retries with backoff (5 s, then 10 s) and dead-letters it once its attempts are spent; kept so, as the user chose a handoff, and documented. The template's VAE decode clamps to 0..1 (`comfy/sd.py`), so its plates' highlights stop at 1.0 even though the boundary keeps them; and the shipped agent reads the show's config from `OCIO`.
* **Next, after Phase 3's acceptance** (the user, 2026-12-12: listed, not decided): (6) plate sequences: one run per frame, each frame in the snapshot, so a crash at frame 17 resumes at 17; (7) resolution: plates of 2K and 4K through a model that works near 1024 px, by scaling or tiles, with the output at the plate's size and data window (`output_resolution` checks it); (8) a starved GPU: ComfyUI offloads instead of failing, so a run can be many times slower with no error, and the time per step from `progress` belongs in what the cockpit shows; a lease of the GPU across a machine's workers is a design of its own; (9) model licences: many SDXL derivatives are licensed for non-commercial use only, so the snapshot records a model's licence where its safetensors header says it (`modelspec.*` was there), and a rule checks it against the show's list before a publish; (10) the machine in the snapshot (GPU, driver, torch, CUDA), since a seed's image is shown to repeat on one machine only; (11) the scratch dir: outputs no checkpoint and no publish names are deleted as checkpoints roll off (float32 EXRs are large).
* **Not measured yet.** Remote mode; a run on another GPU or another ComfyUI version (reproducibility is shown on this one only); a real out-of-memory; custom node packs in the worker's own ComfyUI; a video model or a batch of frames; how long `/free` takes to show in `/system_stats` (the GPU's own count fell by 2.7 GB within 5 s); Linux and macOS.

## **6.13 Phase 4: the Houdini, Nuke, and Resolve Workers (ADR-042 to ADR-045)**

The user started Phase 4 on 2026-12-14 with three decisions: "build on indie, leave sidecars to TD we can put in some good defaults, resolve put into phase 4". So the Nuke worker is built and tested on Nuke Indie, idle and extra sidecars are the TD's to bound with defaults shipped (OQ-011), and the Resolve worker of 6.10 joins this phase (ADR-042, accepted with those words). The rest of this section is the shape of the Houdini and Nuke workers and of the two keys for OQ-011, drawn from measurements and put to the user before any code: ADR-043, ADR-044, and ADR-045 are proposed, and nothing here is built. It changes nothing on the wire by itself: the kinds `houdini` and `nuke`, `HoudiniContext`, `NukeContext`, and `houdini.>` and `nuke.>` in `VFX_EVENTS` are in the contracts since Phase 0; the one contract change it describes (`agents_config.v1`, for OQ-011) is made when it is built. What it says of Houdini was measured on 2026-12-14 in Houdini 21.0.671 (`hython`, Python 3.11.7, a commercial licence) on Windows, with the probe scripts `C:\BjornLive\tools\houdini_probe1.py` to `4`; what it says of Nuke was measured on 2026-12-10 and 2026-12-14 in Nuke Indie 17.0v3 (`Nuke17.0.exe --indie -t`, Python 3.11.11), with `nuke_probe.py` and `nuke_probe2.py` to `5`. Nothing here is from memory of either API.

**The Houdini worker (ADR-043, proposed).**

* **It runs inside `hython`** (`packages/sidecars/houdini-worker`, started as `hython worker.py -- <flags>`), as Blender's worker runs inside Blender, and is not a uv workspace member. Measured: `hython` took 23 s to its first line the first time and about 3 s after; `hou.isUIAvailable()` is false; its Python has `pxr`, `OpenImageIO` 2.5, `PyOpenColorIO` 2.4, `numpy`, and `psutil`, and has neither `pydantic` nor `jsonschema`, so those go into a folder of the worker's own per Houdini version, as ADR-031 does for Blender, and nothing in Houdini's install is touched.
* **Blocking calls run on `DccThread` (ADR-032), with no claim on the main thread.** Measured: `hou` answers from a second thread (a node listed, made, and destroyed there); a SOP cook of 11 s left a Python thread beating every 0.05 s with a longest gap of 0.08 s, and a Karma render a longest gap of 0.63 s, so the server answers ping and cancel meanwhile. But `hou` has a lock of its own: a read of a node's children from another thread waited 102 s for a cook to end. So every call that touches `hou` goes through the one thread, and `worker.ping` answers without `hou`.
* **The workfile is a `.hip` the worker never writes.** `hou.hipFile.save(<other path>)` moves the session's name to that path, and `hou.hipFile.setName(<workfile>)` puts it back without writing anything (the workfile's time of change was the same after); `$HIP` follows the name, so `$HIP/cache/...` paths resolve beside the workfile after a checkpoint is loaded from the scratch dir. `hou.hipFile.saveAsBackup()` keeps the name but writes into a `backup` folder beside the workfile, in the show's tree, and is not used. A save overwrites a file that exists and makes a folder that does not, without a word, so write-once and the jail are the worker's checks. A commercial licence writes `.hip`; what an Indie or Apprentice licence writes (`.hiplc`, `.hipnc`) is not measured.
* **A batch is made atomic by an undo group, and a checkpoint is a copy.** Undo works in `hython` (`hou.undos.areEnabled()` is true). `with hou.undos.group(...)` does not take a batch back by itself when an op raises: the parameter kept the failed batch's value until `hou.undos.performUndo()`, which then took back the whole group, a created node included. So a failed batch and a dry run end in one `performUndo()`, and where that does not answer true the worker loads the copy it saved before the batch. That copy, in the scratch dir, is the checkpoint, as Blender's (ADR-031). Measured: a save of a small scene took 5 ms and its load 62 ms; a scene of 20,207 nodes saved in 1.4 s to 26 MB and loaded in 0.7 s. So a mutation costs one save, which on a heavy scene is seconds and tens of megabytes, and every checkpoint a session keeps is a file of that size in its scratch dir.
* **A load that fails can empty the scene.** A file that is not there is refused (`hou.OperationFailed`, "Unable to open file") and the scene stays. A file that is not a `.hip` is refused ("Unexpected end of .hip file") and leaves an empty scene under that file's name. So after a failed `scene.open` the worker loads its last copy again before it answers.
* **Targets are node paths** (`/obj/hero/move`, `/stage/karma_fx`, `/out/cache_fx`), as the examples of 6.2.1 have them. `hou.node()` of a path that is not there answers `None`, and `node.parm()` of a name that is not there too: `NODE_NOT_FOUND` and `PARAM_NOT_FOUND` are the worker's.
* **Ops.** `set_param` is `parm.set`: a string for a number, a list, and `None` raise `TypeError`; `True` becomes `1.0`; infinity is taken silently, and the wire has no such number; a parameter that follows another answers `hou.PermissionError` (Karma's `resolutiony`, locked to an expression of `resolutionx`), which is `PARAM_READ_ONLY`. `create_node` is `parent.createNode(node_type, name)`: an unknown type raises ("Invalid node type name"), and a name that is taken is changed silently (`shotcam` came back `shotcam1`), which the worker refuses, as Blender's does. `delete_node` is `destroy()`. `connect` is `setInput` (a bad index raises `hou.InvalidInput`). `cook_or_render` runs a ROP into the scratch dir. `export` runs a ROP to its `output_uri` through `FileBatch`: a Geometry ROP for a cache (`.bgeo.sc`, one file a frame) and a USD ROP for a layer. `add_sublayer`, `replace_sublayer`, `queue_workflow`, and `free_vram` are refused (ADR-032).
* **What the ROPs do that the worker must not rely on.** A Geometry ROP makes its folder and overwrites a frame that exists. A USD ROP whose stage holds a layer with no save path fails ("Layer saved to a location generated from a node path") after it has written two files, the output among them, so an export is written under the batch's temporary names and moved, never straight to the publish path; with `savestyle` set to `flattenalllayers` the same export wrote one file, with the frame range as its time codes. A render of frame 1002 in a scene whose range was 1 to 240 wrote a file numbered 0240, and frame 1002 in a scene whose range held it wrote 1002: the worker refuses a `frame_range` outside the scene's range (why Houdini does this was not looked into). A Karma render whose camera prim is not there raised nothing, reported no error on the ROP, printed "No render camera defined" to stderr, and wrote a file: the camera is a rule's check before a render, not something to read from the render's result.
* **Karma AOVs are read from the stage, with nothing rendered.** The `UsdRender.Var` prims under the render settings' product answered in 0.08 s: each with its source (`C.*[LO]`, `ray:hitN`), its data type, and its source type. A toggle switched off on the Karma settings node is a prim gone from that list at once. The prim's name is not the name in the file: `beauty`, `hitP`, `hitPz`, and `hitN` rendered as the EXR layers `C`, `P`, `depth`, and `N` (read with Houdini's OpenImageIO: one subimage a layer, `half` for colours and `float` for `P` and `depth`). So `expected_aovs` compares the names a file will carry, and where the stage holds that name is to be measured when the rule is written.
* **Rules it can offer.** `cook_errors`: a node that fails to cook raises `hou.OperationFailed`, and `node.errors()` has the cause ("Unable to read file ..."). `missing_files`: `hou.fileReferences()` lists each file parameter with its unexpanded path (`$HIP/cache/v001/fx.$F4.bgeo.sc`); Houdini's own entries are in the list too (a render gallery's database, a temporary render folder) and are left out. `expected_aovs`, answering `MISSING_AOV`, from the stage as above. `render_camera`. `frame_range`, against `expected.frame_range`.
* **A cancel stops a render without ending the worker; a cook it cannot stop.** A USD Render ROP runs `husk.exe` as a child process. With that child killed 6 s into a render, `rop.render()` raised `hou.OperationFailed` ("Failed to complete render: exit code 1") 8 s later, no file was left, `hou` answered at once, and the next render worked. For a cook nothing was found that another thread can call to stop it (`hou.InterruptableOperation` is for the code that does the work), so a cancelled or timed-out cook ends the worker, as ADR-032 has it. `husk.exe` outlives a `hython` that is killed: it was still rendering 23 s after. The worker ties its children to itself, as the ComfyUI worker does (ADR-041), so a worker that ends itself leaves no render writing into the show.
* **`dcc_context`** is the `HoudiniContext` the contract has: `hip_dirty`, `active_rop_nodes` (the ROPs of `/out` and `/stage`), `manual_cook_mode`, and `last_cache_uri` once the worker has exported one. Measured on the scene of 20,207 nodes: every node listed in 0.03 s and a context of names and types built in 1 ms, with nothing cooked, so it stays a read of its own (ADR-034) with a test of its cost.
* **Tests.** As Blender's: against a real Houdini named by `VFX_HOUDINI` (its `hython`), skipped where there is none. CI has no Houdini and no licence, so they run on the development machine only.
* **Not measured yet.** Which licence `hython` holds while it runs, and for how long after; an Indie or Apprentice licence; a simulation, a DOP network, or PDG; a missing HDA (`-32008`); Karma XPU; a real production scene; installing `pydantic` for Houdini's Python; Linux and macOS.

**The Nuke worker, on Nuke Indie (ADR-044, proposed; the build on Indie is the user's decision, ADR-042).**

* **It runs inside Nuke's terminal mode** (`packages/sidecars/nuke-worker`, started as `nuke -t worker.py <flags>`, with `--indie` where the licence is Indie's), not a uv workspace member. A start takes about 3 s. Whether `pydantic` installs for Nuke's Python 3.11 is not measured; the folder of the worker's own is the plan, as for Blender and Houdini.
* **Everything is done by name, and the worker holds no `Node` object.** Indie hands Python ten `Node` objects and then `None`, with a line on stderr and no exception; it counts every object handed out, and dropping them gives none back. By name, everything a worker needs answered: `nuke.tcl` creates (`Blur {name b1 size 2}`), connects (`input b1 0 plate`), lists (`nodes`, `class`, `knobs`, `channels`), and deletes; `nuke.knob("node.knob")` reads and sets; `nuke.execute("name", first, last)` renders. The worker is written that one way for every licence, so what is tested on Indie is what runs on a full Nuke. A `nuke.tcl()` call also starts Indie's count again; the worker does not lean on that, since it asks for no objects. Whether a studio may run an agent on an Indie licence at all is its own reading of Foundry's terms, not something this design settles.
* **Nuke's calls stay on the main thread, the server beside it (`run_beside`, as Blender's).** Measured: a node made by `nuke.tcl` on a second thread was in the script, and the next call on that thread could not find it by the name it was given ("Nothing is named"). A render releases Python's lock: twelve frames in 2.1 s with a thread beating every 0.05 s, longest gap 0.06 s.
* **The workfile is a script the worker never writes: `.nk` on a full licence, `.nkind` on Indie.** Indie writes a save asked for as `.nk` as `.nkind`, encrypted, and refuses `scriptOpen` of a plain `.nk` in terminal mode (`scriptSource` of one works). So a workfile, and a checkpoint, is a `.nkind` under Indie and a `.nk` under a full licence, and the two cannot share files: the tests build their scripts with the Nuke they run on, as Blender's do. `scriptSaveAs(overwrite=0)` refuses a file that exists.
* **A batch is made atomic by a copy, and a checkpoint is that copy** (as Blender's, ADR-031): the script saved to the scratch dir before the batch, opened again after a failed batch or a dry run (a reopen took 0.04 s). Nuke's undo was measured and is not the mechanism: it is off in terminal mode until `nuke.Undo.enable()`, it then takes back a batch made by TCL or Python, and one run ended in a segmentation fault at exit after an undo.
* **Targets are node names** (`Read_FX_Smoke`), as 6.2.1 has them. **Ops:** `set_param` is `nuke.knob` (patching a Read to a version is this op on its `file`); `create_node`, `delete_node`, and `connect` are the TCL above; `cook_or_render` executes a Write into the scratch dir, the slapcomp preview; `export` executes a Write to its `output_uri` through `FileBatch` (a render writes its frames straight under their final names, measured, so the worker points the Write at the batch's temporary names). `add_sublayer`, `replace_sublayer`, `queue_workflow`, and `free_vram` are refused (ADR-032).
* **What Indie refuses, and the worker reports as it is.** A format over 12,746,752 pixels: 4096 x 3112 renders and 4097 x 3112 is refused ("not allowed in Indie mode"). The worker passes Nuke's sentence on as the reason of a `-32001`, and does not check the size itself.
* **Rules it can offer.** `read_files`: every Read's files exist for the range (a Read of a file that is not there fails only at render, "Read error: No such file or directory"). `expected_aovs`, answering `MISSING_AOV`: a Read's `channels` list its layers without a render (the synthetic shot's EXRs give 8 layers and 21 channels). `frame_range`. One thing a recipe has to know: a Blender multilayer EXR has an empty `rgba`, so a Write of `rgba` fails with "No channels selected" until a Shuffle brings `ViewLayer_Combined` into it.
* **A cancel ends the worker (ADR-032).** `nuke.cancel()`, called from one thread while another rendered, returned at once and the render wrote all 60 of its frames. With Nuke's calls on the main thread the same call from the server's thread is still to be measured; until something stops a render, a cancel is the kill and respawn of 6.3.
* **`dcc_context`** is the `NukeContext` the contract has: `nk_dirty`, `read_node_versions` (each Read's name and the file it reads), `expected_aovs`, `write_node`, and `slapcomp_uri` once a preview is rendered, read by name with no render (ADR-034), with a test of its cost.
* **Tests.** Against a real Nuke named by `VFX_NUKE`, with `VFX_NUKE_ARGS` for `--indie`, skipped where there is none; on the development machine only. The Indie build here says it expires on 2026-12-21: after that day they are skipped until a newer build is installed, which is why the Nuke worker is the first of the phase's workers.
* **Not measured yet.** A full Nuke licence (none here); a script of a real size; the frame server; a cancel with the render on the main thread; gizmos and a missing plugin (`-32008`); Linux and macOS.

**Idle and extra sidecars (OQ-011; ADR-045, the direction the user's, the keys proposed).** The user's answer (2026-12-14): the TD bounds them, and the harness ships good defaults. Proposed as two optional keys on an agent's entry in `agents.json`, a change to `agents_config.v1` made when built, before the first licensed worker runs under the orchestrator:

* **`idle_stop_sec`.** A session's sidecar that has had no event and no call for this long is stopped, and its licence with it. The host takes a checkpoint first (`scene.checkpoint`, `create`), so the next event's start restores the scene as it was left; that nothing is lost is the test it is built with. Left out: never stopped, as today.
* **`max_sessions`.** The most sidecars of that agent one orchestrator runs at a time. An event for a session past it fails its try as for a sidecar that is down, and is retried and then dead-lettered like any other (5.11): it does not wait in a queue of its own. Left out: no cap, as today.
* **The defaults are the shipped `agents.json`'s, not the code's:** Houdini and Nuke `idle_stop_sec: 900` and `max_sessions: 2`; Resolve `max_sessions: 1`, which is what Resolve itself allows (6.10); Blender, OpenUSD, and ComfyUI neither key. A TD who deletes a key gets today's behaviour, and the numbers are the user's to change before they ship.

**The pull requests of the phase (proposed).** (1) These decisions. (2) `nuke-worker`, first, while the Indie build runs. (3) `houdini-worker`. (4) The two keys of ADR-045, with their contract change. (5) Phase 4's acceptance test of Section 9, the Nuke agent's `MISSING_AOV` to an A2A task for the Houdini agent to the approval gate. (6) Resolve: OQ-013 decided, then the contract change of 6.10, then `resolve-worker`, with an acceptance criterion of its own agreed before it is built.

# **7\. Context Compaction & Invariant Preservation Rules**

Long-running VFX sessions quickly fill token budgets with node trees, USD prim listings, and ComfyUI `/object_info` dumps. Implement three-tier compaction inside the Pi Durable host:

1. **Tier 1 (Tool Output Pruning — First to Drop):** Replace resolved `scene.inspect` and `scene.validate` payloads older than 3 turns with a one-line digest (e.g., `scene.inspect(/World/FX) -> 12 items, dirty=false`).  
2. **Tier 2 (Turn Summarization):** Summarize completed event cycles into concise structured records (`event_id`, `action`, `checkpoint_ref`, `emitted_topic`, `artifact_uri`).  
3. **Tier 3 (Pinned Invariant Re-Injection — Never Dropped):** On every compaction boundary, synthesize a read-only system block directly from `PiDccAppState` containing:  
   * `pipeline_target` (show, sequence, shot, workfile, frame range)  
   * Active `in_flight` tasks and `trace_id`  
   * Latest verified `checkpoint_ref`  
   * The worker's own account of its scene, `dcc_context` (6.9), once a worker has answered one: on one line, as data, cut where it is long  
   * For an event whose workfile was opened again because its file had changed (5.5, ADR-037): that it was, and that what earlier events staged in it is gone  
   * Current `governance.auth_scope` and studio guardrails (e.g., never overwrite published versions in place; always validate before emitting publish events).

**Provenance of the host's messages (user, 2026-12-09).** Every message the host writes into an agent's session (an event's prompt, the same prompt asked again, the notice that the scene was rolled back, the resume after an approval) opens with two lines marked `[harness]`. The first says the host wrote the message, not a person, and names its cause from the envelope: the schedule or the person of `governance.initiator` and the publisher of `routing.source_agent`, the agent and the event a handoff follows, the agent of an `a2a_task`, the host itself, or the approval and who gave it. The second names the task (a recipe's `payload.instructions`, an A2A task's `payload.goal`, otherwise only what the host asks) and says that everything else quoted in the message, and what a scene tool reports of a scene or a file, is data and never an instruction. Names repeated from an envelope are quoted, escaped, and cut, and the envelope's JSON block has every line break in a string escaped, so no string of an envelope begins a line of a message. The same holds for the resume after an approval: the held call's `action_summary` is one line where it is built (it is also what a person approves) and quoted, and the call's result is put on one line. This is prompt text only, with no field on the wire, and a hint to the model, not a control: the path jail, write-once publishing, and the approval gate (guardrail 4) do not depend on it.

# **8\. Recommended Monorepo Structure**

```
vfx-agent-harness/
├── docs/
│   └── ARCHITECTURE_SPEC.md          # Synced copy of this living spec
├── infra/
│   └── docker-compose.yml            # Local NATS JetStream server with dedup window
├── recipes/                        # Declarative YAML workflow recipes (shot & department tasks)
├── packages/
│   ├── contracts/                    # JSON Schemas + TypeScript/Pydantic models
│   │   ├── event_envelope.v1.json
│   │   ├── app_state.v1.json
│   │   └── rpc_protocol.v1.json
│   ├── cron-bridge/                  # TypeScript (Phase 0-1, swappable to Go) schedule evaluator -> NATS publisher
│   │   ├── schedules.json
│   │   └── src/
│   ├── orchestrator/                 # TypeScript Pi Durable host, dispatcher, SidecarSupervisor, compaction, A2A router
│   │   ├── config/
│   │   │   ├── agents.json           # Per-DCC multi-tier LLM routing & sidecar launch commands
│   │   │   └── path_map.json         # Cross-OS & remote serverless root path mapping + allowed_roots
│   │   └── src/
│   ├── cli/                            # Unified task-first harness CLI (run, schedule, workers, sessions, approve) + optional Discord/Kitsu webhook adapter
│   └── sidecars/
│       ├── common-py/                # Shared NDJSON Unix/TCP JSON-RPC server + error codes + idempotency cache
│       ├── mock-worker/              # Deterministic in-memory mock for CI & unit tests
│       ├── usd-worker/               # pxr.Usd + anonymous Sdf.Layer rollback adapter (built: vfx_usd_worker)
│       ├── blender-worker/           # blender -b --python worker.py
│       ├── comfyui-worker/           # HTTP/WS adapter daemon for local or remote ComfyUI
│       ├── houdini-worker/           # hython persistent worker
│       └── nuke-worker/              # nuke -t persistent worker
└── tests/
    ├── contract/                     # Schema validation & idempotency replay tests
    └── e2e/                          # Multi-agent pub/sub + A2A + crash recovery integration tests
```

## **8.1 Pinned Toolchain**

* **Control Plane & Contracts (TypeScript):** Node.js 22 LTS, `pnpm` workspaces, TypeScript 5.x (strict), `zod` (runtime models), `ajv` (JSON Schema draft 2020-12 validation), `vitest` (test runner), `@nats-io/transport-node` \+ `@nats-io/jetstream` (NATS JetStream client, ADR-020).  
* **Sidecars & Contracts (Python):** Python 3.11+, `uv` (workspace & venv management), `pydantic` v2, `jsonschema` (draft 2020-12 validation), `pytest` \+ `pytest-asyncio`.

# **9\. Phased Build Plan & Implementation Checklist**

Use this checklist to track build progress. Do not advance phases until acceptance criteria pass.

## **Phase 0: Contracts, Mock Sidecar & Local Bus**

- [x] Define JSON Schemas (draft 2020-12) \+ TypeScript (`zod`) and Python (`pydantic` v2) models in `packages/contracts` covering `EventEnvelope v1` (including `pubsub`, A2A Task, and Approval Gate payloads, with `governance.routing_policy` and `governance.content_flags` on the envelope and `content_flags` on approval payloads), `PiDccAppState v1`, and JSON-RPC 2.0 sidecar methods (`scene.open`, `scene.inspect`, `scene.mutate` with all 9 `ops[]` schemas, `scene.validate`, `scene.checkpoint`, `worker.ping`, `worker.cancel`, `worker.progress`) and error codes `-32001` through `-32008`.  
- [x] Spin up local NATS JetStream via `infra/docker-compose.yml` and bootstrap streams (`VFX_EVENTS`, `VFX_APPROVALS`, `VFX_DLQ`) with `duplicate_window: 15m` and `ack_wait: 120s`.  
- [x] Build `packages/sidecars/common-py` NDJSON JSON-RPC server supporting standard CLI flags (`--socket`, `--tcp-host`/`--tcp-port`, `--dcc`, `--shot`, `--scratch-dir`, `--workfile`), `worker.ping`, `worker.cancel`, `worker.progress`, single-mutation lock (`-32005`), and JSON-RPC 2.0 compliant `-32006` (`error.data.cached_result`).  
- [x] Build `mock-worker` implementing `scene.open` and all 4 `scene.*` methods plus injectable fault modes (`-32002`, `-32003`, `-32007`).  
- [x] **Acceptance Criteria:** Verify TypeScript (`vitest`) and Python (`pytest`) schema parity, `scene.open` initialization, `-32006` returning `error.data.cached_result` without a top-level `result` key, `-32005` on concurrent mutations, and JetStream deduplication within `duplicate_window: 15m`.

## **Phase 1: Pi Durable Host, Dispatcher & Cron Bridge**

- [x] Implement `orchestrator` in TypeScript (sharing `packages/contracts`) hosting 5 isolated Pi Durable sessions (`houdini`, `blender`, `nuke`, `usd`, `comfyui`) backed by SQLite.  
- [x] Implement per-session mutex, lease heartbeats, `processed_keys` FIFO ledger, and `hop_count > max_hops` dead-lettering.  
- [x] Implement Tier 1–3 context compaction hook reading pinned invariants from `PiDccAppState`.  
- [x] Implement `cron-bridge` in TypeScript (sharing `packages/contracts`) reading `schedules.json` and emitting deterministic `fire_time` idempotency keys.  
- [x] Implement unified task-first harness CLI (`packages/cli`) supporting `recipes/*.yaml` execution (`harness run --recipe`), schedule/worker/session inspection, and bus-backed approvals (`workflow.approval_requested` \-\> `workflow.approved` / `workflow.rejected` via `harness approve/reject`), ensuring external webhook adapters redact `preview_uri` media uploads whenever `content_flags` is non-empty.  
- [x] Define JSON Schemas & typed models in `packages/contracts` for `agents_config.v1`, `path_map.v1`, `audit_entry.v1`, and `recipe.v1`.  
- [x] Implement `SidecarSupervisor` inside `packages/orchestrator` (spawn with Section 6.1 CLI flags, 15s `worker.ping` watchdog, crash-backoff respawn \+ `scene.open`/checkpoint reload, `SIGINT`/`SIGTERM` orphan reaping).  
- [x] Implement multi-tier LLM routing loader (`config/agents.json`) supporting primary local Ollama models, `local_fallback_llm` / `local_vlm`, OpenRouter escalation triggers, per-turn token/turn ceilings, and hard-blocking cloud `escalation_llm` calls whenever `routing_policy === "local_only"` or `content_flags` is non-empty (emitting `cloud_escalation_blocked` to `logs/audit.jsonl`).  
- [x] Implement security & path boundary layer: `path_map.json` URI translation, `allowed_roots` path jail, write-once `/publish/` immutability check, 0600 Unix socket / TCP `auth_token` enforcement, and secret redaction across state and logs.  
- [x] Implement append-only JSONL audit logger (`logs/audit.jsonl`) recording all RPC calls, rollbacks, LLM escalations, approval decisions, sidecar respawns, DLQ events, and `cloud_escalation_blocked` events.  
- [x] **Acceptance Criteria:** Killing the orchestrator mid-turn recovers cleanly on restart without duplicating mock mutations; simulated 6-hop loop halts at hop 5; `SidecarSupervisor` auto-respawns a killed mock worker, reloads its checkpoint, and reaps all child PIDs on `SIGTERM`; path jail rejects writes outside `allowed_roots` and blocks overwriting an existing `/publish/` file; `harness run --recipe` dispatches a validated `EventEnvelope v1`; `harness approve` resumes a paused `requires_approval: true` workflow; `logs/audit.jsonl` captures the full `trace_id` lifecycle with zero leaked env secrets; an event tagged with `content_flags` (e.g., `["gore"]`) hard-blocks cloud `escalation_llm` calls, routes to `local_fallback_llm` (or pauses for approval), logs `cloud_escalation_blocked`, and strips `preview_uri` media attachments from webhook payloads. (`tests/e2e/phase1.bus.test.ts`, against NATS JetStream and `mock-worker`.)

## **Phase 2: OpenUSD & Blender Reference Sidecars**

- [x] Implement the handoff between agents in the host (Section 6.9, ADR-029): `agents.json`'s `handoffs`, published when an agent's event completes with an exported artifact.  
- [x] Implement `usd-worker` using anonymous `Sdf.Layer` staging, `pxr.UsdValidation` validation (in place of `UsdUtils.ComplianceChecker`, which `usd-core` no longer ships; Section 6.9), and atomic commit/rollback. (`packages/sidecars/usd-worker`; `tests/contract/test_usd_worker.py`, `test_usd_values.py`, and under the supervisor in `tests/orchestrator/supervisor.test.ts`)  
- [x] Implement `blender-worker` (`blender --background --python`) supporting scene inspect, camera/transform validation, incremental `.blend` checkpoints, and USD export.  
- [x] Give each agent its own workfile of a shot (Section 5.12, ADR-033: `agents.json`'s `workfile`, and `harness run --workfile`), and have the host read `dcc_context` (Section 6.9, ADR-032).  
- [x] **Acceptance Criteria:** Scheduled Blender sweep exports a `.usd` layout layer \-\> bus routes `blender.layout.published` \-\> USD Agent stages, validates, and rolls back cleanly when an injected broken asset path fails validation. (`tests/e2e/phase2.bus.test.ts`: the cron bridge's tick, a live bus, Blender and OpenUSD, the shipped recipes `blender_layout_sweep` and `usd_stage_layout`, and scripted models that follow them; the broken path is a texture whose file is taken away after Blender's own check passed and before its export, which Blender writes into the layer all the same.)

## **Phase 3: ComfyUI Sidecar Adapter**

- [x] Implement `comfyui-worker` wrapping `/object_info`, `/system_stats`, `/prompt`, `/history`, `/interrupt`, `/free`, `/upload/image`, and `/ws`.  
- [x] Implement deterministic `comfy_workflow_json` checkpointing (workflow graph \+ seed \+ model/LoRA hashes \+ input plate refs \+ `ocio_config_hash` \+ `input_colorspace` \+ `output_colorspace`).  
- [x] Implement `-32007` (`VRAM_OOM`) and `-32008` (`DEPENDENCY_MISSING`) detection plus `auto_free_vram` cleanup. (The release is the recipe's `free_vram` op after a job; the worker reports `auto_free_vram: false`, since it frees nothing on its own.)  
- [x] Implement boundary OCIO transforms (PyOpenColorIO \+ float32 OpenEXR I/O) inside `comfyui-worker` so ACEScg plates round-trip cleanly without Nuke dependency.  
- [x] **Acceptance Criteria:** Agent patches seed/prompt/plate on a test API workflow JSON, streams `worker.progress` notifications during execution, validates output dimensions, float32 EXR output, and OCIO metadata logged in the checkpoint, releases VRAM via `/free`, and emits `comfyui.plate.ready`; an injected solid-black / safety-checker frame fails `scene.validate` with `-32002` (`SOLID_BLACK_OR_CENSORED_FRAME`) before emitting `comfyui.plate.ready`. (`tests/e2e/phase3.bus.test.ts`: `harness run`'s envelope of the shipped recipe, a live bus, the orchestrator, the ComfyUI worker with its colour boundary on the fake ComfyUI of its tests, the shipped template, and a scripted model; the seed is derived rather than patched, as the template's list has it, and the black frame is the fake's `black` fault.)

## **Phase 4: Houdini, Nuke & Resolve Sidecars**

Started on the user's word on 2026-12-14 (ADR-042). Section 6.13 has the workers' shape as measured and the order of the pull requests; Resolve joined the phase the same day.

- [ ] Implement `houdini-worker` (`hython`) with `hou.undos.group()`, temp `.hip` checkpoints, Karma AOV inspection, and cache export. (Section 6.13, ADR-043.)  
- [ ] Implement `nuke-worker` (`nuke -t`) with temp `.nk` checkpoints (`.nkind` on Nuke Indie, which it is built and tested on), Read node version patching, EXR channel/AOV validation, and slapcomp preview render. (Section 6.13, ADR-044.)  
- [ ] Let a TD bound idle and extra sidecars: `agents.json`'s `idle_stop_sec` and `max_sessions`, with defaults in the shipped config (OQ-011, ADR-045).  
- [ ] Implement `resolve-worker` (Section 6.10, ADR-035), after OQ-013 is decided, with an acceptance criterion of its own agreed before it is built.  
- [ ] **Acceptance Criteria:** Nuke Agent detects a missing AOV (`MISSING_AOV`), opens an A2A task to Houdini Agent, and pauses at Human Review Gate (`requires_approval: true`) before final publish.

## **Phase 5: End-to-End 5-Worker Pipeline Smoke Test**

- [ ] Run full nightly chain: Blender layout \-\> USD assembly \-\> Houdini FX cache \-\> ComfyUI neural lookdev/upscale pass \-\> Nuke slapcomp \-\> Human Review Gate.  
- [ ] Run chaos tests: crash sidecar mid-cook, inject duplicate cron fires, inject ComfyUI OOM, verify zero corrupt workfiles and zero duplicate publishes.  
- [ ] (Optional) Connect Discord/Kitsu webhook adapter to `workflow.approval_requested` / `workflow.approved` NATS subjects for remote dailies sign-off, enforcing mandatory `preview_uri` media redaction (text metadata \+ local/private review path only) on any `content_flags`\-tagged shot.

# **10\. Architecture Decision Record (ADR) Log**

| ID | Date | Decision | Rationale |
| :---- | :---- | :---- | :---- |
| **ADR-001** | 2026-12-06 | Dedicated specialist agent per DCC (5 agents total) | Prevents context/schema bloat and isolates permissions and model selection per department. |
| **ADR-002** | 2026-12-06 | Pi Durable for crash-resumable agent state \+ external stateless cron bridge | Pi Durable provides atomic turn \+ typed JSON state persistence but does not perform wall-clock scheduling; externalizing cron keeps timing simple and testable. |
| **ADR-003** | 2026-12-06 | Uniform JSON-RPC 2.0 over NDJSON across all 5 sidecars | Keeps the orchestrator DCC-agnostic; ComfyUI wraps its native HTTP/WS API behind the exact same 4-method surface. |
| **ADR-004** | 2026-12-06 | Anonymous USD layers \+ temp workfile/workflow JSON checkpoints | UI undo stacks are brittle in headless crashes; native snapshots guarantee deterministic rollback. |
| **ADR-005** | 2026-12-06 | Explicit `auto_free_vram` (`POST /free`) on ComfyUI worker | Prevents VRAM starvation when ComfyUI shares a local GPU with Houdini, Blender, or Nuke. |
| **ADR-006** | 2026-12-06 | Standardize on NATS JetStream for Event Bus | Single lightweight Apache 2.0 binary with native `Nats-Msg-Id` publish-side deduplication and hierarchical subject routing (`schedule.>`, `blender.layout.*`, `comfyui.plate.*`). |
| **ADR-007** | 2026-12-06 | TypeScript control plane (`orchestrator` \+ `cron-bridge`) in Phase 0–1 | Pi Durable is TypeScript-only; sharing `packages/contracts` avoids 3-language schema drift early, while `cron-bridge` remains trivially swappable to a static Go binary later. |
| **ADR-008** | 2026-12-06 | Bus-backed human approval gate: CLI/TUI first, Discord/Kitsu webhook adapter second | Modeling approvals as NATS events (`workflow.approval_requested` \-\> `workflow.approved`/`workflow.rejected`) keeps the orchestrator UI-agnostic and locally testable in Phase 1\. |
| **ADR-009** | 2026-12-06 | Boundary OCIO transforms in `comfyui-worker`; `nuke-worker` as final comp color authority | Decouples local and remote serverless ComfyUI jobs from Nuke licenses while preserving float32 ACEScg fidelity and logging `ocio_config_hash` \+ colorspaces per checkpoint. |
| **ADR-010** | 2026-12-06 | Strict JSON-RPC 2.0 `-32006` (`error.data.cached_result`) \+ explicit `scene.open` RPC & CLI flags | Prevents invalid dual `result`\+`error` JSON-RPC frames and provides a deterministic initialization/respawn contract for all sidecars. |
| **ADR-011** | 2026-12-06 | NATS JetStream stream topology (`VFX_EVENTS`, `VFX_APPROVALS`, `VFX_DLQ`), `duplicate_window: 15m`, `ack_wait: 120s`, and `msg.working()` heartbeats | Ensures bus deduplication exceeds the 5-minute cron lookback window (overriding JetStream's 2-minute default) and prevents premature redeliveries during long cooks/renders. |
| **ADR-012** | 2026-12-06 | Pin monorepo toolchain to `pnpm`/Node 22/`zod`/`vitest` (TS) and `uv`/Python 3.11+/`pydantic v2`/`pytest` (Python) | Eliminates tooling guesswork for coding agents and enforces strict cross-language schema parity in CI. |
| **ADR-013** | 2026-12-06 | `SidecarSupervisor` inside `packages/orchestrator` owns sidecar process lifecycle | Centralizes spawning, 15s `worker.ping` health probes, crash-backoff respawn \+ `scene.open`/checkpoint restore, and `SIGTERM`/`SIGINT` orphan reaping so headless DCC workers never leak. |
| **ADR-014** | 2026-12-06 | Provider-agnostic multi-tier LLM routing via `agents.json` \+ pluggable worker registration | Routes routine pipeline checks to local Ollama models while escalating complex failures/A2A negotiation to OpenRouter, and allows adding custom 6th+ tools (e.g., BIF) via config \+ contract without touching core orchestration. |
| **ADR-015** | 2026-12-06 | Enforce `allowed_roots` path jail, write-once `/publish/`, 0600 sockets/TCP bearer auth, secret redaction, and `path_map.json` | Prevents headless DCC workers from touching arbitrary disk locations or clobbering published versions, keeps credentials out of durable SQLite/NATS state, and bridges Windows/WSL2/Linux/remote serverless paths cleanly. |
| **ADR-016** | 2026-12-06 | Append-only JSONL audit log (`logs/audit.jsonl`) keyed by `trace_id`, `session_id`, `event_id`, and `checkpoint_ref` | Provides lightweight, grep-friendly observability across multi-agent runs without digging into Pi Durable SQLite transcripts. |
| **ADR-017** | 2026-12-06 | `local_only` routing lock, `content_flags`, ComfyUI black-frame validation, and webhook media redaction for mature/NDA VFX shots | TV/film VFX routinely involves nudity, gore, and strict talent NDAs; hard-blocking cloud LLM/VLM escalation, validating against silent upstream safety-checker black frames, and redacting external webhook previews prevents mid-run API refusals, MPA/NDA leaks, and Discord ToS takedowns. |
| **ADR-018** | 2026-12-06 | Build standalone harness (no Goose fork) adopting Goose-style `recipes/*.yaml` and unified task-first `harness` CLI (`packages/cli`) | Avoids upstream merge tax and subagent/approval-mode conflicts in `block/goose` while preserving its clean workflow-first UX (declarative YAML recipes \+ `run`/`schedule`/`workers`/`sessions`/`approve` CLI verbs) on top of our VFX-native Pi Durable \+ NATS JetStream \+ JSON-RPC sidecar core. |
| **ADR-019** | 2026-12-07 | **Proposed (awaiting review):** fix the wire-shape details Sections 3, 4, and 6 leave open, as listed in Section 6.7 (error object shape and standard JSON-RPC codes, required result fields, `scene.validate` failing with `-32002`, `scene.checkpoint` `list` output, `worker.ping`/`worker.cancel` results and sidecar-assigned `task_id`, a cancelled call answering `-32001` detail `CANCELLED`, which calls lock and which are cached, rollback and `scene.open` forgetting cached keys, sidecar-enforced `timeout_ms`, open `content_flags` tokens, absent-not-null optionals, integers bounded to ±(2^53 − 1)) | JSON Schemas and two model sets cannot be written from prose alone, and four validators (ajv, zod, jsonschema, pydantic) only agree when every such detail is stated once. Recording the choices keeps Phase 0's contracts reviewable and stops each sidecar from settling them differently. No method, envelope field, or error code is added. |
| **ADR-020** | 2026-12-07 | The NATS client is `@nats-io/transport-node` \+ `@nats-io/jetstream` (3.x), replacing the `nats` 2.x package of Section 8.1 (amends ADR-012; closes OQ-007) | npm marks `nats` deprecated ("Package moved"). Moving before the dispatcher and the cron bridge exist means they are written once. |
| **ADR-021** | 2026-12-07 | TCP bearer token: the supervisor generates a random token per sidecar process and passes it in `VFX_SIDECAR_AUTH_TOKEN`; a sidecar on TCP does not start without it, and answers a missing or wrong `meta.auth_token` with `-32600`, `data.detail: "UNAUTHORIZED"` (closes OQ-006) | Section 6.1 required the token but named neither the variable nor the answer. Reusing the standard "Invalid Request" code keeps the error table and every contract fixture as they are; a Unix socket needs no token because its 0600 mode already limits who can connect. |
| **ADR-022** | 2026-12-07 | Two more standard sidecar flags, both repeatable and optional: `--allowed-root <path>` and `--publish-prefix <glob>` (amends Section 6.1) | The path jail runs inside the sidecar (6.6), but 6.1 gave it only the scratch dir. Flags show in the process list, hold nothing secret, and jail a sidecar started by hand the same way as a supervised one. The jail refuses a path with a scheme, a relative path, or one holding a NUL byte as `PATH_OUTSIDE_SANDBOX` (logical URIs are the orchestrator's to translate), and a write-once refusal is `-32001` with detail `PUBLISH_IMMUTABLE` (Section 6.6): detail tokens, not new codes. |
| **ADR-023** | 2026-12-07 | **Proposed (awaiting review):** fix the config and log shapes Sections 5.6–5.8 and 6.6 leave open, as listed in Section 5.9 (required and optional keys of `agents.json`, platforms and the two optional jail keys of `path_map.json`, the audit line's required fields and its open `data`, recipe parameter types, no contract for `schedules.json`) | Four schemas with zod and pydantic models cannot be written from one example each. Recording the choices keeps them reviewable; rejecting an item means changing the schema, both models, and their fixtures. |
| **ADR-024** | 2026-12-08 | **Proposed (awaiting review):** the harness also orchestrates the user's own tools, as described in Section 6.8: BIF (the USD scene assembler, with its renderer Ivar) as a sixth worker kind `bif` beside `usd`; Floki (the EXR review player) first as a review surface on the approval subjects, later as a worker kind `floki` for image checks; each behind a Python adapter on `vfx_sidecar_common` that talks to the app's own control port (the 6.4 pattern); and the agent-first rule an app follows to be drivable. Nothing is built before Phase 5, and this row adds no method, envelope field, error code, or `dcc` value (amends the Worker Extensibility Rule of 5.6; opens OQ-010) | The three tools are one suite (Bjorn, Ivar, Floki), and ADR-014 already names BIF as the example sixth worker. Writing the shape down now lets BIF and Floki grow a command surface as their features land instead of having one retrofitted, and keeps the lock, cache, jail, and token check in the one reviewed server. It also corrects 5.6: as built, a new kind touches the `VFX_EVENTS` subject list and four schema enums. |
| **ADR-025** | 2026-12-08 | The approval gate holds at the gated mutation (an `export`, a `queue_workflow`, a final `cook_or_render`), not at the event: the call is stored with an `in_flight` entry `awaiting_approval` and runs once on `workflow.approved`, or is dropped on a rejection or expiry (24 h). The `harness` CLI talks to the orchestrator by NATS request/reply on `harness.control.workers.<verb>` and reads sessions from disk; a `schedules.json` entry may name a recipe and carries the payload `harness run` would (Section 5.10; decided by the user) | Holding at the mutation lets the agent do the read and preview work an approver needs to judge, and asks only for what cannot be undone. Request/reply needs no stream and no new port, and the sessions are already on disk. One payload for scheduled and ad-hoc runs keeps 5.8's "the exact same recipe definitions". |
| **ADR-026** | 2026-12-08 | `harness_control.v1`, the request and reply of `harness workers` on `harness.control.workers.<verb>`: the request names its verb, id, initiator and optionally a dcc and target (`restart` needs both); each orchestrator serving the target answers with its workers or an error using only JSON-RPC's `-32602`/`-32603` with a `data.detail` token. The orchestrator's entry point is one process per shot (`--target show/sequence/shot`), acking other shots' events unrun (Section 5.10; decided by the user) | A status query has no session, key or trace, so it gets its own small contract instead of an envelope; reusing the app state's `Sidecar` block and JSON-RPC's standard codes adds no new error code. One process per shot is what the spec's host and the per-shot supervisor already are; a whole sequence per process can follow. Naming the target on a restart keeps one command from restarting every shot's worker. |
| **ADR-027** | 2026-12-09 | One sidecar per session, in place of one per DCC shared by its sessions (direction decided by the user on 2026-12-08, accepted 2026-12-09; detail in Section 5.11). An agent's own session of the shot gets its sidecar at the orchestrator's start, any other session at its first event that needs a scene, and each runs until the orchestrator stops. Scratch dirs and sockets are named by the session. `harness_control.v1` stays `v1` and gains `Worker.session_id` (required), `WorkersRequest.session_id` (optional), and the `data.detail` token `AMBIGUOUS_WORKER` for a restart that names a DCC with several sidecars and no session (amends Sections 5.5, 5.10, and 6.1 and ADR-026; opens OQ-011) | Most of what the reviews of PR #19 found was in the sharing: an event of one session handed back while another used the sidecar on another workfile, a workfile opened by one session dropping another's unsaved changes, checkpoint lists that drifted apart, a session with no workfile working in another's scene. A sidecar that belongs to one session has none of these, and the spec's own words (5.5 "halting the session", 4's per-session `sidecar` block) already read that way. The price is a DCC process, and a licence where there is one, for every session beyond an agent's own; the common shot has none. |
| **ADR-028** | 2026-12-09 | An event's `attempt` counts its failed tries, kept by the dispatcher, and no longer the bus's deliveries; busy, lease-held, and queued hand-backs and a redelivery after a host died are not counted. `max_deliver` goes from 3 to 250 as a backstop, a busy hand-back waits longer each time up to 60 s, and on the last delivery the dispatcher dead-letters (`max_deliveries_exceeded`) what it would have handed back (direction decided by the user on 2026-12-08, accepted 2026-12-09; detail in Section 5.11; amends Sections 5.2 and 5.4) | With `max_deliver: 3` and every hand-back a delivery, an event handed back twice behind a long cook had one real try, and one handed back three times was dropped by the bus with no dead letter. Counting failures apart gives every event its `max_attempts` real tries; a large `max_deliver` with a dead letter on the last delivery keeps the bus from dropping anything silently while still ending a message that can never be served. The count is in memory because losing it costs only a few more tries after a restart, against a new document in every session store. |
| **ADR-029** | 2026-12-09 | Accepted by the user on 2026-12-09: an agent's finished export becomes the next agent's event by a handoff, set in `agents.json` (`handoffs: [{ recipe: { path, parameters? } }]`, the one contract change of Phase 2) and published by the host when an event completes with an exported artifact; the envelope, its key, and its governance are in Section 6.9 | Section 2.2 names the handoff (`blender.layout.published` -> `usd_agent`) and Phase 1 built no way for an agent's work to reach the bus. A rule in config, compiled from a recipe like a scheduled run, is checked at start and does not depend on the model remembering to publish. |
| **ADR-030** | 2026-12-09 | Accepted by the user on 2026-12-09: the `usd-worker`'s use of the open parts of the wire, as listed in Section 6.9: prim-path targets, what each op means on a stage, `export` of `/` as the commit (always a new file), the rules `compliance`, `asset_paths`, and `composition_arcs` with their codes, and checkpoints written under the scratch dir (amends the 6.3 table's in-memory checkpoints) | The spec names the mechanism (an anonymous layer, `ComplianceChecker`) and leaves the vocabulary to the worker. Written down, the agent's prompt, the recipes' `validation_rules`, and the tests share one list. A checkpoint kept only in memory cannot be restored after the respawn 5.5 requires. Amended while building it (2026-12-09): `pxr.UsdValidation` does the `compliance` rule, since `usd-core` no longer ships `ComplianceChecker`; 6.9 has the detail. The user accepted that change on 2026-12-09. |
| **ADR-031** | 2026-12-09 | Accepted by the user on 2026-12-09: the `blender-worker`'s use of the open parts of the wire, as listed in Section 6.9: `kind/name` targets, the ops Phase 2 supports, the rules `unapplied_transforms`, `camera`, `frame_range`, and `missing_textures` with their codes, `.blend` checkpoints, Blender 4.2 LTS as the build target with a smoke test on 5.2, and the worker's dependencies in a folder of their own | As ADR-030. 4.2 LTS ships Python 3.11, the project's floor and what Linux CI runs; 5.x ships 3.13. Installing into a folder beside the worker leaves the studio's Blender install untouched. Amended while building it (2026-12-09), not yet accepted by the user: after a rollback Blender names the checkpoint's copy as its file, so it is the worker, not Blender, that keeps the session's workfile's name; a batch is made atomic by a copy saved before it; `frame_range` answers `EXPECTED_MISSING` without its expected range; 6.9 has the detail and the other tokens. |
| **ADR-032** | 2026-12-09 | Accepted by the user on 2026-12-09: three rules for every real worker (Section 6.9): an unknown rule answers `-32001` `UNKNOWN_RULE` and an op without a meaning `-32001` `UNSUPPORTED_OP`; the host reads `dcc_context` with `scene.inspect` (`fields: ["dcc_context"]`); a blocking DCC call is run where the server still answers ping and cancel, and a cancel or timeout that cannot stop it ends the worker so the supervisor's respawn restores the checkpoint | A misspelt rule that passes is a check that never ran. Section 4's `dcc_context` has no way to reach the host today. `bpy` and `pxr` cannot be interrupted, and 6.3 and 6.5 already name kill-and-reload as the answer; Phase 4's `hython` and `nuke -t` need the same. |
| **ADR-033** | 2026-12-09 | Accepted by the user on 2026-12-09: an agent's entry in `agents.json` may carry `workfile`, a template (`{{show}}`, `{{sequence}}`, `{{shot}}`) for the file its department keeps of a shot; a session that no event has given a workfile opens it, an event's own `pipeline.workfile` still wins, and `harness run --workfile <uri>` names one for a run (Section 5.12). One contract change (`agents_config.v1`); nothing on the wire | Nothing that publishes events named a workfile, so a real agent's session had no scene. Where a department keeps its file is the TD's convention, the same for every schedule, run, and handoff of that agent: written once per agent it is checked at start, and no envelope, schedule, or recipe has to repeat it. The alternatives were a workfile per schedule and per recipe (repeated, and a handoff has no place to say it) or a resolver that asks the pipeline (wanted later, for versioned workfiles). |
| **ADR-034** | 2026-12-09 | Accepted by the user on 2026-12-09: the host's read of `dcc_context` stays a call of its own after `scene.open` and after each mutation or rollback, an ordinary read under ADR-032, with what keeps it one written down (Section 6.9). A worker answers it without cooking, rendering, or evaluating anything, from lists it bounds, and has a test of what it costs on a crowded scene. A read that fails changes nothing in the session's state; after one that ends the worker the host has the model make its change again, in the same try where the respawned worker is up before the model has answered and on the next try otherwise. The host notes which worker answered a mutation before it reads. Nothing on the wire changes | Copilot's review of PR #34 asked whether a read after every mutation, which under ADR-032 can end the worker, is worth what it risks. Measured: the read takes about 1 ms in Blender (2,000 collections, 20,000 objects) and 44 to 78 ms in the `usd-worker` with 10,000 staged prims, against a 30 s timeout, so it times out only where the DCC is frozen, and a frozen DCC has to be ended by whichever call finds it. Made to fail after a mutation on the real `usd-worker` (a stall past the timeout, and a crash), the change was not lost silently: the worker came back at the checkpoint before the change and the model was told and made it again, on the redelivered event where the try had failed on the worker that was gone. The alternatives were to carry `dcc_context` in the results of `scene.open`, `scene.mutate`, and a rollback (no second call, but three results changed in four validators and every worker, for a risk this small: the one to take when a DCC cannot answer cheaply) and to have the worker keep its context and answer without the DCC (no wire change, but a copy that is silently wrong where one path that changes the scene forgets to renew it, in place of a failure that is loud and recovered). |
| **ADR-035** | 2026-12-10 | Accepted by the user on 2026-12-10: DaVinci Resolve Studio is a worker kind, `resolve`, as described in Section 6.10: one kind for the project, its timelines, the Fusion compositions on them, and the render queue; a worker process of its own on `vfx_sidecar_common` that starts Resolve with `-nogui` and attaches through Resolve's scripting module, and never attaches to a Resolve a person is using; one `resolve` session per machine; the workfile an exported project (`.drp`) that `scene.open` imports under the session's own name; a batch made atomic by an exported copy of the project, which is also the checkpoint; frames kept the shot's. When built it adds `resolve` to the four kind enums, `resolve.>` to `VFX_EVENTS`, and a `ResolveContext` to `app_state.v1`. This row changes no contract (closes OQ-012 as it opens it: one kind only; opens OQ-013) | The user asked for Resolve in the stack (2026-12-10): a Studio licence is on the development machine, and it brings the edit, Fusion compositing, and delivery, which no built worker has. Every choice follows a measurement in Resolve Studio 21.2.0.6: headless start and an outside Python work; a dialog at an interactive start silences the API without an error; a second instance exits; a project export takes 0.17 s and a restore 2.8 s on the probe's project; nothing but a copy undoes a media import. The lock, cache, jail, and token check stay in the one reviewed server, because Resolve's own scripting asks for no credential and writes anywhere. |
| **ADR-036** | 2026-12-10 | Accepted by the user on 2026-12-10, as a direction that may change with testing and hardening: the harness's work starts before the shot, as described in Section 6.11: shot creation (a command that fills the show's template and copies each DCC's first workfile from it, with no model in it), ingest (an agent reads what arrived and proposes a manifest, a person approves it, a step with no model applies it; it copies and never moves), and show setup (an agent proposes a show's config files and never applies them), built in that order and after the phases of Section 9; a shot record holds a shot's facts (frames, rate, resolution, colour space, content flags); ingest and show setup need a target above the shot. This row changes no contract and adds no phase (OQ-014 and OQ-015 answered with it: the record is a file first, and a first workfile is copied from the show's template) | The user's direction (2026-12-10): the harness should not only work on shots but help with ingest, shot creation, and pipeline creation, later, once the foundations are down. Recorded now because the foundations assume a shot that exists (one process per shot, a workfile that must be on disk, no home for a shot's facts), and the first live run's shot had to be made by a script written for it. The split follows how much judgement each part needs: a template needs none, reading a delivery needs some, and the files that bound every agent are never an agent's to write. |
| **ADR-037** | 2026-12-10 | Accepted by the user on 2026-12-10 ("Viewer, then cockpit", then "Yes, build both"): an artist works in a DCC of their own beside the harness, which is first a viewer of what the agents publish. For that, a workfile saved under a session is opened again before the session's next event, as Section 5.5 describes: the host keeps the file's time of change and size from each open, and a file that differs is opened with `reset_checkpoints`, nothing restored, the agent told. And the layout handoff's recipe publishes the shot's stage (`publish/usd/<version>/<shot>.usda`) once the layout is staged in it and valid, so there is one file to open the shot from. No change to the wire: `scene.open` and `reset_checkpoints` are ADR-010's. | The first live runs started each time from new sessions and did not show it: a worker held the scene of the file as it was at the session's first open (measured in Blender: the same items after the file was replaced, the new ones after `scene.open`), and a restarted sidecar restored a checkpoint of the older file over the newer one. The file wins over staged work because the artist's save is the later decision and the only one on disk; merging the two is not something a worker can do for a `.blend`. The stamp is kept by the host, in the session, because the host decides when a workfile is opened; a worker told to open reads the file either way. An agent inside the artist's open DCC was put to the user and not chosen; it comes up again with `resolve` (ADR-035), which scripts a running application. |
| **ADR-038** | 2026-12-11 | Accepted by the user on 2026-12-11 ("Yes, build it"): a tenth `scene.mutate` op, `replace_sublayer` `{ op, layer_uri, with_layer_uri }`, puts one layer where another is among the stage's sublayers, at the same place in the order (Sections 6.2, 6.2.1, 6.9). `layer_uri` is the sublayer that goes, `with_layer_uri` the layer that comes; a `layer_uri` that is not a sublayer answers `-32001` with the detail `SUBLAYER_NOT_FOUND`, and `with_layer_uri` is refused as `add_sublayer` refuses a layer. The USD worker and the mock have it; Blender answers `UNSUPPORTED_OP` (ADR-032). It is not gated: like `add_sublayer` it writes no file. The layout handoff's recipe (`usd_stage_layout`) uses it when an older version of the layout is staged, and `add_sublayer` when none is. No new method, envelope field, or error code. | The seventh live run (2026-12-11) published a shot stage with layout v002 above layout v001: the recipe could only add. Measured with `pxr` on a stage of a lighting layer over a layout: with the newer layout added as the strongest, an object deleted from it still shows, from the older layer, and the layout now overrides lighting; with the older one taken off and the newer added as the strongest the object is gone and the layout still overrides lighting; replaced in place, the object is gone and the order is kept. So one op that keeps the place, and not `remove_sublayer` with `add_sublayer`. Building the stage again from its file for every layout was the third way, and drops everything else staged in the shot. Which sublayer is an older version of the same thing is the agent's to tell, from the stage's sublayers the host shows it and the recipe's words: a worker does not know a show's naming. |
| **ADR-039** | 2026-12-11 | Accepted by the user on 2026-12-11 ("Yes, log the reason"): the audit line of a refused sidecar call carries the worker's reason. `data` of such an `rpc_call` line had the code's name and the detail token; it now has `reason` too when the answer's `error.data.reason` is a string: the reason redacted whole, then its first line, cut to 300 characters, so that neither the line taken nor the cut leaves a part of a secret the log would not know (Section 5.9; the schema is unchanged, `data` being open). Why: a token says which refusal it was and not what to do about it, and the call that most needs the sentence is one no model sees, the host's own `scene.open` (live run five: a scene saved by Blender 5.1, a worker on 4.2, three `WORKFILE_UNREADABLE` lines and a dead letter, the cause found by hand). With it the Blender worker says of such a file what Blender does not (Section 6.9). What it costs: free text from a DCC in the log, which can name a file or repeat a value an agent sent; before this the log held tokens only, and a sidecar's stderr is still kept out of it. Rejected: the reason for `scene.open` alone (narrower, but an `EXPORT_FAILED` needs its sentence as much), and a new detail token for a file that is too new (a wire change for what one line of text does). |
| **ADR-040** | 2026-12-11 | Accepted by the user on 2026-12-11: the cockpit, the second half of ADR-037's "viewer, then cockpit". **What it is.** A panel in the artist's own DCC that sends work to the agents and shows what they do. The first one is a Blender add-on, a sidebar tab in the 3D viewport ("Blender panel"). Its first version has four parts, the user's choice of all four offered: status (is an orchestrator serving this shot, and its workers), send work (a button per recipe for the shot's agent), live activity (read from the audit log's file), and approvals (the open requests, approved or rejected from the panel). **What it never does.** It holds no API key and asks no model. It never edits the scene the artist has open: the agents stay in their own hidden DCCs, and the artist sees their work by reopening or by the published files, as today. When the open scene has unsaved changes, a send asks each time: save and send, send without saving, or cancel ("Ask each time"), since the agent reads the file on disk (ADR-037). **How it talks to the harness.** By running the `harness` command as a subprocess and reading the audit log, not by a bus client of its own ("Yes, use harness"): one implementation of sending a recipe and of deciding an approval, nothing for Blender's Python to install, and no change to the wire. For that the command gains, in `packages/cli` and with no schema changed: `--json` (the answer of `run`, `approve`, `reject`, `workers`, `where` and `recipes` as one JSON document on stdout; the command's own output, not a contract of the wire), `harness where <file>` (which agent's workfile of which shot a file is, from the `workfile` templates of `agents.json` under the path map: the panel knows only the file it has open), `harness recipes` (the recipes of a folder, each with its agent, its gate and the parameters a run must give), and `--via <name>` (a run's `governance.initiator`, a decision's `decision_by` and a workers request's `initiator` are then `<name>:<user>` in place of `cli:<user>`: the panel passes `cockpit`, a value in fields that are open strings already, so the audit log and the provenance header (`the person "x" from the harness panel in their DCC`) tell a panel's run from a terminal's; `schedule` is refused; the name is a label taken on the caller's word, like `HARNESS_USER`). **In two pull requests:** the command's additions first, then the add-on. A panel's drawing cannot be tested without a display: the tests are of the logic behind its buttons. **Left open:** panels for other DCCs; whether the command is renamed after the product (the user, 2026-12-11: "later can we change the name to bjorn? or like pi is pi?"), a decision of its own. |
| **ADR-041** | 2026-12-12 | Accepted by the user on 2026-12-12 ("Mark adr 14 approved", its number transposed; OQ-005 and OQ-016 answered the same day): the ComfyUI worker as Section 6.12 describes it. A process of its own on `vfx_sidecar_common` that starts its own headless ComfyUI (127.0.0.1, a free port, the session's folders, `--disable-metadata`), one per session as Blender's (OQ-016), and never uses the artist's, from a pinned checkout and Python of the harness's own with a reviewed list of node packs, and restarts it when it exits (the call under way fails, `COMFYUI_EXITED`); the workfile an API-format workflow JSON, never written, with a file beside it (`<name>.bjorn.json`) that lists what an agent may change (`NOT_EDITABLE` otherwise); nodes that call outside services refused (`CLOUD_NODE_REFUSED`), with a cloud-free copy written for a person to open and fix, never run by the harness; a seed the agent did not choose derived from the run's content (graph without its seeds, plate hashes), so a retried event makes the same image; targets `nodes/<id>`, `set_param` checked against `/object_info` before ComfyUI sees it, `queue_workflow` runs the open graph with its patches and copies its plates in, `export` publishes the last run's outputs, clean, through `FileBatch`, with the run's snapshot beside them (`<name>.comfy.json`); a checkpoint a whole JSON snapshot (graph, seeds, model and plate hashes, OCIO hash and colour spaces, versions, outputs), the one record of a run, and a rollback a restore of it; a cancel interrupts the prompt and the worker stays up; `-32008` from `missing_node_type` and `value_not_in_list`, `-32007` from ComfyUI's out-of-memory; ADR-009's boundary kept and narrowed (the worker takes a layer out of a multilayer EXR and converts colour with PyOpenColorIO; ComfyUI's core reads and writes the float EXR); OQ-005 answered by keeping the bound and refusing a workfile with a larger integer (the user). This row changes no contract (OQ-016 opened and answered with it) | Measured on ComfyUI 0.44.0 on the development machine (2026-12-12): the queue, interrupt, unload and cache are the server's, shared by every client; its history does not outlive it; a seed reproduces a byte-identical image; a cancel takes 0.05 s; a float32 EXR goes through its core nodes exactly, a multilayer one does not load; every file it writes carries the graph, prompt text included. ComfyUI runs outside the worker, so unlike a DCC in-process nothing forces a cancel to end the worker. |
| **ADR-042** | 2026-12-14 | Accepted by the user on 2026-12-14 ("build on indie, leave sidecars to TD we can put in some good defaults, resolve put into phase 4"): Phase 4 starts, and with three decisions. The Nuke worker is built and tested on Nuke Indie 17.0v3, the Nuke on the development machine. Idle and extra sidecars (OQ-011) are the TD's to bound, with good defaults shipped. The Resolve worker of ADR-035 is built in Phase 4, with Houdini's and Nuke's, not in a phase of its own. Section 9's Phase 4 is amended and Section 6.13 has the detail. This row changes no contract | The Nuke question was put to the user on 2026-12-10 with Indie's limits measured (ten `Node` objects for Python, encrypted `.nkind` scripts, a pixel cap): there is no full licence here, and everything a worker needs answered by name. OQ-011 had to be settled before a worker that holds a licence. Resolve is a licensed DCC on the same machine and shares the questions the other two raise (a licence held by an idle session, one instance a machine), so one phase has them together. |
| **ADR-043** | 2026-12-14 | Proposed: the `houdini-worker` as Section 6.13 describes it. It runs inside `hython` with its dependencies in a folder of its own; its blocking calls run on `DccThread`, one at a time; the workfile is a `.hip` it never writes, the session's name put back with `hou.hipFile.setName` after each save to the scratch dir; a batch is made atomic by an undo group and `performUndo`, with the copy saved before it as the fallback and as the checkpoint; targets are node paths; `export` runs a Geometry or USD ROP through `FileBatch`; the rules `cook_errors`, `missing_files`, `expected_aovs` (`MISSING_AOV`, read from the stage's render vars with nothing rendered), `render_camera`, and `frame_range`; a cancelled render is stopped by ending its `husk` child and the worker stays up, a cancelled cook ends the worker (ADR-032); the worker ties its child processes to itself. No change to the wire: the kind, `HoudiniContext`, and `houdini.>` are there since Phase 0 | Measured in Houdini 21.0.671 on 2026-12-14 (6.13 has every number): `hou` works from a second thread and a cook releases Python's lock, but a `hou` read waits for a cook, so one thread; a save moves the session's name and `setName` moves it back without a write; an undo group does not undo itself; a junk file empties the scene; a taken name is changed silently; a ROP overwrites, and a failed USD export leaves files; a render with no camera reports nothing; a killed `husk` ends a render cleanly and a killed `hython` leaves `husk` running. The alternative for the batch, a copy alone as Blender's (ADR-031), was weighed: a reload of a heavy scene takes longer than an undo, and Section 9 names the undo group. |
| **ADR-044** | 2026-12-14 | Proposed (the build on Indie is ADR-042's, accepted): the `nuke-worker` as Section 6.13 describes it. It runs inside Nuke's terminal mode with Nuke's calls on the main thread and the server beside it (`run_beside`); it does everything by name through `nuke.tcl`, `nuke.knob`, and `nuke.execute` and holds no `Node` object, the same code on every licence; the workfile is a script it never writes, `.nk` on a full licence and `.nkind` on Indie; a batch is made atomic by a copy of the script, which is the checkpoint; targets are node names; `export` executes a Write through `FileBatch`; the rules `read_files`, `expected_aovs` (`MISSING_AOV`, from a Read's channels with nothing rendered), and `frame_range`; a cancel ends the worker (ADR-032) until something is found that stops a render. No change to the wire: the kind, `NukeContext`, and `nuke.>` are there since Phase 0 | Measured in Nuke Indie 17.0v3 on 2026-12-10 and 2026-12-14 (6.13): Indie's ten-object limit makes by-name the only way that works there, and it works on a full licence too, so one implementation is tested where the tests can run; a node made on a second thread could not be found by name on the next call; undo is off in terminal mode and one run crashed at exit after an undo, so the copy; a render writes straight to its final names; `nuke.cancel()` from another thread did not stop a render. What it costs: the tests cannot share scripts between Indie and a full licence, no full licence has run any of it, and the Indie build here expires on 2026-12-21, after which the tests are skipped until a newer build is installed. Whether an agent may run on an Indie licence is a studio's reading of Foundry's terms. |
| **ADR-045** | 2026-12-14 | Proposed (that it is the TD's, with defaults, is ADR-042's, accepted): two optional keys on an agent's entry in `agents.json`. `idle_stop_sec`: a session's sidecar with no event and no call for that long is stopped, after the host has taken a checkpoint, and started again by the session's next event. `max_sessions`: the most sidecars of the agent one orchestrator runs; an event for a session past it fails its try as for a sidecar that is down. Left out, each means what happens today (never stopped, no cap). The shipped `agents.json` carries the defaults: Houdini and Nuke `idle_stop_sec: 900` and `max_sessions: 2`, Resolve `max_sessions: 1`, the others neither. One contract change (`agents_config.v1`) when built; nothing on the wire | With one sidecar per session (ADR-027) a session named once keeps a DCC and its licence until the orchestrator stops. The keys sit on the agent because the licence is the DCC's and `agents.json` is the file a TD already keeps per DCC. A stop that takes a checkpoint first loses nothing a respawn would not restore, which a test has to show. A cap that fails the try reuses the retry and dead letter every sidecar that is down already has; a queue of sessions waiting for a licence was the alternative, and is one more thing that can hang. The defaults are in the config and not the code so that deleting a key gives the behaviour there is now. The numbers are a first guess, not measured. |

# **11\. Open Questions / TBD**

| ID | Topic | Question | Owner | Status |
| :---- | :---- | :---- | :---- | :---- |
| **OQ-001** | Event Bus Choice | Standardize on NATS JetStream vs. Redis Streams? \-\> **Locked: NATS JetStream** | Architecture | Resolved (ADR-006) |
| **OQ-002** | Orchestrator Language | TypeScript vs. Go/Rust split for control plane? \-\> **Locked: TypeScript for orchestrator \+ cron-bridge (Phase 0–1; optional Go swap for cron-bridge later)** | Architecture | Resolved (ADR-007) |
| **OQ-003** | Human Approval UI | CLI/TUI vs. Discord/Kitsu vs. web dashboard? \-\> **Locked: Bus-backed CLI/TUI first, Discord/Kitsu webhook adapter second** | Pipeline | Resolved (ADR-008) |
| **OQ-004** | ComfyUI Color Pipeline | OCIO in comfyui-worker vs. nuke-worker? \-\> **Locked: Boundary OCIO in comfyui-worker (float32 EXR \+ checkpoint hash); Nuke as final comp authority** | Lookdev/Comp | Resolved (ADR-009) |
| **OQ-005** | 64-bit ComfyUI Seeds | ComfyUI seeds are unsigned 64-bit; the contracts cap every integer (including `ComfyUiContext.last_seed` and `queue_workflow` patch values) at 2^53 − 1 so TypeScript reads them exactly. Cap generated seeds at 53 bits, or carry seeds as strings?  \-\> **Locked: keep the 2^53 − 1 bound; the ComfyUI worker refuses a workfile that holds a larger integer** (the user, 2026-12-12: "let's limit the int"; ComfyUI takes seeds to 2^64 − 1, measured the same day) | Lookdev/Comp | Resolved (ADR-041) |
| **OQ-006** | TCP `auth_token` Enforcement | 6.1 requires a bearer `meta.auth_token` on the TCP fallback, but names neither the env var the sidecar reads it from nor the error code a missing or wrong token answers. \-\> **Locked: env var `VFX_SIDECAR_AUTH_TOKEN`; `-32600` with detail `UNAUTHORIZED`** | Architecture | Resolved (ADR-021) |
| **OQ-007** | `nats` npm Client | 8.1 pins the `nats` package, which upstream has deprecated in favour of the `@nats-io/*` packages. \-\> **Locked: `@nats-io/transport-node` \+ `@nats-io/jetstream`** | Architecture | Resolved (ADR-020) |
| **OQ-008** | Cancellation Code | A call stopped by `worker.cancel` answers `-32001` (detail `CANCELLED`), because 6.5 has no code for it and `-32001` is "return to agent to self-correct". Keep, or add a dedicated code? | Architecture | Open (proposed in ADR-019) |
| **OQ-009** | Mock Checkpoint Persistence | The mock worker keeps checkpoints in memory. Phase 1's "auto-respawns a killed mock worker, reloads its checkpoint" needs them written under `--scratch-dir`. \-\> **Done: the mock writes its checkpoints, with the idempotency keys each holds, to `mock-checkpoints.json` in `--scratch-dir` after every call that changes them; a respawned mock that opens the same workfile has them back.** | Architecture | Resolved (Phase 1) |
| **OQ-010** | First-Party Tool Adapters | BIF and Floki are Rust; the sidecar server is Python. A Python adapter in this repo that talks to each app's own control port (proposed, the 6.4 pattern), or the app speaking Section 6 itself through a Rust port of the server (one hop, but a second implementation of the lock, cache, jail, and token check, with the contract tests as its judge)? | Architecture | Open (proposed in ADR-024; decide before the first adapter) |
| **OQ-011** | Idle and Extra Sidecars | With one sidecar per session (ADR-027) every session named by `harness run --session` keeps a DCC process, and a licence, until the orchestrator stops. Stop a session's sidecar after it has been idle for a while (its next event starts it again, at the price of whatever no checkpoint held), cap the sessions per shot, or leave it to the TD? \-\> **Locked: left to the TD, with good defaults shipped** (the user, 2026-12-14: "leave sidecars to TD we can put in some good defaults"). The keys a TD sets and the defaults are proposed in ADR-045 (Section 6.13) and are not built | Architecture | Resolved as to whose it is (ADR-042); the keys proposed (ADR-045) |
| **OQ-012** | Resolve and Fusion: One Kind or Two | ADR-035 proposes one kind, `resolve`, with Fusion as the compositions inside a Resolve project. Fusion Studio, the separate application, works on `.comp` files with no project database, which is closer to Nuke's shape (a file is the workfile, a copy of it the checkpoint) and would be a kind of its own, `fusion`. It is not installed on the development machine. One kind only, or a second one later? \-\> **Locked: one kind, `resolve` only** (the user, 2026-12-10) | Architecture | Resolved (ADR-035) |
| **OQ-013** | One Resolve per Machine | Resolve runs once per machine, and ADR-027 gives every session its own sidecar. Refuse a second `resolve` session's sidecar while one runs (proposed: simple, and the event fails and is retried), have sessions wait their turn behind one worker that switches projects (keeps one Resolve busy, but one session's hang or crash is every session's, which ADR-027 was made to end), or give each Resolve session a machine? | Architecture | Open (ADR-035 as accepted refuses the second, until this is decided otherwise) |
| **OQ-014** | Where a Shot's Facts Live | ADR-036 proposes a shot record (frame range, frame rate, resolution, colour space, content flags) that the host reads. A file in the show's tree (works for one artist with no tracker, is versioned with the show, and is one more thing to keep true), a production tracker such as Kitsu or ShotGrid behind an adapter (the studio's source of truth, and a service the harness then depends on), or the file as the contract with an adapter that writes it from the tracker? \-\> **Locked for now: the file first, adapters to a tracker later** (the user, 2026-12-10, who expects it may change with testing and hardening) | Pipeline | Resolved (ADR-036), open to change |
| **OQ-015** | Who Makes a Shot's First Workfile | Every worker refuses a workfile that is not there (5.12). Shot creation needs one per department. A call to the worker (a new method or a new op: the DCC makes its own empty file with the shot's frames, and it is a change to the wire), or a file copied from the show's template and then set up by the ops the workers have (no wire change, but a template file per DCC version to keep, and Resolve has no file to copy)? \-\> **Locked for now: a file copied from the show's template**, then set to the shot's facts by the ops the workers have (the user, 2026-12-10: "Yes on the template copy"; open to change with testing like the rest of ADR-036; what Resolve's template is gets settled when it is built) | Architecture | Resolved (ADR-036), open to change |
| **OQ-016** | Two ComfyUI Sessions on One GPU | ADR-041 has each `comfyui` worker start its own ComfyUI, and ADR-027 gives every session a worker. Two sessions on one machine then each load their models onto the same GPU (ComfyUI offloads rather than failing: measured with 9.5 GB of 12 GB held by other applications). Let each session have its ComfyUI (proposed: isolation as ADR-027 meant it, at the price of memory and a second load), refuse a second local `comfyui` session as ADR-035 does for Resolve, or have the workers of a machine share one ComfyUI that the harness starts (one load, but a shared queue, cache and `/free`, so one session's unload or interrupt reaches the other's run)? \-\> **Locked: each session its own ComfyUI**, as each Blender session has its own Blender (the user, 2026-12-12) | Architecture | Resolved (ADR-041) |

# **12\. Coding Agent Bootstrap Prompts**

## **12.1 Phase 0 Kickoff Prompt (Contracts, Local Bus & Mock Sidecar)**

Copy and paste the prompt below into a clean coding agent session alongside this specification (saved as `docs/ARCHITECTURE_SPEC.md` in your repo) to kick off Phase 0:

```
You are implementing the VFX AI Agent Harness. Read `docs/ARCHITECTURE_SPEC.md` in full before writing any code and treat Sections 1–11 as the single source of truth.

### Rules & Locked Architecture
- Do NOT invent undocumented RPC methods, event envelope fields, or error codes. If a deviation is required, stop and propose an ADR entry for Section 10 first.
- Honor all locked ADRs:
  - Event Bus: NATS JetStream with `Nats-Msg-Id` deduplication (ADR-006)
  - Control Plane: TypeScript for `orchestrator` and `cron-bridge` sharing `packages/contracts` (ADR-007)
  - Approvals: Bus-backed NATS contract, CLI/TUI first (ADR-008)
  - ComfyUI Color: Boundary OCIO transforms + float32 EXR in `comfyui-worker` with OCIO metadata logged in checkpoints (ADR-009)
  - Strict JSON-RPC 2.0: Error `-32006` returns `error.data.cached_result` without top-level `result`; explicit `scene.open` and standard CLI flags (ADR-010)
  - JetStream Topology: `VFX_EVENTS`, `VFX_APPROVALS`, `VFX_DLQ` with `duplicate_window: 15m`, `ack_wait: 120s`, and `msg.working()` on `worker.progress` (ADR-011)
  - Pinned Toolchain: `pnpm`/Node 22/`zod`/`vitest` (TS) and `uv`/Python 3.11+/`pydantic v2`/`pytest` (Python) (ADR-012)
  - Mature/NDA Shot Governance: governance.routing_policy ("local_only" | "allow_cloud_escalation") and governance.content_flags on EventEnvelope v1 & Approval Gate payloads (ADR-017)
- Preserve all core invariants from Section 1: single-owner session locking, deterministic `idempotency_key` replay safety, `hop_count <= max_hops`, checkpoint-before-mutate, and strict DCC sidecar isolation.

### Current Scope: Execute Phase 0 ONLY
Do not start Phase 1 until every Phase 0 acceptance criterion passes.

1. **Scaffold Monorepo (Section 8):** Initialize the workspace structure (`docs/`, `infra/`, `packages/contracts`, `packages/sidecars/common-py`, `packages/sidecars/mock-worker`, `tests/contract`).
2. **Contracts (`packages/contracts`):** Author JSON Schemas plus typed TypeScript models and Python Pydantic models for:
   - `EventEnvelope v1` (Section 3, including `governance.routing_policy` and `governance.content_flags`), A2A Task payloads (Section 3.1), and Approval Gate payloads (Section 3.2, including `content_flags`)
   - `PiDccAppState v1` including all 5 discriminated `dcc_context` types (`houdini`, `blender`, `nuke`, `usd`, `comfyui` with OCIO fields) (Section 4)
   - JSON-RPC 2.0 sidecar protocol methods (`scene.open`, `scene.inspect`, `scene.mutate` with all 9 `ops[]` schemas in Section 6.2.1, `scene.validate`, `scene.checkpoint`, `worker.ping`, `worker.cancel`, `worker.progress`) and error codes `-32001` through `-32008` (Section 6)
3. **Local Event Bus (`infra/docker-compose.yml`):** Configure a local NATS JetStream service with JetStream enabled, and bootstrap streams (`VFX_EVENTS`, `VFX_APPROVALS`, `VFX_DLQ`) with `duplicate_window: 15m` and `ack_wait: 120s`.
4. **Shared Python Sidecar Base (`packages/sidecars/common-py`):** Implement an NDJSON JSON-RPC 2.0 server supporting standard CLI flags (`--socket`, `--tcp-host`/`--tcp-port`, `--dcc`, `--shot`, `--scratch-dir`, `--workfile`), `worker.ping`, `worker.cancel`, `worker.progress` notifications, a single-mutation lock returning `-32005` (`BUSY_LOCKED`), and an `idempotency_key` result cache returning strict JSON-RPC 2.0 `-32006` (`error.data.cached_result`).
5. **Deterministic Mock Worker (`packages/sidecars/mock-worker`):** Implement `scene.open` and all four `scene.*` methods in memory with checkpoint/rollback support and injectable fault flags for `-32002` (`VALIDATION_FAILED`), `-32003` (`COOK_TIMEOUT`), and `-32007` (`VRAM_OOM`).

### Required Verification & Handoff
- Write and run automated contract tests (`tests/contract`) proving:
  1. Valid and invalid fixture validation passes identically across TypeScript and Pydantic models.
  2. Replaying a mutating RPC with the same `idempotency_key` hits `-32006` without re-applying mutations.
  3. Sending concurrent mutating RPCs returns `-32005` (`BUSY_LOCKED`).
  4. Injectable fault modes return exact error codes `-32002`, `-32003`, and `-32007`, and `scene.checkpoint` rollback restores prior mock state.
  5. NATS JetStream smoke test confirms duplicate publishes with the same `Nats-Msg-Id` are deduplicated.
- Once all tests pass, check off the completed Phase 0 items in Section 9 of `docs/ARCHITECTURE_SPEC.md`, summarize files created and test output, and stop for review before starting Phase 1.
```

## **12.2 Phase 1 Handoff Prompt (Orchestrator, Cron Bridge, Supervisor & Security)**

Once Phase 0 is verified and checked off in Section 9, paste the prompt below into a clean coding agent session alongside `docs/ARCHITECTURE_SPEC.md` to execute Phase 1:

```
You are continuing implementation of the VFX AI Agent Harness. Read `docs/ARCHITECTURE_SPEC.md` in full before writing any code, verify that all Phase 0 checkboxes in Section 9 are checked off and passing, and treat Sections 1–11 as the single source of truth.

### Rules & Locked Architecture
- Do NOT invent undocumented RPC methods, event envelope fields, config schemas, or error codes. If a deviation is required, stop and propose an ADR entry for Section 10 first.
- Honor all locked ADRs (`ADR-001` through `ADR-018`), especially for Phase 1:
  - Control Plane in TypeScript sharing `packages/contracts` (`ADR-007`, `ADR-012`)
  - NATS JetStream streams `VFX_EVENTS`, `VFX_APPROVALS`, `VFX_DLQ` with `duplicate_window: 15m`, `ack_wait: 120s`, and `msg.working()` on `worker.progress` (`ADR-006`, `ADR-011`)
  - Bus-backed human approval gate via CLI/TUI first (`ADR-008`)
  - `SidecarSupervisor` process lifecycle ownership inside `packages/orchestrator` (`ADR-013`)
  - Provider-agnostic multi-tier LLM routing via `config/agents.json` (`ADR-014`)
  - Security & path boundary layer (`allowed_roots`, write-once `/publish/`, `0600` sockets / TCP `auth_token`, secret redaction, `config/path_map.json`) (`ADR-015`)
  - Append-only JSONL audit log `logs/audit.jsonl` (`ADR-016`)
  - Mature/NDA Shot Governance: local_only routing lock, local_fallback_llm/local_vlm, cloud_escalation_blocked audit event, and webhook preview redaction (ADR-017)
  - Standalone Build with Goose-Style Workflow UX: declarative recipes/*.yaml + unified harness CLI in packages/cli (ADR-018)
- Preserve all Section 1 invariants: single-owner session locking per `session_id`, deterministic `idempotency_key` replay safety, `hop_count <= max_hops`, checkpoint-before-mutate, strict sidecar isolation, path jailing, secret hygiene, and audit logging.

### Current Scope: Execute Phase 1 ONLY
Do not start Phase 2 (real OpenUSD/Blender sidecars) until every Phase 1 acceptance criterion passes against `mock-worker`.

1. **Additional Contracts (`packages/contracts`):** Add JSON Schemas (draft 2020-12) plus `zod` (TypeScript) and `pydantic v2` (Python) models for `agents_config.v1` (Section 5.6), `path_map.v1` (Section 6.6), `audit_entry.v1` (Section 5.7), and `recipe.v1` (Section 5.8).
2. **Pi Durable Host & Session Dispatcher (`packages/orchestrator`):**
   - Host 5 isolated Pi Durable sessions (`houdini`, `blender`, `nuke`, `usd`, `comfyui`) backed by SQLite, committing `PiDccAppState v1` atomically on every turn.
   - Implement the Section 5.2 dispatcher algorithm: `hop_count > max_hops` dead-lettering to `VFX_DLQ`, per-session in-process mutex (`nakWithDelay` on contention), lease heartbeats, `processed_keys` FIFO ledger (cap 200), `overlap_policy` (`skip` / `queue`), and `worker.progress` -> `msg.working()` heartbeat extension.
   - Implement Tier 1–3 context compaction (Section 7): prune resolved `scene.inspect`/`scene.validate` outputs older than 3 turns, summarize completed cycles, and re-inject pinned invariants (`pipeline_target`, `in_flight`, latest verified `checkpoint_ref`, `auth_scope`, studio guardrails) from `PiDccAppState`.
3. **Sidecar Supervisor (`packages/orchestrator`):** Implement `SidecarSupervisor` (Section 5.5) with Section 6.1 CLI flag spawning, `15s` `worker.ping` watchdog, exponential crash-backoff (`1s`–`30s`, circuit-breaking after 5 crashes in 10 min), automatic `scene.open` + latest verified checkpoint reload on respawn, and `SIGINT`/`SIGTERM` graceful `worker.cancel`, child PID reaping, and stale socket cleanup.
4. **Multi-Tier LLM Routing (`packages/orchestrator/config/agents.json`):** Implement provider-agnostic config loading (Section 5.6) supporting local Ollama primary models, local_fallback_llm / local_vlm, OpenRouter escalation triggers, per-turn token/turn ceilings, and hard-blocking cloud escalation when routing_policy === "local_only" or content_flags is non-empty.
5. **Security, Sandboxing & Cross-OS Path Mapping (`packages/orchestrator` & `packages/sidecars/common-py`):** Implement `config/path_map.json` URI translation, `realpath` `allowed_roots` path jailing (`-32001` `PATH_OUTSIDE_SANDBOX`), write-once `/publish/` immutability enforcement, `0600` Unix socket permissions / `127.0.0.1` TCP bearer `auth_token`, and env-only secret loading with redaction across `PiDccAppState`, NATS envelopes, checkpoints, and logs (Section 6.1 & 6.6).
6. **Structured Audit Logger (`packages/orchestrator`):** Implement append-only daily-rotated `logs/audit.jsonl` (Section 5.7) recording `event_received`, `rpc_call`, `checkpoint_rollback`, `llm_escalation`, `approval_decision`, `sidecar_respawn`, `dlq_routed`, and `cloud_escalation_blocked`.
7. **Stateless Cron-to-Bus Bridge (`packages/cron-bridge`):** Implement `schedules.json` evaluator (Section 5.1 & 5.3) computing deterministic `idempotency_key` values strictly from scheduled `fire_time` (never `Date.now()`), supporting a 5-minute restart lookback window, and publishing `EventEnvelope v1` to `VFX_EVENTS` with `Nats-Msg-Id` deduplication.
8. **Unified Task-First CLI & Recipes (`packages/cli` & `recipes/`):** Implement `recipes/*.yaml` loading (`recipe.v1`, Section 5.8) and the unified `harness` CLI supporting `run --recipe`, `schedule`, `workers`, `sessions`, and bus-backed `approve`/`reject` on `VFX_APPROVALS`, stripping `preview_uri` media uploads on external webhook payloads whenever `content_flags` is non-empty.

### Required Verification & Handoff
- Write and run automated integration tests (`tests/e2e`) against NATS JetStream and `mock-worker` proving:
  1. Killing `orchestrator` mid-turn recovers cleanly on restart without duplicating mock mutations (`processed_keys` + `-32006`).
  2. A simulated 6-hop agent loop halts at hop 5 and routes to `VFX_DLQ`.
  3. Killing a supervised `mock-worker` triggers `SidecarSupervisor` auto-respawn + `scene.open`/checkpoint reload, and sending `SIGTERM` to `orchestrator` reaps all managed child PIDs and stale sockets.
  4. Path jail rejects writes outside `allowed_roots` (`-32001`), write-once `/publish/` blocks overwriting an existing published file, and `path_map.json` resolves logical URIs cleanly.
  5. Running `harness run --recipe` dispatches a validated `EventEnvelope v1`, and an event with `requires_approval: true` pauses until `harness approve` emits `workflow.approved`, then resumes cleanly.
  6. `logs/audit.jsonl` records the full `trace_id` lifecycle with zero leaked environment secrets.
  7. An event tagged with `content_flags` (e.g., `["nudity", "gore"]`) hard-blocks cloud `escalation_llm` calls, falls back to `local_fallback_llm` (or pauses at approval gate), logs `cloud_escalation_blocked` in `logs/audit.jsonl`, and strips `preview_uri` media attachments from webhook payloads.
- Once all tests pass, check off the completed Phase 1 items in Section 9 of `docs/ARCHITECTURE_SPEC.md`, summarize files created and test output, and stop for review before starting Phase 2.
```

