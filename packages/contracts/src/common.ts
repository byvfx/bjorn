// Shared building blocks for the zod models. The JSON Schema files beside `src/` are the source
// of truth: patterns are read from them at import, never retyped here.
import { readFileSync } from "node:fs";
import { z } from "zod";

export const SCHEMA_FILES = [
  "event_envelope.v1.json",
  "app_state.v1.json",
  "rpc_protocol.v1.json",
  "agents_config.v1.json",
  "path_map.v1.json",
  "audit_entry.v1.json",
  "recipe.v1.json",
  "harness_control.v1.json",
  "shot_record.v1.json",
] as const;
export type SchemaFile = (typeof SCHEMA_FILES)[number];

export interface JsonSchemaDocument {
  $id: string;
  $defs: Record<string, Record<string, unknown>>;
  [keyword: string]: unknown;
}

const documents = new Map<SchemaFile, JsonSchemaDocument>();

export function loadSchema(file: SchemaFile): JsonSchemaDocument {
  let doc = documents.get(file);
  if (!doc) {
    doc = JSON.parse(
      readFileSync(new URL(`../${file}`, import.meta.url), "utf8"),
    ) as JsonSchemaDocument;
    documents.set(file, doc);
  }
  return doc;
}

/** The `pattern` at a path below `$defs`, e.g. `patternOf(file, "ContentFlags", "items")`. */
export function patternOf(file: SchemaFile, ...path: string[]): RegExp {
  let node: unknown = loadSchema(file).$defs;
  for (const key of path) {
    node = (node as Record<string, unknown> | undefined)?.[key];
  }
  const pattern = (node as { pattern?: unknown } | undefined)?.pattern;
  if (typeof pattern !== "string") {
    throw new Error(`${file}: no pattern at $defs/${path.join("/")}`);
  }
  return new RegExp(pattern);
}

/** 2^53 - 1: the largest integer the control plane carries through JSON unchanged. */
export const MAX_SAFE_INT = Number.MAX_SAFE_INTEGER;

export const boundedInt = (min: number, max: number = MAX_SAFE_INT) => z.int().min(min).max(max);
export const NonNegativeInt = boundedInt(0);
export const PositiveInt = boundedInt(1);
export const AnyInt = boundedInt(-MAX_SAFE_INT);

export const NonEmptyString = z.string().min(1);
export const Timestamp = z.string().regex(patternOf("event_envelope.v1.json", "Timestamp"));

/** `[first_frame, last_frame]`. */
export const FrameRange = z.tuple([AnyInt, AnyInt]);
export type FrameRange = z.infer<typeof FrameRange>;

export type JsonValue = null | boolean | string | number | JsonValue[] | { [key: string]: JsonValue };
export type JsonObject = { [key: string]: JsonValue };

/**
 * Any JSON value; unlike `z.unknown()` it rejects a missing key. A number at any depth is within
 * ±(2^53 − 1): past that, TypeScript has already read a different number than was written.
 */
export const JsonValue: z.ZodType<JsonValue> = z.lazy(() =>
  z.union([
    z.null(),
    z.boolean(),
    z.string(),
    z.number().min(-MAX_SAFE_INT).max(MAX_SAFE_INT),
    z.array(JsonValue),
    JsonObject,
  ]),
);

/** An open JSON object: any keys, each value a `JsonValue`. */
export const JsonObject: z.ZodType<JsonObject> = z.lazy(() => z.record(z.string(), JsonValue));
