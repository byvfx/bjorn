// The content flags of a shot's `shot.json` (spec 6.14, ADR-048), as every run for the shot reads
// them: a person's list is taken as it is, anything less leaves the shot a flagged one, and the
// flags are only ever added to what the event says.
import { constants } from "node:buffer";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, symlinkSync, truncateSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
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

  test("one flag that is none does not take the others of its list with it", async () => {
    writeShotRecord(shows, shotRecord({ content_flags: ["talent_nda", null, "Not A Token", "gore"] }));
    expect(await readShotFlags(paths, SHOT)).toEqual({
      content_flags: ["talent_nda", "gore"],
      unsaid: `${URI} is not a valid shot record (content_flags.1, content_flags.2)`,
    });
  });

  test("content_flags twice in one record is no person's word, though JSON takes the last", async () => {
    const unsaid = `${URI} has content_flags more than once`;
    // The flags of each list count, however its name is written.
    for (const name of ['"content_flags" :', '"content\\u005fflags":']) {
      for (const [last, flags] of [[[], ["talent_nda"]], [["gore", "talent_nda"], ["talent_nda", "gore"]]]) {
        writeShotRecord(shows, JSON.stringify(shotRecord({ content_flags: last })).replace("{", `{${name} ["talent_nda"], `));
        expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: flags, unsaid });
      }
    }
    writeShotRecord(shows, JSON.stringify(shotRecord()).replace(/}$/, ', "content_flags": null}'));
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: [], unsaid });
  });

  test("a record that changes while it is read clears no shot", async () => {
    // Written over as it is read, a file can come out as half of each: what clears a shot is read twice.
    const toHost = paths.toHost.bind(paths);
    let after: Record<string, unknown> = {};
    let reads = 0;
    paths.toHost = (uri) => {
      reads += 1;
      if (reads === 2) writeShotRecord(shows, after);
      return toHost(uri);
    };
    const changed = async (from: string[], to: Record<string, unknown>) => {
      reads = 0;
      after = shotRecord(to);
      writeShotRecord(shows, shotRecord({ content_flags: from }));
      return readShotFlags(paths, SHOT);
    };
    const unsaid = "the shot's record changed while it was read";
    expect(await changed([], { shot: "sh020" })).toEqual({ content_flags: [], unsaid: `${URI} is the record of another shot` });
    expect(await changed([], { content_flags: ["gore"] })).toEqual({ content_flags: ["gore"], unsaid });
    expect(await changed(["gore"], { content_flags: [] })).toEqual({ content_flags: ["gore"], unsaid });
    expect(await changed([], { fps: 25 })).toEqual({ content_flags: [] }); // what it says of the flags is the same
  });

  test("content_flags inside another field is not the record's own", async () => {
    const evidence = { content_flags: ["gore"], of: [{ content_flags: [] }, "content_flags"], text: 'a "content_flags": ["gore"], {[' };
    const suggested = { by: "a_tool", at: "2026-12-24T00:00:00Z", evidence };
    writeShotRecord(shows, { suggested, ...shotRecord({ colour_config: 'the "content_flags": [] of \\ show.ocio' }) });
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: [] });
    writeShotRecord(shows, { suggested, ...shotRecord({ content_flags: undefined }) });
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: [], unsaid: `${URI} has no content_flags: nobody has said what applies to the shot` });
  });

  test("a text that is no JSON still gives the flags that can be read in it", async () => {
    const unsaid = `${URI} is not JSON`;
    for (const [text, flags] of [
      ['{"content_flags":["talent_nda"],"fps":', ["talent_nda"]], // a write that stopped
      ['{"content_flags":["talent_nda","go', ["talent_nda"]],
      ['{"fps":24,"content_flags":["talent_nda","gore",],}', ["talent_nda", "gore"]], // a comma too many
      ['{"content_flags":["no flag","gore",["talent_nda"],{"talent_nda":"talent_nda"}],', ["gore"]],
      ['{"content_flags":"gore","notes":["talent_nda"],"gate":{"content_flags":["gore"]},', []],
      ['{"\\x":1,"content_flags":["\\x","gore"]', ["gore"]],
    ] as const) {
      writeShotRecord(shows, text);
      expect(await readShotFlags(paths, SHOT), text).toEqual({ content_flags: flags, unsaid });
    }
  });

  test("a record nested too deeply for the schema fails no run, and its flags count", async () => {
    const evidence = `{"a":${"[".repeat(200_000)}${"]".repeat(200_000)}}`;
    const suggested = `"suggested":{"by":"a_tool","at":"2026-12-24T00:00:00Z","evidence":${evidence}}`;
    writeShotRecord(shows, JSON.stringify(shotRecord({ content_flags: ["gore"] })).replace(/}$/, `,${suggested}}`));
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: ["gore"], unsaid: `${URI} is nested too deeply to be checked` });
  });

  test("a file too long to be text says nothing, and fails no run", async () => {
    // One byte more than a string may hold; the file is sparse where the disk can have one.
    const file = writeShotRecord(shows);
    truncateSync(file, constants.MAX_STRING_LENGTH + 1);
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: [], unsaid: `${URI} is not JSON` });
  }, 60_000);

  test.each<[string, string[]]>([
    ["an empty list", []],
    ["a flag", ["gore"]],
  ])("a file that is not UTF-8 is no person's word, whatever it decodes to: one with %s", async (_label, content_flags) => {
    const file = writeShotRecord(shows, shotRecord({ colour_config: "caf#.ocio", content_flags }));
    const text = readFileSync(file);
    text[text.indexOf("#")] = 0xe9; // an e acute as Latin-1 has it
    writeFileSync(file, text);
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags, unsaid: `${URI} is not UTF-8` });
  });

  // Opening a pipe nobody writes to waits for a writer, and the session with it. Windows has none in a folder.
  test.skipIf(process.platform === "win32")("a pipe of that name is not read", async () => {
    execFileSync("mkfifo", [writeShotRecord(shows).replace("shot.json", "pipe")]);
    renameSync(join(shows, "TEST_SHOW", "sq010", "sh010", "pipe"), join(shows, "TEST_SHOW", "sq010", "sh010", "shot.json"));
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: [], unsaid: `${URI} is no file` });
  });

  // Windows lets only some accounts make a link.
  test.skipIf(process.platform === "win32")("a link is read as the record it leads to", async () => {
    const file = writeShotRecord(shows, shotRecord({ content_flags: ["gore"] }));
    renameSync(file, file.replace("shot.json", "shot_v001.json"));
    symlinkSync("shot_v001.json", file);
    expect(await readShotFlags(paths, SHOT)).toEqual({ content_flags: ["gore"] });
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
    expect((await readShotFlags(paths, SHOT)).unsaid).toBe(`${URI} is no file`);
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
    expect(withShotFlags({ ...open, content_flags: ["gore"] }, { content_flags: [] })).toEqual({ routing_policy: "local_only", content_flags: ["gore"] });
  });

  test("a record that says nothing locks the policy and says why, naming no flag nobody gave", () => {
    expect(withShotFlags(open, { content_flags: [], unsaid: "why" })).toEqual({ routing_policy: "local_only", content_flags: [], shot_record: "why" });
  });
});
