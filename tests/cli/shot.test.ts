// `bjorn shot` (spec 5.16, ADR-050): a shot's facts and the newest version of each of its files,
// from a show made in a temporary folder.
import { execFileSync, spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, test } from "vitest";
import { bjorn } from "../../packages/cli/src/cli.ts";
import { type ShotReport, sequences, shotLines, shotReport } from "../../packages/cli/src/shot.ts";
import { PathResolver, currentPlatform } from "../../packages/orchestrator/src/path_map.ts";

const SHOT = { show: "SYNTH", sequence: "s000", shot: "sh010" };
const AT = "shows://SYNTH/s000/sh010";

let dir: string;
let map: string;
let paths: PathResolver;
beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "bjorn-shot-"));
  map = join(dir, "path_map.json");
  writeFileSync(map, JSON.stringify({ roots: { shows: { [currentPlatform()]: join(dir, "shows").replaceAll("\\", "/") } } }));
  mkdirSync(join(dir, "shows", "SYNTH", "s000", "sh010"), { recursive: true });
  paths = PathResolver.load(map);
});
afterEach(() => rmSync(dir, { recursive: true, force: true }));

/** Write files of the shot, each named from the shot's folder. */
function put(...files: string[]): void {
  for (const file of files) {
    const path = join(dir, "shows", "SYNTH", "s000", "sh010", file);
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, "x");
  }
}
const frames = (path: string, first: number, last: number) =>
  Array.from({ length: last - first + 1 }, (_, at) => path.replace("####", String(first + at).padStart(4, "0")));

function record(change: Record<string, unknown> = {}): void {
  const fixture = JSON.parse(
    readFileSync(new URL("../contract/fixtures/valid/shot_record.ShotRecord.as_shot_create_writes.json", import.meta.url), "utf8"),
  ) as { data: Record<string, unknown> };
  const data = { ...fixture.data, ...SHOT, content_flags: [], ...change };
  writeFileSync(join(dir, "shows", "SYNTH", "s000", "sh010", "shot.json"), JSON.stringify(data));
}
const read = async (): Promise<ShotReport> => (await shotReport(paths, SHOT))!;

describe("files as sequences", () => {
  test("two or more numbered alike are one, with its range and its gaps; one alone is a file", () => {
    expect(sequences(["a.1001.exr", "a.1002.exr", "a.1005.exr", "b.1001.exr", "comp.mov"])).toEqual([
      { file: "a.####.exr", frames: [1001, 1005], missing: 2 },
      { file: "b.1001.exr" },
      { file: "comp.mov" },
    ]);
  });

  test("numbers that grow past their padding stay one sequence, and other paddings are others", () => {
    expect(sequences(["a.0999.exr", "a.1000.exr", "a.9999.exr", "a.10000.exr"])).toEqual([
      { file: "a.####.exr", frames: [999, 10000], missing: 8998 },
    ]);
    expect(sequences(["a.1.exr", "a.2.exr", "a.001.exr", "a.002.exr"])).toEqual([
      { file: "a.###.exr", frames: [1, 2] },
      { file: "a.#.exr", frames: [1, 2] },
    ]);
  });
});

