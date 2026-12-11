// What a model is told the scene tools take (`tool_schema.ts`): the contract's own definitions,
// in the keywords a provider reads. The first live run (2026-12-10) had a hand-written copy that
// gave an op of `scene.mutate` the one field `op`, and the model sent `{"op": "export"}` thirty
// times.
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { validateToolArguments } from "@earendil-works/pi-ai/utils/validation";
import { MutateOp, SceneCheckpointParams, SceneInspectParams, SceneMutateParams, SceneValidateParams, loadSchema } from "@vfx-harness/contracts";
import { describe, expect, test } from "vitest";
import { type ToolSchema, ToolSchemaError, toolParameters } from "../../packages/orchestrator/src/tool_schema.ts";

const TOOLS = {
  SceneInspectParams,
  SceneValidateParams,
  SceneMutateParams,
  SceneCheckpointParams,
};
const FIXTURES = join(import.meta.dirname, "..", "contract", "fixtures");
interface Fixture {
  file: string;
  definition: string;
  data: unknown;
}
const fixtures = (folder: "valid" | "invalid", definition: string): Fixture[] =>
  readdirSync(join(FIXTURES, folder))
    .filter((file) => file.startsWith(`rpc_protocol.${definition}.`))
    .map((file) => ({ file, ...(JSON.parse(readFileSync(join(FIXTURES, folder, file), "utf8")) as { definition: string; data: unknown }) }));

/** Every keyword used anywhere in a schema. */
function keywords(node: unknown, found = new Set<string>(), inProperties = false): Set<string> {
  if (Array.isArray(node)) for (const item of node) keywords(item, found);
  else if (typeof node === "object" && node !== null) {
    for (const [key, value] of Object.entries(node)) {
      if (!inProperties) found.add(key);
      keywords(value, found, key === "properties" && !inProperties);
    }
  }
  return found;
}
/** A tool call's arguments as the harness checks them against the tool's schema before `execute`. */
function checked(parameters: ToolSchema, args: unknown): unknown {
  const call = { type: "toolCall", id: "c1", name: "tool", arguments: args } as Parameters<typeof validateToolArguments>[1];
  return validateToolArguments({ name: "tool", description: "", parameters }, call);
}
const ops = (schema: ToolSchema) => ((schema.properties as Record<string, ToolSchema>).ops?.items as ToolSchema).anyOf as ToolSchema[];
const opNamed = (schema: ToolSchema, name: string) =>
  ops(schema).find((op) => ((op.properties as Record<string, ToolSchema>).op?.enum as string[])[0] === name) as ToolSchema;

