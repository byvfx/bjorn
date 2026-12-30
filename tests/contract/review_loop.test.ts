// The review loop (.claude/workflows/review-loop.js) is run by Claude Code's workflow
// tool, which nothing else in the repository loads: these tests are what catch a script
// that no longer parses, and they run it with its agents stood in for.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const SCRIPT = fileURLToPath(new URL("../../.claude/workflows/review-loop.js", import.meta.url));
const BODY = readFileSync(SCRIPT, "utf8").replace(/^export\s+/gm, "");
const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;

type Opts = { label: string; schema?: unknown };
type Agent = (prompt: string, opts: Opts) => Promise<unknown>;

// Runs the workflow the way the tool does: its body as an async function, given the
// tool's globals. `agent` answers by the step's label.
function run(agent: Agent): Promise<Record<string, unknown>> {
  const loop = new AsyncFunction("args", "agent", "parallel", "phase", "log", BODY);
  const parallel = (thunks: Array<() => Promise<unknown>>) => Promise.all(thunks.map((t) => t()));
  return loop({}, agent, parallel, () => {}, () => {});
}

const BUG = { file: "a.ts", line: 1, summary: "a bug", scenario: "it breaks" };

// What each reviewer answers: the code-review agent text, the Fable pass its schema's object.
function review(label: string, findings: unknown[], skillReport = true): unknown {
  return label.startsWith("code-review")
    ? `\`\`\`json\n${JSON.stringify({ skill_report: skillReport, findings })}\n\`\`\``
    : { findings };
}

// A run whose head never moves and whose checks pass, with the reviews answered by the test.
function runReviews(answer: (label: string, opts: Opts) => unknown): Promise<Record<string, unknown>> {
  return run(async (_prompt, opts) => {
    if (opts.label === "head") return { sha: "aaaa" };
    if (opts.label.startsWith("checks")) return { green: true, failures: "" };
    if (opts.label.startsWith("verify")) {
      return { verdicts: [{ index: 1, real: true, evidence: "ran it", tier: "Note", origin: "main", small_fix: false }] };
    }
    return answer(opts.label, opts);
  });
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
      return review(label, [BUG]);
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
      return review(label, [BUG]);
    });
    expect(result.stopped).toMatch(/no commit read after the fix step/);
    expect(result.unreviewed_fixes).toEqual(["aaaa..HEAD"]);
    const ledger = result.ledger as Array<{ outcome: string }>;
    expect(ledger[0]?.outcome).toBe("fixed in bbbb, not confirmed (no commit read after the fix step)");
  });

  // The skill runs in a fork that inherits its caller's tools: with a schema that is
  // StructuredOutput, the fork puts its findings there and the skill reports nothing.
  it("gives the code-review agent no schema, and reads the findings from its text", async () => {
    const schemas = new Map<string, unknown>();
    const result = await runReviews((label, opts) => {
      schemas.set(label, opts.schema);
      return review(label, label.startsWith("code-review") ? [BUG] : []);
    });
    expect(schemas.has("code-review:1")).toBe(true);
    expect(schemas.get("code-review:1")).toBeUndefined();
    expect(result.ledger).toMatchObject([BUG]);
    expect(result).not.toHaveProperty("no_skill_review");
  });

  it("says which rounds had no report from the skill, and keeps the agent's own findings", async () => {
    const result = await runReviews((label) => review(label, label.startsWith("code-review") ? [BUG] : [], false));
    expect(result.no_skill_review).toMatch(/round 1\b.*code-review skill gave no report/);
    expect(result.ledger).toMatchObject([BUG]);
  });

  it("says so in a round that found nothing too", async () => {
    const result = await runReviews((label) => review(label, [], false));
    expect(result.no_skill_review).toMatch(/round 1\b/);
  });

  it("stops on a code-review answer it cannot read, and returns the answer", async () => {
    const result = await runReviews((label) => (label.startsWith("code-review") ? "No bugs {here}." : { findings: [BUG] }));
    expect(result.stopped).toMatch(/code-review.*could not be read/);
    expect(result.code_review_answer).toBe("No bugs {here}.");
    expect(result.ledger).toMatchObject([BUG]);
  });
});
