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

// What each review step answers: the code-review agent text, the step that copies it out and
// the Fable pass their schema's object.
function review(label: string, findings: unknown[], skillReport = true): unknown {
  if (label.startsWith("code-review")) return "the review, as text";
  return label.startsWith("findings") ? { findings, skill_report: skillReport } : { findings };
}

// A run whose head never moves and whose checks pass, with the reviews answered by the test.
function runReviews(answer: (label: string, opts: Opts, prompt: string) => unknown): Promise<Record<string, unknown>> {
  return run(async (prompt, opts) => {
    if (opts.label === "head") return { sha: "aaaa" };
    if (opts.label.startsWith("checks")) return { green: true, failures: "" };
    if (opts.label.startsWith("verify")) {
      return { verdicts: [{ index: 1, real: true, evidence: "ran it", tier: "Note", origin: "main", small_fix: false }] };
    }
    return answer(opts.label, opts, prompt);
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
  it("gives the code-review agent no schema, and has its text copied out by a step that has one", async () => {
    const schemas = new Map<string, unknown>();
    const prompts = new Map<string, string>();
    const result = await runReviews((label, opts, prompt) => {
      schemas.set(label, opts.schema);
      prompts.set(label, prompt);
      return review(label, label.startsWith("findings") ? [BUG] : []);
    });
    expect(schemas.has("code-review:1")).toBe(true);
    expect(schemas.get("code-review:1")).toBeUndefined();
    expect(schemas.get("findings:1")).toMatchObject({ required: ["findings", "skill_report"] });
    expect(prompts.get("findings:1")).toContain("the review, as text");
    expect(result.ledger).toMatchObject([BUG]);
    expect(result).not.toHaveProperty("no_skill_review");
  });

  it("says which rounds had no report from the skill, and keeps the agent's own findings", async () => {
    const result = await runReviews((label) => review(label, label.startsWith("findings") ? [BUG] : [], false));
    expect(result.no_skill_review).toMatch(/^round 1 \(origin\/main\.\.\.aaaa\): the code-review skill gave no report/);
    expect(result.ledger).toMatchObject([BUG]);
  });

  it("says so of a round that found nothing too, without saying that the agent read the change", async () => {
    const result = await runReviews((label) => review(label, [], false));
    expect(result.no_skill_review).toMatch(/^round 1 .*its agent's own reading, if it gave one/);
  });

  it("returns the code-review agent's text when the step that copies it out gives nothing", async () => {
    const result = await runReviews((label) => (label.startsWith("findings") ? null : review(label, [BUG])));
    expect(result.stopped).toMatch(/code-review gave nothing/);
    expect(result.code_review_text).toBe("the review, as text");
    expect(result.ledger).toMatchObject([BUG]);
  });
  // AGENTS.md, Checks: a new corner is left. A Minor there is filed whatever its fix's size;
  // a Blocker or a Major there gets the smallest fix, and its proper design an issue.
  type Corner = { origin?: string; newCorner?: boolean; fixed?: string; heads?: Array<string | null> };
  function cornerRun(tier: string, prompts: Map<string, string>, c: Corner = {}): Promise<Record<string, unknown>> {
    const heads = c.heads ? [...c.heads] : null;
    return run(async (prompt, { label }) => {
      prompts.set(label, prompt);
      if (label === "head") {
        if (!heads) return { sha: "aaaa" };
        const sha = heads.length > 1 ? heads.shift() : heads[0];
        return sha ? { sha } : null;
      }
      if (label.startsWith("checks")) return { green: true, failures: "" };
      if (label.startsWith("verify")) {
        return { verdicts: [{ index: 1, real: true, evidence: "ran it", tier, origin: c.origin ?? "change", small_fix: true, new_corner: c.newCorner ?? true }] };
      }
      if (label.startsWith("fix")) return c.fixed ? { fixed: [{ index: 1, commit: c.fixed }], not_fixed: [] } : null;
      return review(label, [BUG]);
    });
  }

  it("leaves a small Minor that turns a new corner to an issue filed with file_issue.py", async () => {
    const prompts = new Map<string, string>();
    const result = await cornerRun("Minor", prompts);
    expect([...prompts.keys()].some((l) => l.startsWith("fix"))).toBe(false);
    const ledger = result.ledger as Array<{ outcome: string }>;
    expect(ledger[0]?.outcome).toMatch(/new corner/);
    expect(ledger[0]?.outcome).toMatch(/tools\/codereview\/file_issue\.py/);
  });

  it("asks only the smallest fix of a Major that turns a new corner", async () => {
    const prompts = new Map<string, string>();
    await cornerRun("Major", prompts);
    expect(prompts.get("fix:1")).toMatch(/smallest fix that closes the hole/);
    expect(prompts.get("fix:1")).toContain("1. [Major, a new corner] a.ts:1: a bug");
  });

  it("does not mark a Major that turns no new corner", async () => {
    const prompts = new Map<string, string>();
    await cornerRun("Major", prompts, { newCorner: false });
    expect(prompts.get("fix:1")).toContain("1. [Major] a.ts:1: a bug");
  });

  it("asks for the proper design's issue on the row of a new corner's fixed Major", async () => {
    const prompts = new Map<string, string>();
    const result = await cornerRun("Major", prompts, { fixed: "bbbb", heads: ["aaaa", "bbbb"] });
    const ledger = result.ledger as Array<{ outcome: string }>;
    expect(ledger[0]?.outcome).toMatch(/^fixed in bbbb \(the smallest fix of a new corner: .*file_issue\.py\)/);
  });

  it("keeps that ask on the row when no head is read after the fix step", async () => {
    const prompts = new Map<string, string>();
    const result = await cornerRun("Major", prompts, { fixed: "bbbb", heads: ["aaaa", null] });
    const ledger = result.ledger as Array<{ outcome: string }>;
    expect(ledger[0]?.outcome).toMatch(/^fixed in bbbb, not confirmed .*new corner.*file_issue\.py/);
  });

  it("leaves a Major from main that turns a new corner to a pull request of its own", async () => {
    const prompts = new Map<string, string>();
    const result = await cornerRun("Major", prompts, { origin: "main" });
    expect([...prompts.keys()].some((l) => l.startsWith("fix"))).toBe(false);
    const ledger = result.ledger as Array<{ outcome: string }>;
    expect(ledger[0]?.outcome).toMatch(/pull request of its own/);
  });

  it("asks the verify step whether a finding turns a new corner", async () => {
    const prompts = new Map<string, string>();
    await cornerRun("Minor", prompts);
    expect(prompts.get("verify:1")).toMatch(/new corner/);
  });
});
