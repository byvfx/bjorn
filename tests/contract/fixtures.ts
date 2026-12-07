// The shared fixtures: tests/contract/fixtures/{valid,invalid}/*.json. The pytest suite reads
// the same files (conftest.py), so both languages are held to the same verdicts.
import { readFileSync, readdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
import type { SchemaFile } from "@vfx-harness/contracts";

export interface Fixture {
  /** The file name without `.json`. */
  name: string;
  kind: "valid" | "invalid";
  schema: SchemaFile;
  definition: string;
  why: string;
  data: unknown;
}

const root = new URL("./fixtures/", import.meta.url);

export function loadFixtures(): Fixture[] {
  const fixtures: Fixture[] = [];
  for (const kind of ["valid", "invalid"] as const) {
    const dir = new URL(`${kind}/`, root);
    for (const file of readdirSync(fileURLToPath(dir)).sort()) {
      if (!file.endsWith(".json")) continue;
      const document = JSON.parse(readFileSync(new URL(file, dir), "utf8"));
      fixtures.push({ name: file.slice(0, -".json".length), kind, ...document });
    }
  }
  return fixtures;
}
