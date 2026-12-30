// The review loop (.claude/workflows/review-loop.js) is run by Claude Code's workflow
// tool, which nothing else in the repository loads: these tests are what catch a script
// that no longer parses, and they run it with its agents stood in for.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const SCRIPT = fileURLToPath(new URL("../../.claude/workflows/review-loop.js", import.meta.url));
const BODY = readFileSync(SCRIPT, "utf8").replace(/^export\s+/gm, "");
const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;

type Opts = { label: string };
type Agent = (prompt: string, opts: Opts) => Promise<unknown>;

// Runs the workflow the way the tool does: its body as an async function, given the
// tool's globals. `agent` answers by the step's label.
function run(agent: Agent): Promise<Record<string, unknown>> {
  const loop = new AsyncFunction("args", "agent", "parallel", "phase", "log", BODY);
  const parallel = (thunks: Array<() => Promise<unknown>>) => Promise.all(thunks.map((t) => t()));
  return loop({}, agent, parallel, () => {}, () => {});
}

describe("review-loop workflow", () => {
  it("parses as the workflow tool runs it: an async function body", () => {
    expect(() => new AsyncFunction(BODY)).not.toThrow();
  });

  it("keeps the fixes as unreviewed when the fix step and the head read after it both give nothing", async () => {
    const heads: Array<string | null> = ["aaaa", null];
    const result = await run(async (_prompt, { label }) => {
      if (label === "head") {
        const sha = heads.shift();
        return sha ? { sha } : null;
      }
      if (label.startsWith("checks")) return { green: true, failures: "" };
      if (label.startsWith("verify")) {
        return { verdicts: [{ index: 1, real: true, evidence: "ran it", tier: "Major", origin: "change", small_fix: false }] };
      }
      if (label.startsWith("fix")) return null;
      return { findings: [{ file: "a.ts", line: 1, summary: "a bug", scenario: "it breaks" }] };
    });
    expect(result.stopped).toMatch(/fix step gave nothing/);
    expect(result.unreviewed_fixes).toEqual(["aaaa..HEAD"]);
  });

  it("keeps the fixes as unreviewed, and the fix step's word as not confirmed, when it answers and no head can be read after it", async () => {
    const heads: Array<string | null> = ["aaaa", null];
    const result = await run(async (_prompt, { label }) => {
      if (label === "head") {
        const sha = heads.shift();
        return sha ? { sha } : null;
      }
      if (label.startsWith("checks")) return { green: true, failures: "" };
      if (label.startsWith("verify")) {
        return { verdicts: [{ index: 1, real: true, evidence: "ran it", tier: "Major", origin: "change", small_fix: false }] };
      }
      if (label.startsWith("fix")) return { fixed: [{ index: 1, commit: "bbbb" }], not_fixed: [] };
      return { findings: [{ file: "a.ts", line: 1, summary: "a bug", scenario: "it breaks" }] };
    });
    expect(result.stopped).toMatch(/no commit read after the fix step/);
    expect(result.unreviewed_fixes).toEqual(["aaaa..HEAD"]);
    const ledger = result.ledger as Array<{ outcome: string }>;
    expect(ledger[0]?.outcome).toBe("fixed in bbbb, not confirmed (no commit read after the fix step)");
  });
});
