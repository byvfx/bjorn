// An NDJSON JSON-RPC 2.0 client for one sidecar (spec section 6), over a Unix socket or the
// 127.0.0.1 TCP fallback with its bearer token (ADR-021).
import { type Socket, createConnection } from "node:net";
import { createInterface } from "node:readline";
import {
  type DccKind,
  IdempotencyHitData,
  type JsonObject,
  JsonRpcMessage,
  type JsonRpcRequest,
  RESULT_MODELS,
  type RequestMethod,
  WorkerProgressNotification,
  type WorkerProgressParams,
  errorCodeName,
} from "@vfx-harness/contracts";
import type { z } from "zod";
import type { AuditLog } from "./audit_log.ts";

export type ParamsOf<M extends RequestMethod> = Omit<Extract<JsonRpcRequest, { method: M }>["params"], "meta">;
export type ResultOf<M extends RequestMethod> = z.infer<(typeof RESULT_MODELS)[M]>;

/** An error response from the sidecar, or a call that got no answer (`code` 0). */
export class RpcCallError extends Error {
  override name = "RpcCallError";
  readonly code: number;
  readonly data: JsonObject | undefined;

  constructor(code: number, message: string, data?: JsonObject) {
    super(message);
    this.code = code;
    this.data = data;
  }

  /** The machine-readable reason, `error.data.detail`. */
  get detail(): string | undefined {
    const detail = this.data?.detail;
    return typeof detail === "string" ? detail : undefined;
  }
}

/** The longest reason an audit line carries. */
export const AUDIT_REASON_MAX = 300;

/**
 * What a sidecar gave as the reason for refusing a call (`error.data.reason`: one line of what
 * the DCC said, or the worker's own sentence), as an audit line carries it: its first line, cut
 * to `AUDIT_REASON_MAX` characters. The detail token says which refusal it was; the reason is
 * what a person reading the log needs to act on it ("saved by Blender 5.1, which is newer than
 * this worker's Blender 4.2"). `undefined` when the answer has none.
 *
 * `redact` is applied to the whole reason before anything is taken from it. The audit log
 * redacts every line it writes, but it knows a secret only whole: one that the cut went through,
 * or one of several lines (a key in PEM form) whose first line was taken, would be written in
 * part. A reason the worker itself cut is past that help, so a worker must not put a secret in
 * one.
 */
export function auditReason(data: JsonObject | undefined, redact: (text: string) => string = (text) => text): string | undefined {
  const given = data?.reason;
  if (typeof given !== "string") return undefined;
  const reason = redact(given);
  // The first line with anything on it, found in one pass over a reason of any length.
  const at = reason.search(/\S/);
  if (at === -1) return undefined;
  const start = Math.max(reason.lastIndexOf("\n", at), reason.lastIndexOf("\r", at)) + 1;
  const end = reason.slice(at).search(/[\r\n]/);
  const line = reason.slice(start, end === -1 ? undefined : at + end).trim();
  // By character, not by half of one; `slice` first so that only a little is spread.
  return [...line.slice(0, AUDIT_REASON_MAX * 2)].slice(0, AUDIT_REASON_MAX).join("");
}

export interface CallOptions {
  traceId: string;
  sessionId: string;
  idempotencyKey: string;
  timeoutMs: number;
  /** How long past `timeoutMs` to wait for an answer; default the client's `graceMs`. */
  graceMs?: number;
  /** `worker.progress` while this call runs (only a call that holds the lock gets any). */
  onProgress?: (progress: WorkerProgressParams) => void;
}

export interface Answer<M extends RequestMethod> {
  result: ResultOf<M>;
  /** `-32006`: applied before, and `result` is the cached one (ADR-010). */
  replayed: boolean;
}

export interface SidecarClientOptions {
  /** On TCP; `null` on a Unix socket. */
  authToken: string | null;
  dcc: DccKind;
  /** Every call is written to it as an `rpc_call` line. */
  audit?: AuditLog;
  /** How long past `timeout_ms` to wait before giving up on an answer the sidecar owes. */
  graceMs?: number;
}

interface Pending {
  method: RequestMethod;
  resolve: (message: JsonRpcMessage) => void;
  reject: (error: Error) => void;
  onProgress: ((progress: WorkerProgressParams) => void) | undefined;
  /** Sent as a call the sidecar runs under its lock. */
  locking: boolean;
}

