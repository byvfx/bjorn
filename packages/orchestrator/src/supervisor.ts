// SidecarSupervisor (spec sections 5.5 and 5.11, ADR-013, ADR-027): spawns a sidecar for each
// session with the Section 6.1 flags, watches it with worker.ping, respawns a crashed one with
// backoff and puts its scene back, and reaps every child on shutdown.
import { type ChildProcess, spawn, spawnSync } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { existsSync, mkdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { type DccKind, ERROR_CODES, type Sidecar, type SidecarStatus } from "@vfx-harness/contracts";
import { type AuditInput, type AuditLog, utcTimestamp } from "./audit_log.ts";
import { Redactor, withoutSecrets } from "./redact.ts";
import { type CallOptions, RpcCallError, SidecarClient } from "./sidecar_client.ts";

/** Errors from `attach` and a handshake after which the scene may not be what it was. */
const replaced = new WeakSet<object>();
const sceneReplaced = (error: unknown): unknown => {
  if (typeof error === "object" && error !== null) replaced.add(error);
  return error;
};
/**
 * Two host paths name one file: on Windows without case and with either slash (as
 * `PathResolver.toLogical` compares), elsewhere as written.
 */
export function sameHostPath(a: string | undefined, b: string | undefined, platform: NodeJS.Platform = process.platform): boolean {
  if (a === undefined || b === undefined) return a === b;
  if (platform !== "win32") return a === b;
  const plain = (path: string) => path.replaceAll("\\", "/").toLowerCase();
  return plain(a) === plain(b);
}
/** `scene.open` answers that leave the scene as it was: refused, or busy. */
const UNTOUCHED = new Set<number>([ERROR_CODES.INVALID_PARAMS, ERROR_CODES.DCC_SCENE_ERROR, ERROR_CODES.BUSY_LOCKED]);

/**
 * A failed `SidecarSupervisor.attach` that may still have replaced the scene (its `scene.open`
 * went through, or got no answer), so whatever no checkpoint held is gone.
 */
export function attachReplacedScene(error: unknown): boolean {
  return typeof error === "object" && error !== null && replaced.has(error);
}
export const AUTH_TOKEN_ENV = "VFX_SIDECAR_AUTH_TOKEN";

export interface SidecarSpec {
  dcc: DccKind;
  /** `sidecar_cmd` from agents.json; the supervisor appends the Section 6.1 flags. */
  command: readonly string[];
  /**
   * The session the sidecar serves, and the name it is supervised by (ADR-027). Default: the
   * DCC's own session of the shot, as `SupervisorOptions.sessionId` names it.
   */
  sessionId?: string;
  /** Opened in the handshake, and again after each respawn. */
  workfile?: string;
}

export interface SupervisorOptions {
  shot: string;
  /**
   * Tells this supervisor's sidecars from another shot's in the names of their scratch dirs and
   * Unix sockets (`sidecarName`); default `shot`. The orchestrator, one process per shot
   * (ADR-026), names it `shotInstance(target)`, so two shots of one name in different sequences
   * share neither.
   */
  instance?: string;
  /** Each sidecar gets `<scratchRoot>/<sidecarName>` as its `--scratch-dir`. */
  scratchRoot: string;
  /** `--allowed-root` and `--publish-prefix` flags, as `PathResolver.sidecarFlags()` makes them. */
  jailFlags?: readonly string[];
  /** `unix` (Linux, macOS) or `tcp` (the Windows fallback). Default: by platform. */
  transport?: "unix" | "tcp";
  /** Where Unix sockets go, as `pi-<sidecarName>.sock` (default: the OS temp dir, as /tmp). */
  socketDir?: string;
  audit?: AuditLog;
  /** Learns each sidecar's token, so no log line can hold it. Default: the audit log's. */
  redactor?: Redactor;
  env?: NodeJS.ProcessEnv;
  /** A DCC's own session of the shot: whose sidecar a spec with no `sessionId` starts. */
  sessionId?: (dcc: DccKind) => string;
  /**
   * The latest verified `checkpoint_ref` in the session's PiDccAppState, restored after
   * `scene.open`. `null`: the session has none, so the sidecar drops any it kept from an earlier
   * run (`reset_checkpoints`). Left out or `undefined`: the sidecar's newest verified checkpoint,
   * on a first start as on a respawn, so the scene and the checkpoints it reports always agree.
   */
  checkpointRef?: (sessionId: string, dcc: DccKind) => string | null | undefined;
  /** Every change of a session's PiDccAppState `sidecar` block. */
  onState?: (sessionId: string, sidecar: Sidecar, dcc: DccKind) => void;
  /** The circuit opened: the session halts and a TD is alerted. */
  onHalt?: (sessionId: string, reason: string, dcc: DccKind) => void;
  pingIntervalMs?: number;
  pingTimeoutMs?: number;
  missedPingsLimit?: number;
  backoffBaseMs?: number;
  backoffMaxMs?: number;
  maxCrashes?: number;
  crashWindowMs?: number;
  /** How long a sidecar may take to say where it listens. */
  startTimeoutMs?: number;
  /** Between SIGTERM and SIGKILL on shutdown. */
  killGraceMs?: number;
  now?: () => Date;
}

const DEFAULTS = {
  pingIntervalMs: 15_000,
  pingTimeoutMs: 5_000,
  missedPingsLimit: 3,
  backoffBaseMs: 1_000,
  backoffMaxMs: 30_000,
  maxCrashes: 5,
  crashWindowMs: 10 * 60_000,
  startTimeoutMs: 60_000,
  killGraceMs: 5_000,
};

/** One supervised sidecar, as the supervisor sees it now. */
export class ManagedSidecar {
  readonly spec: SidecarSpec;
  /** The one session it serves. */
  readonly sessionId: string;
  /** Its name in its scratch dir and socket (`sidecarName`). */
  readonly name: string;
  readonly scratchDir: string;
  /** The process the supervisor spawned (a launcher such as `uv` may stand before the worker). */
  child: ChildProcess | null = null;
  /** The worker's own PID, from `worker.ping`. */
  workerPid: number | null = null;
  endpoint: string | null = null;
  status: SidecarStatus = "stopped";
  /** The last answered `worker.ping`; until the first, when the supervisor took it on. */
  lastPingAt: string = utcTimestamp(new Date());
  client: SidecarClient | null = null;
  /** When each crash in the current window happened (ms since the epoch). */
  crashes: number[] = [];
  halted = false;
  /** Its scene could not be restored (-32004): its crash halts it instead of respawning (6.5). */
  haltOnCrash = false;
  /** The last lines the process wrote to stderr, for a TD; never written to the audit log. */
  readonly stderrTail: string[] = [];
  socketPath: string | null = null;
  /** Bumped by every launch and stop: events from an older process are ignored. */
  generation = 0;
  /** The generation whose crash was handled, so one crash is handled once. */
  crashHandled = -1;
  /** Why the supervisor killed it, for the crash its exit then reports. */
  killReason: string | null = null;
  missedPings = 0;
  /** A watchdog ping is out: the next tick waits for it, so pings never overlap. */
  pinging = false;
  /** A stop is under way: no client is handed out, so no call starts after its drain. */
  stopping = false;
  timer: NodeJS.Timeout | null = null;
  /** The workfile its handshake opens: the spec's, or the one a session attached since. */
  workfile: string | undefined;
  /** The generation whose handshake or attach opened `workfile`; -1 for none. */
  opened = -1;
  /** An attach under way: a second one waits for it. */
  attaching: Promise<void> | null = null;

  constructor(spec: SidecarSpec, sessionId: string, name: string, scratchDir: string) {
    this.spec = spec;
    this.sessionId = sessionId;
    this.name = name;
    this.scratchDir = scratchDir;
    this.workfile = spec.workfile;
  }

  get dcc(): DccKind {
    return this.spec.dcc;
  }

  /** The PiDccAppState `sidecar` block. */
  state(): Sidecar {
    return {
      endpoint: this.endpoint ?? "tcp://127.0.0.1:0",
      pid: this.workerPid ?? this.child?.pid ?? null,
      status: this.status,
      last_ping_at: this.lastPingAt,
    };
  }
}

export class SupervisorError extends Error {
  override name = "SupervisorError";
}

/** Kill a process and everything it started. */
export function killTree(pid: number, signal: NodeJS.Signals = "SIGTERM"): void {
  if (process.platform === "win32") {
    // No signals on Windows: end the tree. A venv's python.exe is a launcher whose child is the
    // interpreter, so killing only the PID would orphan the worker.
    spawnSync("taskkill", ["/pid", String(pid), "/T", "/F"], { stdio: "ignore", windowsHide: true });
    return;
  }
  try {
    process.kill(-pid, signal); // the process group made by `detached: true`
  } catch {
    try {
      process.kill(pid, signal);
    } catch {
      // already gone
    }
  }
}

/** A Unix socket path's bytes must fit `sun_path`: 108 on Linux, 104 on macOS, with its NUL. */
const SOCKET_PATH_MAX = 103;

/**
 * A session's sidecar in the names of its scratch dir and socket (ADR-027):
 * `<session_id>_<hash>`, the hash of the supervisor's instance (the shot) and the session id, so
 * one session id under two shots shares neither. A character a file name may not hold becomes `-`.
 */
export function sidecarName(instance: string, sessionId: string): string {
  const hash = createHash("sha256").update(JSON.stringify([instance, sessionId])).digest("hex").slice(0, 8);
  return `${sessionId.replace(/[^A-Za-z0-9_.-]/g, "-")}_${hash}`;
}

/**
 * `<dir>/pi-<name>.sock`, or `<dir>/pi-<hash of name>.sock` when that would not fit `sun_path`,
 * so a session with a long name still gets a socket it can bind.
 */
export function socketPath(dir: string, name: string): string {
  const named = join(dir, `pi-${name}.sock`);
  if (Buffer.byteLength(named) <= SOCKET_PATH_MAX) return named;
  return join(dir, `pi-${createHash("sha256").update(name).digest("hex").slice(0, 16)}.sock`);
}

export function isAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "EPERM";
  }
}

