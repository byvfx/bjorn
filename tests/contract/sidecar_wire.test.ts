// The wire contract across the language boundary: the control plane is TypeScript, the sidecars
// are Python. This spawns the real mock worker and reads what it sends with the zod models,
// so the two sets of models are held to each other and not only to the fixtures.
import { type ChildProcess, spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { existsSync, mkdtempSync, rmSync } from "node:fs";
import { type Socket, createConnection } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline";
import {
  ERROR_CODES,
  IdempotencyHitData,
  JsonRpcErrorResponse,
  JsonRpcMessage,
  JsonRpcRequest,
  type JsonRpcResponse,
  RESULT_MODELS,
  type RequestMethod,
  WorkerProgressNotification,
} from "@vfx-harness/contracts";
import { afterAll, beforeAll, describe, expect, test } from "vitest";
import type { z } from "zod";

const python =
  process.env.VFX_PYTHON ??
  (process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python");
const WORKFILE = "/shows/TEST_SHOW/sq010/sh010/mock/sh010_v001.mock";
/** The worker's bearer token on TCP (ADR-021): made per run, as the supervisor makes one. */
const AUTH_TOKEN = randomBytes(24).toString("base64url");

/**
 * The port the worker logs once it listens. It is started with `--tcp-port 0`, so that line is
 * the only place the port is known, and no free port has to be guessed beforehand.
 */
function listeningPort(worker: ChildProcess): Promise<number> {
  return new Promise((resolve, reject) => {
    const log = createInterface({ input: worker.stderr! });
    log.on("line", (line) => {
      const port = / listening on tcp:\/\/127\.0\.0\.1:([0-9]+)$/.exec(line)?.[1];
      if (port) resolve(Number(port));
      else process.stderr.write(`${line}\n`);
    });
    worker.once("error", reject);
    worker.once("exit", () => reject(new Error("the worker exited before it listened")));
  });
}

function connect(port: number): Promise<Socket> {
  return new Promise((resolve, reject) => {
    const socket = createConnection({ host: "127.0.0.1", port });
    socket.once("connect", () => resolve(socket));
    socket.once("error", reject);
  });
}

/** A minimal NDJSON client: every line received must parse as a JsonRpcMessage. */
class WireClient {
  readonly notifications: WorkerProgressNotification[] = [];
  private nextId = 1;
  private readonly waiting = new Map<number, (response: JsonRpcResponse) => void>();
  private readonly socket: Socket;

  constructor(socket: Socket) {
    this.socket = socket;
    createInterface({ input: socket }).on("line", (line) => {
      const message = JsonRpcMessage.parse(JSON.parse(line));
      if ("method" in message) {
        this.notifications.push(WorkerProgressNotification.parse(message));
      } else {
        this.waiting.get(message.id as number)?.(message);
        this.waiting.delete(message.id as number);
      }
    });
  }

  call(
    method: RequestMethod,
    key: string,
    params: object = {},
    authToken: string | null = AUTH_TOKEN,
  ): Promise<JsonRpcResponse> {
    const request = JsonRpcRequest.parse({
      jsonrpc: "2.0",
      id: this.nextId++,
      method,
      params: {
        meta: {
          trace_id: "trc_wire_test",
          session_id: "pi_sess_mock_sh010",
          idempotency_key: key,
          timeout_ms: 10_000,
          ...(authToken === null ? {} : { auth_token: authToken }),
        },
        ...params,
      },
    });
    return new Promise((resolve) => {
      this.waiting.set(request.id as number, resolve);
      this.socket.write(`${JSON.stringify(request)}\n`);
    });
  }

  async result<M extends RequestMethod>(
    method: M,
    key: string,
    params: object = {},
  ): Promise<z.infer<(typeof RESULT_MODELS)[M]>> {
    const response = await this.call(method, key, params);
    if ("error" in response) throw new Error(`${method}: ${JSON.stringify(response.error)}`);
    return RESULT_MODELS[method].parse(response.result) as z.infer<(typeof RESULT_MODELS)[M]>;
  }
}

describe("the mock worker, read with the zod models", () => {
  let worker: ChildProcess;
  let socket: Socket;
  let client: WireClient;
  let scratch: string;

  beforeAll(async () => {
    if (!existsSync(python)) {
      throw new Error(`no Python environment at ${python}: run \`uv sync\` (or set VFX_PYTHON)`);
    }
    scratch = mkdtempSync(join(tmpdir(), "vfx-wire-"));
    worker = spawn(
      python,
      ["-m", "vfx_mock_worker", "--tcp-port", "0", "--dcc", "mock", "--shot", "sh010"]
        .concat(["--scratch-dir", scratch, "--step-delay-ms", "150"])
        .concat(["--allowed-root", "/shows", "--allowed-root", "/comfy"]),
      {
        stdio: ["ignore", "ignore", "pipe"],
        env: { ...process.env, VFX_SIDECAR_AUTH_TOKEN: AUTH_TOKEN },
      },
    );
    socket = await connect(await listeningPort(worker));
    client = new WireClient(socket);
  }, 60_000);

  afterAll(() => {
    socket?.destroy();
    worker?.kill();
    if (scratch) rmSync(scratch, { recursive: true, force: true });
  });

  const rop = { op: "create_node", parent: "/out", node_type: "karma", name: "karma_fx" };
  const cook = { op: "cook_or_render", target: "/out/karma_fx", frame_range: [1001, 1120] };

  test("a request without the token, or with another, is -32600 UNAUTHORIZED", async () => {
    for (const token of [null, `${AUTH_TOKEN}x`]) {
      const response = await client.call("worker.ping", "ping", {}, token);
      expect(JsonRpcErrorResponse.parse(response).error).toEqual({
        code: ERROR_CODES.INVALID_REQUEST,
        message: "INVALID_REQUEST",
        data: { detail: "UNAUTHORIZED" },
      });
    }
  });

  test("scene.open initializes the session", async () => {
    const opened = await client.result("scene.open", "open", { workfile: WORKFILE });
    expect(opened).toEqual({
      workfile: WORKFILE,
      loaded: true,
      dcc: "mock",
      active_checkpoint_ref: null,
    });
    const ping = await client.result("worker.ping", "ping");
    expect(ping.status).toBe("warm");
    // Not worker.pid: a Windows venv's python.exe is a launcher, and the interpreter is its child.
    expect(ping.pid).toBeGreaterThan(0);
  });

  test("a second mutation during a cook is BUSY_LOCKED, and progress streams", async () => {
    await client.result("scene.mutate", "rop", { ops: [rop] });
    const [first, second] = await Promise.all([
      client.call("scene.mutate", "cook", { ops: [cook] }),
      client.call("scene.mutate", "other", { ops: [{ ...rop, name: "second" }] }),
    ]);
    expect("result" in first).toBe(true);
    expect(JsonRpcErrorResponse.parse(second).error).toEqual({
      code: ERROR_CODES.BUSY_LOCKED,
      message: "BUSY_LOCKED",
    });
    expect(client.notifications.map((n) => n.params.percent)).toEqual([25, 50, 75, 100]);
  });

  test("replaying a key returns -32006 with error.data.cached_result and no result", async () => {
    const queue = { op: "queue_workflow", workflow_uri: "/comfy/upscale.api.json" };
    const first = await client.result("scene.mutate", "sh010:comp:queue_v001", { ops: [queue] });
    const replay = await client.call("scene.mutate", "sh010:comp:queue_v001", { ops: [queue] });

    expect(Object.keys(replay).sort()).toEqual(["error", "id", "jsonrpc"]);
    const { error } = JsonRpcErrorResponse.parse(replay);
    expect(error.code).toBe(-32006);
    expect(error.message).toBe("IDEMPOTENCY_HIT");
    const data = IdempotencyHitData.parse(error.data);
    expect(data.idempotency_key).toBe("sh010:comp:queue_v001");
    expect(RESULT_MODELS["scene.mutate"].parse(data.cached_result)).toEqual(first);

    const scene = await client.result("scene.inspect", "inspect", { target: "/", depth: 0 });
    expect((scene.items[0] as { workflows: unknown[] }).workflows).toHaveLength(1);
  });
});
