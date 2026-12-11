// Acceptance criterion 1 (TypeScript half): every shared fixture gets the same verdict from the
// JSON Schema (ajv) and from the zod model, and that verdict is the one its folder states.
// test_schema_parity.py holds pydantic and jsonschema to the same files.
import {
  APPROVAL_TOPICS,
  AuditKind,
  ERROR_CODES,
  MODEL_REGISTRY,
  REQUEST_METHODS,
  SCHEMA_FILES,
  definitionNames,
  effectiveRoutingPolicy,
  errorCodeName,
  loadSchema,
  validateWithModel,
  validateWithSchema,
} from "@vfx-harness/contracts";
import { describe, expect, test } from "vitest";
import { loadFixtures } from "./fixtures.ts";

const fixtures = loadFixtures();

describe.each(["valid", "invalid"] as const)("%s fixtures", (kind) => {
  const expected = kind === "valid";
  test.each(fixtures.filter((fixture) => fixture.kind === kind))("$name", (fixture) => {
    const verdicts = {
      schema: validateWithSchema(fixture.schema, fixture.definition, fixture.data),
      model: validateWithModel(fixture.schema, fixture.definition, fixture.data),
    };
    expect(verdicts, fixture.why).toEqual({ schema: expected, model: expected });
  });
});

describe("the fixtures cover the contracts", () => {
  const validFor = (definition: string) =>
    fixtures.filter((fixture) => fixture.kind === "valid" && fixture.definition === definition);

  test("there are fixtures of both kinds for each schema file", () => {
    for (const file of SCHEMA_FILES) {
      for (const kind of ["valid", "invalid"]) {
        const count = fixtures.filter((f) => f.schema === file && f.kind === kind).length;
        expect(count, `${kind} fixtures for ${file}`).toBeGreaterThan(0);
      }
    }
  });

  test("all ten scene.mutate ops have a valid fixture", () => {
    const ops = new Set(validFor("MutateOp").map((fixture) => (fixture.data as { op: string }).op));
    expect([...ops].sort()).toEqual(
      [
        "add_sublayer",
        "connect",
        "cook_or_render",
        "create_node",
        "delete_node",
        "export",
        "free_vram",
        "queue_workflow",
        "replace_sublayer",
        "set_param",
      ].sort(),
    );
  });

  test("all seven request methods have a valid fixture", () => {
    const methods = validFor("JsonRpcRequest").map((f) => (f.data as { method: string }).method);
    expect(methods.sort()).toEqual([...REQUEST_METHODS].sort());
  });

  test("all eight audit kinds have a valid AuditEntry fixture", () => {
    const kinds = new Set(validFor("AuditEntry").map((f) => (f.data as { kind: string }).kind));
    expect([...kinds].sort()).toEqual([...AuditKind.options].sort());
  });

  test("all five dcc_context kinds have a valid PiDccAppState fixture", () => {
    const kinds = new Set(validFor("PiDccAppState").map((f) => (f.data as { dcc: string }).dcc));
    expect([...kinds].sort()).toEqual(["blender", "comfyui", "houdini", "nuke", "usd"]);
  });
});

describe("the zod models mirror the schema files", () => {
  test.each(SCHEMA_FILES)("%s: one model per definition, under the same name", (file) => {
    expect(Object.keys(MODEL_REGISTRY[file]).sort()).toEqual(definitionNames(file).sort());
  });

  test("a definition in several schema files is the same in each, descriptions aside", () => {
    const seen = new Map<string, { file: string; body: Record<string, unknown> }>();
    for (const file of SCHEMA_FILES) {
      for (const [name, definition] of Object.entries(loadSchema(file).$defs)) {
        const { description: _, ...body } = definition;
        const first = seen.get(name);
        if (first) expect(body, `${name} in ${file} and ${first.file}`).toEqual(first.body);
        else seen.set(name, { file, body });
      }
    }
    expect(seen.has("Timestamp")).toBe(true);
  });

  test("ERROR_CODES is the schema's ErrorCode list, name for name", () => {
    const listed = loadSchema("rpc_protocol.v1.json").$defs.ErrorCode?.oneOf as {
      const: number;
      title: string;
    }[];
    expect(Object.fromEntries(listed.map((entry) => [entry.title, entry.const]))).toEqual(
      ERROR_CODES,
    );
    for (const code of [-32001, -32002, -32003, -32004, -32005, -32006, -32007, -32008]) {
      expect(errorCodeName(code), `${code}`).toBeDefined();
    }
    expect(errorCodeName(-32009)).toBeUndefined();
  });

  test("REQUEST_METHODS is the schema's JsonRpcRequest list", () => {
    const defs = loadSchema("rpc_protocol.v1.json").$defs;
    const methods = (defs.JsonRpcRequest?.oneOf as { $ref: string }[]).map((entry) => {
      const definition = defs[entry.$ref.split("/").at(-1) as string] as {
        properties: { method: { const: string } };
      };
      return definition.properties.method.const;
    });
    expect(methods).toEqual([...REQUEST_METHODS]);
  });

  test("APPROVAL_TOPICS is the schema's list", () => {
    const text = JSON.stringify(loadSchema("event_envelope.v1.json").$defs.EventEnvelope);
    expect(text).toContain(JSON.stringify([...APPROVAL_TOPICS]));
  });
});

describe("effectiveRoutingPolicy (guardrail 5, ADR-017)", () => {
  test("any content flag forces local_only", () => {
    expect(
      effectiveRoutingPolicy({ routing_policy: "allow_cloud_escalation", content_flags: ["gore"] }),
    ).toBe("local_only");
  });

  test("without flags the stated policy stands", () => {
    expect(
      effectiveRoutingPolicy({ routing_policy: "allow_cloud_escalation", content_flags: [] }),
    ).toBe("allow_cloud_escalation");
    expect(effectiveRoutingPolicy({ routing_policy: "local_only", content_flags: [] })).toBe(
      "local_only",
    );
  });
});
