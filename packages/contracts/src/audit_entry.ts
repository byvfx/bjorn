// One line of logs/audit.jsonl (spec sections 5.7 and 5.9). Mirrors audit_entry.v1.json
// definition for definition.
import { z } from "zod";
import { DccKind } from "./app_state.ts";
import { AnyInt, JsonObject, NonEmptyString, NonNegativeInt, Timestamp } from "./common.ts";

export const AuditKind = z.enum([
  "event_received",
  "rpc_call",
  "checkpoint_rollback",
  "llm_escalation",
  "approval_decision",
  "sidecar_respawn",
  "dlq_routed",
  "cloud_escalation_blocked",
]);
export type AuditKind = z.infer<typeof AuditKind>;

export const AuditLevel = z.enum(["info", "warn", "error"]);
export type AuditLevel = z.infer<typeof AuditLevel>;

export const AuditOutcome = z.enum(["ok", "error"]);
export type AuditOutcome = z.infer<typeof AuditOutcome>;

/** What an `rpc_call` line must carry. */
export const RPC_CALL_FIELDS = [
  "trace_id",
  "session_id",
  "dcc",
  "method",
  "idempotency_key",
  "duration_ms",
  "outcome",
] as const;

export const AuditEntry = z
  .strictObject({
    ts: Timestamp,
    level: AuditLevel,
    kind: AuditKind,
    trace_id: NonEmptyString.optional(),
    session_id: NonEmptyString.optional(),
    event_id: NonEmptyString.optional(),
    dcc: DccKind.optional(),
    method: NonEmptyString.optional(),
    idempotency_key: NonEmptyString.optional(),
    checkpoint_ref: NonEmptyString.optional(),
    duration_ms: NonNegativeInt.optional(),
    outcome: AuditOutcome.optional(),
    error_code: AnyInt.optional(),
    /** What is specific to one kind; redacted like the rest of the line. */
    data: JsonObject.optional(),
  })
  .superRefine((entry, ctx) => {
    if (entry.error_code !== undefined && entry.outcome !== "error") {
      ctx.addIssue({ code: "custom", message: "a line with an error_code has outcome error", path: ["outcome"] });
    }
    if (entry.kind !== "rpc_call") return;
    for (const field of RPC_CALL_FIELDS) {
      if (entry[field] === undefined) {
        ctx.addIssue({ code: "custom", message: `an rpc_call line needs ${field}`, path: [field] });
      }
    }
  });
export type AuditEntry = z.infer<typeof AuditEntry>;