export class SidecarSupervisor {
  readonly #options: SupervisorOptions & typeof DEFAULTS;
  /** By session id: a sidecar serves one session (ADR-027). */
  readonly #sidecars = new Map<string, ManagedSidecar>();
  /** First starts under way, so a second request for one session's sidecar waits on the first. */
  readonly #starting = new Map<string, Promise<ManagedSidecar>>();
  readonly #redactor: Redactor;
  #stopping = false;

  constructor(options: SupervisorOptions) {
    this.#options = { ...DEFAULTS, ...options };
    this.#redactor = options.redactor ?? options.audit?.redactor ?? new Redactor(options.env);
  }

  /** The sidecar of a session, if it has one. */
  get(sessionId: string): ManagedSidecar | undefined {
    return this.#sidecars.get(sessionId);
  }

  /** The id of a DCC's own session of the shot (the default of `SidecarSpec.sessionId`). */
  ownSession(dcc: DccKind): string {
    return this.#options.sessionId?.(dcc) ?? `pi_sess_${dcc}_${this.#options.shot}`;
  }

  /** Every supervised sidecar, in the order they were started. */
  sidecars(): ManagedSidecar[] {
    return [...this.#sidecars.values()];
  }

  /**
   * A sidecar's crashes within `crashWindowMs` of now. `ManagedSidecar.crashes` is pruned only
   * at the next crash, so it may still hold crashes from long ago.
   */
  recentCrashes(sessionId: string): number {
    const now = Date.now();
    return this.#sidecars.get(sessionId)?.crashes.filter((at) => now - at < this.#options.crashWindowMs).length ?? 0;
  }

  /** `shutdown()` has begun: nothing starts or restarts from here. */
  get shuttingDown(): boolean {
    return this.#stopping;
  }

  /**
   * The client of a sidecar that is up: its handshake done, so its scene and checkpoints are
   * restored. Until then a call could be applied and then undone by the handshake's rollback.
   */
  client(sessionId: string): SidecarClient {
    const sidecar = this.#sidecars.get(sessionId);
    if (!sidecar) throw new SupervisorError(`session ${sessionId} has no sidecar`);
    const of = `the ${sidecar.dcc} sidecar of ${sessionId}`;
    const client = sidecar.client;
    if (!client || client.closed) throw new SupervisorError(`${of} is not running`);
    if (sidecar.stopping) throw new SupervisorError(`${of} is stopping`);
    if (sidecar.status !== "warm" && sidecar.status !== "busy") {
      throw new SupervisorError(`${of} is ${sidecar.status === "crashed" ? "respawning" : "starting"}`);
    }
    return client;
  }

  /**
   * Spawn a session's sidecar and finish its handshake (`worker.ping`, `scene.open`, a
   * rollback). A session has one sidecar: a second start for it is refused.
   */
  async start(spec: SidecarSpec): Promise<ManagedSidecar> {
    if (this.#stopping) throw new SupervisorError("the supervisor is shutting down");
    const sessionId = spec.sessionId ?? this.ownSession(spec.dcc);
    if (this.#sidecars.has(sessionId)) throw new SupervisorError(`session ${sessionId} has a sidecar already`);
    const name = sidecarName(this.#instance, sessionId);
    const sidecar = new ManagedSidecar(spec, sessionId, name, join(this.#options.scratchRoot, name));
    this.#sidecars.set(sessionId, sidecar);
    const starting = this.#launch(sidecar, { respawn: false })
      .then(() => sidecar)
      .finally(() => this.#starting.delete(sessionId));
    this.#starting.set(sessionId, starting);
    return starting;
  }

  /**
   * The session's sidecar, started now if it has none (ADR-027: a session other than a DCC's own
   * gets its sidecar at its first event, and one whose start failed is tried again). A start
   * under way is waited for, so two callers never spawn two.
   */
  async ensure(spec: SidecarSpec): Promise<ManagedSidecar> {
    const sessionId = spec.sessionId ?? this.ownSession(spec.dcc);
    // Looked up and started in one step: nothing runs between the look and the start, so a
    // second caller finds the start under way and never a sidecar that is not up yet.
    const sidecar = await (this.#starting.get(sessionId) ?? this.#sidecars.get(sessionId) ?? this.start(spec));
    if (sidecar.dcc !== spec.dcc) throw new SupervisorError(`session ${sessionId} has a ${sidecar.dcc} sidecar, not a ${spec.dcc} one`);
    return sidecar;
  }

  /**
   * Open a session's workfile in its running sidecar (section 6.2: `scene.open` on the session's
   * attach, then a rollback to the newest verified checkpoint) and keep it as the sidecar's, so
   * every respawn opens it again. A no-op while that workfile is open; one that cannot be
   * opened (outside the jail, say) throws and is not kept, so a respawn does not fail on it.
   * Resolves true when it opened the workfile (whatever the scene held and no checkpoint had is
   * gone), false for the no-op.
   *
   * `fresh` is for a workfile that was written again since it was opened (ADR-037): it is opened
   * even while it is open, its checkpoints are dropped and none is restored, since each holds
   * the scene of a file that is no longer the one on disk.
   */
  async attach(sessionId: string, workfile: string, fresh = false): Promise<boolean> {
    const sidecar = this.#sidecars.get(sessionId);
    if (!sidecar) throw new SupervisorError(`session ${sessionId} has no sidecar`);
    while (sidecar.attaching !== null) await sidecar.attaching.catch(() => {});
    if (!fresh && sameHostPath(sidecar.workfile, workfile) && sidecar.opened === sidecar.generation) return false;
    const client = this.client(sessionId);
    const generation = sidecar.generation;
    sidecar.attaching = this.#openScene(sidecar, client, workfile, generation, "session_attach", fresh).finally(() => {
      sidecar.attaching = null;
    });
    await sidecar.attaching;
    return true;
  }

  /** Kill a session's sidecar and start it again now (`harness workers restart`), without the backoff. */
  async restart(sessionId: string): Promise<void> {
    // A first start under way is waited for, not killed from under its caller: then the sidecar
    // is up and is restarted, or its start failed and there is none to restart.
    await this.#starting.get(sessionId)?.catch(() => {});
    const sidecar = this.#sidecars.get(sessionId);
    if (!sidecar) throw new SupervisorError(`session ${sessionId} has no sidecar`);
    const stopping = new SupervisorError("the supervisor is shutting down");
    if (this.#stopping) throw stopping;
    await this.#stop(sidecar);
    // A shutdown that began meanwhile reaps what exists now: spawn nothing after it.
    if (this.#stopping) throw stopping;
    sidecar.halted = false;
    sidecar.crashes = [];
    await this.#launch(sidecar, { respawn: true });
  }

  /**
   * Cancel what is running, SIGTERM every child, SIGKILL what is left after the grace period,
   * and remove the Unix sockets. Safe to call more than once.
   */
  async shutdown(): Promise<void> {
    this.#stopping = true;
    await Promise.all([...this.#sidecars.values()].map((sidecar) => this.#stop(sidecar)));
  }

  /**
   * On SIGINT or SIGTERM, shut down and exit (130 or 143). A second signal while that runs
   * kills every sidecar tree at once and exits: the handlers stay installed, so Node's default
   * never ends the host and leaves its detached sidecars running. Returns a function that
   * undoes it.
   */
  installSignalHandlers(exit: (code: number) => void = (code) => process.exit(code)): () => void {
    let signalled = false;
    const handlers = (["SIGINT", "SIGTERM"] as const).map((signal) => {
      const code = signal === "SIGINT" ? 130 : 143;
      const handler = (): void => {
        if (signalled) {
          for (const sidecar of this.#sidecars.values()) this.#killAll(sidecar, "SIGKILL");
          exit(code);
          return;
        }
        signalled = true;
        void this.shutdown().finally(() => exit(code));
      };
      process.on(signal, handler);
      return () => process.off(signal, handler);
    });
    return () => {
      for (const undo of handlers) undo();
    };
  }

  // --- one sidecar's life ---

  #callOptions(sidecar: ManagedSidecar, key: string, timeoutMs = 10_000): CallOptions {
    return {
      traceId: `trc_supervisor_${sidecar.dcc}_${this.#options.shot}`,
      sessionId: sidecar.sessionId,
      idempotencyKey: `supervisor:${sidecar.dcc}:${key}:${Date.now()}`,
      timeoutMs,
    };
  }

  get #instance(): string {
    return this.#options.instance ?? this.#options.shot;
  }

  #setStatus(sidecar: ManagedSidecar, status: SidecarStatus): void {
    sidecar.status = status;
    try {
      this.#options.onState?.(sidecar.sessionId, sidecar.state(), sidecar.dcc);
    } catch (error) {
      // The host's hook is a report: if it throws, the sidecar is no less alive. Letting it through
      // would count an answered ping as missed, leave a started sidecar with no watchdog, or end
      // the process from #crashed, which nothing awaits.
      process.emitWarning(`the onState hook failed for ${sidecar.dcc} (${status}): ${(error as Error).message}`);
    }
  }

  #halt(sidecar: ManagedSidecar, reason: string): void {
    try {
      this.#options.onHalt?.(sidecar.sessionId, reason, sidecar.dcc);
    } catch (error) {
      // Called from #crashed, which nothing awaits: a throw would end the process, and with it
      // every other session, with the sidecars left running.
      process.emitWarning(`the onHalt hook failed for ${sidecar.dcc}: ${(error as Error).message}`);
    }
  }

  #audit(sidecar: ManagedSidecar, entry: Omit<AuditInput, "dcc" | "session_id">): void {
    try {
      this.#options.audit?.write({ dcc: sidecar.dcc, session_id: sidecar.sessionId, ...entry });
    } catch (error) {
      // A line that cannot be written must not stop a respawn or turn a rollback into a crash.
      process.emitWarning(`could not write the ${entry.kind} audit line: ${(error as Error).message}`);
    }
  }

  async #launch(sidecar: ManagedSidecar, { respawn }: { respawn: boolean }): Promise<void> {
    const generation = ++sidecar.generation;
    sidecar.child = null;
    // The previous process is gone: its pid may be another process's by now.
    sidecar.workerPid = null;
    sidecar.haltOnCrash = false;
    const started = { ready: false };
    try {
      await this.#bringUp(sidecar, respawn, generation, started);
    } catch (error) {
      if (!respawn) {
        // A first start that fails is the caller's to handle: no respawning behind its back.
        await this.#stop(sidecar);
        this.#sidecars.delete(sidecar.sessionId);
      } else if (sidecar.generation === generation && !this.#stopping) {
        // Another crash: the kill's exit handles it, or this call when there is no exit to
        // come (the child is gone already, or none was spawned: the scratch dir, the command).
        const rollbackFailed = error instanceof RpcCallError && error.code === ERROR_CODES.ROLLBACK_FAILED;
        sidecar.killReason = rollbackFailed ? "rollback failed" : "handshake failed";
        sidecar.haltOnCrash = rollbackFailed;
        this.#killAll(sidecar, "SIGKILL");
        const child = sidecar.child as ChildProcess | null;
        if (child === null) void this.#crashed(sidecar, `launch failed: ${(error as Error).message}`);
        else if (child.pid === undefined || child.exitCode !== null || child.signalCode !== null) {
          // No pid: the spawn itself failed (ENOENT, EACCES), and an exit may never be emitted.
          void this.#crashed(sidecar, sidecar.killReason);
        }
      }
      throw error;
    }
    if (sidecar.generation !== generation) return;
    started.ready = true;
    this.#setStatus(sidecar, "warm");
    sidecar.timer = setInterval(() => void this.#watch(sidecar, generation), this.#options.pingIntervalMs);
    sidecar.timer.unref();
  }

  /** Spawn the child, wait for its listening line, connect and run the handshake. */
  async #bringUp(
    sidecar: ManagedSidecar,
    respawn: boolean,
    generation: number,
    started: { ready: boolean },
  ): Promise<void> {
    const options = this.#options;
    const transport = options.transport ?? (process.platform === "win32" ? "tcp" : "unix");
    mkdirSync(sidecar.scratchDir, { recursive: true });

    const token = transport === "tcp" ? randomBytes(32).toString("base64url") : null;
    if (token !== null) this.#redactor.add(token);
    const flags = ["--dcc", sidecar.dcc, "--shot", options.shot, "--scratch-dir", sidecar.scratchDir];
    if (transport === "unix") {
      sidecar.socketPath = socketPath(options.socketDir ?? tmpdir(), sidecar.name);
      flags.unshift("--socket", sidecar.socketPath);
    } else {
      flags.unshift("--tcp-host", "127.0.0.1", "--tcp-port", "0");
    }
    const [command, ...args] = sidecar.spec.command;
    if (command === undefined) throw new SupervisorError(`the ${sidecar.dcc} sidecar_cmd is empty`);
    // The child gets no provider keys: a sidecar has no use for them (section 6.6).
    const env = { ...withoutSecrets(options.env ?? process.env), ...(token ? { [AUTH_TOKEN_ENV]: token } : {}) };
    const child = spawn(command, [...args, ...flags, ...(options.jailFlags ?? [])], {
      env,
      stdio: ["ignore", "ignore", "pipe"],
      detached: process.platform !== "win32", // its own process group, so the tree can be reaped
      windowsHide: true,
    });
    sidecar.child = child;
    sidecar.workerPid = null;
    sidecar.endpoint = null;
    sidecar.missedPings = 0;
    sidecar.killReason = null;
    sidecar.pinging = false;

    const listening = new Promise<string>((resolve, reject) => {
      const timer = setTimeout(
        () => reject(new SupervisorError(`the ${sidecar.dcc} sidecar did not listen within ${options.startTimeoutMs} ms`)),
        options.startTimeoutMs,
      );
      createInterface({ input: child.stderr! }).on("error", () => {}).on("line", (line) => {
        sidecar.stderrTail.push(line);
        sidecar.stderrTail.splice(0, Math.max(0, sidecar.stderrTail.length - 50));
        const endpoint = / listening on ((?:unix|tcp):\/\/\S+)$/.exec(line)?.[1];
        if (endpoint) {
          clearTimeout(timer);
          resolve(endpoint);
        }
      });
      child.once("error", (error) => {
        clearTimeout(timer);
        reject(error);
      });
      child.once("exit", (code) => {
        clearTimeout(timer);
        reject(new SupervisorError(`the ${sidecar.dcc} sidecar exited (${code}) before it listened`));
      });
    });
    child.once("exit", (code, signal) => {
      // A first start that never got ready is reported to its caller instead.
      if (sidecar.generation === generation && (respawn || started.ready)) {
        void this.#crashed(sidecar, sidecar.killReason ?? `exit ${code ?? signal}`);
      }
    });

    sidecar.endpoint = await listening;
    sidecar.client = await SidecarClient.connect(sidecar.endpoint, {
      authToken: token,
      dcc: sidecar.dcc,
      ...(options.audit ? { audit: options.audit } : {}),
    });
    await this.#handshake(sidecar, respawn);
  }

  async #handshake(sidecar: ManagedSidecar, respawn: boolean): Promise<void> {
    const client = sidecar.client!;
    const ping = await client.call("worker.ping", {}, this.#callOptions(sidecar, "ping"));
    sidecar.workerPid = ping.pid;
    sidecar.lastPingAt = utcTimestamp(this.#now());
    if (sidecar.workfile === undefined) return;
    await this.#openScene(sidecar, client, sidecar.workfile, sidecar.generation, respawn ? "sidecar_respawn" : "sidecar_start");
  }

  /**
   * `scene.open`, then a rollback to the checkpoint `checkpointRef` names or the newest verified.
   * `fresh`: the checkpoints are dropped with the open and nothing is restored.
   */
  async #openScene(
    sidecar: ManagedSidecar,
    client: SidecarClient,
    workfile: string,
    generation: number,
    reason: "sidecar_start" | "sidecar_respawn" | "session_attach",
    fresh = false,
  ): Promise<void> {
    const ref = fresh ? null : this.#options.checkpointRef?.(sidecar.sessionId, sidecar.dcc);
    const open = ref === null ? { workfile, reset_checkpoints: true } : { workfile };
    try {
      await client.call("scene.open", open, this.#callOptions(sidecar, "open", 120_000));
    } catch (error) {
      // Refused or busy: the scene is as it was. Anything else (no answer, a timeout) may have opened it.
      const untouched = error instanceof RpcCallError && UNTOUCHED.has(error.code);
      // Perhaps opened: which workfile the sidecar has is not known, so none counts as open and
      // the next attach opens its own, even the one that was open before.
      if (!untouched && sidecar.generation === generation) sidecar.opened = -1;
      throw untouched ? error : sceneReplaced(error);
    }
    try {
      await this.#restore(sidecar, client, workfile, generation, reason, ref);
    } catch (error) {
      throw sceneReplaced(error); // opened: what the scene held is gone, restored or not
    }
  }

  /** After `scene.open`: the rollback to the checkpoint `checkpointRef` names or the newest verified. */
  async #restore(
    sidecar: ManagedSidecar,
    client: SidecarClient,
    workfile: string,
    generation: number,
    reason: "sidecar_start" | "sidecar_respawn" | "session_attach",
    ref: string | null | undefined,
  ): Promise<void> {
    // Opened: from here a respawn opens it again, even if the rollback below fails. It counts as
    // open (an attach of it a no-op) only once the rollback is done too, so a failed one is retried.
    const current = sidecar.generation === generation;
    if (current) {
      sidecar.workfile = workfile;
      sidecar.opened = -1; // whatever was open before, this one is not done until its rollback is
    }
    if (ref === undefined) {
      const listed = await client.call("scene.checkpoint", { action: "list" }, this.#callOptions(sidecar, "list", 10_000));
      ref = listed.checkpoints?.filter((checkpoint) => checkpoint.verified).at(-1)?.checkpoint_ref ?? null;
    }
    if (!ref) {
      if (current) sidecar.opened = generation;
      return;
    }
    const started = Date.now();
    const rolled = await client.call(
      "scene.checkpoint",
      { action: "rollback", checkpoint_ref: ref },
      this.#callOptions(sidecar, "rollback", 120_000),
    );
    this.#audit(sidecar, {
      level: "info",
      kind: "checkpoint_rollback",
      checkpoint_ref: rolled.checkpoint_ref ?? ref,
      duration_ms: Date.now() - started,
      outcome: "ok",
      data: { reason },
    });
    if (current && sidecar.generation === generation) sidecar.opened = generation;
  }

  async #watch(sidecar: ManagedSidecar, generation: number): Promise<void> {
    const client = sidecar.client;
    // Nothing to watch once it is being killed; one ping at a time, so a late answer to an
    // earlier ping is never counted twice or after the kill.
    if (sidecar.generation !== generation || !client || this.#stopping) return;
    if (sidecar.pinging || sidecar.killReason !== null) return;
    const options = this.#options;
    // A task in flight proves it is alive with worker.progress; ping only an idle sidecar.
    if (client.inFlight > 0 && Date.now() - client.lastProgressAt < options.pingIntervalMs * options.missedPingsLimit) {
      sidecar.missedPings = 0;
      return;
    }
    sidecar.pinging = true;
    try {
      const ping = await client.call("worker.ping", {}, {
        ...this.#callOptions(sidecar, "ping", options.pingTimeoutMs),
        graceMs: 0,
      });
      if (sidecar.generation !== generation) return;
      sidecar.missedPings = 0;
      sidecar.workerPid = ping.pid;
      sidecar.lastPingAt = utcTimestamp(this.#now());
      this.#setStatus(sidecar, ping.status === "busy" ? "busy" : "warm");
    } catch {
      if (sidecar.generation !== generation) return;
      sidecar.missedPings += 1;
      if (sidecar.missedPings >= options.missedPingsLimit) {
        // Hung: kill it. Its exit is the crash that respawns it.
        sidecar.killReason = `${sidecar.missedPings} missed pings`;
        this.#killAll(sidecar, "SIGKILL");
        if (sidecar.child && (sidecar.child.exitCode !== null || sidecar.child.signalCode !== null)) {
          void this.#crashed(sidecar, sidecar.killReason);
        }
      }
    } finally {
      sidecar.pinging = false;
    }
  }

  async #crashed(sidecar: ManagedSidecar, reason: string): Promise<void> {
    const generation = sidecar.generation;
    if (this.#stopping || sidecar.crashHandled === generation) return;
    sidecar.crashHandled = generation;
    this.#clear(sidecar);
    this.#killAll(sidecar, "SIGKILL"); // what the exited launcher may have left
    this.#setStatus(sidecar, "crashed");
    const now = Date.now();
    const options = this.#options;
    sidecar.crashes = sidecar.crashes.filter((at) => now - at < options.crashWindowMs);
    sidecar.crashes.push(now);
    const attempt = sidecar.crashes.length;
    if (sidecar.haltOnCrash) {
      // Respawning would only try the same restore again: halt, for a TD (6.5, -32004).
      sidecar.halted = true;
      this.#audit(sidecar, {
        level: "error",
        kind: "sidecar_respawn",
        outcome: "error",
        error_code: ERROR_CODES.ROLLBACK_FAILED,
        data: { reason, halted: true, crashes: attempt },
      });
      this.#halt(sidecar, `its checkpoint could not be restored (${reason})`);
      return;
    }
    if (attempt >= options.maxCrashes) {
      sidecar.halted = true;
      this.#audit(sidecar, {
        level: "error",
        kind: "sidecar_respawn",
        outcome: "error",
        data: { reason, circuit_open: true, crashes: attempt, window_ms: options.crashWindowMs },
      });
      this.#halt(sidecar, `${attempt} crashes within ${options.crashWindowMs} ms`);
      return;
    }
    const backoffMs = Math.min(options.backoffBaseMs * 2 ** (attempt - 1), options.backoffMaxMs);
    this.#audit(sidecar, {
      level: "warn",
      kind: "sidecar_respawn",
      data: { reason, attempt, backoff_ms: backoffMs },
    });
    await new Promise((resolve) => setTimeout(resolve, backoffMs).unref());
    if (this.#stopping || sidecar.generation !== generation || sidecar.halted) return;
    try {
      await this.#launch(sidecar, { respawn: true });
    } catch {
      // A failed handshake is another crash: its exit (or the kill above) runs this again.
    }
  }