describe("a shot's report", () => {
  test("the record's facts, and the newest version of each thing as an address, plates first", async () => {
    record();
    put(
      ...frames("in/plate/sh010_pl01_v001/sh010_pl01_v001.####.exr", 1001, 1003),
      ...frames("in/element/sh010_el01_v002/sh010_el01_v002.####.exr", 1001, 1003),
      ...frames("render/lighting/v009/l.####.exr", 1001, 1003),
      ...frames("render/lighting/v010/l.####.exr", 1001, 1003),
      "publish/plates/comfyui/v001/sh010_plate.exr",
      "publish/plates/comfyui/v001/sh010_plate.comfy.json",
      "publish/comp/v001/sh010_comp.mov",
    );
    const report = await read();
    expect(report).toMatchObject({ ...SHOT, content_flags: [], left_out: 0 });
    expect(report.record).toHaveProperty("fps");
    expect(report).not.toHaveProperty("record_problem");
    expect(report.files).toEqual([
      { kind: "plate", name: "sh010_pl01", version: "v001", uri: `${AT}/in/plate/sh010_pl01_v001/sh010_pl01_v001.####.exr`, frames: [1001, 1003] },
      { kind: "element", name: "sh010_el01", version: "v002", uri: `${AT}/in/element/sh010_el01_v002/sh010_el01_v002.####.exr`, frames: [1001, 1003] },
      // By number: v010 is after v009, and the one before it is named.
      { kind: "render", name: "lighting", version: "v010", uri: `${AT}/render/lighting/v010/l.####.exr`, frames: [1001, 1003], older: ["v009"] },
      { kind: "publish", name: "comp", version: "v001", uri: `${AT}/publish/comp/v001/sh010_comp.mov` },
      { kind: "publish", name: "plates/comfyui", version: "v001", uri: `${AT}/publish/plates/comfyui/v001/sh010_plate.exr` },
    ]);
  });

  test("a version still empty, or with only a batch's temporary files, is not the newest", async () => {
    put("render/lighting/v001/a.exr", "render/lighting/v003/.a.123.0.tmp.exr");
    mkdirSync(join(dir, "shows", "SYNTH", "s000", "sh010", "render", "lighting", "v002"));
    expect((await read()).files).toEqual([{ kind: "render", name: "lighting", version: "v001", uri: `${AT}/render/lighting/v001/a.exr` }]);
  });

  test("one version that came as several files lists them all, and is not the version before itself", async () => {
    put(
      ...frames("in/plate/sh010_pl01_v002.####.exr", 1001, 1003),
      "in/plate/sh010_pl01_v002.mov",
      "in/plate/sh010_pl01_v001.mov",
      "in/element/roto_v001/a.exr",
      "in/element/roto_v001.nk",
      "in/ref/board.jpg",
      "in/ref/board.png",
      "render/lighting/v001/a.exr",
      "render/lighting/v1/b.exr",
    );
    const report = await read();
    expect(report.left_out).toBe(0);
    expect(report.files).toEqual([
      { kind: "plate", name: "sh010_pl01", version: "v002", uri: `${AT}/in/plate/sh010_pl01_v002.####.exr`, frames: [1001, 1003], older: ["v001"] },
      { kind: "plate", name: "sh010_pl01", version: "v002", uri: `${AT}/in/plate/sh010_pl01_v002.mov`, older: ["v001"] },
      { kind: "element", name: "roto", version: "v001", uri: `${AT}/in/element/roto_v001/a.exr` },
      { kind: "element", name: "roto", version: "v001", uri: `${AT}/in/element/roto_v001.nk` },
      { kind: "ref", name: "board", uri: `${AT}/in/ref/board.jpg` },
      { kind: "ref", name: "board", uri: `${AT}/in/ref/board.png` },
      // One number written in two ways is one version, each file under the name it has.
      { kind: "render", name: "lighting", version: "v001", uri: `${AT}/render/lighting/v001/a.exr` },
      { kind: "render", name: "lighting", version: "v1", uri: `${AT}/render/lighting/v1/b.exr` },
    ]);
  });

  test("what came in under in/render or in/publish is not the shot's own", async () => {
    put("in/render/lighting_v003/a.exr", "render/lighting/v002/b.exr", "in/publish/comp_v002.mov", "publish/comp/v001/comp.mov");
    expect((await read()).files).toEqual([
      { kind: "in/publish", name: "comp", version: "v002", uri: `${AT}/in/publish/comp_v002.mov` },
      { kind: "in/render", name: "lighting", version: "v003", uri: `${AT}/in/render/lighting_v003/a.exr` },
      { kind: "render", name: "lighting", version: "v002", uri: `${AT}/render/lighting/v002/b.exr` },
      { kind: "publish", name: "comp", version: "v001", uri: `${AT}/publish/comp/v001/comp.mov` },
    ]);
  });

  test("a version is not empty for having its files many folders down", async () => {
    put("in/plate/sh010_pl01_v001/p.exr", ...frames("in/plate/sh010_pl01_v002/exr/2048x1080/aces/graded/p.####.exr", 1001, 1002));
    expect((await read()).files).toEqual([
      { kind: "plate", name: "sh010_pl01", version: "v002", uri: `${AT}/in/plate/sh010_pl01_v002/exr/2048x1080/aces/graded/p.####.exr`, frames: [1001, 1002], older: ["v001"] },
    ]);
  });

  test("a link is not followed: it can lead out of the shot", async () => {
    const outside = join(dir, "elsewhere", "v001");
    mkdirSync(outside, { recursive: true });
    writeFileSync(join(outside, "secret.exr"), "x");
    put("render/lighting/v001/a.exr");
    symlinkSync(join(dir, "elsewhere"), join(dir, "shows", "SYNTH", "s000", "sh010", "render", "other"), "junction");
    expect((await read()).files.map((file) => file.name)).toEqual(["lighting"]);
  });

  test("nor is a link in place of in/, render/ or publish/ itself", async () => {
    const other = join(dir, "shows", "SYNTH", "s000", "sh020");
    for (const file of ["in/plate/p_v001/p.exr", "render/lighting/v001/a.exr", "publish/comp/v001/c.mov"]) {
      mkdirSync(dirname(join(other, file)), { recursive: true });
      writeFileSync(join(other, file), "x");
    }
    for (const name of ["in", "render", "publish"]) symlinkSync(join(other, name), join(dir, "shows", "SYNTH", "s000", "sh010", name), "junction");
    expect((await read()).files).toEqual([]);
  });

  test("a single numbered file is a version of its name, as a sequence is", async () => {
    put(...frames("in/plate/plate_v001.####.exr", 1001, 1002), "in/plate/plate_v002.1001.exr", "in/plate/still.1001.exr");
    expect((await read()).files).toEqual([
      { kind: "plate", name: "plate", version: "v002", uri: `${AT}/in/plate/plate_v002.1001.exr`, older: ["v001"] },
      { kind: "plate", name: "still.1001", uri: `${AT}/in/plate/still.1001.exr` },
    ]);
  });

  test("what is over the limit of one version is counted", async () => {
    put(...Array.from({ length: 11 }, (_, at) => `publish/layout/v001/part_${String.fromCharCode(97 + at)}.usda`));
    const report = await read();
    expect(report.files).toHaveLength(8);
    expect(report.left_out).toBe(3);
    expect(shotLines(report).at(-1)).toBe("  and 3 more, not listed");
  });

  test("no record, one of another shot, or one that does not say: no facts or no clear, and why", async () => {
    const none = await read();
    expect(none).toMatchObject({ files: [], record_problem: `${AT}/shot.json is not there` });
    expect(none).not.toHaveProperty("record");
    expect(none).not.toHaveProperty("content_flags");
    record({ shot: "sh020" });
    const other = await read();
    expect(other).not.toHaveProperty("record");
    expect(other).not.toHaveProperty("content_flags");
    expect(other.record_problem).toBeDefined();
    record({ content_flags: undefined });
    const unsaid = await read();
    expect(unsaid).toHaveProperty("record");
    expect(unsaid).not.toHaveProperty("content_flags");
    expect(shotLines(unsaid)[1]).toMatch(/^ {2}runs on local models only: /);
    record({ content_flags: ["client_nda"] });
    expect(await read()).toMatchObject({ content_flags: ["client_nda"] });
  });

  test("a record replaced while it is read: never one version's facts under the other's flags", async () => {
    record();
    let reads = 0;
    const replaced: Pick<PathResolver, "toHost"> = {
      toHost: (uri) => {
        if (uri.endsWith("/shot.json") && ++reads === swapAt) record({ content_flags: ["client_nda"], frames: [1001, 1200] });
        return paths.toHost(uri);
      },
    };
    let swapAt = 0;
    for (swapAt of [1, 2, 3, 4]) {
      reads = 0;
      record();
      const report = (await shotReport(replaced as PathResolver, SHOT))!;
      if (report.record === undefined) continue;
      const flagged = report.content_flags?.length !== 0;
      expect([swapAt, report.record.frames[1] === 1200]).toEqual([swapAt, flagged]);
    }
  });
});

