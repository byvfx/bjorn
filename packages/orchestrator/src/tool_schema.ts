// What a model is told a scene tool takes: the contract's own definition of the method's params
// (`rpc_protocol.v1.json`), without `meta`, which the host fills in.
//
// It is built from the schema file and never written by hand: a hand-written copy said an op of
// `scene.mutate` has the one field `op`, and a model that keeps to what it is told then sends
// `{"op": "export"}` for ever (the first live run, 2026-12-10).
//
// The contract is written for four validators; this is written for a model and for the provider
// between: one self-contained object in the keywords every provider's tool schema reads. So a
// `$ref` is replaced by what it names, `oneOf` becomes `anyOf`, a `const` a one-value `enum` with
// its type, a tuple of like items an array of that length, and the ±(2^53 − 1) bounds every
// integer of the contract carries are left out. The zod model still judges what comes back.
import { loadSchema } from "@vfx-harness/contracts";

export type ToolSchema = { [keyword: string]: unknown };
type Definitions = Record<string, unknown>;

const FILE = "rpc_protocol.v1.json";
const REF = "#/$defs/";
const MAX_SAFE = Number.MAX_SAFE_INTEGER;
/** The open values of the contract, which are recursive there: told as what they are. */
const OPEN: Record<string, ToolSchema> = {
  JsonValue: { description: "Any JSON value." },
  JsonObject: { type: "object", description: "A JSON object: any keys, any JSON values." },
};
/** The keywords carried over as they are. Any other is an error: see `plain`. */
const KEPT = new Set(["type", "description", "enum", "required", "minItems", "maxItems", "minLength", "pattern"]);

export class ToolSchemaError extends Error {}

/** The parameters of the tool for the method whose params are `definition` (`SceneMutateParams`). */
export function toolParameters(definition: string, defs: Definitions = loadSchema(FILE).$defs): ToolSchema {
  const schema = plain({ $ref: `${REF}${definition}` }, definition, defs, []);
  const properties = schema.properties as Record<string, unknown> | undefined;
  if (schema.type !== "object" || properties === undefined) throw new ToolSchemaError(`${definition}: not an object with properties`);
  const { meta: _meta, ...rest } = properties;
  const required = Array.isArray(schema.required) ? schema.required.filter((name) => name !== "meta") : [];
  return { ...schema, properties: rest, required };
}

/** `node` in the keywords a provider reads. A keyword this does not know stops it: a contract
 *  that starts to use one (`if`, `not`) must be given a rule here, not sent on unread. */
function plain(node: unknown, at: string, defs: Definitions, inside: readonly string[]): ToolSchema {
  if (typeof node !== "object" || node === null || Array.isArray(node)) throw new ToolSchemaError(`${at}: not a schema object`);
  const from = node as ToolSchema;
  const out: ToolSchema = {};
  if (typeof from.$ref === "string") {
    if (!from.$ref.startsWith(REF)) throw new ToolSchemaError(`${at}: a $ref outside the file, ${from.$ref}`);
    const name = from.$ref.slice(REF.length);
    const target = defs[name];
    // A definition that leads back to itself has no written-out form: the two the contract has
    // are the open values, told as open.
    if (OPEN[name] !== undefined) Object.assign(out, OPEN[name]);
    else if (target === undefined) throw new ToolSchemaError(`${at}: no definition ${name}`);
    else if (inside.includes(name)) throw new ToolSchemaError(`${at}: the definition ${name} contains itself`);
    else Object.assign(out, plain(target, name, defs, [...inside, name]));
  }
  // What stands beside a `$ref` (a description of this use of it) is read after it.
  for (const [keyword, value] of Object.entries(from)) {
    if (keyword === "$ref") continue;
    if (KEPT.has(keyword)) out[keyword] = value;
    else if (keyword === "const") {
      out.type = typeOf(value, at);
      out.enum = [value];
    } else if (keyword === "oneOf" || keyword === "anyOf") {
      if (!Array.isArray(value)) throw new ToolSchemaError(`${at}: ${keyword} is not a list`);
      out.anyOf = value.map((variant, index) => plain(variant, `${at}.${keyword}.${index}`, defs, inside));
    } else if (keyword === "properties") {
      out.properties = Object.fromEntries(
        Object.entries(value as Record<string, unknown>).map(([name, property]) => [name, plain(property, `${at}.${name}`, defs, inside)]),
      );
    } else if (keyword === "items") {
      if (value !== false) out.items = plain(value, `${at}.items`, defs, inside);
      else if (from.prefixItems === undefined) throw new ToolSchemaError(`${at}: items: false without prefixItems has no rule`);
    } else if (keyword === "prefixItems") {
      Object.assign(out, tuple(from, at, defs, inside));
    } else if (keyword === "additionalProperties") {
      out.additionalProperties = typeof value === "boolean" ? value : plain(value, `${at}.additionalProperties`, defs, inside);
    } else if (keyword === "minimum" || keyword === "maximum") {
      if (value !== MAX_SAFE && value !== -MAX_SAFE) out[keyword] = value;
    } else throw new ToolSchemaError(`${at}: the keyword ${keyword} has no rule in tool_schema.ts`);
  }
  // A bare list of values says no type; some providers want one beside it.
  if (out.type === undefined && Array.isArray(out.enum) && out.enum.length > 0) {
    const types = new Set(out.enum.map((value) => typeOf(value, at)));
    if (types.size === 1) out.type = [...types][0];
  }
  return out;
}

/** A closed tuple whose items are all alike (`FrameRange`), as an array of exactly that length. */
function tuple(from: ToolSchema, at: string, defs: Definitions, inside: readonly string[]): ToolSchema {
  const prefix = from.prefixItems;
  if (!Array.isArray(prefix) || prefix.length === 0 || from.items !== false) {
    throw new ToolSchemaError(`${at}: only a closed tuple (prefixItems with items: false) has a rule`);
  }
  const items = prefix.map((item, index) => plain(item, `${at}.${index}`, defs, inside));
  const first = JSON.stringify(items[0]);
  if (items.some((item) => JSON.stringify(item) !== first)) throw new ToolSchemaError(`${at}: a tuple of unlike items has no rule`);
  return { items: items[0], minItems: prefix.length, maxItems: prefix.length };
}

function typeOf(value: unknown, at: string): string {
  if (typeof value === "string") return "string";
  if (typeof value === "boolean") return "boolean";
  if (typeof value === "number") return Number.isInteger(value) ? "integer" : "number";
  throw new ToolSchemaError(`${at}: a constant that is no string, number or boolean`);
}
