// agents.json v1 (spec sections 5.6 and 5.9). Mirrors agents_config.v1.json definition for
// definition.
import { z } from "zod";
import { DccKind } from "./app_state.ts";
import { NonEmptyString, PositiveInt, patternOf } from "./common.ts";

const FILE = "agents_config.v1.json";

export const Token = z.string().regex(patternOf(FILE, "Token"));

export const LlmRef = z.strictObject({
  provider: NonEmptyString,
  model: NonEmptyString,
});
export type LlmRef = z.infer<typeof LlmRef>;

export const AgentEntry = z.strictObject({
  dcc: DccKind,
  primary_llm: LlmRef,
  local_fallback_llm: LlmRef,
  local_vlm: LlmRef.optional(),
  escalation_llm: LlmRef,
  escalate_on: z.array(Token),
  max_tokens_per_turn: PositiveInt,
  max_turns_per_event: PositiveInt,
  /** The program and its arguments; the supervisor appends the section 6.1 flags. */
  sidecar_cmd: z.array(NonEmptyString).min(1),
});
export type AgentEntry = z.infer<typeof AgentEntry>;

export const AgentsConfig = z.strictObject({
  agents: z
    .record(Token, AgentEntry)
    .refine((agents) => Object.keys(agents).length > 0, { message: "at least one agent" }),
});
export type AgentsConfig = z.infer<typeof AgentsConfig>;
