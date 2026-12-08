// recipes/*.yaml (spec 5.8, recipe.v1, ADR-025): a recipe read and checked, its parameters
// resolved, and the payload a run of it carries. `harness run --recipe` and a schedules.json
// entry that names a recipe both build their payload here, so both run the same definition.
import { readFileSync } from "node:fs";
import { type JsonObject, Recipe } from "@vfx-harness/contracts";
import { parseDocument } from "yaml";

export class RecipeError extends Error {
  override name = "RecipeError";
}

/** A resolved parameter: `string`, or `int_pair` as `[first, last]`. */
export type ParameterValue = string | [number, number];
export type ParameterValues = Record<string, ParameterValue>;

/** The parameters that say which shot a run is for: a target or `--param` fills them. */
export const PIPELINE_PARAMETERS = ["show", "sequence", "shot"] as const;

const PLACEHOLDER = /\{\{([^{}]*)\}\}/g;
const MAX_INT = Number.MAX_SAFE_INTEGER;

/** Read, parse and check a recipe; also that its instructions name only its own parameters. */
export function loadRecipe(path: string): Recipe {
  let text: string;
  try {
    text = readFileSync(path, "utf8");
  } catch (error) {
    throw new RecipeError(`${path}: ${(error as Error).message}`);
  }
  let document: unknown;
  try {
    // The core schema only. A tag it does not know (`!!js/function`, `!custom`) is only a warning
    // to the parser, which reads the value as a string: here it refuses the file, as does a key
    // given twice, and aliases are capped (a "billion laughs" file is refused).
    const parsed = parseDocument(text, { schema: "core", uniqueKeys: true, logLevel: "silent" });
    const problem = parsed.errors[0] ?? parsed.warnings[0];
    if (problem !== undefined) throw problem;
    document = parsed.toJS({ maxAliasCount: 100 });
  } catch (error) {
    throw new RecipeError(`${path}: not a plain YAML recipe: ${(error as Error).message.split("\n")[0]}`);
  }
  return checkRecipe(document, path);
}

/** A parsed recipe document checked against recipe.v1 and its placeholders. */
export function checkRecipe(document: unknown, source = "recipe"): Recipe {
  const parsed = Recipe.safeParse(document);
  if (!parsed.success) {
    const where = parsed.error.issues.map((issue) => `${issue.path.join(".") || "(top)"}: ${issue.message}`);
    throw new RecipeError(`${source}: ${where.join("; ")}`);
  }
  const recipe = parsed.data;
  const unknown = [...recipe.instructions.matchAll(PLACEHOLDER)]
    .map((match) => match[1] ?? "")
    .filter((name) => !Object.hasOwn(recipe.parameters, name));
  if (unknown.length > 0) {
    throw new RecipeError(`${source}: instructions use ${unknown.map((name) => `{{${name}}}`).join(", ")}, which are not parameters`);
  }
  return recipe;
}

/** `1001-1120` or `1001,1120` (each may be negative), or a two-integer array. */
function intPair(value: unknown, name: string): [number, number] {
  let pair: unknown = value;
  if (typeof value === "string") {
    const match = /^\s*(-?[0-9]+)\s*[-,]\s*(-?[0-9]+)\s*$/.exec(value);
    if (match === null) throw new RecipeError(`${name} is an int_pair: write it as first-last, like 1001-1120`);
    pair = [Number(match[1]), Number(match[2])];
  }
  if (
    !Array.isArray(pair) ||
    pair.length !== 2 ||
    !pair.every((n) => typeof n === "number" && Number.isInteger(n) && Math.abs(n) <= MAX_INT)
  ) {
    throw new RecipeError(`${name} is an int_pair: two integers`);
  }
  const [first, last] = pair as [number, number];
  if (first > last) throw new RecipeError(`${name}: ${first}-${last} runs backwards`);
  return [first, last];
}

/**
 * The recipe's parameters with `given` applied: each given name must be a parameter, a string
 * one takes a string, an `int_pair` takes `first-last` or two integers; a parameter not given
 * takes its default, and a required one without a value is refused. Optional parameters with
 * no default and no value are left out.
 */
export function resolveParameters(recipe: Recipe, given: Readonly<Record<string, unknown>>): ParameterValues {
  const values: ParameterValues = {};
  const problems: string[] = [];
  for (const name of Object.keys(given)) {
    if (!Object.hasOwn(recipe.parameters, name)) problems.push(`${name} is not a parameter of ${recipe.name}`);
  }
  for (const [name, spec] of Object.entries(recipe.parameters)) {
    const value = Object.hasOwn(given, name) ? given[name] : spec.default;
    if (value === undefined) {
      if (spec.required === true) problems.push(`${name} is required`);
      continue;
    }
    try {
      if (spec.type === "int_pair") {
        values[name] = intPair(value, name);
      } else if (typeof value === "string" && value.length > 0) {
        values[name] = value;
      } else {
        problems.push(`${name} is a string`);
      }
    } catch (error) {
      problems.push((error as Error).message);
    }
  }
  if (problems.length > 0) throw new RecipeError(`${recipe.name}: ${problems.join("; ")}`);
  return values;
}

const text = (value: ParameterValue) => (typeof value === "string" ? value : `${value[0]}-${value[1]}`);

/**
 * What a run of the recipe carries as `payload` (ADR-025): its name, the instructions with each
 * `{{parameter}}` filled in, the parameters, and its validation rules. A placeholder whose
 * optional parameter has no value stays as written.
 */
export function recipePayload(recipe: Recipe, values: ParameterValues): JsonObject {
  const instructions = recipe.instructions.replace(PLACEHOLDER, (whole, name: string) =>
    Object.hasOwn(values, name) ? text(values[name]!) : whole,
  );
  return {
    recipe: recipe.name,
    instructions,
    parameters: values as JsonObject,
    validation_rules: [...recipe.validation_rules],
  };
}