/** Whether the sidecar runs this call under its mutation lock (the server's `call_mode`). */
export function holdsLock(method: RequestMethod, params: unknown): boolean {
  if (method === "scene.open" || method === "scene.mutate") return true;
  return method === "scene.checkpoint" && (params as { action?: string }).action !== "list";
}

/** `unix:///tmp/pi-<session>_<hash>.sock` or `tcp://127.0.0.1:9400` (`tcp://[::1]:9400`). */
export function parseEndpoint(endpoint: string): { path: string } | { host: string; port: number } {
  if (endpoint.startsWith("unix://")) return { path: endpoint.slice("unix://".length) };
  const match = /^tcp:\/\/\[?([^\]]+?)\]?:([0-9]+)$/.exec(endpoint);
  if (match === null) throw new Error(`not a sidecar endpoint: ${endpoint}`);
  return { host: match[1] ?? "", port: Number(match[2]) };
}

export class SidecarClient {
  readonly endpoint: string;
  readonly #socket: Socket;
  readonly #options: SidecarClientOptions;
  readonly #pending = new Map<number, Pending>();
  #nextId = 1;
  #closed = false;
  #lastProgressAt = 0;

  private constructor(endpoint: string, socket: Socket, options: SidecarClientOptions) {
    this.endpoint = endpoint;
    this.#socket = socket;
    this.#options = options;
    // readline re-emits the socket's errors: both need a listener, or a reset kills the process.
    createInterface({ input: socket, crlfDelay: Infinity })
      .on("line", (line) => this.#receive(line))
      .on("error", () => {});
    socket.on("close", () => this.#fail(new RpcCallError(0, "the sidecar connection closed")));
    socket.on("error", () => {}); // "close" follows and fails what is pending
  }

  static connect(endpoint: string, options: SidecarClientOptions): Promise<SidecarClient> {
    return new Promise((resolve, reject) => {
      const socket = createConnection(parseEndpoint(endpoint));
      socket.once("error", reject);
      socket.once("connect", () => {
        socket.off("error", reject);
        resolve(new SidecarClient(endpoint, socket, options));
      });
    });
  }

  /** Calls waiting for an answer. */
  get inFlight(): number {
    return this.#pending.size;
  }

  /** When the last `worker.progress` arrived (ms since the epoch), or 0. */
  get lastProgressAt(): number {
    return this.#lastProgressAt;
  }

  get closed(): boolean {
    return this.#closed;
  }

  /** The result; a replay (`-32006`) gives the cached result. Any other error throws. */
  async call<M extends RequestMethod>(method: M, params: ParamsOf<M>, options: CallOptions): Promise<ResultOf<M>> {
    return (await this.request(method, params, options)).result;
  }

  async request<M extends RequestMethod>(
    method: M,
    params: ParamsOf<M>,
    options: CallOptions,
  ): Promise<Answer<M>> {
    const started = Date.now();
    let outcome: { answer: Answer<M> } | { error: unknown } | undefined;
    try {
      const answer = await this.#send(method, params, options);
      outcome = { answer };
      return answer;
    } catch (error) {
      outcome = { error };
      throw error;
    } finally {
      this.#audit(method, options, Date.now() - started, outcome);
    }
  }

  close(): void {
    this.#closed = true;
    this.#socket.destroy();
  }

  async #send<M extends RequestMethod>(method: M, params: ParamsOf<M>, options: CallOptions): Promise<Answer<M>> {
    if (this.#closed) throw new RpcCallError(0, "the sidecar connection is closed");
    const id = this.#nextId++;
    const meta = {
      trace_id: options.traceId,
      session_id: options.sessionId,
      idempotency_key: options.idempotencyKey,
      timeout_ms: options.timeoutMs,
      ...(this.#options.authToken === null ? {} : { auth_token: this.#options.authToken }),
    };
    const line = `${JSON.stringify({ jsonrpc: "2.0", id, method, params: { meta, ...params } })}\n`;
    const message = await new Promise<JsonRpcMessage>((resolve, reject) => {
      // The sidecar answers -32003 itself once timeout_ms runs out; this only covers a sidecar
      // that answers nothing at all.
      const timer = setTimeout(() => {
        this.#pending.delete(id);
        reject(new RpcCallError(0, `no answer to ${method} within ${options.timeoutMs} ms`));
      }, options.timeoutMs + (options.graceMs ?? this.#options.graceMs ?? 5_000));
      this.#pending.set(id, {
        method,
        onProgress: options.onProgress,
        locking: holdsLock(method, params),
        resolve: (value) => {
          clearTimeout(timer);
          resolve(value);
        },
        reject: (error) => {
          clearTimeout(timer);
          reject(error);
        },
      });
      if (this.#socket.destroyed) this.#fail(new RpcCallError(0, "the sidecar connection closed"));
      else this.#socket.write(line);
    });
    if ("error" in message) {
      const { code, message: name, data } = message.error;
      if (code === -32006) {
        const hit = IdempotencyHitData.parse(data);
        return { result: RESULT_MODELS[method].parse(hit.cached_result) as ResultOf<M>, replayed: true };
      }
      throw new RpcCallError(code, name, data);
    }
    if (!("result" in message)) throw new RpcCallError(0, "a response with neither result nor error");
    return { result: RESULT_MODELS[method].parse(message.result) as ResultOf<M>, replayed: false };
  }

  #receive(line: string): void {
    if (!line.trim()) return;
    let message: JsonRpcMessage;
    try {
      message = JsonRpcMessage.parse(JSON.parse(line));
    } catch {
      // A sidecar that breaks the contract can't be read in step any more.
      this.#fail(new RpcCallError(0, "the sidecar sent a line that is not a JSON-RPC message"));
      this.close();
      return;
    }
    if ("method" in message) {
      const progress = WorkerProgressNotification.safeParse(message);
      if (!progress.success) return; // a request from the sidecar: nothing asks for one
      this.#lastProgressAt = Date.now();
      // worker.progress carries only a task_id, which the host never learns. It belongs to the
      // call holding the lock: the oldest locking call still waiting, since the sidecar refuses
      // (-32005) one sent while another holds it. A read beside it (a ping, an inspect) gets none.
      for (const pending of this.#pending.values()) {
        if (!pending.locking) continue;
        try {
          pending.onProgress?.(progress.data.params);
        } catch (error) {
          // This runs in the socket's line listener: a throw would end the process. Progress is a
          // report; the call it belongs to goes on.
          process.emitWarning(`a worker.progress callback failed: ${(error as Error).message}`);
        }
        break;
      }
      return;
    }
    const id = typeof message.id === "number" ? message.id : Number.NaN;
    const pending = this.#pending.get(id);
    if (pending === undefined) return; // an answer after its call gave up waiting
    this.#pending.delete(id);
    pending.resolve(message);
  }

  #fail(error: Error): void {
    this.#closed = true;
    const pending = [...this.#pending.values()];
    this.#pending.clear();
    for (const call of pending) call.reject(error);
  }

  #audit<M extends RequestMethod>(
    method: M,
    options: CallOptions,
    durationMs: number,
    outcome: { answer: Answer<M> } | { error: unknown } | undefined,
  ): void {
    const audit = this.#options.audit;
    if (audit === undefined || outcome === undefined) return;
    const failed = "error" in outcome;
    const code = failed && outcome.error instanceof RpcCallError ? outcome.error.code : undefined;
    const result = failed ? undefined : (outcome.answer.result as Record<string, unknown>);
    const reason =
      failed && outcome.error instanceof RpcCallError
        ? auditReason(outcome.error.data, (text) => audit.redactor.redact(text))
        : undefined;
    const checkpointRef = typeof result?.checkpoint_ref === "string" ? result.checkpoint_ref : undefined;
    try {
      audit.write({
        level: failed ? "error" : "info",
        kind: "rpc_call",
        trace_id: options.traceId,
        session_id: options.sessionId,
        dcc: this.#options.dcc,
        method,
        idempotency_key: options.idempotencyKey,
        duration_ms: durationMs,
        outcome: failed ? "error" : "ok",
        ...(checkpointRef === undefined ? {} : { checkpoint_ref: checkpointRef }),
        ...(code === undefined || code === 0 ? {} : { error_code: code }),
        ...(failed
          ? {
              data: {
                error: code ? (errorCodeName(code) ?? String(code)) : "NO_ANSWER",
                ...(outcome.error instanceof RpcCallError && outcome.error.detail
                  ? { detail: outcome.error.detail }
                  : {}),
                ...(reason === undefined ? {} : { reason }),
              },
            }
          : outcome.answer.replayed
            ? { data: { replayed: true } }
            : {}),
      });
    } catch (error) {
      // The call's own outcome stands: a mutation the sidecar applied must not read as failed.
      process.emitWarning(`could not write the audit line for ${method}: ${(error as Error).message}`);
    }
  }
}
