// The audit log (spec 5.7) and secret redaction (spec 6.6).
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { AuditEntry } from "@vfx-harness/contracts";
import { afterEach, describe, expect, test } from "vitest";
import { AuditLog, REDACTED, Redactor, withoutSecrets } from "../../packages/orchestrator/src/index.ts";

const dirs: string[] = [];
function tempDir(): string {
  const dir = mkdtempSync(join(tmpdir(), "vfx-audit-"));
  dirs.push(dir);
  return dir;
}
afterEach(() => {
  for (const dir of dirs.splice(0)) rmSync(dir, { recursive: true, force: true });
});

function lines(path: string): unknown[] {
  return readFileSync(path, "utf8").trimEnd().split("\n").map((line) => JSON.parse(line));
}

const rpcCall = {
  level: "info",
  kind: "rpc_call",
  trace_id: "trc_nightly_sh010_20261206",
  session_id: "pi_sess_nuke_sh010",
  dcc: "nuke",
  method: "scene.mutate",
  idempotency_key: "sh010:comp:update_read_fx_v014",
  duration_ms: 418,
  outcome: "ok",
} as const;

describe("Redactor", () => {
  const env = {
    OPENROUTER_API_KEY: "sk-or-v1-0123456789abcdef",
    VFX_SIDECAR_AUTH_TOKEN: "tok_abcdefghijklmnop",
    DB_PASSWORD: "hunter2hunter2",
    PATH: "/usr/bin",
    SHORT_TOKEN: "abc",
  };

  test("replaces secret env values wherever they appear, keys included", () => {
    const redactor = new Redactor(env);
    const value = {
      msg: "calling with sk-or-v1-0123456789abcdef now",
      nested: [{ deep: "tok_abcdefghijklmnop" }, 42, null, true],
      ["hunter2hunter2"]: "a key that is a secret",
      path: "/usr/bin",
      short: "abc",
    };
    expect(redactor.redact(value)).toEqual({
      msg: `calling with ${REDACTED} now`,
      nested: [{ deep: REDACTED }, 42, null, true],
      [REDACTED]: "a key that is a secret",
      path: "/usr/bin",
      short: "abc",
    });
    expect(value.msg).toContain("sk-or"); // a copy: the input is untouched
  });

  test("a field named like a secret is redacted whatever its value", () => {
    const redactor = new Redactor({});
    expect(redactor.redact({ meta: { auth_token: "x", trace_id: "t" }, api_key: 5, token: null })).toEqual({
      meta: { auth_token: REDACTED, trace_id: "t" },
      api_key: REDACTED,
      token: null,
    });
  });

  test("a secret added later is redacted too", () => {
    const redactor = new Redactor({});
    redactor.add("generated-token-123");
    expect(redactor.redact("x generated-token-123 y")).toBe(`x ${REDACTED} y`);
  });

  test("a child's environment loses the secrets and keeps the rest", () => {
    expect(withoutSecrets(env)).toEqual({ PATH: "/usr/bin" });
  });
});

describe("AuditLog", () => {
  test("appends one valid line per entry, with ts filled in", () => {
    const dir = tempDir();
    const log = new AuditLog({ dir, now: () => new Date("2026-12-06T08:12:41.123Z") });
    log.write(rpcCall);
    log.write({ level: "warn", kind: "sidecar_respawn", dcc: "nuke", data: { attempt: 1, backoff_ms: 1000 } });
    const written = lines(log.path);
    expect(written).toHaveLength(2);
    expect(written[0]).toEqual({ ts: "2026-12-06T08:12:41Z", ...rpcCall });
    for (const line of written) expect(AuditEntry.safeParse(line).success).toBe(true);
  });

  test("a line that breaks the contract throws and is not written", () => {
    const dir = tempDir();
    const log = new AuditLog({ dir });
    const { idempotency_key: _, ...incomplete } = rpcCall;
    expect(() => log.write(incomplete)).toThrow(/idempotency_key/);
    expect(() => log.write({ level: "info", kind: "dlq_routed", error_code: -32001, outcome: "ok" })).toThrow();
    expect(existsSync(log.path)).toBe(false);
  });

  test("no env secret reaches the file", () => {
    const dir = tempDir();
    const secret = "sk-or-v1-fedcba9876543210";
    const log = new AuditLog({ dir, redactor: new Redactor({ OPENROUTER_API_KEY: secret }) });
    log.write({
      level: "warn",
      kind: "cloud_escalation_blocked",
      trace_id: `trc_${secret}`,
      data: { request: { headers: { authorization: `Bearer ${secret}` } }, note: `key=${secret}` },
    });
    const text = readFileSync(log.path, "utf8");
    expect(text).not.toContain(secret);
    expect(text).toContain(REDACTED);
  });

  test("a rotation that fails is tried again on the next write, so days never mix", () => {
    const dir = tempDir();
    let now = new Date("2026-12-06T23:59:59Z");
    const log = new AuditLog({ dir, now: () => now });
    log.write(rpcCall);
    // Something in the way of the rotated file: the first write of the new day fails.
    const rotated = join(dir, "audit-2026-12-06.jsonl");
    mkdirSync(rotated);
    now = new Date("2026-12-07T00:00:01Z");
    expect(() => log.write({ ...rpcCall, duration_ms: 1 })).toThrow();
    rmSync(rotated, { recursive: true });
    log.write({ ...rpcCall, duration_ms: 2 });
    expect(lines(rotated)).toHaveLength(1);
    expect(lines(log.path)).toEqual([expect.objectContaining({ duration_ms: 2 })]);
  });

  test("rotates daily: the first line of a new UTC day moves the old file aside", () => {
    const dir = tempDir();
    let now = new Date("2026-12-06T23:59:59Z");
    const log = new AuditLog({ dir, now: () => now });
    log.write(rpcCall);
    now = new Date("2026-12-07T00:00:01Z");
    log.write({ ...rpcCall, duration_ms: 1 });
    log.write({ ...rpcCall, duration_ms: 2 });
    expect(readdirSync(dir).sort()).toEqual(["audit-2026-12-06.jsonl", "audit.jsonl"]);
    expect(lines(join(dir, "audit-2026-12-06.jsonl"))).toHaveLength(1);
    expect(lines(log.path)).toHaveLength(2);
  });

  test("a restart keeps what is there and appends", () => {
    const dir = tempDir();
    writeFileSync(join(dir, "audit.jsonl"), `${JSON.stringify({ ts: "2026-12-06T08:00:00Z", ...rpcCall })}\n`);
    const log = new AuditLog({ dir });
    log.write(rpcCall);
    // The same day: no rotation, both lines in audit.jsonl itself.
    expect(readdirSync(dir)).toEqual(["audit.jsonl"]);
    expect(lines(join(dir, "audit.jsonl"))).toHaveLength(2);
  });
});