describe("bjorn shot", () => {
  const run = async (...argv: string[]) => {
    const out: string[] = [];
    const err: string[] = [];
    const code = await bjorn(["shot", ...argv, "--path-map", map], { out: (line) => out.push(line), err: (line) => err.push(line), env: {}, now: () => new Date() });
    return { code, out, err };
  };

  // Opening a pipe waits for a writer and holds the whole process, so the command runs in one of its own.
  test.skipIf(process.platform === "win32")("a record that is a named pipe is said, not waited on", () => {
    execFileSync("mkfifo", [join(dir, "shows", "SYNTH", "s000", "sh010", "shot.json")]);
    const command = ["--import", "./tools/workspace-packages.mjs", "packages/cli/src/main.ts", "shot", "SYNTH/s000/sh010", "--path-map", map];
    const { status, stdout } = spawnSync(process.execPath, command, { cwd: fileURLToPath(new URL("../..", import.meta.url)), encoding: "utf8", timeout: 20_000 });
    expect({ status, stdout }).toMatchObject({ status: 0, stdout: expect.stringContaining("shot.json is no file") });
  }, 30_000);

  test("lines for a person, one document with --json, 1 for no such shot, 2 for what names none", async () => {
    record({ frames: [1001, 1024], fps: 24, size: [640, 360] });
    put(...frames("in/plate/sh010_pl01_v001/p.####.exr", 1001, 1002));
    const listed = await run("SYNTH/s000/sh010");
    expect(listed).toMatchObject({ code: 0, err: [] });
    expect(listed.out).toEqual([
      "SYNTH/s000/sh010  frames 1001-1024  24 fps  640x360  content flags: none",
      `  plate  sh010_pl01 v001  ${AT}/in/plate/sh010_pl01_v001/p.####.exr  1001-1002`,
    ]);
    const document = await run("SYNTH/s000/sh010", "--json");
    expect(document.out).toHaveLength(1);
    expect(JSON.parse(document.out[0]!)).toEqual(await read());
    expect(await run("SYNTH/s000/sh999")).toMatchObject({ code: 1, out: [], err: [expect.stringContaining("no folder for SYNTH/s000/sh999")] });
    for (const argv of [[], ["SYNTH/s000"], ["SYNTH/../sh010"], ["SYNTH/s000/sh010", "extra"]]) {
      expect(await run(...argv), argv.join(" ")).toMatchObject({ code: 2, out: [] });
    }
  });
});
