// `harness workers` on the orchestrator's side (spec 5.10, 5.11, ADR-026, ADR-027): WorkerControl's answers from
// a real supervisor running the mock worker, and from a fake one for the failures a real sidecar
// will not show on demand; the shot gate in front of the dispatcher; the durable names.
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve, sep } from "node:path";
import { type ControlTarget, type Sidecar, WorkersReply } from "@vfx-harness/contracts";
import { afterEach, describe, expect, test } from "vitest";
import {
  type BusMessage,
  type ControlledSidecar,
  type ControlledSupervisor,
  RpcCallError,
  SidecarSupervisor,
  SupervisorError,
  WorkerControl,
  controlRequestId,
  durableNames,
  forShot,
  parseTarget,
  pingFailure,
  sameHostPath,
  shotInstance,
  sidecarName,
  socketPath,
} from "../../packages/orchestrator/src/index.ts";
import { bytes, envelope } from "./envelopes.ts";

const python = resolve(
  process.env.VFX_PYTHON ?? (process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python"),
);
const MOCK = [python, "-m", "vfx_mock_worker"];
const TARGET: ControlTarget = { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" };
const SUBJECT = (verb: string) => `harness.control.workers.${verb}`;
/** The usd agent's own session of the shot, as the supervisor names it by default, and a second one. */
const OWN = "pi_sess_usd_sh010";
const ALT = "pi_sess_usd_lookdev_alt";

const request = (fields: Record<string, unknown>) =>
  bytes({ spec_version: "1.0", request_id: controlRequestId(), initiator: "cli:tester", ...fields });

const cleanups: (() => Promise<void>)[] = [];
afterEach(async () => {
  for (const cleanup of cleanups.splice(0)) await cleanup();
});

describe("WorkerControl with the mock worker", { timeout: 60_000 }, () => {
  async function running(): Promise<{ supervisor: SidecarSupervisor; control: WorkerControl; root: string }> {
    const root = mkdtempSync(join(tmpdir(), "vfx-control-"));
    const supervisor = new SidecarSupervisor({
      shot: "sh010",
      instance: "TEST_SHOW_sq010_sh010",
      scratchRoot: join(root, "scratch"),
      socketDir: root,
      pingIntervalMs: 60_000,
    });
    cleanups.push(async () => {
      await supervisor.shutdown();
      rmSync(root, { recursive: true, force: true });
    });
    await supervisor.start({ dcc: "usd", command: MOCK });
    return { supervisor, control: new WorkerControl({ supervisor, target: TARGET, orchestrator: "host:1" }), root };
  }

  test("status, ping and restart answer from the supervisor; a restart brings up a new worker", async () => {
    const { supervisor, control, root } = await running();
    // The session and the instance name the scratch dir, so neither two sessions of the shot
    // nor two sh010s of different sequences share one.
    expect(supervisor.get(OWN)!.scratchDir).toBe(join(root, "scratch", sidecarName("TEST_SHOW_sq010_sh010", OWN)));

    const status = await control.answer(SUBJECT("status"), request({ verb: "status" }));
    expect(WorkersReply.parse(status)).toEqual(status);
    expect(status).toMatchObject({ orchestrator: "host:1", target: TARGET, workers: [{ dcc: "usd", session_id: OWN, halted: false, crashes: 0 }] });
    const before = status!.workers![0]!.sidecar;
    expect(before.status).toBe("warm");
    expect(before.pid).toEqual(expect.any(Number));
    expect(status!.workers![0]).not.toHaveProperty("ping");

    const ping = await control.answer(SUBJECT("ping"), request({ verb: "ping", dcc: "usd" }));
    expect(ping!.workers![0]!.ping).toEqual({ ok: true, ms: expect.any(Number) });

    const restart = await control.answer(SUBJECT("restart"), request({ verb: "restart", dcc: "usd", target: TARGET }));
    expect(restart!.error).toBeUndefined();
    expect(restart!.workers).toHaveLength(1);
    expect(restart!.workers![0]!.sidecar.status).toBe("warm");
    expect(restart!.workers![0]!.sidecar.pid).not.toBe(before.pid);
  });

  test("a request for another shot is not answered; a dcc or a session with no sidecar is NO_SUCH_WORKER", async () => {
    const { control } = await running();
    expect(await control.answer(SUBJECT("status"), request({ verb: "status", target: { ...TARGET, sequence: "sq020" } }))).toBeNull();
    const refused = { error: { code: -32602, message: "INVALID_PARAMS", data: { detail: "NO_SUCH_WORKER" } } };
    const missing = await control.answer(SUBJECT("ping"), request({ verb: "ping", dcc: "nuke" }));
    expect(missing).toMatchObject(refused);
    expect(missing).not.toHaveProperty("workers");
    expect(await control.answer(SUBJECT("status"), request({ verb: "status", session_id: ALT }))).toMatchObject(refused);
    // A dcc and a session must agree: the session is usd's.
    expect(await control.answer(SUBJECT("status"), request({ verb: "status", dcc: "nuke", session_id: OWN }))).toMatchObject(refused);
  });

  test("two sessions of a DCC are two workers; a restart of the DCC must name which (ADR-027)", async () => {
    const { supervisor, control } = await running();
    await supervisor.start({ dcc: "usd", command: MOCK, sessionId: ALT });
    const status = await control.answer(SUBJECT("status"), request({ verb: "status", dcc: "usd" }));
    expect(WorkersReply.parse(status)).toEqual(status);
    expect(status!.workers!.map((worker) => worker.session_id)).toEqual([OWN, ALT]);
    const pids = Object.fromEntries(status!.workers!.map((worker) => [worker.session_id, worker.sidecar.pid]));
    expect(pids[OWN]).not.toBe(pids[ALT]);

    const one = await control.answer(SUBJECT("ping"), request({ verb: "ping", session_id: ALT }));
    expect(one!.workers).toMatchObject([{ dcc: "usd", session_id: ALT, ping: { ok: true } }]);

    // A restart drops what no checkpoint holds: it never takes two sidecars at once.
    const both = await control.answer(SUBJECT("restart"), request({ verb: "restart", dcc: "usd", target: TARGET }));
    expect(both).toMatchObject({ error: { code: -32602, message: "INVALID_PARAMS", data: { detail: "AMBIGUOUS_WORKER" } } });
    expect(supervisor.get(OWN)!.state().pid).toBe(pids[OWN]);
    expect(supervisor.get(ALT)!.state().pid).toBe(pids[ALT]);

    const named = await control.answer(SUBJECT("restart"), request({ verb: "restart", dcc: "usd", target: TARGET, session_id: ALT }));
    expect(named!.workers).toMatchObject([{ session_id: ALT, sidecar: { status: "warm" } }]);
    expect(named!.workers![0]!.sidecar.pid).not.toBe(pids[ALT]);
    expect(supervisor.get(OWN)!.state().pid).toBe(pids[OWN]); // the other session's is left alone
  });
});

/** A supervisor whose sidecars and failures a test sets. */
function fake(overrides: Partial<ControlledSupervisor> = {}) {
  const state: Sidecar = { endpoint: "tcp://127.0.0.1:9400", pid: 4242, status: "warm", last_ping_at: "2026-12-08T10:00:00Z" };
  const usd: ControlledSidecar = { dcc: "usd", sessionId: OWN, halted: false, state: () => state };
  const restarts: string[] = [];
  const supervisor: ControlledSupervisor & { restarts: string[] } = {
    restarts,
    shuttingDown: false,
    sidecars: () => [usd],
    get: (sessionId) => (sessionId === OWN ? usd : undefined),
    client: () => {
      throw new SupervisorError(`the usd sidecar of ${OWN} is respawning`);
    },
    recentCrashes: () => 2,
    restart: async (sessionId) => {
      restarts.push(sessionId);
      await new Promise((resolve) => setTimeout(resolve, 20));
    },
    ...overrides,
  };
  return supervisor;
}

describe("WorkerControl's refusals", () => {
  const problems: string[] = [];
  const control = (supervisor: ControlledSupervisor) =>
    new WorkerControl({ supervisor, target: TARGET, orchestrator: "host:1", onProblem: (line) => problems.push(line) });

  test("a ping that cannot be sent is a failed ping with its token, and the reply still lists the worker", async () => {
    const reply = await control(fake()).answer(SUBJECT("ping"), request({ verb: "ping" }));
    expect(reply!.workers).toEqual([
      expect.objectContaining({ dcc: "usd", session_id: OWN, crashes: 2, ping: { ok: false, detail: "NOT_RUNNING" } }),
    ]);
  });

  test("a verb unlike its subject is VERB_MISMATCH, and nothing restarts", async () => {
    const supervisor = fake();
    const reply = await control(supervisor).answer(SUBJECT("status"), request({ verb: "restart", dcc: "usd", target: TARGET }));
    expect(reply).toMatchObject({ error: { code: -32602, message: "INVALID_PARAMS", data: { detail: "VERB_MISMATCH" } } });
    expect(supervisor.restarts).toEqual([]);
  });

  test("while shutting down every verb is SHUTTING_DOWN", async () => {
    const reply = await control(fake({ shuttingDown: true })).answer(SUBJECT("status"), request({ verb: "status" }));
    expect(reply).toMatchObject({ error: { code: -32603, message: "INTERNAL_ERROR", data: { detail: "SHUTTING_DOWN" } } });
  });

  test("a restart that throws is RESTART_FAILED, its reason told to the person running the orchestrator", async () => {
    problems.length = 0;
    const supervisor = fake({ restart: async () => Promise.reject(new Error("the usd sidecar did not listen within 60000 ms")) });
    const reply = await control(supervisor).answer(SUBJECT("restart"), request({ verb: "restart", dcc: "usd", target: TARGET }));
    expect(reply).toMatchObject({ error: { code: -32603, message: "INTERNAL_ERROR", data: { detail: "RESTART_FAILED" } } });
    expect(problems).toEqual([`could not restart the usd sidecar of ${OWN} (cli:tester): the usd sidecar did not listen within 60000 ms`]);
  });

  test("two restarts of one sidecar at once are one restart", async () => {
    const supervisor = fake();
    const answering = control(supervisor);
    const replies = await Promise.all([
      answering.answer(SUBJECT("restart"), request({ verb: "restart", dcc: "usd", target: TARGET })),
      answering.answer(SUBJECT("restart"), request({ verb: "restart", dcc: "usd", target: TARGET })),
    ]);
    expect(supervisor.restarts).toEqual([OWN]);
    expect(replies.every((reply) => reply?.workers?.length === 1)).toBe(true);
  });

  test("what is not a WorkersRequest gets no answer (it has no id to answer), and the person is told", async () => {
    problems.length = 0;
    expect(await control(fake()).answer(SUBJECT("status"), bytes({ verb: "status" }))).toBeNull();
    expect(await control(fake()).answer(SUBJECT("status"), new TextEncoder().encode("not json"))).toBeNull();
    // A restart without a target is not a WorkersRequest either: it could restart every shot's.
    expect(await control(fake()).answer(SUBJECT("restart"), request({ verb: "restart", dcc: "usd" }))).toBeNull();
    expect(problems).toHaveLength(3);
    expect(problems[0]).toMatch(/is not a harness_control\.v1 WorkersRequest/);
  });
});

class Message implements BusMessage {
  readonly subject = "blender.layout.published";
  readonly deliveryCount = 1;
  readonly data: Uint8Array;
  readonly calls: string[] = [];
  constructor(data: Uint8Array) {
    this.data = data;
  }
  ack = () => void this.calls.push("ack");
  nak = () => void this.calls.push("nak");
  working = () => void this.calls.push("working");
  term = () => void this.calls.push("term");
}

test("a failed ping's detail is a token, never the error's text", () => {
  expect(pingFailure(new SupervisorError(`the usd sidecar of ${OWN} is starting`))).toBe("NOT_RUNNING");
  expect(pingFailure(new RpcCallError(0, "no answer to worker.ping within 5000 ms"))).toBe("TIMEOUT");
  expect(pingFailure(new RpcCallError(0, "the sidecar connection closed"))).toBe("DISCONNECTED");
  expect(pingFailure(new RpcCallError(-32005, "BUSY"))).toBe("BUSY");
  expect(pingFailure(new RpcCallError(-32000, "something went wrong"))).toBe("RPC_ERROR");
  expect(pingFailure(new Error("?"))).toBe("RPC_ERROR");
});

describe("one shot's orchestrator", () => {
  test("acks another shot's event unrun, and hands on its own shot's and what is not an envelope", async () => {
    const handled: Uint8Array[] = [];
    const gate = forShot({ handle: async (message) => void handled.push(message.data) }, TARGET);
    const other = new Message(bytes(envelope({ shot: { show: "TEST_SHOW", sequence: "sq020", shot: "sh010" } })));
    const own = new Message(bytes(envelope()));
    const junk = new Message(new TextEncoder().encode("{"));
    for (const message of [other, own, junk]) await gate.handle(message);
    expect(other.calls).toEqual(["ack"]);
    expect(handled).toEqual([own.data, junk.data]);
  });

  test("acks a decision for a tool unrun (ADR-046), and hands on an agent's decision of the same shot", async () => {
    const handled: Uint8Array[] = [];
    const gate = forShot({ handle: async (message) => void handled.push(message.data) }, TARGET);
    const decision = (topic: string, agent: string) =>
      new Message(
        bytes(
          envelope({
            topic,
            target_agent: agent,
            payload: {
              approval_id: "apr_0123456789abcdef0123456789",
              trace_id: "trc_test_sh010",
              session_id: "tool_sess_track_shot_TEST_SHOW_sq010_sh010",
              action_summary: "track v003",
              preview_uri: null,
              content_flags: [],
              expires_at: "2026-12-09T10:00:00Z",
              decision_by: "cli:tester",
              reason: null,
            },
          }),
        ),
      );
    const approved = decision("workflow.approved", "tool:track_shot");
    const rejected = decision("workflow.rejected", "tool:track_shot");
    const agents = decision("workflow.approved", "usd_agent");
    // A tool's name on an event that is no decision is not this gate's to pass over.
    const event = new Message(bytes(envelope({ target_agent: "tool:track_shot" })));
    expect(await gate.handle(approved)).toBe("tool_decision");
    expect(await gate.handle(rejected)).toBe("tool_decision");
    for (const message of [agents, event]) await gate.handle(message);
    expect(approved.calls).toEqual(["ack"]);
    expect(rejected.calls).toEqual(["ack"]);
    expect(handled).toEqual([agents.data, event.data]);
  });

  test("durable names are readable, unique per target, and hold no character NATS refuses", () => {
    const names = durableNames(TARGET);
    expect(names.events).toMatch(/^orchestrator_TEST_SHOW_sq010_sh010_[0-9a-f]{8}_events$/);
    expect(names.decisions).toBe(names.events.replace(/_events$/, "_decisions"));
    // `_` joins the parts, so a_b/c and a/b_c must still differ.
    expect(durableNames({ show: "a_b", sequence: "c", shot: "d" }).events).not.toBe(durableNames({ show: "a", sequence: "b_c", shot: "d" }).events);
    expect(durableNames({ show: "my show.v2", sequence: "sq>1", shot: "sh*1" }).events).toMatch(/^[A-Za-z0-9_-]+$/);
    // The shot's instance tells its sidecars' files from another shot's (Qwen on #18).
    expect(shotInstance({ show: "a_b", sequence: "c", shot: "d" })).not.toBe(shotInstance({ show: "a", sequence: "b_c", shot: "d" }));
    expect(shotInstance(TARGET)).toMatch(/^TEST_SHOW_sq010_sh010_[0-9a-f]{8}$/);
  });

  test("a sidecar's scratch dir and socket are named by its session and its shot (ADR-027)", () => {
    const instance = shotInstance(TARGET);
    const name = sidecarName(instance, "pi_sess_usd_TEST_SHOW_sq010_sh010");
    expect(name).toMatch(/^pi_sess_usd_TEST_SHOW_sq010_sh010_[0-9a-f]{8}$/);
    // Two sessions of a shot share neither, nor does one session id under two shots.
    expect(sidecarName(instance, ALT)).not.toBe(name);
    expect(sidecarName(shotInstance({ ...TARGET, sequence: "sq020" }), ALT)).not.toBe(sidecarName(instance, ALT));
    // A session id is the host's to check; whatever it holds, the name is one file name.
    expect(sidecarName(instance, "a/b\\c d")).toMatch(/^a-b-c-d_[0-9a-f]{8}$/);
    // A Unix socket path must fit sun_path: a long name falls back to a hash of it.
    expect(socketPath("/tmp", name)).toBe(`/tmp/pi-${name}.sock`.replaceAll("/", sep));
    const long = sidecarName(instance, "pi_sess_comfyui_A_VERY_LONG_FEATURE_PROJECT_NAME_2027_DIRECTORS_CUT_sq0100_previs_sh0100_comp_alt");
    const fallback = socketPath("/tmp", long);
    expect(Buffer.byteLength(fallback)).toBeLessThanOrEqual(103);
    expect(fallback).toMatch(/pi-[0-9a-f]{16}\.sock$/);
    expect(socketPath("/tmp", `${long}x`)).not.toBe(fallback);
  });

  test("sameHostPath: one Windows file in any case and with either slash; elsewhere as written", () => {
    expect(sameHostPath("Z:/shows/SHOW/a.usda", "z:\\Shows\\SHOW\\A.usda", "win32")).toBe(true);
    expect(sameHostPath("Z:/shows/SHOW/a.usda", "Z:/shows/SHOW/b.usda", "win32")).toBe(false);
    expect(sameHostPath("/shows/SHOW/a.usda", "/shows/show/a.usda", "linux")).toBe(false);
    expect(sameHostPath("/shows/a.usda", "/shows/a.usda", "linux")).toBe(true);
    expect(sameHostPath(undefined, "/shows/a.usda", "linux")).toBe(false);
  });

  test("--target is show/sequence/shot", () => {
    expect(parseTarget("TEST_SHOW/sq010/sh010")).toEqual(TARGET);
    for (const bad of ["TEST_SHOW/sq010", "a/b/c/d", "a//c", ""]) expect(parseTarget(bad)).toBeNull();
  });
});

