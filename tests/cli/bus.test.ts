// The bjorn CLI on a live JetStream (spec 5.8, 5.10, ADR-025): `bjorn run` publishes the
// recipe's envelope to VFX_EVENTS, `bjorn approve` finds an open request on VFX_APPROVALS and
// answers it, and the orchestrator's consumer on VFX_APPROVALS hands the decision on; a tool asks
// with `bjorn approval request` and learns the decision with `bjorn approval wait` (ADR-046).
//
// Needs `pnpm bus:up`; SKIP_NATS_TESTS=1 skips it (see tests/contract/jetstream.test.ts).
import { randomUUID } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import { createModels } from "@earendil-works/pi-ai/models";
import { Harness, createRegistry } from "@earendil-works/pi-durable";
import { openNodeSqliteStorage } from "@earendil-works/pi-durable/storage/sqlite/node";
import { type ConsumerConfig, type JetStreamClient, type JetStreamManager, jetstream, jetstreamManager } from "@nats-io/jetstream";
import { type NatsConnection, connect } from "@nats-io/transport-node";
import { AuditEntry, EventEnvelope, PiDccAppState } from "@vfx-harness/contracts";
import { afterAll, beforeAll, describe, expect, test, vi } from "vitest";
import { readApprovals } from "../../packages/cli/src/approve.ts";
import { type Io, bjorn } from "../../packages/cli/src/cli.ts";
import { printableNatsUrl } from "../../packages/cron-bridge/src/index.ts";
import { approvalMessages } from "../orchestrator/envelopes.ts";
import {
  AppStateDoc,
  Dispatcher,
  JetStreamDeadLetters,
  type SessionHost,
  approvalRequest,
  consumeEvents,
  currentPlatform,
  jetStreamApprovals,
} from "../../packages/orchestrator/src/index.ts";

const url = process.env.NATS_URL ?? `nats://127.0.0.1:${process.env.NATS_PORT || "4222"}`;
const consumerDefaults: Partial<ConsumerConfig> = JSON.parse(
  readFileSync(new URL("../../infra/nats/consumer-defaults.json", import.meta.url), "utf8"),
);
const SLAPCOMP = new URL("../../recipes/nightly_slapcomp.yaml", import.meta.url);