describe("the scene tools' parameters, as the model is told them", () => {
  test.each(Object.keys(TOOLS))("%s is one self-contained object without meta, in keywords every provider reads", (definition) => {
    const schema = toolParameters(definition);
    expect(schema.type).toBe("object");
    expect(schema.additionalProperties).toBe(false);
    const contract = loadSchema("rpc_protocol.v1.json").$defs[definition] as { properties: object; required: string[] };
    expect(Object.keys(schema.properties as object)).toEqual(Object.keys(contract.properties).filter((name) => name !== "meta"));
    expect(schema.required).toEqual(contract.required.filter((name) => name !== "meta"));
    const used = keywords(schema);
    for (const unread of ["$ref", "$defs", "oneOf", "const", "prefixItems", "if", "then", "not", "allOf"]) expect(used.has(unread), unread).toBe(false);
    // Every integer of the contract is bounded by ±(2^53 − 1): noise to a model, left out.
    expect(JSON.stringify(schema)).not.toContain(String(Number.MAX_SAFE_INTEGER));
  });

  test("replace_sublayer is told with which layer goes and which takes its place (ADR-038)", () => {
    const op = opNamed(toolParameters("SceneMutateParams"), "replace_sublayer");
    expect(op.required).toEqual(["op", "layer_uri", "with_layer_uri"]);
    const fields = op.properties as Record<string, ToolSchema>;
    expect(fields.layer_uri).toEqual({ type: "string", minLength: 1, description: "The sublayer that goes: one of the stage's sublayers now." });
    expect(fields.with_layer_uri).toEqual({ type: "string", minLength: 1, description: "The layer that takes its place." });
  });

  test("an op of scene.mutate has its own fields: export names target and output_uri (the first live run)", () => {
    const schema = toolParameters("SceneMutateParams");
    expect(ops(schema).map((op) => ((op.properties as Record<string, ToolSchema>).op?.enum as string[])[0])).toEqual(
      MutateOp.options.map((option) => option.shape.op.value),
    );
    expect(opNamed(schema, "export")).toEqual({
      type: "object",
      properties: {
        op: { type: "string", enum: ["export"] },
        target: { type: "string", minLength: 1 },
        output_uri: { type: "string", minLength: 1 },
        frame_range: { description: "[first_frame, last_frame].", type: "array", items: { type: "integer" }, minItems: 2, maxItems: 2 },
      },
      required: ["op", "target", "output_uri"],
      additionalProperties: false,
    });
    // An open value of the contract is told as open, and never as a reference to follow.
    expect((opNamed(schema, "set_param").properties as Record<string, ToolSchema>).value).toEqual({ description: "Any JSON value." });
    expect((opNamed(schema, "create_node").properties as Record<string, ToolSchema>).params).toMatchObject({ type: "object" });
  });

  test("every op the contract's fixtures hold as valid passes the tool's schema as it is, and the model", () => {
    const schema = toolParameters("SceneMutateParams");
    const valid = [...fixtures("valid", "MutateOp"), ...fixtures("valid", "QueueWorkflowOp")];
    expect(valid.length).toBeGreaterThan(10);
    expect(new Set(valid.map((fixture) => (fixture.data as { op: string }).op)).size).toBe(10);
    for (const fixture of valid) {
      const args = { ops: [fixture.data], dry_run: true };
      expect(checked(schema, args), fixture.file).toEqual(args);
      expect(SceneMutateParams.omit({ meta: true }).safeParse(args).success, fixture.file).toBe(true);
    }
  });

  test("an op the contract's fixtures hold as invalid is refused by the tool's schema or by the model behind it", () => {
    const schema = toolParameters("SceneMutateParams");
    const invalid = fixtures("invalid", "MutateOp");
    expect(invalid.length).toBeGreaterThan(3);
    const passedTheSchema: string[] = [];
    for (const fixture of invalid) {
      const args = { ops: [fixture.data] };
      let repaired: unknown;
      try {
        repaired = checked(schema, args);
        passedTheSchema.push(fixture.file);
      } catch {
        continue;
      }
      // What the schema lets through (a number past 2^53, which it does not bound; a value the
      // harness repairs) the contract's model still judges, in `execute`.
      const stillRefused = !SceneMutateParams.omit({ meta: true }).safeParse(repaired).success;
      const repairedToValid = JSON.stringify(repaired) !== JSON.stringify(args);
      expect(stillRefused || repairedToValid, fixture.file).toBe(true);
    }
    expect(passedTheSchema.length).toBeLessThan(invalid.length);
  });

  test("the other three tools take what the contract says, and refuse a value or a field it does not have", () => {
    expect(checked(toolParameters("SceneInspectParams"), { target: "/", depth: 2 })).toEqual({ target: "/", depth: 2 });
    expect(checked(toolParameters("SceneValidateParams"), { rules: ["camera"], expected: { fps: 24 } })).toEqual({ rules: ["camera"], expected: { fps: 24 } });
    expect(checked(toolParameters("SceneCheckpointParams"), { action: "rollback", checkpoint_ref: "cp_1" })).toEqual({ action: "rollback", checkpoint_ref: "cp_1" });
    expect(() => checked(toolParameters("SceneCheckpointParams"), { action: "erase" })).toThrow(/action/);
    expect(() => checked(toolParameters("SceneInspectParams"), { target: "/", rules: ["camera"] })).toThrow(/rules/);
  });

  test("a keyword with no rule stops the build instead of going to a provider unread", () => {
    const defs = (extra: object) => ({ Params: { type: "object", properties: { meta: { type: "object" }, x: extra }, required: ["meta"] } });
    expect(toolParameters("Params", defs({ type: "string", pattern: "^[a-z]+$" }))).toEqual({
      type: "object",
      properties: { x: { type: "string", pattern: "^[a-z]+$" } },
      required: [],
    });
    expect(() => toolParameters("Params", defs({ if: { type: "string" }, then: { minLength: 1 } }))).toThrow(ToolSchemaError);
    expect(() => toolParameters("Params", defs({ $ref: "#/$defs/Missing" }))).toThrow(/no definition Missing/);
    expect(() => toolParameters("Params", defs({ $ref: "other.json#/$defs/X" }))).toThrow(/outside the file/);
    expect(() => toolParameters("Params", defs({ type: "array", prefixItems: [{ type: "string" }, { type: "integer" }], items: false }))).toThrow(/unlike items/);
    expect(() => toolParameters("Params", defs({ type: "array", prefixItems: [{ type: "string" }] }))).toThrow(/closed tuple/);
    expect(() => toolParameters("Missing", {})).toThrow(/no definition Missing/);
    expect(() => toolParameters("Params", defs({ type: "array", items: false }))).toThrow(/items: false/);
    // A definition that contains itself cannot be written out; what stands beside a $ref is kept.
    const tree = { type: "object", properties: { children: { type: "array", items: { $ref: "#/$defs/Tree" } } } };
    expect(() => toolParameters("Params", { ...defs({ $ref: "#/$defs/Tree" }), Tree: tree })).toThrow(/Tree contains itself/);
    const named = { ...defs({ $ref: "#/$defs/Name", description: "The node's name." }), Name: { type: "string", minLength: 1 } };
    expect((toolParameters("Params", named).properties as Record<string, ToolSchema>).x).toEqual({ type: "string", minLength: 1, description: "The node's name." });
    // The same definition twice, side by side, is no cycle.
    const twice = { Params: { type: "object", properties: { a: { $ref: "#/$defs/Name" }, b: { $ref: "#/$defs/Name" } } }, Name: { type: "string" } };
    expect(toolParameters("Params", twice).properties).toEqual({ a: { type: "string" }, b: { type: "string" } });
    expect(() => toolParameters("NotAnObject", { NotAnObject: { type: "string" } })).toThrow(/not an object with properties/);
  });
});
