// A recipes/*.yaml file (spec sections 5.8 and 5.9), read as JSON after YAML parsing. Mirrors
// recipe.v1.json definition for definition.
import { z } from "zod";
import { FrameRange, NonEmptyString, patternOf } from "./common.ts";
import { ContentFlags, RoutingPolicy, Subject } from "./event_envelope.ts";

const FILE = "recipe.v1.json";

export const Token = z.string().regex(patternOf(FILE, "Token"));

export const OneLine = z.string().regex(patternOf(FILE, "OneLine"));

export const ParameterType = z.enum(["string", "int_pair"]);
export type ParameterType = z.infer<typeof ParameterType>;

export const RecipeParameter = z
  .strictObject({
    type: ParameterType,
    required: z.boolean().optional(),
    default: z.union([z.string(), FrameRange]).optional(),
    /** One line for whoever fills it in, a person or a model (ADR-050). */
    description: OneLine.optional(),
  })
  .superRefine((parameter, ctx) => {
    if (parameter.default === undefined) return;
    const isString = typeof parameter.default === "string";
    if (isString !== (parameter.type === "string")) {
      ctx.addIssue({ code: "custom", message: "default must be of the parameter's type", path: ["default"] });
    }
    if (parameter.required === true) {
      ctx.addIssue({ code: "custom", message: "a required parameter has no default", path: ["default"] });
    }
  });
export type RecipeParameter = z.infer<typeof RecipeParameter>;

export const RecipeGovernance = z.strictObject({
  auth_scope: z.array(NonEmptyString),
  requires_approval: z.boolean(),
  routing_policy: RoutingPolicy,
  content_flags: ContentFlags,
});
export type RecipeGovernance = z.infer<typeof RecipeGovernance>;

export const Recipe = z.strictObject({
  schema_version: z.literal("1.0"),
  name: Token,
  description: NonEmptyString,
  target_agent: Token,
  topic: Subject,
  parameters: z.record(Token, RecipeParameter),
  instructions: NonEmptyString,
  validation_rules: z.array(NonEmptyString),
  governance: RecipeGovernance,
});
export type Recipe = z.infer<typeof Recipe>;
