// JSON Schema (draft 2020-12) validation with ajv, beside the zod models.
import { Ajv2020 } from "ajv/dist/2020.js";
import type { ValidateFunction } from "ajv";
import { SCHEMA_FILES, type SchemaFile, loadSchema } from "./common.ts";

// strictTypes is off: the schemas use `properties` inside `if`/`then` without repeating
// `type: object`, and bounds on `["string", "integer"]` unions. Unknown keywords still throw.
const ajv = new Ajv2020({ strict: true, strictTypes: false, allowUnionTypes: true });
for (const file of SCHEMA_FILES) ajv.addSchema(loadSchema(file));

/** The names under `$defs` in a schema file. */
export function definitionNames(file: SchemaFile): string[] {
  return Object.keys(loadSchema(file).$defs);
}

export function schemaValidator(file: SchemaFile, definition: string): ValidateFunction {
  const validate = ajv.getSchema(`${loadSchema(file).$id}#/$defs/${definition}`);
  if (!validate) throw new Error(`${file}: no definition named ${definition}`);
  return validate;
}

export function validateWithSchema(file: SchemaFile, definition: string, data: unknown): boolean {
  return schemaValidator(file, definition)(data) === true;
}
