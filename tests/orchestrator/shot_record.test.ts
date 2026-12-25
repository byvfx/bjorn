// The content flags of a shot's `shot.json` (spec 6.14, ADR-048), as every run for the shot reads
// them: a person's list is taken as it is, anything less leaves the shot a flagged one, and the
// flags are only ever added to what the event says.
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { effectiveRoutingPolicy } from "@vfx-harness/contracts";
import { afterEach, beforeEach, describe, expect, test } from "vitest";
import { PathResolver, currentPlatform, readShotFlags, withShotFlags } from "../../packages/orchestrator/src/index.ts";
import { SHOT, shotRecord, writeShotRecord } from "./envelopes.ts";

const URI = "shows://TEST_SHOW/sq010/sh010/shot.json";
let shows: string;
let paths: PathResolver;
beforeEach(() => {
  shows = mkdtempSync(join(tmpdir(), "vfx-record-"));
  paths = new PathResolver({ roots: { shows: { [currentPlatform()]: shows.replaceAll("\\", "/") } } });
});
afterEach(() => rmSync(shows, { recursive: true, force: true }));

describe("readShotFlags", () => {
  test("a person's list is taken as it is, the empty one too", async () => {
    writeShotRecord(shows, shotRecord({ content_flags: ["gore", "talent_nda"] }));
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: ["gore", "talent_nda"] });
    writeShotRecord(shows, shotRecord());
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: [] });
  });

  test("the file is read each time: a flag set later is there at the next read", async () => {
    writeShotRecord(shows, shotRecord());
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: [] });
    writeShotRecord(shows, shotRecord({ content_flags: ["gore"] }));
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: ["gore"] });
  });

  test.each<[string, unknown, string]>([
    ["leaves content_flags out", shotRecord({ content_flags: undefined }), `${URI} has no content_flags: nobody has said what applies to the shot`],
    ["is empty", "", `${URI} is not JSON`],
    ["is cut short", '{"show": "TEST_SHOW", "content_flags": [', `${URI} is not JSON`],
    ["is no object", "null", `${URI} is not a valid shot record (invalid_type)`],
    ["has content_flags that are no list", shotRecord({ content_flags: "gore" }), `${URI} is not a valid shot record (content_flags)`],
    ["has a null for them", shotRecord({ content_flags: null }), `${URI} is not a valid shot record (content_flags)`],
    ["lacks a fact, with an empty list", shotRecord({ fps: undefined }), `${URI} is not a valid shot record (fps)`],
    ["is another shot's, with an empty list", shotRecord({ shot: "sh020" }), `${URI} is the record of another shot`],
  ])("a record that %s says nothing", async (_label, record, unsaid) => {
    writeShotRecord(shows, record);
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: [], unsaid });
  });

  test("the flags of a record that is not valid, or is another shot's, are added all the same", async () => {
    writeShotRecord(shows, shotRecord({ fps: "24", content_flags: ["gore"] }));
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: ["gore"], unsaid: `${URI} is not a valid shot record (fps)` });
    writeShotRecord(shows, shotRecord({ sequence: "sq020", content_flags: ["gore"] }));
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: ["gore"], unsaid: `${URI} is the record of another shot` });
  });

  test("why a file is not valid names places in it, and no value of it", async () => {
    writeShotRecord(shows, `{"show": "sk-secret-value`);
    expect(JSON.stringify(await readShotFlags(paths, SHOT))).not.toContain("secret");
    writeShotRecord(shows, shotRecord({ fps: "sk-secret-value", size: "sk-secret-value" }));
    const read = await readShotFlags(paths, SHOT);
    expect(read.unsaid).toBe(`${URI} is not a valid shot record (fps, size)`);
  });

  test("a record that is not there, cannot be read or has no path here says nothing", async () => {
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: [], unsaid: `${URI} is not there` });
    mkdirSync(join(shows, "TEST_SHOW", "sq010", "sh010", "shot.json"), { recursive: true }); // a folder of that name
    expect((await readShotFlags(paths, SHOT)).unsaid).toMatch(/shot\.json cannot be read \([A-Z]+\)$/);
    const scratchOnly = new PathResolver({ roots: { scratch: { [currentPlatform()]: "/tmp" } } });
    expect((await readShotFlags(scratchOnly, SHOT)).unsaid).toBe(`${URI} has no path here (no root named shows in path_map.json)`);
    expect((await readShotFlags(undefined, SHOT)).unsaid).toBe(`there is no path map to find ${URI} by`);
    expect((await readShotFlags(paths, undefined)).unsaid).toContain("without its shot");
  });

  test("a name that is no folder name finds no record, not another shot's", async () => {
    writeShotRecord(shows, shotRecord());
    for (const shot of ["../sh010", "..", "a/../sh010", ""]) {
      const read = await readShotFlags(paths, { ...SHOT, shot });
      expect(read).toEqual({ content_flags: [], unsaid: "the shot's names are no folder names, so it has no record" });
    }
  });
});

describe("withShotFlags", () => {
  const open = { routing_policy: "allow_cloud_escalation", content_flags: [] } as const;

  test("the record's flags are added to the event's, once each, and lock the policy", () => {
    expect(withShotFlags(open, { content_flags: ["gore"] })).toEqual({ routing_policy: "local_only", content_flags: ["gore"] });
    expect(withShotFlags({ ...open, content_flags: ["nda", "gore"] }, { content_flags: ["gore", "nudity"] })).toEqual({
      routing_policy: "local_only",
      content_flags: ["nda", "gore", "nudity"],
    });
  });

  test("an empty list changes nothing: it takes no flag and no lock of the event's away", () => {
    expect(withShotFlags(open, { content_flags: [] })).toEqual(open);
    const locked = { routing_policy: "local_only", content_flags: [] } as const;
    expect(withShotFlags(locked, { content_flags: [] })).toEqual(locked);
    const flagged = withShotFlags({ ...open, content_flags: ["gore"] }, { content_flags: [] });
    expect(flagged.content_flags).toEqual(["gore"]);
    expect(effectiveRoutingPolicy({ ...flagged, content_flags: [...flagged.content_flags] })).toBe("local_only");
  });

  test("a record that says nothing locks the policy and says why, naming no flag nobody gave", () => {
    expect(withShotFlags(open, { content_flags: [], unsaid: "why" })).toEqual({ routing_policy: "local_only", content_flags: [], shot_record: "why" });
  });
});
