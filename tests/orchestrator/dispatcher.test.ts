// The session dispatcher (spec 5.2, 5.11) against a scripted host and bus message.
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { AuditEntry, type EventEnvelope, type PiDccAppState, type ProcessedKeyStatus } from "@vfx-harness/contracts";
import { afterEach, describe, expect, test } from "vitest";
import {
  AuditLog,
  type BusMessage,
  Dispatcher,
  type DispatcherOptions,
  LeaseHeldError,
  type SessionHost,
  SidecarBusyError,
  newAppState,
} from "../../packages/orchestrator/src/index.ts";
import { bytes, envelope } from "./envelopes.ts";

class Message implements BusMessage {
  readonly subject: string;
  readonly data: Uint8Array;
  readonly deliveryCount: number;
  readonly calls: string[] = [];
  constructor(data: unknown, deliveryCount = 1, subject = "blender.layout.published") {
    this.subject = subject;
    this.data = data instanceof Uint8Array ? data : bytes(data);
    this.deliveryCount = deliveryCount;
  }
  ack(): void {
    this.calls.push("ack");
  }
  nak(delayMs?: number): void {
    this.calls.push(`nak:${delayMs}`);
  }
  working(): void {
    this.calls.push("working");
  }
  term(reason?: string): void {
    this.calls.push(`term:${reason}`);
  }
}

class Host implements SessionHost {
  state: PiDccAppState | null = null;
  recorded: [string, ProcessedKeyStatus][] = [];
  turns: string[] = [];
  turn: (envelope: EventEnvelope, signals: { working: () => void }) => Promise<void> = async () => {};
  prepareError: Error | null = null;
  /** Called by `prepare` with the signals it was given. */
  preparing: (signals: { working: () => void }) => void = () => {};

  async prepare(_e: EventEnvelope, signals: { working: () => void }): Promise<PiDccAppState | null> {
    this.preparing(signals);
    if (this.prepareError) throw this.prepareError;
    return this.state ?? null;
  }
  async recordKey(e: EventEnvelope, status: ProcessedKeyStatus): Promise<void> {
    this.recorded.push([e.durability.idempotency_key, status]);
  }
  async runTurn(e: EventEnvelope, signals: { working: () => void }): Promise<void> {
    this.turns.push(e.durability.idempotency_key);
    await this.turn(e, signals);
  }
}

const dirs: string[] = [];
afterEach(() => {
  for (const dir of dirs.splice(0)) rmSync(dir, { recursive: true, force: true });
});

function setup(options: Partial<DispatcherOptions> = {}) {
  const dir = mkdtempSync(join(tmpdir(), "vfx-disp-"));
  dirs.push(dir);
  const audit = new AuditLog({ dir });
  const host = new Host();
  const letters: { subject: string; reason: string; detail: unknown }[] = [];
  const dispatcher = new Dispatcher({
    host,
    audit,
    deadLetters: { publish: async (message, reason, detail) => void letters.push({ subject: message.subject, reason, detail }) },
    ...options,
  });
  const lines = () =>
    readFileSync(audit.path, "utf8")
      .trimEnd()
      .split("\n")
      .map((line) => AuditEntry.parse(JSON.parse(line)));
  return { host, dispatcher, letters, lines };
}

function stateWith(key?: string, inFlight = false): PiDccAppState {
  const s = newAppState({
    sessionId: "pi_sess_usd_sh010",
    dcc: "usd",
    envelope: envelope(),
    ownerId: "host:1",
    now: new Date("2026-12-08T10:00:00Z"),
    leaseTtlSec: 120,
    sidecar: { endpoint: "tcp://127.0.0.1:1", pid: null, status: "warm", last_ping_at: "2026-12-08T10:00:00Z" },
  });
  if (key) s.processed_keys[key] = { status: "completed", completed_at: "2026-12-08T10:00:00Z" };
  if (inFlight) {
    s.in_flight.push({ task_id: "t", trace_id: "trc", kind: "cook", started_at: "2026-12-08T10:00:00Z", timeout_sec: 60, status: "running" });
  }
  return s;
}