  async #stop(sidecar: ManagedSidecar): Promise<void> {
    sidecar.generation += 1; // nothing from the old process counts as a crash now
    sidecar.stopping = true; // client() refuses from here: nothing new starts behind the drain
    try {
      await this.#drain(sidecar);
      await this.#terminate(sidecar);
      if (sidecar.socketPath && existsSync(sidecar.socketPath)) rmSync(sidecar.socketPath, { force: true });
      sidecar.child = null;
      sidecar.client = null;
      sidecar.workerPid = null; // dead now: a second stop must not signal whoever gets its pid
      this.#setStatus(sidecar, "stopped");
    } finally {
      sidecar.stopping = false;
    }
  }

  /**
   * Cancel the active task and let the calls in flight be answered before the client closes
   * (5.5). A call handed out before the stop began can take the lock after a ping found none, so
   * this pings again until nothing is in flight, within 2 s. Its pings and cancels get no grace
   * past their 2 s, so a hung sidecar is signalled on time.
   */
  async #drain(sidecar: ManagedSidecar): Promise<void> {
    // The watchdog stops; the client stays open until the active task is cancelled.
    if (sidecar.timer) clearInterval(sidecar.timer);
    sidecar.timer = null;
    const client = sidecar.client;
    if (!client || client.closed) return;
    const until = Date.now() + 2_000;
    try {
      while (!client.closed && Date.now() < until) {
        const ping = await client.call("worker.ping", {}, { ...this.#callOptions(sidecar, "ping", 2_000), graceMs: 0 });
        if (ping.active_task_id) {
          await client.call("worker.cancel", { task_id: ping.active_task_id }, { ...this.#callOptions(sidecar, "cancel", 2_000), graceMs: 0 });
        }
        // The cancel is answered first; the cancelled call's own -32001 CANCELLED follows once
        // its task unwinds. Closing now would answer that call "connection closed".
        const settle = Math.min(Date.now() + 200, until);
        while (client.inFlight > 0 && !client.closed && Date.now() < settle) {
          await new Promise((resolve) => setTimeout(resolve, 20));
        }
        if (client.inFlight === 0) break;
      }
    } catch {
      // gone or hung: the signals settle it
    }
    client.close();
  }

  /**
   * SIGTERM every process, then SIGKILL what is left after the grace (5.5). The grace is the
   * worker's as well as the launcher's: a launcher such as a shell script may exit at once while
   * the worker it started is still saving.
   */
  async #terminate(sidecar: ManagedSidecar): Promise<void> {
    const child = sidecar.child;
    const launcherRunning = () => child?.pid !== undefined && child.exitCode === null && child.signalCode === null;
    const workerRunning = () => sidecar.workerPid !== null && sidecar.workerPid !== child?.pid && isAlive(sidecar.workerPid);
    if (!launcherRunning() && !workerRunning()) return;
    this.#killAll(sidecar, "SIGTERM");
    const until = Date.now() + this.#options.killGraceMs;
    while ((launcherRunning() || workerRunning()) && Date.now() < until) {
      await new Promise((resolve) => setTimeout(resolve, 50)); // kept: the shutdown must finish
    }
    this.#killAll(sidecar, "SIGKILL"); // what outlived the grace
  }

  #killAll(sidecar: ManagedSidecar, signal: NodeJS.Signals): void {
    const pids = new Set([sidecar.child?.pid, sidecar.workerPid].filter((pid): pid is number => pid !== undefined && pid !== null));
    for (const pid of pids) if (isAlive(pid)) killTree(pid, signal);
  }

  #clear(sidecar: ManagedSidecar): void {
    if (sidecar.timer) clearInterval(sidecar.timer);
    sidecar.timer = null;
    sidecar.client?.close();
  }

  #now(): Date {
    return this.#options.now?.() ?? new Date();
  }
}