describe.skipIf(process.env.SKIP_NATS_TESTS === "1")("the bjorn CLI on a live bus", { timeout: 30_000 }, () => {
  let nc: NatsConnection;
  let js: JetStreamClient;
  let jsm: JetStreamManager;
  let dir: string;
  const run = randomUUID().replaceAll("-", "").slice(0, 12);
  const topic = `schedule.cli_test_${run}.slapcomp`;
  const durable = `cli_test_${run}`;
  /** VFX_APPROVALS messages this test wrote, deleted afterwards (the stream is shared). */
  const approvalSeqs: number[] = [];
  /** The approval ids of the tools' requests the CLI itself published here, deleted the same way. */
  const toolIds = new Set<string>();
  /** Publish a request, noting the message by the bus's own answer: the last on the subject may be another's. */
  const publishRequest = (request: EventEnvelope) =>
    jetStreamApprovals({
      ...js,
      publish: async (...args: Parameters<JetStreamClient["publish"]>) => {
        const ack = await js.publish(...args);
        approvalSeqs.push(ack.seq);
        return ack;
      },
    } as JetStreamClient).publish(request);

  const streams = () => {
    const out: string[] = [];
    const err: string[] = [];
    const io: Io = { out: (line) => out.push(line), err: (line) => err.push(line), env: { NATS_URL: url, BJORN_USER: "tester" }, now: () => new Date() };
    return { io, out, err };
  };

  beforeAll(async () => {
    try {
      nc = await connect({ servers: url, timeout: 5000, reconnect: false });
    } catch (cause) {
      throw new Error(`NATS is not reachable at ${printableNatsUrl(url)}: run \`pnpm bus:up\` (or set SKIP_NATS_TESTS=1)`, { cause });
    }
    js = jetstream(nc);
    jsm = await jetstreamManager(nc);
    dir = mkdtempSync(join(tmpdir(), "harness-bus-"));
  });

  afterAll(async () => {
    // Leave the dev bus as it was found.
    await jsm?.streams.purge("VFX_EVENTS", { filter: topic }).catch(() => {});
    await jsm?.consumers.delete("VFX_APPROVALS", durable).catch(() => {});
    if (jsm !== undefined) approvalSeqs.push(...(await approvalMessages(js, jsm, (id) => toolIds.has(id))));
    for (const seq of approvalSeqs) await jsm?.streams.deleteMessage("VFX_APPROVALS", seq).catch(() => {});
    await nc?.close();
    if (dir) rmSync(dir, { recursive: true, force: true });
  });

  test("bjorn run publishes the recipe's envelope once, with its key as Nats-Msg-Id", async () => {
    const recipe = join(dir, "slapcomp.yaml");
    writeFileSync(recipe, readFileSync(SLAPCOMP, "utf8").replace("topic: \"schedule.nuke.dailies_slapcomp\"", `topic: "${topic}"`));
    const { io, out, err } = streams();
    const argv = ["run", "--recipe", recipe, "--param", "show=TEST_SHOW", "--param", "sequence=sq010", "--param", "shot=sh010", "--param", "frame_range=1001-1010"];
    expect(await bjorn(argv, io)).toBe(0);
    expect(err).toEqual([]);
    expect(out[0]).toMatch(new RegExp(`^published evt_[0-9a-f]{26} on ${topic.replaceAll(".", "\\.")}$`));
    expect(out.join("\n")).toContain("waits for approval: bjorn approve trc_nightly_slapcomp_TEST_SHOW_sq010_sh010_");

    const stored = await jsm.streams.getMessage("VFX_EVENTS", { last_by_subj: topic });
    const envelope = EventEnvelope.parse(JSON.parse(new TextDecoder().decode(stored!.data)));
    expect(stored!.header?.get("Nats-Msg-Id")).toBe(envelope.durability.idempotency_key);
    expect(envelope).toMatchObject({
      routing: { source_agent: "harness_cli", target_agent: "nuke_agent" },
      durability: { session_id: "pi_sess_nuke_TEST_SHOW_sq010_sh010" },
      governance: { initiator: "cli:tester", requires_approval: true },
      payload: { recipe: "nightly_slapcomp", parameters: { frame_range: [1001, 1010] } },
    });
    expect(envelope.durability.idempotency_key).toMatch(/^sh010:nightly_slapcomp:nuke:[0-9a-f]{26}:run$/);

    // With --json the answer is one document, and --via signs the run (ADR-040).
    const panel = streams();
    expect(await bjorn([...argv, "--json", "--via", "cockpit"], panel.io)).toBe(0);
    expect(panel.out).toHaveLength(1);
    const sent = EventEnvelope.parse(JSON.parse(new TextDecoder().decode((await jsm.streams.getMessage("VFX_EVENTS", { last_by_subj: topic }))!.data)));
    expect(JSON.parse(panel.out[0]!)).toEqual({
      event_id: sent.event_id,
      topic,
      trace_id: sent.trace.trace_id,
      session_id: "pi_sess_nuke_TEST_SHOW_sq010_sh010",
      idempotency_key: sent.durability.idempotency_key,
      requires_approval: true,
    });
    expect(sent.event_id).not.toBe(envelope.event_id);
    expect(sent.governance.initiator).toBe("cockpit:tester");
  });

  test("workers restart --json: answers to its first asking that are not replies are counted, not taken for silence", async () => {
    // Something on the control subject that answers this test's shot with what is no reply.
    const shot = `sh_${run}`;
    const responder = nc.subscribe("harness.control.workers.status", {
      callback: (_error, message) => {
        try {
          if ((JSON.parse(new TextDecoder().decode(message.data)) as { target?: { shot?: string } }).target?.shot === shot) message.respond(new TextEncoder().encode("not a reply"));
        } catch {
          // not ours
        }
      },
    });
    try {
      const { io, out, err } = streams();
      expect(await bjorn(["workers", "restart", "usd", "--target", `TEST_SHOW/sq010/${shot}`, "--json"], io)).toBe(1);
      expect(out.map((line) => JSON.parse(line))).toEqual([{ replies: [], malformed: 1 }]);
      expect(err.join("\n")).toContain("1 answer was not a harness_control.v1 reply");
    } finally {
      responder.unsubscribe();
    }
  });

  test("a bus that refuses the publish (no stream takes the topic) is one line and exit 2, not a stack", async () => {
    const recipe = join(dir, "nowhere.yaml");
    writeFileSync(recipe, readFileSync(SLAPCOMP, "utf8").replace("topic: \"schedule.nuke.dailies_slapcomp\"", `topic: "nowhere.cli_test_${run}.slapcomp"`));
    const { io, out, err } = streams();
    const argv = ["run", "--recipe", recipe, "--param", "show=TEST_SHOW", "--param", "sequence=sq010", "--param", "shot=sh010", "--param", "frame_range=1001-1010"];
    expect(await bjorn(argv, io)).toBe(2);
    expect(out).toEqual([]);
    expect(err).toHaveLength(1);
    expect(err[0]).toMatch(/^bjorn: the bus refused it: .*pnpm bus:up/);
  });

  test("schedule run-now publishes the minute's envelopes with the bridge's keys, once", async () => {
    const recipe = join(dir, "slapcomp.yaml");
    const schedulesPath = join(dir, "schedules.json");
    writeFileSync(
      schedulesPath,
      JSON.stringify({
        schedules: [
          {
            id: `cli_test_${run}`,
            cron: "30 7 * * 1-5",
            timezone: "UTC",
            overlap_policy: "queue",
            topic,
            target_agent: "nuke_agent",
            session_template: "pi_sess_nuke_{{shot}}",
            idempotency_template: "{{shot}}:{{schedule_id}}:{{fire_iso_day}}",
            auth_scope: ["nuke:read_update", "nuke:preview_render"],
            requires_approval: true,
            targets: [{ show: "TEST_SHOW", sequence: "sq010", shot: "sh020" }],
            recipe: { path: "slapcomp.yaml", parameters: { frame_range: "1001-1002" } },
          },
        ],
      }),
    );
    writeFileSync(recipe, readFileSync(SLAPCOMP, "utf8").replace("topic: \"schedule.nuke.dailies_slapcomp\"", `topic: "${topic}"`));
    const first = streams();
    expect(await bjorn(["schedule", "run-now", `cli_test_${run}`, "--schedules", schedulesPath], first.io)).toBe(0);
    expect(first.out[0]).toMatch(new RegExp(`^published: sh020:cli_test_${run}:[0-9]{4}-[0-9]{2}-[0-9]{2} \\(trace trc_cli_test_${run}_`));
    expect(first.out.join("\n")).toContain("the session drops it as a duplicate");
    const second = streams();
    expect(await bjorn(["schedule", "run-now", `cli_test_${run}`, "--schedules", schedulesPath], second.io)).toBe(0);
    expect(second.out[0]).toMatch(/^already on the bus: sh020:/);
    const stored = await jsm.streams.getMessage("VFX_EVENTS", { last_by_subj: topic });
    const envelope = EventEnvelope.parse(JSON.parse(new TextDecoder().decode(stored!.data)));
    expect(envelope).toMatchObject({
      routing: { source_agent: "cron_bridge" },
      governance: { initiator: `schedule:cli_test_${run}` },
      payload: { recipe: "nightly_slapcomp", parameters: { shot: "sh020", frame_range: [1001, 1002] } },
    });
  });

  test("a held call asked for with a new expiry reaches the bus and is the one offered; the same request again is dropped", async () => {
    const trace = `trc_cli_test_${run}_anew`;
    const at = (seconds: number) => new Date(Date.now() + seconds * 1000);
    const asked = (made: Date, until: Date) =>
      approvalRequest(
        {
          approval_id: `apr_${run}${"a".repeat(14)}`,
          agent: "nuke_agent",
          parent_event_id: `evt_${run}_anew`,
          trace_id: trace,
          hop_count: 0,
          max_hops: 5,
          session_id: "pi_sess_nuke_sh010",
          max_attempts: 3,
          backoff_ms: 5000,
          ttl_sec: 3600,
          pipeline: { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" },
          governance: { initiator: "cli:tester", auth_scope: [], requires_approval: true, routing_policy: "allow_cloud_escalation", content_flags: [] },
          action_summary: "render /Anew (1001-1010)",
          preview_uri: null,
          expires_at: until.toISOString().replace(/\.[0-9]{3}Z$/, "Z"),
        },
        made,
      );
    // All within the bus's duplicate window: sent again just before it ran out, then asked for anew.
    const ranOut = at(-60);
    const first = asked(at(-120), ranOut);
    const anew = asked(at(0), at(60));
    expect(await publishRequest(first)).toEqual({ duplicate: false });
    expect(await publishRequest(asked(at(-90), ranOut))).toEqual({ duplicate: true });
    expect(await publishRequest(anew)).toEqual({ duplicate: false });
    expect(await publishRequest(anew)).toEqual({ duplicate: true });
    const listed = streams();
    expect(await bjorn(["approve", "--json"], listed.io)).toBe(0);
    const open = (JSON.parse(listed.out[0]!) as { open: { trace_id: string; expires_at: string }[] }).open;
    expect(open.filter((item) => item.trace_id === trace).map((item) => item.expires_at)).toEqual([anew.payload.expires_at]);
  });

  test("bjorn approve lists the open request, answers it, and the orchestrator's consumer gets the answer", async () => {
    const trace = `trc_cli_test_${run}`;
    const approval = `apr_${run}${"0".repeat(14)}`;
    // The preview the agent rendered before its call was held, as the Nuke worker names one.
    const preview = `${dir.replaceAll("\\", "/")}/scratch/pi_sess_nuke_sh010/slapcomp/out_0f9e8d7c/out.mov`;
    const request = approvalRequest(
      {
        approval_id: approval,
        agent: "nuke_agent",
        parent_event_id: `evt_${run}`,
        trace_id: trace,
        hop_count: 0,
        max_hops: 5,
        session_id: "pi_sess_nuke_sh010",
        max_attempts: 3,
        backoff_ms: 5000,
        ttl_sec: 3600,
        pipeline: { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" },
        governance: { initiator: "cli:tester", auth_scope: ["nuke:preview_render"], requires_approval: true, routing_policy: "allow_cloud_escalation", content_flags: [] },
        action_summary: "render /Write1 (1001-1010)",
        preview_uri: preview,
        expires_at: new Date(Date.now() + 3_600_000).toISOString().replace(/\.[0-9]{3}Z$/, "Z"),
      },
      new Date(),
    );
    await publishRequest(request);

    // The request, then where its preview is: the line a person opens before deciding.
    const listed = streams();
    expect(await bjorn(["approve"], listed.io)).toBe(0);
    const line = listed.out.findIndex((text) => text.startsWith(`  ${approval}  ${trace}  nuke_agent on TEST_SHOW/sq010/sh010: render /Write1 (1001-1010)`));
    expect(line).toBeGreaterThan(0);
    expect(listed.out[line + 1]).toBe(`      preview: ${preview}`);
    expect(listed.err).toEqual([]);

    // `bjorn activity` lists it for its shot, by its trace, and for no other shot (ADR-050).
    const logs = join(dir, "activity_logs");
    mkdirSync(logs, { recursive: true });
    writeFileSync(join(logs, "audit.jsonl"), "");
    const sessions = join(dir, "activity_sessions");
    const activity = async (shot: string) => {
      const { out, io } = streams();
      expect(await bjorn(["activity", shot, "--trace", trace, "--logs", logs, "--sessions", sessions, "--json"], io)).toBe(0);
      return JSON.parse(out[0]!) as { runs: unknown[]; approvals: unknown[] };
    };
    expect(await activity("TEST_SHOW/sq010/sh010")).toMatchObject({
      runs: [{ trace_id: trace, state: "not_seen" }],
      approvals: [{ approval_id: approval, preview_uri: preview }],
    });
    expect((await activity("TEST_SHOW/sq010/sh020")).approvals).toEqual([]);

    const document = streams();
    expect(await bjorn(["approve", "--json"], document.io)).toBe(0);
    expect(document.out).toHaveLength(1);
    expect((JSON.parse(document.out[0]!) as { open: unknown[] }).open).toContainEqual({
      approval_id: approval,
      trace_id: trace,
      agent: "nuke_agent",
      show: "TEST_SHOW",
      sequence: "sq010",
      shot: "sh010",
      action_summary: "render /Write1 (1001-1010)",
      expires_at: request.payload.expires_at,
      content_flags: [],
      preview_uri: preview,
    });

    // A second trace's request names its preview as a logical URI, and a third names none.
    const other = (suffix: string, uri: string | null) =>
      approvalRequest(
        {
          approval_id: `apr_${run}${suffix.repeat(14)}`,
          agent: "nuke_agent",
          parent_event_id: `evt_${run}_${suffix}`,
          trace_id: `${trace}_${suffix}`,
          hop_count: 0,
          max_hops: 5,
          session_id: "pi_sess_nuke_sh010",
          max_attempts: 3,
          backoff_ms: 5000,
          ttl_sec: 3600,
          pipeline: { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" },
          governance: { initiator: "cli:tester", auth_scope: ["nuke:preview_render"], requires_approval: true, routing_policy: "allow_cloud_escalation", content_flags: [] },
          action_summary: `render /Other${suffix} (1001-1010)`,
          preview_uri: uri,
          // Expired a minute after the test: nothing of it is decided here, and it leaves the list.
          expires_at: new Date(Date.now() + 60_000).toISOString().replace(/\.[0-9]{3}Z$/, "Z"),
        },
        new Date(),
      );
    const uri = `shows://TEST_SHOW/sq010/sh010/preview/sh010_${run}.mov`;
    for (const sent of [other("1", uri), other("2", null)]) {
      await publishRequest(sent);
    }
    const shows = join(dir, "shows").replaceAll("\\", "/");
    mkdirSync(shows, { recursive: true });
    const map = join(dir, "path_map.json");
    writeFileSync(map, JSON.stringify({ roots: { shows: { [currentPlatform()]: shows } } }));
    const mapped = streams();
    expect(await bjorn(["approve", "--path-map", map], mapped.io)).toBe(0);
    const at = (suffix: string) => mapped.out.findIndex((text) => text.startsWith(`  apr_${run}${suffix.repeat(14)}  `) && text.includes(`: render /Other${suffix} (1001-1010)`));
    // Through the path map, the URI is the file on this machine; the request with none has no line.
    expect(mapped.out[at("1") + 1]).toBe(`      preview: ${shows}/TEST_SHOW/sq010/sh010/preview/sh010_${run}.mov`);
    expect(at("2")).toBeGreaterThan(0);
    expect(mapped.out[at("2") + 1] ?? "").not.toContain("preview:");
    const mappedDocument = streams();
    expect(await bjorn(["approve", "--json", "--path-map", map], mappedDocument.io)).toBe(0);
    const open = (JSON.parse(mappedDocument.out[0]!) as { open: { trace_id: string; preview_uri: string | null; preview_path?: string }[] }).open;
    expect(open.find((item) => item.trace_id === `${trace}_1`)).toMatchObject({ preview_uri: uri, preview_path: `${shows}/TEST_SHOW/sq010/sh010/preview/sh010_${run}.mov` });
    const bare2 = open.find((item) => item.trace_id === `${trace}_2`);
    expect(bare2).toMatchObject({ preview_uri: null });
    expect(bare2).not.toHaveProperty("preview_path");
    // A path map that cannot be read costs the listing nothing but the path: the URI is listed, and stderr says why.
    const unmapped = streams();
    expect(await bjorn(["approve", "--path-map", join(dir, "no_such_map.json")], unmapped.io)).toBe(0);
    expect(unmapped.out).toContain(`      preview: ${uri}`);
    expect(unmapped.err).toHaveLength(1);
    expect(unmapped.err[0]).toMatch(/^bjorn: cannot read .*no_such_map\.json .*: a preview is listed as its request names it$/);

    // A rejection without a reason is refused before anything is published.
    const bare = streams();
    expect(await bjorn(["reject", trace], bare.io)).toBe(2);
    expect(bare.err[0]).toBe("bjorn: a rejection needs --reason");

    // The run as the host leaves it while the call is held: answered, with the request's line.
    const said = { ts: request.timestamp, level: "info", trace_id: trace, session_id: "pi_sess_nuke_sh010", idempotency_key: `k_${run}` } as const;
    const asked = { decision: "requested", approval_id: approval, action: "render", expires_at: String(request.payload.expires_at) };
    const story: AuditEntry[] = [
      { ...said, kind: "event_received", data: { topic, attempt: 1 } },
      { ...said, kind: "approval_decision", data: asked },
    ];
    writeFileSync(join(logs, "audit.jsonl"), story.map((entry) => `${JSON.stringify(entry)}\n`).join(""));
    const fixture = JSON.parse(readFileSync(new URL("../contract/fixtures/valid/app_state.PiDccAppState.nuke.json", import.meta.url), "utf8")) as { data: PiDccAppState };
    mkdirSync(sessions);
    const harness = await Harness.open(
      await openNodeSqliteStorage(join(sessions, "pi_sess_nuke_sh010.sqlite")),
      { models: createModels(), registry: createRegistry() },
      BACKGROUND_CONTEXT,
    );
    const root = await harness.root(BACKGROUND_CONTEXT, { agent: { model: { provider: "ollama", modelId: "none" } } });
    await root.commit(async (tx) => {
      (await tx.doc(AppStateDoc)).state = PiDccAppState.parse({
        ...fixture.data,
        pipeline_target: { ...fixture.data.pipeline_target, show: "TEST_SHOW", sequence: "sq010", shot: "sh010" },
        lease: { ...fixture.data.lease, heartbeat_at: request.timestamp, ttl_sec: 3600 },
        in_flight: [{ task_id: "t1", trace_id: trace, kind: "render", started_at: request.timestamp, timeout_sec: 3600, status: "awaiting_approval" }],
        processed_keys: { [said.idempotency_key]: { status: "completed", completed_at: request.timestamp } },
      });
    }, BACKGROUND_CONTEXT);
    await harness.close(BACKGROUND_CONTEXT);
    expect(await activity("TEST_SHOW/sq010/sh010")).toMatchObject({ runs: [{ state: "waiting_for_approval" }], approvals: [{ approval_id: approval }] });

    const approved = streams();
    expect(await bjorn(["approve", trace, "--reason", "looks right"], approved.io)).toBe(0);
    expect(approved.out).toEqual([`approved ${approval} for trace ${trace}: render /Write1 (1001-1010)`]);
    // Decided, and no host has taken the decision up: the run goes on, and waits for nobody.
    expect(await activity("TEST_SHOW/sq010/sh010")).toMatchObject({ runs: [{ state: "working" }], approvals: [] });
    const stored = await jsm.streams.getMessage("VFX_APPROVALS", { last_by_subj: "workflow.approved" });
    const decision = EventEnvelope.parse(JSON.parse(new TextDecoder().decode(stored!.data)));
    if (decision.payload.approval_id === approval) approvalSeqs.push(stored!.seq); // never another's
    expect(decision).toMatchObject({
      topic: "workflow.approved",
      routing: { source_agent: "harness_cli", target_agent: "nuke_agent" },
      trace: { trace_id: trace, parent_event_id: request.event_id },
      durability: { idempotency_key: `${approval}:approved`, session_id: "pi_sess_nuke_sh010" },
      governance: { initiator: "cli:tester" },
      payload: { approval_id: approval, decision_by: "cli:tester", reason: "looks right" },
    });

    // Decided: no longer open, and a second approve is refused.
    const again = streams();
    expect(await bjorn(["approve", trace], again.io)).toBe(2);
    expect(again.err[0]).toContain("decided already, or expired");

    // The orchestrator consumes the decisions from VFX_APPROVALS, as it does events.
    const seen: string[] = [];
    const host: SessionHost = {
      prepare: async () => null,
      recordKey: async () => {},
      runTurn: async (envelope) => void seen.push(envelope.durability.idempotency_key),
    };
    const stop = new AbortController();
    const consuming = consumeEvents({
      js,
      jsm,
      dispatcher: new Dispatcher({ host, deadLetters: new JetStreamDeadLetters(js) }),
      durable,
      stream: "VFX_APPROVALS",
      consumerConfig: consumerDefaults,
      filterSubjects: ["workflow.approved", "workflow.rejected"],
      signal: stop.signal,
    });
    try {
      await vi.waitFor(() => expect(seen).toContain(`${approval}:approved`), { timeout: 15_000, interval: 100 });
    } finally {
      stop.abort();
      await consuming;
    }
    expect(seen.every((key) => /:(approved|rejected)$/.test(key))).toBe(true);
  });

  describe("a tool's own request (ADR-046)", () => {
    const tool = `cli_test_${run}`;
    let shows: string;
    let map: string;
    let logs: string;
    /** The command, with the tool's shot and folders; `later` moves its clock on. */
    const harnessAt = async (argv: string[], later = 0) => {
      const { io, out, err } = streams();
      const code = await bjorn([...argv, "--path-map", map, "--logs", logs], { ...io, now: () => new Date(Date.now() + later) });
      return { code, out, err, document: () => JSON.parse(out[0] ?? "null") as Record<string, unknown> };
    };
    const ask = (subject: string, ...more: string[]) =>
      ["approval", "request", "--target", "TEST_SHOW/sq010/sh010", "--tool", tool, "--subject", subject, "--summary", `track ${subject} of sh010`, ...more];
    const asked = async (subject: string, ...more: string[]) => {
      const answer = await harnessAt([...ask(subject, ...more), "--json"]);
      expect(answer.err).toEqual([]);
      expect(answer.code).toBe(0);
      const document = answer.document();
      toolIds.add(String(document.approval_id));
      return document as { approval_id: string; trace_id: string; expires_at: string; state: string; published: boolean };
    };
    /** This tool's `approval_decision` lines in the CLI's audit log, as `<decision> <approval_id>`. */
    const decisionLines = (id: string) =>
      (existsSync(join(logs, "audit.jsonl")) ? readFileSync(join(logs, "audit.jsonl"), "utf8").split("\n").filter(Boolean) : [])
        .map((text) => AuditEntry.parse(JSON.parse(text)))
        .filter((line) => line.kind === "approval_decision" && line.data?.approval_id === id);

    beforeAll(() => {
      shows = join(dir, "tool_shows").replaceAll("\\", "/");
      logs = join(dir, "tool_logs");
      mkdirSync(`${shows}/TEST_SHOW/sq010/sh010/track/v003`, { recursive: true });
      writeFileSync(`${shows}/TEST_SHOW/sq010/sh010/shot.json`, JSON.stringify({ show: "TEST_SHOW", content_flags: ["client_nda"] }));
      writeFileSync(`${shows}/TEST_SHOW/sq010/sh010/track/v003/playblast.mov`, "");
      map = join(dir, "tool_path_map.json");
      writeFileSync(map, JSON.stringify({ roots: { shows: { [currentPlatform()]: shows } } }));
    });

    test("asked once: listed as the tool's with its preview, the same ask again sends nothing, one requested line", async () => {
      const playblast = `${shows}/TEST_SHOW/sq010/sh010/track/v003/playblast.mov`;
      const first = await asked("track_v003", "--preview", playblast);
      expect(first).toMatchObject({ state: "pending", published: true });
      expect(first.approval_id).toMatch(/^apr_[0-9a-f]{26}$/);
      expect(first.trace_id).toBe(`trc_${first.approval_id.slice(4)}`);

      const listed = await harnessAt(["approve", "--json"]);
      expect((listed.document().open as unknown[])).toContainEqual({
        approval_id: first.approval_id,
        trace_id: first.trace_id,
        agent: `tool:${tool}`,
        show: "TEST_SHOW",
        sequence: "sq010",
        shot: "sh010",
        action_summary: "track track_v003 of sh010",
        expires_at: first.expires_at,
        content_flags: ["client_nda"],
        preview_uri: "shows://TEST_SHOW/sq010/sh010/track/v003/playblast.mov",
        preview_path: playblast,
      });

      // Asked again a minute on: nothing is published, and the first request's expiry stands.
      const again = await harnessAt([...ask("track_v003", "--preview", playblast), "--json"], 60_000);
      expect(again.code).toBe(0);
      expect(again.document()).toMatchObject({ approval_id: first.approval_id, state: "pending", published: false, expires_at: first.expires_at });
      const said = await harnessAt(ask("track_v003", "--preview", playblast), 60_000);
      expect(said.out[0]).toBe(`asked already: ${first.approval_id} (trace ${first.trace_id}, open until ${first.expires_at}): track track_v003 of sh010: waiting for a decision`);
      const requests = (await readApprovals(js, jsm)).filter((envelope) => envelope.payload.approval_id === first.approval_id);
      expect(requests).toHaveLength(1);
      expect(requests[0]).toMatchObject({ routing: { source_agent: `tool:${tool}` }, governance: { routing_policy: "local_only" } });
      expect(decisionLines(first.approval_id)).toMatchObject([
        {
          level: "info",
          trace_id: first.trace_id,
          session_id: `tool_sess_${tool}_TEST_SHOW_sq010_sh010`,
          data: { approval_id: first.approval_id, decision: "requested", action: "track track_v003 of sh010", expires_at: first.expires_at },
        },
      ]);

      // Undecided: a wait that may not wait times out, exit 2; an id nobody asked for is exit 2 at once.
      const impatient = await harnessAt(["approval", "wait", first.approval_id, "--timeout", "0", "--json"]);
      expect(impatient.code).toBe(2);
      expect(impatient.document()).toMatchObject({ approval_id: first.approval_id, state: "pending" });
      const nobody = await harnessAt(["approval", "wait", `apr_${"0".repeat(14)}${run}`, "--json"]);
      expect(nobody.code).toBe(2);
      expect(nobody.document()).toEqual({ approval_id: `apr_${"0".repeat(14)}${run}`, state: "unknown" });

      // Approved: the wait says so with exit 0, and the decision's line is written once.
      expect((await harnessAt(["approve", first.trace_id, "--reason", "lines up"])).code).toBe(0);
      const waited = await harnessAt(["approval", "wait", first.approval_id, "--json"]);
      expect(waited.code).toBe(0);
      expect(waited.document()).toMatchObject({ state: "approved", decision_by: "cli:tester", reason: "lines up" });
      expect((await harnessAt(["approve", first.trace_id])).code).toBe(2); // decided already
      expect((await harnessAt(["approval", "wait", first.approval_id])).out).toEqual([
        `${first.approval_id} (trace ${first.trace_id}, open until ${first.expires_at}): track track_v003 of sh010: approved by cli:tester: lines up`,
      ]);
      expect(decisionLines(first.approval_id).map((line) => line.data?.decision)).toEqual(["requested", "approved"]);
      expect(decisionLines(first.approval_id)[1]?.data).toMatchObject({ decision_by: "cli:tester", reason: "lines up" });
      // Asked again once decided: nothing is sent, and the decision is what it says.
      expect((await harnessAt([...ask("track_v003"), "--json"])).document()).toMatchObject({ state: "approved", published: false, decision_by: "cli:tester" });
    });

    test("rejected: the wait exits 1 with the reason", async () => {
      const request = await asked("track_v004");
      expect((await harnessAt(["reject", request.trace_id, "--reason", "the floor slides"])).code).toBe(0);
      const waited = await harnessAt(["approval", "wait", request.approval_id, "--json"]);
      expect(waited.code).toBe(1);
      expect(waited.document()).toMatchObject({ state: "rejected", decision_by: "cli:tester", reason: "the floor slides" });
      expect(decisionLines(request.approval_id).map((line) => line.data?.decision)).toEqual(["requested", "rejected"]);
    });

    test("left alone past its ttl: the wait ends at the expiry with exit 2, and writes the expired line", async () => {
      const request = await asked("track_v005", "--ttl", "1");
      const waited = await harnessAt(["approval", "wait", request.approval_id, "--json"]);
      expect(waited.code).toBe(2);
      expect(waited.document()).toMatchObject({ state: "expired", expires_at: request.expires_at });
      expect(waited.document()).not.toHaveProperty("decision_by");
      expect(decisionLines(request.approval_id)).toMatchObject([
        { data: { decision: "requested" } },
        { level: "warn", data: { decision: "expired", expires_at: request.expires_at } },
      ]);
      // Expired, it is no longer open: neither listed nor decided.
      expect((await harnessAt(["approve", request.trace_id])).code).toBe(2);
      // Asked again, even at once (inside the bus's 15-minute window), it is a request of its own:
      // a new approval id in the same trace, with a new expiry, listed, decided and waited for.
      const again = await asked("track_v005", "--ttl", "60");
      expect(again).toMatchObject({ trace_id: request.trace_id, state: "pending", published: true });
      expect(again.approval_id).not.toBe(request.approval_id);
      expect(again.expires_at > request.expires_at).toBe(true);
      expect((await harnessAt(["approve", again.trace_id, "--approval", request.approval_id])).code).toBe(2); // the one seen before
      expect((await harnessAt(["approve", again.trace_id])).code).toBe(0);
      expect((await harnessAt(["approval", "wait", again.approval_id, "--json"])).document()).toMatchObject({ state: "approved", expires_at: again.expires_at });
      // The first stays expired: its wait still says so, and the second's decision is not its.
      expect((await harnessAt(["approval", "wait", request.approval_id])).code).toBe(2);
      expect(decisionLines(request.approval_id).map((line) => line.data?.decision)).toEqual(["requested", "expired", "expired"]);
      expect(decisionLines(again.approval_id).map((line) => line.data?.decision)).toEqual(["requested", "approved"]);
      // Asked once more, the second stands, approved.
      expect((await harnessAt([...ask("track_v005"), "--json"])).document()).toMatchObject({ approval_id: again.approval_id, state: "approved", published: false });
    });

    test("a secret of the environment in the summary reaches neither the bus nor the audit log", async () => {
      const secret = `sk-or-${run}-not-a-real-key`;
      const { io, out } = streams();
      const code = await bjorn([...ask("track_v006"), "--summary", `track v006 ${secret}`, "--path-map", map, "--logs", logs, "--json"], {
        ...io,
        env: { ...io.env, OPENROUTER_API_KEY: secret },
      });
      expect(code).toBe(0);
      const id = String((JSON.parse(out[0]!) as { approval_id: string }).approval_id);
      toolIds.add(id);
      const [sent] = (await readApprovals(js, jsm)).filter((envelope) => envelope.payload.approval_id === id);
      expect(sent?.payload.action_summary).toBe("track v006 [REDACTED]");
      expect(JSON.stringify(decisionLines(id))).not.toContain(secret);
    });
  });
});