describe("Dispatcher", () => {
  test("an event runs one turn, gets working() from progress, and is acked", async () => {
    const { host, dispatcher, lines } = setup();
    host.turn = async (_e, signals) => signals.working();
    const message = new Message(envelope());
    expect(await dispatcher.handle(message)).toBe("completed");
    expect(message.calls).toEqual(["working", "ack"]);
    expect(lines().map((line) => line.kind)).toEqual(["event_received"]);
    expect(lines()[0]).toMatchObject({ trace_id: "trc_test_sh010", session_id: "pi_sess_usd_sh010" });
  });

  test("hop_count over max_hops is dead-lettered without a turn (6 hops halt at 5)", async () => {
    const { host, dispatcher, letters, lines } = setup();
    const message = new Message(envelope({ hop_count: 6 }));
    expect(await dispatcher.handle(message)).toBe("dead_lettered");
    expect(host.turns).toEqual([]);
    expect(message.calls).toEqual(["term:max_hops_exceeded"]);
    expect(letters).toEqual([{ subject: "blender.layout.published", reason: "max_hops_exceeded", detail: { hop_count: 6, max_hops: 5 } }]);
    expect(lines().at(-1)).toMatchObject({ kind: "dlq_routed", level: "error", trace_id: "trc_test_sh010" });
    expect(await dispatcher.handle(new Message(envelope({ hop_count: 5 })))).toBe("completed");
  });

  test("a message that is not an envelope is dead-lettered", async () => {
    const { dispatcher, letters } = setup();
    expect(await dispatcher.handle(new Message(new TextEncoder().encode("{not json")))).toBe("dead_lettered");
    expect(await dispatcher.handle(new Message({ spec_version: "1.0" }))).toBe("dead_lettered");
    expect(letters.map((letter) => letter.reason)).toEqual(["invalid_envelope", "invalid_envelope"]);
  });

  test("a second message for a busy session is handed back with its backoff; other sessions go on", async () => {
    const { host, dispatcher } = setup();
    let release = () => {};
    host.turn = (e) =>
      e.durability.session_id === "pi_sess_usd_sh010" ? new Promise<void>((done) => (release = done)) : Promise.resolve();
    const first = dispatcher.handle(new Message(envelope()));
    await new Promise((done) => setTimeout(done, 10));
    const again = new Message(envelope({ key: "sh010:layout:usd:v001:other", backoff_ms: 2500 }));
    expect(await dispatcher.handle(again)).toBe("busy");
    expect(again.calls).toEqual(["nak:2500"]);
    // Each hand-back waits longer than the last: backoff_ms times the delivery, 1 s to 60 s.
    const waits = async (backoff_ms: number, delivery: number) => {
      const message = new Message(envelope({ key: "sh010:layout:usd:v001:other", backoff_ms }), delivery);
      expect(await dispatcher.handle(message)).toBe("busy");
      return message.calls;
    };
    expect(await waits(2500, 3)).toEqual(["nak:7500"]);
    expect(await waits(2500, 200)).toEqual(["nak:60000"]);
    expect(await waits(0, 7)).toEqual(["nak:1000"]);
    const other = new Message(envelope({ session: "pi_sess_usd_sh020", key: "sh020:layout:usd:v001:stage_layout" }));
    expect(await dispatcher.handle(other)).toBe("completed");
    release();
    expect(await first).toBe("completed");
    expect(dispatcher.activeSessions.size).toBe(0);
  });

  test("an event that waits behind another of its session has a line that says so, once", async () => {
    const { host, dispatcher, lines } = setup();
    let release = () => {};
    host.turn = () => new Promise<void>((done) => (release = done));
    const running = dispatcher.handle(new Message(envelope()));
    const key = "sh010:layout:usd:v001:other";
    for (const delivery of [1, 2, 3]) expect(await dispatcher.handle(new Message(envelope({ key }), delivery))).toBe("busy");
    // The event under way, delivered again: it is not waiting.
    expect(await dispatcher.handle(new Message(envelope(), 2))).toBe("busy");
    release();
    await running;
    expect(lines().map((line) => [line.idempotency_key, line.data])).toEqual([
      ["sh010:layout:usd:v001:stage_layout", { topic: "blender.layout.published", attempt: 1, delivery: 1 }],
      [key, { topic: "blender.layout.published", delivery: 1, waits: true }],
    ]);
  });

  test("a key already in processed_keys is acked without a turn", async () => {
    const { host, dispatcher } = setup();
    host.state = stateWith("sh010:layout:usd:v001:stage_layout");
    const message = new Message(envelope());
    expect(await dispatcher.handle(message)).toBe("duplicate");
    expect(message.calls).toEqual(["ack"]);
    expect(host.turns).toEqual([]);
  });

  test("a schedule tick while work is in flight: skip records the key and acks, queue naks 15 s", async () => {
    const tick = () => envelope({ topic: "schedule.usd.asset_validate", key: "sh010:usd_validate:2026-12-08T10" });
    const skip = setup();
    skip.host.state = stateWith(undefined, true);
    const skipped = new Message(tick());
    expect(await skip.dispatcher.handle(skipped)).toBe("skipped");
    expect(skipped.calls).toEqual(["ack"]);
    expect(skip.host.recorded).toEqual([["sh010:usd_validate:2026-12-08T10", "skipped"]]);

    const queue = setup({ overlapPolicy: () => "queue" });
    queue.host.state = stateWith(undefined, true);
    const queued = new Message(tick());
    expect(await queue.dispatcher.handle(queued)).toBe("queued");
    expect(queued.calls).toEqual(["nak:15000"]);
    expect(queue.host.turns).toEqual([]);

    // A bus event (not schedule.*) is not held back by in-flight work.
    expect(await queue.dispatcher.handle(new Message(envelope()))).toBe("completed");
  });

  test("a call held for approval is not work in flight: the next tick runs (ADR-025)", async () => {
    const tick = () => envelope({ topic: "schedule.usd.asset_validate", key: "sh010:usd_validate:2026-12-08T11" });
    const queue = setup({ overlapPolicy: () => "queue" });
    const state = stateWith();
    state.in_flight.push({ task_id: "t", trace_id: "trc", kind: "export", started_at: "2026-12-08T10:00:00Z", timeout_sec: 86400, status: "awaiting_approval" });
    queue.host.state = state;
    const message = new Message(tick());
    expect(await queue.dispatcher.handle(message)).toBe("completed");
    expect(queue.host.turns).toHaveLength(1);
  });

  test("a failed turn is naked with backoff_ms * attempt, then dead-lettered at max_attempts", async () => {
    const { host, dispatcher, letters, lines } = setup();
    host.turn = async () => {
      throw new Error("the model is down");
    };
    const first = new Message(envelope({ backoff_ms: 1000 }), 1);
    expect(await dispatcher.handle(first)).toBe("retry");
    expect(first.calls).toEqual(["nak:1000"]);
    const second = new Message(envelope({ backoff_ms: 1000 }), 2);
    expect(await dispatcher.handle(second)).toBe("retry");
    expect(second.calls).toEqual(["nak:2000"]);
    const third = new Message(envelope({ backoff_ms: 1000 }), 3);
    expect(await dispatcher.handle(third)).toBe("dead_lettered");
    expect(third.calls).toEqual(["term:max_attempts_exceeded"]);
    expect(letters[0]).toMatchObject({ reason: "max_attempts_exceeded", detail: { attempt: 3, error: "the model is down" } });
    expect(host.recorded).toEqual([["sh010:layout:usd:v001:stage_layout", "failed"]]);
    expect(lines().filter((line) => line.outcome === "error")).toHaveLength(2);
    // An envelope republished at attempt 2 counts from there.
    expect(await dispatcher.handle(new Message(envelope({ attempt: 3 }), 1))).toBe("dead_lettered");
  });

  test("a lease held by another live host naks without counting as a failure", async () => {
    const { host, dispatcher, letters } = setup();
    host.prepareError = new LeaseHeldError("leased to other:2");
    const message = new Message(envelope({ backoff_ms: 700 }), 3);
    expect(await dispatcher.handle(message)).toBe("lease_held");
    expect(message.calls).toEqual(["nak:2100"]);
    expect(letters).toEqual([]);
  });

  test("hand-backs are not tries: after many deliveries a failing event still gets max_attempts of them (ADR-028)", async () => {
    const { host, dispatcher, letters, lines } = setup();
    const event = () => envelope({ backoff_ms: 1000 });
    // Deliveries 1 to 6: another process holds the lease, then the session's sidecar is locked.
    host.prepareError = new LeaseHeldError("leased to other:2");
    for (let delivery = 1; delivery <= 3; delivery++) expect(await dispatcher.handle(new Message(event(), delivery))).toBe("lease_held");
    host.prepareError = new SidecarBusyError("the usd sidecar of pi_sess_usd_sh010 is still locked");
    for (let delivery = 4; delivery <= 6; delivery++) {
      const message = new Message(event(), delivery);
      expect(await dispatcher.handle(message)).toBe("busy");
      expect(message.calls).toEqual([`nak:${1000 * delivery}`]);
    }
    expect(letters).toEqual([]);
    // Deliveries 7 to 9 fail: tries 1, 2 and 3, whatever the bus counted.
    host.prepareError = null;
    host.turn = async () => {
      throw new Error("the model is down");
    };
    const seventh = new Message(event(), 7);
    expect(await dispatcher.handle(seventh)).toBe("retry");
    expect(seventh.calls).toEqual(["nak:1000"]);
    const eighth = new Message(event(), 8);
    expect(await dispatcher.handle(eighth)).toBe("retry");
    expect(eighth.calls).toEqual(["nak:2000"]);
    expect(await dispatcher.handle(new Message(event(), 9))).toBe("dead_lettered");
    expect(letters).toMatchObject([{ reason: "max_attempts_exceeded", detail: { attempt: 3 } }]);
    expect(lines().filter((line) => line.kind === "event_received" && line.outcome !== "error").map((line) => line.data)).toContainEqual(
      { topic: "blender.layout.published", attempt: 1, delivery: 7 },
    );
    // Dead-lettered: the count is forgotten, and the same key sent again starts at try 1.
    const again = new Message(event(), 1);
    expect(await dispatcher.handle(again)).toBe("retry");
    expect(again.calls).toEqual(["nak:1000"]);
  });

  test("a failure of one event counts against no other: the count is by session and key", async () => {
    const { host, dispatcher } = setup();
    host.turn = async (e) => {
      if (e.durability.idempotency_key.endsWith(":bad")) throw new Error("no");
    };
    const bad = () => new Message(envelope({ key: "sh010:layout:usd:v001:bad", backoff_ms: 1000 }));
    expect(await dispatcher.handle(bad())).toBe("retry");
    expect(await dispatcher.handle(bad())).toBe("retry");
    // Another key of the session, and the same key in another session, are at their first try.
    expect(await dispatcher.handle(new Message(envelope()))).toBe("completed");
    host.turn = async () => {
      throw new Error("no");
    };
    const elsewhere = new Message(envelope({ session: "pi_sess_usd_sh020", key: "sh010:layout:usd:v001:bad", backoff_ms: 1000 }));
    expect(await dispatcher.handle(elsewhere)).toBe("retry");
    expect(elsewhere.calls).toEqual(["nak:1000"]);
  });

  test("on the bus's last delivery a hand-back or a retry is dead-lettered instead of dropped (ADR-028)", async () => {
    const hold = setup({ maxDeliver: 4 });
    hold.host.prepareError = new LeaseHeldError("leased to other:2");
    const early = new Message(envelope(), 3);
    expect(await hold.dispatcher.handle(early)).toBe("lease_held");
    const last = new Message(envelope(), 4);
    expect(await hold.dispatcher.handle(last)).toBe("dead_lettered");
    expect(last.calls).toEqual(["term:max_deliveries_exceeded"]);
    expect(hold.letters).toEqual([
      { subject: "blender.layout.published", reason: "max_deliveries_exceeded", detail: { deliveries: 4, outcome: "lease_held" } },
    ]);
    // The session is another process's to write: the key is not recorded here.
    expect(hold.host.recorded).toEqual([]);
    expect(hold.lines().at(-1)).toMatchObject({ kind: "dlq_routed", data: { reason: "max_deliveries_exceeded", deliveries: 4 } });

    // Busy behind another event of its session, on the last delivery.
    const busy = setup({ maxDeliver: 4 });
    let release = () => {};
    busy.host.turn = () => new Promise<void>((done) => (release = done));
    const running = busy.dispatcher.handle(new Message(envelope()));
    await new Promise((done) => setTimeout(done, 10));
    const behind = new Message(envelope({ key: "sh010:layout:usd:v001:other" }), 4);
    expect(await busy.dispatcher.handle(behind)).toBe("dead_lettered");
    expect(busy.letters).toMatchObject([{ reason: "max_deliveries_exceeded", detail: { outcome: "busy" } }]);
    expect(busy.host.recorded).toEqual([["sh010:layout:usd:v001:other", "failed"]]);
    release();
    await running;

    // A queued tick and a failed first try, each on the last delivery.
    const queue = setup({ maxDeliver: 4, overlapPolicy: () => "queue" });
    queue.host.state = stateWith(undefined, true);
    const tick = new Message(envelope({ topic: "schedule.usd.asset_validate", key: "sh010:usd_validate:2026-12-08T10" }), 4);
    expect(await queue.dispatcher.handle(tick)).toBe("dead_lettered");
    expect(queue.letters).toMatchObject([{ reason: "max_deliveries_exceeded", detail: { outcome: "queued" } }]);
    const fail = setup({ maxDeliver: 4 });
    fail.host.turn = async () => {
      throw new Error("the model is down");
    };
    const failed = new Message(envelope(), 4);
    expect(await fail.dispatcher.handle(failed)).toBe("dead_lettered");
    expect(fail.letters).toMatchObject([
      { reason: "max_deliveries_exceeded", detail: { deliveries: 4, outcome: "retry", attempt: 1, error: "the model is down" } },
    ]);

    // A turn that completes on the last delivery is acked like any other.
    const fine = setup({ maxDeliver: 4 });
    const done = new Message(envelope(), 4);
    expect(await fine.dispatcher.handle(done)).toBe("completed");
    expect(done.calls).toEqual(["ack"]);
    expect(fine.letters).toEqual([]);
  });

  test("the event under way, delivered again on its last delivery, is not dead-lettered under its own turn (Grok on #22)", async () => {
    const { host, dispatcher, letters } = setup({ maxDeliver: 4 });
    let finish: (error?: Error) => void = () => {};
    host.turn = () => new Promise<void>((done, fail) => (finish = (error) => (error ? fail(error) : done())));
    // Delivery 1 is in its turn when the ack wait runs out: the bus delivers the message again.
    const first = new Message(envelope({ backoff_ms: 1000 }), 1);
    const running = dispatcher.handle(first);
    await new Promise((done) => setTimeout(done, 10));
    const again = new Message(envelope({ backoff_ms: 1000 }), 4);
    expect(await dispatcher.handle(again)).toBe("busy");
    expect(again.calls).toEqual(["nak:4000"]);
    expect(letters).toEqual([]);
    expect(host.recorded).toEqual([]);
    // The turn completes: acked, and never called failed.
    finish();
    expect(await running).toBe("completed");
    expect(first.calls).toEqual(["ack"]);
    expect(host.recorded).toEqual([]);

    // The same, and the turn fails: the bus has no delivery left for a retry, so it is dead-lettered now.
    const failing = new Message(envelope({ key: "sh010:layout:usd:v001:other", backoff_ms: 1000 }), 1);
    const failed = dispatcher.handle(failing);
    await new Promise((done) => setTimeout(done, 10));
    expect(await dispatcher.handle(new Message(envelope({ key: "sh010:layout:usd:v001:other", backoff_ms: 1000 }), 4))).toBe("busy");
    finish(new Error("the model is down"));
    expect(await failed).toBe("dead_lettered");
    expect(letters).toMatchObject([{ reason: "max_deliveries_exceeded", detail: { deliveries: 4, outcome: "retry", attempt: 1 } }]);
    expect(host.recorded).toEqual([["sh010:layout:usd:v001:other", "failed"]]);
  });

  test("prepare gets the working signal, so a wait in it extends the ack wait", async () => {
    const { host, dispatcher } = setup();
    host.preparing = (signals) => signals.working();
    const message = new Message(envelope());
    expect(await dispatcher.handle(message)).toBe("completed");
    expect(message.calls).toEqual(["working", "ack"]);
  });

  test("a long prepare keeps the ack wait extended on a timer, which stops with it (Copilot on #31)", async () => {
    const pause = (ms: number) => new Promise((done) => setTimeout(done, ms));
    const { host, dispatcher } = setup({ workingIntervalMs: 50 });
    // A start and an open, neither of which says anything while it runs.
    host.prepare = async () => {
      await pause(330);
      return null;
    };
    const message = new Message(envelope());
    let duringTurn = -1;
    host.turn = async () => {
      const before = message.calls.length;
      await pause(200);
      duringTurn = message.calls.length - before;
    };
    expect(await dispatcher.handle(message)).toBe("completed");
    expect(message.calls.filter((call) => call === "working").length).toBeGreaterThanOrEqual(3);
    // The turn has its own signal (worker.progress, 5.4): the timer is prepare's alone.
    expect(duringTurn).toBe(0);
    expect(message.calls.at(-1)).toBe("ack");

    // A prepare that fails stops the timer too, and a signal the bus refuses fails nothing.
    const failing = new Message(envelope({ key: "sh010:layout:usd:v001:other" }));
    failing.working = () => {
      failing.calls.push("working");
      throw new Error("the connection is closed");
    };
    host.prepare = async () => {
      await pause(130);
      throw new Error("the sidecar did not start");
    };
    expect(await dispatcher.handle(failing)).toBe("retry");
    const settled = failing.calls.length;
    expect(failing.calls.filter((call) => call === "working").length).toBeGreaterThanOrEqual(1);
    await pause(150);
    expect(failing.calls).toHaveLength(settled);
  });

  test("when the dead-letter queue cannot be reached the message is naked, not lost", async () => {
    const { dispatcher } = setup({
      deadLetters: {
        publish: async () => {
          throw new Error("no bus");
        },
      },
      defaultBackoffMs: 900,
    });
    const message = new Message(envelope({ hop_count: 9 }));
    expect(await dispatcher.handle(message)).toBe("retry");
    expect(message.calls).toEqual(["nak:900"]);
  });
});
