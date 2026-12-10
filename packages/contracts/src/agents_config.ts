// agents.json v1 (spec sections 5.6, 5.9 and 5.12). Mirrors agents_config.v1.json definition for
// definition.
import { z } from "zod";
import { DccKind } from "./app_state.ts";
import { FrameRange, NonEmptyString, PositiveInt, patternOf } from "./common.ts";

const FILE = "agents_config.v1.json";

export const Token = z.string().regex(patternOf(FILE, "Token"));

/** What a workfile template may name: the shot an event works on. */
export const WORKFILE_PLACEHOLDERS = ["show", "sequence", "shot"] as const;

/**
 * Where an agent's workfile of a shot is (ADR-033): a logical URI or a host path in which
 * `{{show}}`, `{{sequence}}` and `{{shot}}` stand for the event's.
 */
export const WorkfileTemplate = z.string().regex(patternOf(FILE, "WorkfileTemplate"));
export type WorkfileTemplate = z.infer<typeof WorkfileTemplate>;

export const LlmRef = z.strictObject({
  provider: NonEmptyString,
  model: NonEmptyString,
});
export type LlmRef = z.infer<typeof LlmRef>;

/** What the finished event gives a handoff's recipe: an entry may not set these itself. */
export const HANDOFF_EVENT_PARAMETERS = ["show", "sequence", "shot", "artifact_uri"] as const;

/**
 * The recipe a handoff runs (ADR-029): its path, relative to agents.json, and the values of
 * its parameters other than the four the finished event gives.
 */
export const HandoffRecipe = z.strictObject({
  path: NonEmptyString,
  parameters: z
    .record(
      Token.refine((name) => !(HANDOFF_EVENT_PARAMETERS as readonly string[]).includes(name), {
        message: "given by the finished event",
      }),
      z.union([NonEmptyString, FrameRange]),
    )
    .optional(),
});
export type HandoffRecipe = z.infer<typeof HandoffRecipe>;

/**
 * What the host publishes when an event of this agent completes with an exported artifact
 * (spec section 6.9). An object, so a later key can say when it applies.
 */
export const Handoff = z.strictObject({ recipe: HandoffRecipe });
export type Handoff = z.infer<typeof Handoff>;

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
  /** ADR-033. The workfile a session of this agent opens when no event of it has named one. */
  workfile: WorkfileTemplate.optional(),
  /** ADR-029. Each is published once per completed event that exported an artifact. */
  handoffs: z.array(Handoff).optional(),
});
export type AgentEntry = z.infer<typeof AgentEntry>;

export const AgentsConfig = z.strictObject({
  agents: z
    .record(Token, AgentEntry)
    .refine((agents) => Object.keys(agents).length > 0, { message: "at least one agent" }),
});
export type AgentsConfig = z.infer<typeof AgentsConfig>;
