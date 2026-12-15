// SidecarSupervisor against the real mock worker (spec 5.5, 5.11): handshake, respawn with the
// checkpoint reloaded, the watchdog, the circuit breaker, a sidecar per session, and reaping on
// shutdown. At the end, the real OpenUSD worker under the same supervisor, the real Blender
// worker where VFX_BLENDER names a Blender, and the real Nuke worker where VFX_NUKE names a Nuke.
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { AuditEntry, type DccKind, type JsonObject, Sidecar } from "@vfx-harness/contracts";
import { afterEach, describe, expect, test, vi } from "vitest";
import {
  AUDIT_REASON_MAX,
  AuditLog,
  type CallOptions,
  Redactor,
  type RpcCallError,
  SidecarSupervisor,
  type SupervisorOptions,
  attachReplacedScene,
  auditReason,
  holdsLock,
  isAlive,
  killTree,
} from "../../packages/orchestrator/src/index.ts";

const python = resolve(
  process.env.VFX_PYTHON ?? (process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python"),
);
const MOCK = [python, "-m", "vfx_mock_worker"];
/** A DCC's own session of the shot: the session a spec with no `sessionId` starts a sidecar for. */
const own = (dcc: DccKind) => `pi_sess_${dcc}_sh010`;

interface Run {
  root: string;
  supervisor: SidecarSupervisor;
  audit: AuditLog;
  states: Sidecar[];
  halted: string[];
  workfile: string;
}
const runs: Run[] = [];

function setup(options: Partial<SupervisorOptions> = {}): Run {
  const root = mkdtempSync(join(tmpdir(), "vfx-sup-"));
  const audit = new AuditLog({ dir: join(root, "logs") });
  const states: Sidecar[] = [];
  const halted: string[] = [];
  const supervisor = new SidecarSupervisor({
    shot: "sh010",
    scratchRoot: join(root, "scratch"),
    socketDir: root,
    jailFlags: ["--allowed-root", join(root, "shows")],
    audit,
    pingIntervalMs: 200,
    pingTimeoutMs: 500,
    backoffBaseMs: 20,
    killGraceMs: 2_000,
    onState: (_dcc, state) => states.push(state),
    onHalt: (_dcc, reason) => halted.push(reason),
    ...options,
  });
  const run = { root, supervisor, audit, states, halted, workfile: join(root, "shows", "sh010_v001.usda") };
  runs.push(run);
  return run;
}

afterEach(async () => {
  for (const run of runs.splice(0)) {
    await run.supervisor.shutdown();
    rmSync(run.root, { recursive: true, force: true });
  }
});

function call(key: string): CallOptions {
  return { traceId: "trc_sup_test", sessionId: "pi_sess_usd_sh010", idempotencyKey: key, timeoutMs: 10_000 };
}

function auditLines(run: Run): AuditEntry[] {
  if (!existsSync(run.audit.path)) return [];
  return readFileSync(run.audit.path, "utf8")
    .trimEnd()
    .split("\n")
    .map((line) => AuditEntry.parse(JSON.parse(line)));
}

const node = (name: string) => ({ op: "create_node", parent: "/obj", node_type: "null", name }) as const;

async function nodes(run: Run, dcc: DccKind): Promise<string[]> {
  const result = await run.supervisor.client(own(dcc)).call("scene.inspect", { target: "/" }, call("inspect"));
  return result.items.map((item) => String(item.path)).sort();
}

// Real processes, respawns and backoff: more time than a unit test.
describe("SidecarSupervisor", { timeout: 60_000 }, () => {
  test("starts a sidecar: ping, scene.open, warm, and a valid PiDccAppState block", async () => {
    const run = setup();
    const sidecar = await run.supervisor.start({ dcc: "usd", command: MOCK, workfile: run.workfile });
    expect(sidecar.status).toBe("warm");
    expect(sidecar.workerPid).toBeGreaterThan(0);
    expect(sidecar.endpoint).toMatch(process.platform === "win32" ? /^tcp:\/\/127\.0\.0\.1:[0-9]+$/ : /^unix:\/\//);
    for (const state of run.states) expect(Sidecar.safeParse(state).success).toBe(true);
    expect(run.states.at(-1)?.status).toBe("warm");
    const ping = await run.supervisor.client(own("usd")).call("worker.ping", {}, call("ping"));
    expect(ping.pid).toBe(sidecar.workerPid);
    // The handshake's calls are in the audit log, and its token is not. A fresh scratch dir has
    // no checkpoints, so nothing is rolled back.
    const lines = auditLines(run);
    expect(lines.map((line) => line.method)).toEqual(["worker.ping", "scene.open", "scene.checkpoint", "worker.ping"]);
  });

  test("an audit line that cannot be written fails neither the call it records nor a respawn", async () => {
    let failing = false;
    class FullDisk extends AuditLog {
      override write(input: Parameters<AuditLog["write"]>[0]): AuditEntry {
        if (failing) throw new Error("ENOSPC: no space left on device");
        return super.write(input);
      }
    }
    const root = mkdtempSync(join(tmpdir(), "vfx-audit-"));
    const run = setup({ audit: new FullDisk({ dir: join(root, "logs") }) });
    const sidecar = await run.supervisor.start({ dcc: "usd", command: MOCK, workfile: run.workfile });
    failing = true;
    const warned = vi.spyOn(process, "emitWarning").mockImplementation(() => {});
    try {
      const applied = await run.supervisor.client(own("usd")).call("scene.mutate", { ops: [node("a")] }, call("a"));
      expect(applied.applied_ops).toBe(1);
      expect(String(warned.mock.calls[0]?.[0])).toMatch(/audit line for scene\.mutate: ENOSPC/);
      // The supervisor's own lines (sidecar_respawn, checkpoint_rollback) fail too: it recovers.
      // The newest checkpoint is the one taken before "b".
      await run.supervisor.client(own("usd")).call("scene.mutate", { ops: [node("b")] }, call("b"));
      const oldPid = sidecar.workerPid!;
      killTree(oldPid, "SIGKILL");
      await vi.waitFor(
        () => {
          expect(sidecar.status).toBe("warm");
          expect(sidecar.workerPid).not.toBe(oldPid);
        },
        { timeout: 30_000, interval: 100 },
      );
      expect(await nodes(run, "usd")).toEqual(["/", "/obj/a"]);
      const warnings = warned.mock.calls.map((args) => String(args[0]));
      expect(warnings.some((text) => /the sidecar_respawn audit line/.test(text))).toBe(true);
      expect(warnings.some((text) => /the checkpoint_rollback audit line/.test(text))).toBe(true);
    } finally {
      warned.mockRestore();
      failing = false;
      rmSync(root, { recursive: true, force: true });
    }
  });

  test("an onState hook that throws neither kills a healthy sidecar nor stops a respawn", async () => {
    const warned = vi.spyOn(process, "emitWarning").mockImplementation(() => {});
    try {
      const run = setup({
        pingIntervalMs: 100,
        onState: () => {
          throw new Error("SQLITE_BUSY: database is locked");
        },
      });
      // Before the fix the start itself threw, from the "warm" report, with no watchdog installed.
      const sidecar = await run.supervisor.start({ dcc: "usd", command: MOCK, workfile: run.workfile });
      const pid = sidecar.workerPid!;
      // Every answered ping reports a status, and every report throws: after four of the watchdog's
      // pings, one more than it lets a sidecar miss, the sidecar is the same process. Waited for,
      // not slept for: a slow machine answers fewer pings in a second (the Windows runner, once).
      const pings = () => auditLines(run).filter((line) => line.method === "worker.ping").length;
      const started = pings();
      await vi.waitFor(() => expect(pings()).toBeGreaterThanOrEqual(started + 4), { timeout: 10_000, interval: 50 });
      expect(sidecar.workerPid).toBe(pid);
      expect(auditLines(run).filter((line) => line.kind === "sidecar_respawn")).toEqual([]);

      // A crash reports "crashed" from #crashed, which nothing awaits: the respawn still happens.
      killTree(pid, "SIGKILL");
      await vi.waitFor(
        () => {
          expect(sidecar.status).toBe("warm");
          expect(sidecar.workerPid).not.toBe(pid);
        },
        { timeout: 30_000, interval: 100 },
      );
      const warnings = warned.mock.calls.map((args) => String(args[0]));
      expect(warnings.some((text) => /onState hook failed for usd \(crashed\): SQLITE_BUSY/.test(text))).toBe(true);
    } finally {
      warned.mockRestore();
    }
  });

  test("an onHalt hook or a progress callback that throws does not end the process", async () => {
    const warned = vi.spyOn(process, "emitWarning").mockImplementation(() => {});
    try {
      let halts = 0;
      const run = setup({
        maxCrashes: 1, // the first crash opens the circuit
        onHalt: () => {
          halts += 1;
          throw new Error("the alert channel is closed");
        },
      });
      const sidecar = await run.supervisor.start({ dcc: "usd", command: [...MOCK, "--step-delay-ms", "50"], workfile: run.workfile });
      const client = run.supervisor.client(own("usd"));

      // worker.progress is read in the socket's line listener, where a throw was uncaught.
      await client.call("scene.mutate", { ops: [{ op: "create_node", parent: "/out", node_type: "rop", name: "r" }] }, call("rop"));
      let reported = 0;
      const cooked = await client.call(
        "scene.mutate",
        { ops: [{ op: "cook_or_render", target: "/out/r" }] },
        {
          ...call("cook"),
          onProgress: () => {
            reported += 1;
            throw new Error("the message has already been acked");
          },
        },
      );
      expect(cooked.applied_ops).toBe(1);
      expect(reported).toBeGreaterThan(0);

      // #crashed, which nothing awaits, calls onHalt: a throw there was an unhandled rejection.
      killTree(sidecar.workerPid!, "SIGKILL");
      await vi.waitFor(() => expect(sidecar.halted).toBe(true), { timeout: 30_000, interval: 50 });
      expect(halts).toBe(1);
      const warnings = warned.mock.calls.map((args) => String(args[0]));
      expect(warnings.some((text) => /worker\.progress callback failed: the message has already been acked/.test(text))).toBe(true);
      expect(warnings.some((text) => /onHalt hook failed for usd: the alert channel is closed/.test(text))).toBe(true);
    } finally {
      warned.mockRestore();
    }
  });

  test("a call sent as the stop begins is cancelled, not cut off, and no client is handed out after", async () => {
    const run = setup();
    await run.supervisor.start({ dcc: "usd", command: [...MOCK, "--step-delay-ms", "200"], workfile: run.workfile });
    const client = run.supervisor.client(own("usd"));
    await client.call("scene.mutate", { ops: [{ op: "create_node", parent: "/out", node_type: "rop", name: "r" }] }, call("rop"));
    // The stop's ping goes out first and finds no task; the cook, on a client the host already
    // holds, takes the lock just after it.
    const stopped = run.supervisor.shutdown();
    const cook = client.call("scene.mutate", { ops: [{ op: "cook_or_render", target: "/out/r" }] }, call("cook"));
    expect(() => run.supervisor.client(own("usd"))).toThrow(/stopping/);
    await expect(cook).rejects.toMatchObject({ code: -32001, data: { detail: "CANCELLED" } });
    await stopped;
  });

  test.skipIf(process.platform === "win32")(
    "the grace is the worker's too: a launcher that exits at once does not cut its save short",
    async () => {
      const run = setup({ killGraceMs: 3_000 });
      const launcher = join(run.root, "launcher.py");
      const worker = join(run.root, "slow_save.py");
      const marker = join(run.root, "saved");
      // A launcher that leaves at once on SIGTERM, before the worker it started.
      writeFileSync(
        launcher,
        [
          "import signal, subprocess, sys",
          "worker = subprocess.Popen([sys.executable, *sys.argv[1:]])",
          "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))",
          "sys.exit(worker.wait())",
        ].join("\n"),
      );
      // A worker that takes a second after SIGTERM to save, as a DCC writing its scene would.
      writeFileSync(
        worker,
        [
          "import pathlib, runpy, sys, time",
          "marker = pathlib.Path(sys.argv[1])",
          'sys.argv = ["mock-worker", *sys.argv[2:]]',
          "try:",
          '    runpy.run_module("vfx_mock_worker", run_name="__main__")',
          "finally:",
          "    time.sleep(1)",
          '    marker.write_text("saved")',
        ].join("\n"),
      );
      const sidecar = await run.supervisor.start({ dcc: "usd", command: [python, launcher, worker, marker], workfile: run.workfile });
      const workerPid = sidecar.workerPid!;
      expect(workerPid).not.toBe(sidecar.child?.pid);
      await run.supervisor.shutdown();
      expect(existsSync(marker)).toBe(true);
      // Its parent was the launcher: init reaps it, which may take a moment.
      await vi.waitFor(() => expect(isAlive(workerPid)).toBe(false), { timeout: 10_000 });
    },
  );

  test("no client is handed out before the handshake has restored the scene", async () => {
    const run = setup();
    let ready = false;
    const early: string[] = [];
    const starting = run.supervisor.start({ dcc: "usd", command: MOCK, workfile: run.workfile }).then((sidecar) => {
      ready = true;
      return sidecar;
    });
    while (!ready) {
      try {
        run.supervisor.client(own("usd"));
        if (!ready) early.push(run.supervisor.get(own("usd"))?.status ?? "none");
      } catch {
        // not ready: refused
      }
      await new Promise((done) => setImmediate(done));
    }
    await starting;
    expect(early).toEqual([]);
    expect(() => run.supervisor.client(own("usd"))).not.toThrow();
  });

  test("a first start finds an earlier run's checkpoints: restored, or dropped when the session has none", async () => {
    const first = setup();
    await first.supervisor.start({ dcc: "usd", command: MOCK, workfile: first.workfile });
    await first.supervisor.client(own("usd")).call("scene.mutate", { ops: [node("a")] }, call("a"));
    await first.supervisor.client(own("usd")).call("scene.mutate", { ops: [node("b")] }, call("b"));
    await first.supervisor.shutdown();
    // The same scratch dir and workfile (jailed under the first run's root): the next run of this shot.
    const same = { scratchRoot: join(first.root, "scratch"), jailFlags: ["--allowed-root", join(first.root, "shows")] };
    const checkpoints = async (run: Run) =>
      (await run.supervisor.client(own("usd")).call("scene.checkpoint", { action: "list" }, call(`list-${Date.now()}`))).checkpoints ?? [];

    // A new orchestrator, no session state given: the newest verified checkpoint, as on a respawn.
    const restored = setup(same);
    await restored.supervisor.start({ dcc: "usd", command: MOCK, workfile: first.workfile });
    expect(await nodes(restored, "usd")).toEqual(["/", "/obj/a"]);
    expect(auditLines(restored).find((line) => line.kind === "checkpoint_rollback")).toMatchObject({
      outcome: "ok",
      data: { reason: "sidecar_start" },
    });
    await restored.supervisor.shutdown();

    // The session says it has no checkpoint: the earlier run's are dropped, not left to roll back to.
    const fresh = setup({ ...same, checkpointRef: () => null });
    await fresh.supervisor.start({ dcc: "usd", command: MOCK, workfile: first.workfile });
    expect(await nodes(fresh, "usd")).toEqual(["/"]);
    expect(await checkpoints(fresh)).toEqual([]);
  });

  test("a killed sidecar is respawned, reopens its workfile and rolls back to its newest checkpoint", async () => {
    const run = setup();
    const sidecar = await run.supervisor.start({ dcc: "usd", command: MOCK, workfile: run.workfile });
    const client = run.supervisor.client(own("usd"));
    await client.call("scene.mutate", { ops: [node("a")] }, call("a"));
    await client.call("scene.mutate", { ops: [node("b")] }, call("b"));
    const oldPid = sidecar.workerPid!;

    killTree(oldPid, "SIGKILL");
    await vi.waitFor(
      () => {
        expect(sidecar.status).toBe("warm");
        expect(sidecar.workerPid).not.toBe(oldPid);
      },
      { timeout: 30_000, interval: 100 },
    );
    expect(run.states.map((state) => state.status)).toContain("crashed");
    // The newest checkpoint was taken before "b": the scene and the keys agree on that.
    expect(await nodes(run, "usd")).toEqual(["/", "/obj/a"]);
    const again = run.supervisor.client(own("usd"));
    expect((await again.request("scene.mutate", { ops: [node("a")] }, call("a"))).replayed).toBe(true);
    expect((await again.request("scene.mutate", { ops: [node("b")] }, call("b"))).replayed).toBe(false);

    const lines = auditLines(run);
    const respawn = lines.find((line) => line.kind === "sidecar_respawn");
    expect(respawn).toMatchObject({ level: "warn", dcc: "usd", data: { attempt: 1, backoff_ms: 20 } });
    expect(lines.find((line) => line.kind === "checkpoint_rollback")).toMatchObject({
      outcome: "ok",
      data: { reason: "sidecar_respawn" },
    });
  });

  test("a sidecar that stops answering pings is killed and respawned", async () => {
    const root = mkdtempSync(join(tmpdir(), "vfx-hang-"));
    const script = join(root, "hang.py");
    // Answers the handshake's ping, then nothing.
    writeFileSync(
      script,
      [
        "import asyncio, json, os, sys",
        "async def main():",
        "    answered = 0",
        "    async def handle(reader, writer):",
        "        nonlocal answered",
        "        while line := await reader.readline():",
        "            message = json.loads(line)",
        "            if answered >= 1:",
        "                continue",
        "            answered += 1",
        '            result = {"status": "warm", "version": "0.0.0", "pid": os.getpid(), "active_task_id": None}',
        '            writer.write((json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}) + "\\n").encode())',
        "            await writer.drain()",
        '    server = await asyncio.start_server(handle, "127.0.0.1", 0)',
        "    port = server.sockets[0].getsockname()[1]",
        '    print(f"hang listening on tcp://127.0.0.1:{port}", file=sys.stderr, flush=True)',
        "    await asyncio.Event().wait()",
        "asyncio.run(main())",
      ].join("\n"),
    );
    const run = setup({ transport: "tcp", pingIntervalMs: 100, pingTimeoutMs: 100, maxCrashes: 2 });
    runs.push({ ...run, root }); // remove the script's folder too
    await run.supervisor.start({ dcc: "comfyui", command: [python, script] });
    await vi.waitFor(() => expect(run.halted).toHaveLength(1), { timeout: 30_000, interval: 100 });
    const respawns = auditLines(run).filter((line) => line.kind === "sidecar_respawn");
    expect(respawns[0]?.data).toMatchObject({ reason: "3 missed pings", attempt: 1 });
    expect(respawns.at(-1)).toMatchObject({ level: "error", outcome: "error", data: { circuit_open: true } });
    expect(run.supervisor.get(own("comfyui"))?.status).toBe("crashed");
  });

  test("a respawn whose checkpoint cannot be restored (-32004) halts at once instead of retrying", async () => {
    let ref: string | undefined;
    const run = setup({ checkpointRef: () => ref });
    const sidecar = await run.supervisor.start({ dcc: "usd", command: MOCK, workfile: run.workfile });
    ref = "chk_usd_sh010_999999"; // the session names a checkpoint the sidecar does not have
    killTree(sidecar.workerPid!, "SIGKILL");
    await vi.waitFor(() => expect(run.halted).toHaveLength(1), { timeout: 30_000, interval: 100 });
    expect(run.halted[0]).toMatch(/could not be restored/);
    expect(sidecar.status).toBe("crashed");
    const respawns = auditLines(run).filter((line) => line.kind === "sidecar_respawn");
    expect(respawns.at(-1)).toMatchObject({ level: "error", error_code: -32004, data: { halted: true } });
    // One respawn tried, not one per crash until the circuit opens.
    await new Promise((done) => setTimeout(done, 300));
    expect(auditLines(run).filter((line) => line.method === "scene.checkpoint" && line.error_code === -32004)).toHaveLength(1);
  });

  test("attach, fresh: the open workfile is opened again, its checkpoints dropped and none restored (ADR-037)", async () => {
    const run = setup();
    await run.supervisor.start({ dcc: "usd", command: MOCK });
    const client = () => run.supervisor.client(own("usd"));
    const list = async () => (await client().call("scene.checkpoint", { action: "list" }, call(`list:${Math.random()}`))).checkpoints ?? [];
    await run.supervisor.attach(own("usd"), run.workfile);
    await client().call("scene.mutate", { ops: [node("a")] }, call("a"));
    await client().call("scene.validate", { rules: ["usd_compliance"] }, call("check")); // verified: an open would restore it
    expect((await list()).some((checkpoint) => checkpoint.verified)).toBe(true);
    const opens = () => auditLines(run).filter((line) => line.method === "scene.open").length;
    const rollbacks = () => auditLines(run).filter((line) => line.kind === "checkpoint_rollback").length;
    const [opened, rolled] = [opens(), rollbacks()];

    expect(await run.supervisor.attach(own("usd"), run.workfile)).toBe(false); // open: a no-op
    expect(await run.supervisor.attach(own("usd"), run.workfile, true)).toBe(true);
    expect(opens()).toBe(opened + 1);
    expect(rollbacks()).toBe(rolled);
    expect(await list()).toEqual([]);
    // It is the open workfile again: the next attach of it is a no-op.
    expect(await run.supervisor.attach(own("usd"), run.workfile)).toBe(false);
    expect(opens()).toBe(opened + 1);
  });

  test("attach: a workfile whose rollback failed is not open, so the next attach of it tries again", async () => {
    let ref: string | null | undefined = null;
    const run = setup({ checkpointRef: () => ref });
    await run.supervisor.start({ dcc: "usd", command: MOCK });
    await run.supervisor.attach(own("usd"), run.workfile);
    const opens = () => auditLines(run).filter((line) => line.method === "scene.open").length;
    expect(opens()).toBe(1);
    await run.supervisor.attach(own("usd"), run.workfile); // open: a no-op
    expect(opens()).toBe(1);
    // A second workfile opens, but its checkpoint cannot be restored (-32004).
    ref = "chk_usd_sh010_999999";
    const second = join(run.root, "shows", "sh010_v002.usda");
    const failed = await run.supervisor.attach(own("usd"), second).catch((error: unknown) => error);
    expect(failed).toMatchObject({ code: -32004 });
    expect(attachReplacedScene(failed)).toBe(true); // opened, then not restored: the scene was replaced
    expect(run.supervisor.get(own("usd"))?.workfile).toBe(second); // a respawn opens it again
    // A workfile outside the jail is refused by scene.open itself: the scene is as it was.
    const refused = await run.supervisor.attach(own("usd"), join(run.root, "elsewhere.usda")).catch((error: unknown) => error);
    expect(refused).toMatchObject({ code: -32001 });
    expect(attachReplacedScene(refused)).toBe(false);
    expect(run.supervisor.get(own("usd"))?.workfile).toBe(second);
    await expect(run.supervisor.attach(own("usd"), second)).rejects.toMatchObject({ code: -32004 });
    expect(opens()).toBe(4); // v001, v002, the refused one, v002 again
    ref = undefined; // the newest verified checkpoint: none yet, so nothing to restore
    await run.supervisor.attach(own("usd"), second);
    await run.supervisor.attach(own("usd"), second);
    expect(opens()).toBe(5);
  });

  test("the circuit opens after maxCrashes crashes in the window, and nothing respawns after", async () => {
    const run = setup({ maxCrashes: 3 });
    const marker = join(run.root, "started-once");
    const script = join(run.root, "once.py");
    // Runs the mock the first time; every later start exits at once.
    writeFileSync(
      script,
      [
        "import pathlib, runpy, sys",
        "marker = pathlib.Path(sys.argv[1])",
        "if marker.exists():",
        "    sys.exit(3)",
        'marker.write_text("x")',
        'sys.argv = ["mock-worker", *sys.argv[2:]]',
        'runpy.run_module("vfx_mock_worker", run_name="__main__")',
      ].join("\n"),
    );
    const sidecar = await run.supervisor.start({ dcc: "blender", command: [python, script, marker] });
    killTree(sidecar.workerPid!, "SIGKILL");
    await vi.waitFor(() => expect(run.halted).toHaveLength(1), { timeout: 30_000, interval: 50 });
    const respawns = auditLines(run).filter((line) => line.kind === "sidecar_respawn");
    expect(respawns.map((line) => line.data?.attempt ?? line.data?.crashes)).toEqual([1, 2, 3]);
    expect(respawns.map((line) => line.data?.backoff_ms)).toEqual([20, 40, undefined]);
    expect(sidecar.halted).toBe(true);
    const generation = sidecar.generation;
    await new Promise((done) => setTimeout(done, 300));
    expect(sidecar.generation).toBe(generation);
  });

  test("shutdown cancels, kills every child and removes the Unix sockets", async () => {
    const run = setup();
    const usd = await run.supervisor.start({ dcc: "usd", command: [...MOCK, "--step-delay-ms", "500"], workfile: run.workfile });
    const nuke = await run.supervisor.start({ dcc: "nuke", command: MOCK });
    const pids = [usd.workerPid!, nuke.workerPid!, usd.child!.pid!, nuke.child!.pid!];
    const sockets = [usd.socketPath, nuke.socketPath];
    // A long cook in flight when the shutdown comes.
    const client = run.supervisor.client(own("usd"));
    await client.call("scene.mutate", { ops: [{ op: "create_node", parent: "/out", node_type: "rop", name: "r" }] }, call("rop"));
    const cook = client.call("scene.mutate", { ops: [{ op: "cook_or_render", target: "/out/r" }] }, call("cook"));
    cook.catch(() => {});
    await vi.waitFor(() => expect(client.lastProgressAt).toBeGreaterThan(0), { timeout: 10_000 });

    await run.supervisor.shutdown();
    // The cook was asked to stop before any signal (section 5.5), and its own answer came back.
    const cancelled = (await cook.catch((error: unknown) => error)) as RpcCallError;
    expect([cancelled.code, cancelled.detail]).toEqual([-32001, "CANCELLED"]);
    const cancels = auditLines(run).filter((line) => line.method === "worker.cancel");
    expect(cancels).toMatchObject([{ dcc: "usd", outcome: "ok" }]);
    for (const pid of pids) await vi.waitFor(() => expect(isAlive(pid)).toBe(false), { timeout: 10_000 });
    for (const socket of sockets) if (socket) expect(existsSync(socket)).toBe(false);
    expect([usd.status, nuke.status]).toEqual(["stopped", "stopped"]);
    // No pid is kept for a process that is gone: a second shutdown signals nobody.
    expect([usd.workerPid, nuke.workerPid]).toEqual([null, null]);
    // A stop is not a crash: nothing respawns.
    await new Promise((done) => setTimeout(done, 300));
    expect(auditLines(run).filter((line) => line.kind === "sidecar_respawn")).toEqual([]);
  });

  test("SIGTERM to the orchestrator shuts every sidecar down, then exits 143", async () => {
    const run = setup();
    const usd = await run.supervisor.start({ dcc: "usd", command: MOCK });
    const pid = usd.workerPid!;
    const codes: number[] = [];
    const undo = run.supervisor.installSignalHandlers((code) => codes.push(code));
    try {
      process.emit("SIGTERM", "SIGTERM");
      await vi.waitFor(() => expect(codes).toEqual([143]), { timeout: 20_000 });
      await vi.waitFor(() => expect(isAlive(pid)).toBe(false), { timeout: 10_000 });
      expect(usd.status).toBe("stopped");
    } finally {
      undo();
    }
  });

  test("a second SIGINT during shutdown kills the sidecars at once and exits 130", async () => {
    const run = setup({ killGraceMs: 30_000 });
    const usd = await run.supervisor.start({ dcc: "usd", command: MOCK });
    const pid = usd.workerPid!;
    const codes: number[] = [];
    const undo = run.supervisor.installSignalHandlers((code) => codes.push(code));
    try {
      process.emit("SIGINT", "SIGINT");
      process.emit("SIGINT", "SIGINT");
      expect(codes).toEqual([130]); // the second one did not wait for the shutdown
      await vi.waitFor(() => expect(isAlive(pid)).toBe(false), { timeout: 10_000 });
    } finally {
      undo();
      await run.supervisor.shutdown();
    }
  });

  test("a first start that fails throws and leaves nothing running", async () => {
    const run = setup();
    await expect(
      run.supervisor.start({ dcc: "houdini", command: [python, "-c", "import sys; sys.exit(4)"] }),
    ).rejects.toThrow(/exited \(4\) before it listened/);
    expect(run.supervisor.get(own("houdini"))).toBeUndefined();
    expect(auditLines(run).filter((line) => line.kind === "sidecar_respawn")).toEqual([]);
    // One that fails before it spawns anything leaves nothing registered either.
    await expect(run.supervisor.start({ dcc: "houdini", command: [] })).rejects.toThrow(/sidecar_cmd is empty/);
    expect(run.supervisor.get(own("houdini"))).toBeUndefined();
  });

  test("worker.progress goes to the call that holds the lock, not to a read beside it", async () => {
    const run = setup();
    await run.supervisor.start({ dcc: "usd", command: [...MOCK, "--step-delay-ms", "200"], workfile: run.workfile });
    const client = run.supervisor.client(own("usd"));
    await client.call("scene.mutate", { ops: [{ op: "create_node", parent: "/out", node_type: "rop", name: "r" }] }, call("rop"));
    const cooked: number[] = [];
    const inspected: number[] = [];
    const cook = client.call(
      "scene.mutate",
      { ops: [{ op: "cook_or_render", target: "/out/r" }] },
      { ...call("cook"), onProgress: (progress) => cooked.push(progress.percent) },
    );
    cook.catch(() => {});
    await vi.waitFor(() => expect(cooked.length).toBeGreaterThan(0), { timeout: 10_000 });
    const before = cooked.length;
    // An inspect answered while the cook runs: progress keeps coming, none of it to the inspect.
    const inspect = client.call(
      "scene.inspect",
      { target: "/" },
      { ...call("inspect"), onProgress: (progress) => inspected.push(progress.percent) },
    );
    await vi.waitFor(() => expect(cooked.length).toBeGreaterThan(before + 1), { timeout: 10_000 });
    await inspect;
    expect(inspected).toEqual([]);
    // Nor to a second locking call, which the sidecar refuses while the cook holds the lock.
    const refused: number[] = [];
    const second = client.call(
      "scene.mutate",
      { ops: [node("x")] },
      { ...call("second"), onProgress: (progress) => refused.push(progress.percent) },
    );
    await expect(second).rejects.toMatchObject({ code: -32005 });
    expect(refused).toEqual([]);
    // The rule itself, since an inspect is answered in less time than progress takes to come.
    expect(holdsLock("scene.mutate", { ops: [] })).toBe(true);
    expect(holdsLock("scene.checkpoint", { action: "rollback" })).toBe(true);
    expect(holdsLock("scene.checkpoint", { action: "list" })).toBe(false);
    expect(holdsLock("scene.inspect", { target: "/" })).toBe(false);
    expect(holdsLock("worker.ping", {})).toBe(false);
  });

  test("a respawn whose command is gone is another crash, up to the circuit", async () => {
    const run = setup({ maxCrashes: 3, backoffBaseMs: 50 });
    const sidecar = await run.supervisor.start({ dcc: "usd", command: MOCK });
    (sidecar.spec as { command: readonly string[] }).command = [join(run.root, "no-such-sidecar")];
    killTree(sidecar.workerPid!, "SIGKILL");
    await vi.waitFor(() => expect(run.halted).toHaveLength(1), { timeout: 30_000, interval: 100 });
    expect(sidecar.halted).toBe(true);
  });

  test("each session has its own sidecar: its process, scratch dir, scene and checkpoints (ADR-027)", async () => {
    const run = setup();
    const alt = "pi_sess_usd_lookdev_alt";
    const second = join(run.root, "shows", "sh010_v002.usda");
    const first = await run.supervisor.start({ dcc: "usd", command: MOCK, workfile: run.workfile });
    const other = await run.supervisor.start({ dcc: "usd", command: MOCK, workfile: second, sessionId: alt });
    expect(run.supervisor.sidecars().map((sidecar) => [sidecar.dcc, sidecar.sessionId])).toEqual([["usd", own("usd")], ["usd", alt]]);
    expect(run.supervisor.get(alt)).toBe(other);
    expect(other.workerPid).not.toBe(first.workerPid);
    expect(other.scratchDir).not.toBe(first.scratchDir);
    expect(other.endpoint).not.toBe(first.endpoint);
    // A session has one sidecar.
    await expect(run.supervisor.start({ dcc: "usd", command: MOCK, sessionId: alt })).rejects.toThrow(/has a sidecar already/);

    const inspect = async (sessionId: string) =>
      (await run.supervisor.client(sessionId).call("scene.inspect", { target: "/" }, { ...call(`inspect-${sessionId}`), sessionId }))
        .items.map((item) => String(item.path)).sort();
    await run.supervisor.client(own("usd")).call("scene.mutate", { ops: [node("a")] }, call("a"));
    await run.supervisor.client(alt).call("scene.mutate", { ops: [node("b")] }, { ...call("b"), sessionId: alt });
    await run.supervisor.client(alt).call("scene.mutate", { ops: [node("c")] }, { ...call("c"), sessionId: alt });
    expect(await inspect(own("usd"))).toEqual(["/", "/obj/a"]);
    expect(await inspect(alt)).toEqual(["/", "/obj/b", "/obj/c"]);

    // One crashes: it alone is respawned, with the scene its own newest checkpoint held (the
    // mock takes one before each mutation, so the one before "c").
    const before = other.workerPid!;
    killTree(before, "SIGKILL");
    // Up again as another process (the pid is null while it respawns, and "warm" until the crash is seen).
    await vi.waitFor(() => expect([other.status, typeof other.workerPid, other.workerPid === before]).toEqual(["warm", "number", false]), {
      timeout: 20_000,
      interval: 50,
    });
    expect(await inspect(alt)).toEqual(["/", "/obj/b"]);
    expect(first.crashes).toEqual([]);
    expect(run.supervisor.recentCrashes(alt)).toBe(1);
    expect(run.supervisor.recentCrashes(own("usd"))).toBe(0);
    const respawns = auditLines(run).filter((line) => line.kind === "sidecar_respawn");
    expect(respawns.map((line) => line.session_id)).toEqual([alt]);
    // The supervisor's own calls carry the session of the sidecar they go to.
    const opens = auditLines(run).filter((line) => line.method === "scene.open");
    expect(new Set(opens.map((line) => line.session_id))).toEqual(new Set([own("usd"), alt]));

    // One session opens another workfile: only its own scene is replaced.
    const third = join(run.root, "shows", "sh010_v003.usda");
    expect(await run.supervisor.attach(alt, third)).toBe(true);
    expect(other.workfile).toBe(third);
    expect(first.workfile).toBe(run.workfile);
    expect(await inspect(own("usd"))).toEqual(["/", "/obj/a"]);
    expect(await inspect(alt)).toEqual(["/"]);
  });

  test("ensure starts a session's sidecar once, however many ask, and again after a start that failed", async () => {
    const run = setup();
    const alt = "pi_sess_usd_lookdev_alt";
    const spec = { dcc: "usd" as const, command: MOCK, sessionId: alt };
    const [a, b] = await Promise.all([run.supervisor.ensure(spec), run.supervisor.ensure(spec)]);
    expect(a).toBe(b);
    expect(run.supervisor.sidecars()).toHaveLength(1);
    expect(await run.supervisor.ensure(spec)).toBe(a);
    expect(a.status).toBe("warm");
    // The session is usd's: its sidecar is not handed out as another DCC's.
    await expect(run.supervisor.ensure({ ...spec, dcc: "nuke" })).rejects.toThrow(/has a usd sidecar, not a nuke one/);
    // With no session named, a DCC's own session of the shot.
    expect((await run.supervisor.ensure({ dcc: "nuke", command: MOCK })).sessionId).toBe(own("nuke"));

    // A start that fails leaves nothing behind, so the next ensure tries again.
    const broken = { dcc: "houdini" as const, command: [python, "-c", "import sys; sys.exit(4)"], sessionId: "pi_sess_houdini_alt" };
    await expect(run.supervisor.ensure(broken)).rejects.toThrow("exited (4) before it listened");
    expect(run.supervisor.get(broken.sessionId)).toBeUndefined();
    const mended = await run.supervisor.ensure({ ...broken, command: MOCK });
    expect(mended.status).toBe("warm");
  });

  test("a restart that comes during a session's first start waits for it: the sidecar stays supervised, one process (Grok on #22)", async () => {
    const run = setup();
    const alt = "pi_sess_usd_lookdev_alt";
    // A sidecar that takes a while to listen, as a real DCC does.
    const slow = [
      python,
      "-c",
      "import runpy, sys, time; time.sleep(1.5); sys.argv = ['vfx_mock_worker', *sys.argv[1:]]; runpy.run_module('vfx_mock_worker', run_name='__main__')",
    ];
    const starting = run.supervisor.ensure({ dcc: "usd", command: slow, sessionId: alt });
    await new Promise((done) => setTimeout(done, 300));
    expect(run.supervisor.get(alt)?.status).not.toBe("warm");
    await run.supervisor.restart(alt);
    const sidecar = await starting;
    expect(run.supervisor.get(alt)).toBe(sidecar);
    expect(sidecar.status).toBe("warm");
    expect(run.supervisor.sidecars()).toHaveLength(1);
    await run.supervisor.client(alt).call("worker.ping", {}, { ...call("ping"), sessionId: alt });
    // The session's next event finds it, and starts no second one.
    expect(await run.supervisor.ensure({ dcc: "usd", command: slow, sessionId: alt })).toBe(sidecar);
    // A restart of a first start that fails has nothing to restart, and says so.
    const broken = run.supervisor.ensure({ dcc: "nuke", command: [python, "-c", "import sys, time; time.sleep(1); sys.exit(4)"], sessionId: "pi_sess_nuke_alt" });
    broken.catch(() => {});
    await new Promise((done) => setTimeout(done, 200));
    await expect(run.supervisor.restart("pi_sess_nuke_alt")).rejects.toThrow("has no sidecar");
    await expect(broken).rejects.toThrow("exited (4) before it listened");
  });

  test("restart after shutdown is refused and spawns nothing", async () => {
    const run = setup();
    const usd = await run.supervisor.start({ dcc: "usd", command: MOCK });
    await run.supervisor.shutdown();
    await expect(run.supervisor.restart(own("usd"))).rejects.toThrow(/shutting down/);
    expect(usd.child).toBeNull();
    expect(usd.status).toBe("stopped");
  });

  test("a respawn that fails before it spawns is another crash, up to the circuit", async () => {
    const run = setup({ maxCrashes: 3, backoffBaseMs: 300 });
    const sidecar = await run.supervisor.start({ dcc: "usd", command: MOCK });
    // The scratch dir can no longer be made: a file stands where it was.
    killTree(sidecar.workerPid!, "SIGKILL");
    await vi.waitFor(() => expect(sidecar.status).toBe("crashed"), { timeout: 10_000, interval: 20 });
    rmSync(sidecar.scratchDir, { recursive: true, force: true });
    writeFileSync(sidecar.scratchDir, "");
    await vi.waitFor(() => expect(run.halted).toHaveLength(1), { timeout: 30_000, interval: 100 });
    expect(sidecar.halted).toBe(true);
  });
});

// The real OpenUSD worker (6.9, ADR-030) under the same supervisor: the flags, the token, the
// handshake, and a checkpoint that outlives the process.
describe("the usd-worker under the supervisor", { timeout: 60_000 }, () => {
  const USD = [python, "-m", "vfx_usd_worker"];
  const prim = (name: string) => ({ op: "create_node", parent: "/World", node_type: "Xform", name }) as const;

  test("a killed usd-worker is respawned, reopens its stage and restores its newest checkpoint", async () => {
    const run = setup();
    mkdirSync(join(run.root, "shows"), { recursive: true });
    writeFileSync(run.workfile, '#usda 1.0\n(\n    defaultPrim = "World"\n)\ndef Xform "World"\n{\n}\n');
    const sidecar = await run.supervisor.start({ dcc: "usd", command: USD, workfile: run.workfile });
    expect(sidecar.status).toBe("warm");
    const client = run.supervisor.client(own("usd"));
    await client.call("scene.mutate", { ops: [prim("a")] }, call("a"));
    await client.call("scene.mutate", { ops: [prim("b")] }, call("b"));
    const oldPid = sidecar.workerPid!;

    killTree(oldPid, "SIGKILL");
    await vi.waitFor(
      () => {
        expect(sidecar.status).toBe("warm");
        expect(sidecar.workerPid).not.toBe(oldPid);
      },
      { timeout: 30_000, interval: 100 },
    );
    // The edit layer died with the process; the checkpoint taken before "b" is in the scratch dir.
    expect(await nodes(run, "usd")).toEqual(["/", "/World", "/World/a"]);
    const again = run.supervisor.client(own("usd"));
    expect((await again.request("scene.mutate", { ops: [prim("a")] }, call("a"))).replayed).toBe(true);
    expect((await again.request("scene.mutate", { ops: [prim("b")] }, call("b"))).replayed).toBe(false);
    expect(auditLines(run).find((line) => line.kind === "checkpoint_rollback")).toMatchObject({
      outcome: "ok",
      data: { reason: "sidecar_respawn" },
    });
    // The workfile was never written.
    expect(readFileSync(run.workfile, "utf8")).not.toContain('"a"');
  });

  test("a refused call's audit line says why, in the worker's words", async () => {
    const run = setup();
    mkdirSync(join(run.root, "shows"), { recursive: true });
    writeFileSync(run.workfile, '#usda 1.0\ndef Xform "World"\n{\n}\n');
    const garbage = join(run.root, "shows", "garbage.usda");
    writeFileSync(garbage, "not a usd layer");
    await run.supervisor.start({ dcc: "usd", command: USD, workfile: run.workfile });
    const client = run.supervisor.client(own("usd"));

    const refused = await client.call("scene.open", { workfile: garbage }, call("bad")).catch((error: unknown) => error);
    expect(refused).toMatchObject({ code: -32001, data: { detail: "WORKFILE_UNREADABLE" } });
    const said = (refused as RpcCallError).data?.reason;
    expect(typeof said === "string" && said.length > 0).toBe(true);
    const line = auditLines(run).find((entry) => entry.method === "scene.open" && entry.outcome === "error");
    expect(line).toMatchObject({
      level: "error",
      error_code: -32001,
      data: { error: "DCC_SCENE_ERROR", detail: "WORKFILE_UNREADABLE", reason: auditReason({ reason: said as string }) },
    });
    // A refusal with no reason has none in its line, and a call that went well has no data at all.
    await client.call("scene.checkpoint", { action: "rollback", checkpoint_ref: "chk_usd_sh010_000099" }, call("rb")).catch(() => undefined);
    const rollback = auditLines(run).find((entry) => entry.method === "scene.checkpoint" && entry.outcome === "error");
    expect(rollback?.data).toEqual({ error: "ROLLBACK_FAILED", detail: "CHECKPOINT_NOT_FOUND" });
  });
});

describe("auditReason", () => {
  test("is the first line of the worker's reason, cut to what a log line should carry", () => {
    expect(auditReason({ detail: "X", reason: "saved by Blender 5.1" })).toBe("saved by Blender 5.1");
    expect(auditReason({ reason: "\n  first line  \nsecond line" })).toBe("first line");
    expect(auditReason({ reason: "é".repeat(AUDIT_REASON_MAX + 50) })).toBe("é".repeat(AUDIT_REASON_MAX));
    // Cut by character, not by half of one.
    expect(auditReason({ reason: "😀".repeat(AUDIT_REASON_MAX + 1) })).toBe("😀".repeat(AUDIT_REASON_MAX));
    expect(auditReason({ reason: "x".repeat(5_000_000) })).toBe("x".repeat(AUDIT_REASON_MAX));
    expect(auditReason({ reason: "\n".repeat(5_000_000) + "late" })).toBe("late");
    expect(auditReason({ reason: " ".repeat(5_000_000) })).toBeUndefined();
    expect(auditReason({ reason: `${" ".repeat(5_000_000)}\r\n  late, after spaces  \r\nand more` })).toBe("late, after spaces");
    expect(auditReason({ reason: "one\rtwo" })).toBe("one");
    const none: (JsonObject | undefined)[] = [undefined, {}, { reason: "" }, { reason: " \n " }, { reason: 5 }, { reason: ["a"] }, { reason: null }];
    for (const data of none) {
      expect(auditReason(data)).toBeUndefined();
    }
  });

  test("has no part of a secret in it, wherever the cut falls", () => {
    // Copilot on #54. The log redacts a line when it writes it, and knows a secret only whole.
    const secret = "sk-or-v1-0123456789abcdef0123456789abcdef";
    const redactor = new Redactor({ OPENROUTER_API_KEY: secret });
    const redact = (text: string) => redactor.redact(text);
    for (const before of [0, 1, AUDIT_REASON_MAX - secret.length, AUDIT_REASON_MAX - 20, AUDIT_REASON_MAX - 1, AUDIT_REASON_MAX]) {
      const said = auditReason({ reason: `${"x".repeat(before)}${secret} and more` }, redact)!;
      expect([...said].length).toBeLessThanOrEqual(AUDIT_REASON_MAX);
      for (let length = 8; length <= secret.length; length += 1) expect(said, `${before}`).not.toContain(secret.slice(0, length));
    }
    // Whole, it is the marker that is there.
    expect(auditReason({ reason: `the key ${secret} was refused` }, redact)).toBe("the key [REDACTED] was refused");
    // A line that is nothing but a secret is still a line.
    expect(auditReason({ reason: secret }, redact)).toBe("[REDACTED]");
  });

  test("has no line of a secret that is several lines", () => {
    // Copilot on #54, again. A key in PEM form is lines, and the log knows it only whole: the
    // first line taken before the redaction would be the secret's own first line.
    for (const secret of ["first-secret-value\nsecond-secret-value", "first-secret-value\r\nsecond-secret-value", "first-secret-value\nsecond-secret-value\n"]) {
      const redactor = new Redactor({ SIGNING_PRIVATE_KEY: secret });
      const redact = (text: string) => redactor.redact(text);
      expect(auditReason({ reason: secret }, redact)).toBe("[REDACTED]");
      expect(auditReason({ reason: `${secret}and what follows it` }, redact)).toBe("[REDACTED]and what follows it");
      expect(auditReason({ reason: `could not read ${secret}` }, redact)).toBe("could not read [REDACTED]");
      expect(auditReason({ reason: `\n\n  key: ${secret}` }, redact)).toBe("key: [REDACTED]");
      expect(auditReason({ reason: `${"x".repeat(AUDIT_REASON_MAX - 5)}${secret}` }, redact)).not.toContain("first");
    }
  });

  test("is redacted before the cut in the line a refused call writes", async () => {
    const root = mkdtempSync(join(tmpdir(), "vfx-reason-"));
    try {
      const secret = "sk-or-v1-0123456789abcdef0123456789abcdef";
      const audit = new AuditLog({ dir: join(root, "logs"), redactor: new Redactor({ OPENROUTER_API_KEY: secret }) });
      const said = auditReason({ reason: "x".repeat(AUDIT_REASON_MAX - 20) + secret }, (text) => audit.redactor.redact(text));
      const entry = audit.write({ level: "error", kind: "rpc_call", trace_id: "t", session_id: "s", dcc: "usd", method: "scene.open", idempotency_key: "k", duration_ms: 1, outcome: "error", error_code: -32001, data: { error: "DCC_SCENE_ERROR", reason: said! } });
      expect(JSON.stringify(entry)).not.toContain("sk-or");
      expect(readFileSync(audit.path, "utf8")).not.toContain("sk-or");
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });
});

// The real Blender worker (6.9, ADR-031) under the same supervisor, inside a real Blender: its
// dependencies must be installed (packages/sidecars/blender-worker/install_deps.py). What only a
// supervisor shows is here: a call Blender cannot be told to stop ends the worker (ADR-032), and
// the respawn that follows restores the newest checkpoint.
const BLENDER = process.env.VFX_BLENDER;
describe.skipIf(!BLENDER)("the blender-worker under the supervisor", { timeout: 120_000 }, () => {
  const WORKER = [BLENDER!, "--background", "--factory-startup", "--python", resolve("packages/sidecars/blender-worker/worker.py"), "--"];
  const empty = (name: string) => ({ op: "create_node", parent: "scenes/Scene", node_type: "EMPTY", name }) as const;

  test("a call that outlives its timeout ends the worker, and the respawn restores its newest checkpoint", async () => {
    const run = setup();
    const shows = join(run.root, "shows");
    const written = spawnSync(
      BLENDER!,
      ["--background", "--factory-startup", "--python", resolve("tests/contract/blender_scene.py"), "--", shows, "sh010"],
      { encoding: "utf8", windowsHide: true },
    );
    expect(written.stdout).toContain("BLENDER_SCENE_WRITTEN");
    const workfile = join(shows, "sh010.blend");
    const before = readFileSync(workfile);

    const sidecar = await run.supervisor.start({ dcc: "blender", command: WORKER, workfile });
    expect(sidecar.status).toBe("warm");
    const client = run.supervisor.client(own("blender"));
    await client.call("scene.mutate", { ops: [empty("a")] }, call("a"));
    await client.call("scene.mutate", { ops: [empty("b")] }, call("b"));
    const oldPid = sidecar.workerPid!;

    // Blender steps through every frame of an animated export and cannot be interrupted: a
    // million frames is many seconds, in a call given half of one.
    const exported = { op: "export" as const, target: "/", output_uri: join(shows, "long.usdc").replaceAll("\\", "/"), frame_range: [1, 1_000_000] as [number, number] };
    const slow = client.call("scene.mutate", { ops: [empty("c"), exported] }, { ...call("c"), timeoutMs: 500 });
    await expect(slow).rejects.toMatchObject({ code: -32003 });
    await vi.waitFor(
      () => {
        expect(sidecar.status).toBe("warm");
        expect(sidecar.workerPid).not.toBe(oldPid);
      },
      { timeout: 60_000, interval: 100 },
    );
    expect(run.states.some((state) => state.status === "crashed")).toBe(true);

    // The newest checkpoint is the scene before "b": "a" is in it, "b" and "c" are not.
    const objects = (await nodes(run, "blender")).filter((path) => /^objects\/[abc]$/.test(path));
    expect(objects).toEqual(["objects/a"]);
    const again = run.supervisor.client(own("blender"));
    expect((await again.request("scene.mutate", { ops: [empty("a")] }, call("a"))).replayed).toBe(true);
    expect((await again.request("scene.mutate", { ops: [empty("b")] }, call("b"))).replayed).toBe(false);
    expect(auditLines(run).find((line) => line.kind === "checkpoint_rollback")).toMatchObject({
      outcome: "ok",
      data: { reason: "sidecar_respawn" },
    });
    // Neither the export nor the workfile was written.
    expect(existsSync(join(shows, "long.usdc"))).toBe(false);
    expect(readFileSync(workfile).equals(before)).toBe(true);
  });
});

// The real Nuke worker (6.13, ADR-044) under the same supervisor, inside a real Nuke: VFX_NUKE
// names it and VFX_NUKE_ARGS has the flags it needs to start (--indie), and its dependencies
// must be installed (packages/sidecars/nuke-worker/install_deps.py). What only a supervisor
// shows is here: a render nothing can stop ends the worker (ADR-032; nuke.cancel() does not
// stop one, measured), and the respawn that follows restores the newest checkpoint.
const NUKE = process.env.VFX_NUKE;
const NUKE_ARGS = (process.env.VFX_NUKE_ARGS ?? "").split(/\s+/).filter(Boolean);
describe.skipIf(!NUKE)("the nuke-worker under the supervisor", { timeout: 180_000 }, () => {
  const WORKER = [NUKE!, ...NUKE_ARGS, "-t", resolve("packages/sidecars/nuke-worker/worker.py")];
  const noop = (name: string) => ({ op: "create_node", parent: "/", node_type: "NoOp", name }) as const;

  test("a render that outlives its timeout ends the worker, and the respawn restores its newest checkpoint", async (context) => {
    const run = setup();
    const shows = join(run.root, "shows");
    const written = spawnSync(NUKE!, [...NUKE_ARGS, "-t", resolve("tests/contract/nuke_scene.py"), shows], {
      encoding: "utf8",
      windowsHide: true,
      timeout: 300_000,
    });
    // A Nuke that hangs is a failure, not a skip.
    if (written.error) throw written.error;
    // An Indie licence saves .nkind and opens nothing else: the script says which it wrote.
    const extension = /NUKE_SCENE_WRITTEN (\.[a-z]+)/.exec(written.stdout ?? "")?.[1];
    // A Nuke that runs no script (no licence, a build past its date) has nothing of the
    // worker's to fail.
    if (extension === undefined) return context.skip();
    const workfile = join(shows, `heavy${extension}`);
    const before = readFileSync(workfile);

    const sidecar = await run.supervisor.start({ dcc: "nuke", command: WORKER, workfile });
    expect(sidecar.status).toBe("warm");
    const client = run.supervisor.client(own("nuke"));
    await client.call("scene.mutate", { ops: [noop("a")] }, call("a"));
    await client.call("scene.mutate", { ops: [noop("b")] }, call("b"));
    const oldPid = sidecar.workerPid!;

    // Each frame of this script is a good part of a second: 90,000 of them in a call given
    // half of one.
    const output = join(shows, "long.%04d.exr").replaceAll("\\", "/");
    const exported = { op: "export" as const, target: "slow", output_uri: output, frame_range: [1, 90_000] as [number, number] };
    const slow = client.call("scene.mutate", { ops: [noop("c"), exported] }, { ...call("c"), timeoutMs: 500 });
    await expect(slow).rejects.toMatchObject({ code: -32003 });
    await vi.waitFor(
      () => {
        expect(sidecar.status).toBe("warm");
        expect(sidecar.workerPid).not.toBe(oldPid);
      },
      { timeout: 60_000, interval: 100 },
    );
    expect(run.states.some((state) => state.status === "crashed")).toBe(true);

    // The newest checkpoint is the script before "b": "a" is in it, "b" and "c" are not.
    const made = (await nodes(run, "nuke")).filter((path) => /^[abc]$/.test(path));
    expect(made).toEqual(["a"]);
    const again = run.supervisor.client(own("nuke"));
    expect((await again.request("scene.mutate", { ops: [noop("a")] }, call("a"))).replayed).toBe(true);
    expect((await again.request("scene.mutate", { ops: [noop("b")] }, call("b"))).replayed).toBe(false);
    expect(auditLines(run).find((line) => line.kind === "checkpoint_rollback")).toMatchObject({
      outcome: "ok",
      data: { reason: "sidecar_respawn" },
    });
    // No frame reached its name, and the workfile was not written.
    expect(existsSync(join(shows, "long.0001.exr"))).toBe(false);
    expect(readFileSync(workfile).equals(before)).toBe(true);
  });
});
