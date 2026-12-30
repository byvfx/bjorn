// The review loop (.claude/workflows/review-loop.js) is run by Claude Code's workflow
// tool, which nothing else in the repository loads: this test is what catches a script
// that no longer parses.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const SCRIPT = fileURLToPath(new URL("../../.claude/workflows/review-loop.js", import.meta.url));

describe("review-loop workflow", () => {
  it("parses as the workflow tool runs it: an async function body", () => {
    const body = readFileSync(SCRIPT, "utf8").replace(/^export\s+/gm, "");
    const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
    expect(() => new AsyncFunction(body)).not.toThrow();
  });
});
