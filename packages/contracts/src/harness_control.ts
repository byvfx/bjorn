// `harness workers` over NATS request/reply (spec sections 5.10 and 5.11, ADR-026, ADR-027). Mirrors
// harness_control.v1.json definition for definition.
import { z } from "zod";
import { DccKind, Sidecar } from "./app_state.ts";
import { NonEmptyString, NonNegativeInt, patternOf } from "./common.ts";

const FILE = "harness_control.v1.json";

/** The subject a verb is asked on. */
export const CONTROL_SUBJECT_PREFIX = "harness.control.workers";

export const Verb = z.enum(["status", "ping", "restart"]);
export type Verb = z.infer<typeof Verb>;

export const RequestId = z.string().regex(patternOf(FILE, "RequestId"));

export const ControlTarget = z.strictObject({
  show: NonEmptyString,
  sequence: NonEmptyString,
  shot: NonEmptyString,
});
export type ControlTarget = z.infer<typeof ControlTarget>;

export const WorkersRequest = z
  .strictObject({
    spec_version: z.literal("1.0"),
    verb: Verb,
    request_id: RequestId,
    initiator: NonEmptyString,
    dcc: DccKind.optional(),
    target: ControlTarget.optional(),
    session_id: NonEmptyString.optional(),
  })
  .superRefine((request, ctx) => {
    if (request.verb !== "restart") return;
    for (const field of ["dcc", "target"] as const) {
      if (request[field] === undefined) ctx.addIssue({ code: "custom", message: `restart needs a ${field}`, path: [field] });
    }
  });
export type WorkersRequest = z.infer<typeof WorkersRequest>;

export const PingOutcome = z
  .strictObject({
    ok: z.boolean(),
    ms: NonNegativeInt.optional(),
    detail: z.string().regex(patternOf(FILE, "PingOutcome", "properties", "detail")).optional(),
  })
  .superRefine((ping, ctx) => {
    if (ping.ok && (ping.ms === undefined || ping.detail !== undefined)) {
      ctx.addIssue({ code: "custom", message: "an answered ping has ms and no detail" });
    }
    if (!ping.ok && (ping.detail === undefined || ping.ms !== undefined)) {
      ctx.addIssue({ code: "custom", message: "an unanswered ping has a detail and no ms" });
    }
  });
export type PingOutcome = z.infer<typeof PingOutcome>;

export const Worker = z.strictObject({
  dcc: DccKind,
  session_id: NonEmptyString,
  sidecar: Sidecar,
  halted: z.boolean(),
  crashes: NonNegativeInt,
  ping: PingOutcome.optional(),
});
export type Worker = z.infer<typeof Worker>;

export const ControlErrorData = z.strictObject({
  detail: z.string().regex(patternOf(FILE, "ControlErrorData", "properties", "detail")),
});

/** JSON-RPC's own codes only, `message` the code's name. */
export const CONTROL_ERRORS = { INVALID_PARAMS: -32602, INTERNAL_ERROR: -32603 } as const;

export const ControlError = z
  .strictObject({
    code: z.union([z.literal(CONTROL_ERRORS.INVALID_PARAMS), z.literal(CONTROL_ERRORS.INTERNAL_ERROR)]),
    message: z.enum(["INVALID_PARAMS", "INTERNAL_ERROR"]),
    data: ControlErrorData.optional(),
  })
  .superRefine((error, ctx) => {
    if (CONTROL_ERRORS[error.message] !== error.code) {
      ctx.addIssue({ code: "custom", message: "message must be the code's name", path: ["message"] });
    }
  });
export type ControlError = z.infer<typeof ControlError>;

export const WorkersReply = z
  .strictObject({
    spec_version: z.literal("1.0"),
    request_id: RequestId,
    orchestrator: NonEmptyString,
    target: ControlTarget,
    workers: z.array(Worker).optional(),
    error: ControlError.optional(),
  })
  .superRefine((reply, ctx) => {
    if ((reply.workers === undefined) === (reply.error === undefined)) {
      ctx.addIssue({ code: "custom", message: "a reply has workers or an error, not both or neither" });
    }
  });
export type WorkersReply = z.infer<typeof WorkersReply>;
