// `bjorn recipes` (ADR-040): the recipes of a folder, for a person or a panel to choose from.
import { readdirSync } from "node:fs";
import { join } from "node:path";
import type { Recipe } from "@vfx-harness/contracts";
import { PIPELINE_PARAMETERS, RecipeError, loadRecipe } from "@vfx-harness/cron-bridge";
import { flat } from "@vfx-harness/orchestrator";

/** One recipe as the list shows it. */
export interface RecipeSummary {
  name: string;
  path: string;
  target_agent: string;
  topic: string;
  description: string;
  requires_approval: boolean;
  /** The parameters besides show, sequence and shot, each with whether a run must give it. */
  parameters: { name: string; type: string; required: boolean; description?: string }[];
}

export interface RecipeList {
  recipes: RecipeSummary[];
  /** The files of the folder that are not recipes, each with why. */
  unreadable: { path: string; message: string }[];
}

const pipeline: readonly string[] = PIPELINE_PARAMETERS;

function summary(recipe: Recipe, path: string): RecipeSummary {
  return {
    name: recipe.name,
    path,
    target_agent: recipe.target_agent,
    topic: recipe.topic,
    description: recipe.description,
    requires_approval: recipe.governance.requires_approval,
    parameters: Object.entries(recipe.parameters)
      .filter(([name]) => !pipeline.includes(name))
      .map(([name, parameter]) => ({
        name,
        type: parameter.type,
        required: parameter.required === true && parameter.default === undefined,
        ...(parameter.description === undefined ? {} : { description: parameter.description }),
      })),
  };
}

/** The `.yaml` files of `dir`, by name; `agent` keeps the recipes that are for that agent. */
export function listRecipes(dir: string, agent?: string): RecipeList {
  let names: string[];
  try {
    names = readdirSync(dir, { withFileTypes: true })
      .filter((entry) => !entry.isDirectory() && /\.ya?ml$/i.test(entry.name))
      .map((entry) => entry.name)
      .sort();
  } catch (error) {
    throw new RecipeError(`cannot read the recipes folder ${dir}: ${(error as Error).message}`);
  }
  const list: RecipeList = { recipes: [], unreadable: [] };
  for (const name of names) {
    const path = join(dir, name);
    try {
      const recipe = loadRecipe(path);
      if (agent === undefined || recipe.target_agent === agent) list.recipes.push(summary(recipe, path));
    } catch (error) {
      if (!(error instanceof RecipeError)) throw error;
      list.unreadable.push({ path, message: error.message });
    }
  }
  return list;
}

export function recipeLine(recipe: RecipeSummary): string {
  const needs = recipe.parameters.filter((parameter) => parameter.required).map((parameter) => parameter.name);
  const gate = recipe.requires_approval ? ", waits for approval" : "";
  const more = needs.length > 0 ? `, needs ${needs.join(", ")}` : "";
  return `${recipe.name}  for ${recipe.target_agent}${gate}${more}: ${recipe.description}`;
}

/** The lines under it: each parameter that says what it takes (ADR-050). */
export function parameterLines(recipe: RecipeSummary): string[] {
  return recipe.parameters.flatMap(({ name, required, description }) =>
    description === undefined ? [] : [flat(`    ${name}${required ? "" : " (optional)"}: ${description}`)],
  );
}
