// `bjorn shot show/sequence/shot` (spec 5.16, ADR-050): a shot's facts and its files, for whoever
// has to name them in a recipe's parameters. Read from disk at each call; nothing is kept, and no
// file but `shot.json` is opened.
import { type Dirent, lstatSync, readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { isDeepStrictEqual } from "node:util";
import { type ControlTarget, LogicalUri, PathSegment, ShotRecord } from "@vfx-harness/contracts";
import { type PathResolver, flat, parseTarget, readShotFlags, targetText } from "@vfx-harness/orchestrator";

export class ShotError extends Error {
  override name = "ShotError";
}

/** One file of the shot, or one sequence of them. */
export interface ShotFile {
  /** The folder of `in/` it came to (`plate`, `element`, ...; `in/render` and `in/publish` in full), or `render` or `publish`. */
  kind: string;
  /** What it is a version of: `sh010_pl01`, `lighting`, `plates/comfyui`. */
  name: string;
  /** Left out for a file whose name has none. */
  version?: string;
  /** A sequence has `####` for its frame number, as many as its numbers have digits. */
  uri: string;
  /** A sequence's first and last frame. */
  frames?: [number, number];
  /** How many frames between them have no file; left out when none is missing. */
  missing?: number;
  /** The versions before this one, the latest first. */
  older?: string[];
}

export interface ShotReport extends ControlTarget {
  /** What the shot's record says; left out where there is no valid one. */
  record?: Pick<ShotRecord, "frames" | "handles" | "fps" | "size">;
  /** The flags a person set, `[]` for none. Left out where nobody has said. */
  content_flags?: string[];
  /** Why the record is no person's word on the flags: such a shot is a flagged one (6.14). */
  record_problem?: string;
  /** The newest version of each, by kind and name. */
  files: ShotFile[];
  /** How many files were left out of `files`. */
  left_out: number;
}

/** The most files listed of one version, and in all. */
const MAX_OF_VERSION = 8;
const MAX_FILES = 80;
const MAX_OLDER = 10;
/** How far under `render/` and `publish/` a version's folder is looked for. */
const VERSION_DEPTH = 4;

const VERSION = /^v[0-9]+$/i;
const VERSIONED = /^(.+)[_.-](v[0-9]+)$/i;
/** The version's name of a frame that came by itself (`plate_v002.1001`). */
const ONE_FRAME = /^(.+[_.-]v[0-9]+)[._][0-9]{1,9}$/i;
/** A frame's file: its number stands alone before the file type. */
const NUMBERED = /^(.*[._])([0-9]{1,9})(\.[^.]+)$/;

/** `show/sequence/shot` as an argument, each a folder's name. */
export function shotTarget(text: string | undefined): ControlTarget | null {
  const target = text === undefined ? null : parseTarget(text);
  if (target === null) return null;
  return [target.show, target.sequence, target.shot].every((name) => PathSegment.safeParse(name).success) ? target : null;
}

const byName = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0);

/**
 * The entries of a folder, by name; none where it is not there. A name that starts with a dot is
 * passed over: a sidecar writes a batch's files under such names until it moves them into place.
 * So is a link, which can lead out of the shot.
 */
function entries(dir: string): Dirent[] {
  try {
    return readdirSync(dir, { withFileTypes: true })
      .filter((entry) => !entry.name.startsWith("."))
      .sort((a, b) => byName(a.name, b.name));
  } catch (error) {
    const code = (error as NodeJS.ErrnoException).code;
    if (code === "ENOENT" || code === "ENOTDIR") return [];
    throw new ShotError(`cannot read ${dir} (${code ?? (error as Error).message})`);
  }
}

const foldersOf = (list: Dirent[]) => list.filter((entry) => entry.isDirectory()).map((entry) => entry.name);
/** A `.json` beside a picture says how it was made (6.12): it is no picture to give a recipe. */
const filesOf = (list: Dirent[]) => list.filter((entry) => entry.isFile() && !/\.json$/i.test(entry.name)).map((entry) => entry.name);

type Group = Pick<ShotFile, "frames" | "missing"> & { file: string };

/**
 * Files as sequences: two or more that differ only in the number before the type are one, and any
 * other is itself. Numbers of one sequence are padded alike (`0999`, `1000`, `10000`).
 */
export function sequences(names: readonly string[]): Group[] {
  const found = new Map<string, { head: string; tail: string; numbers: string[] }>();
  const groups: Group[] = [];
  for (const name of names) {
    const [, head, number, tail] = NUMBERED.exec(name) ?? [];
    if (head === undefined || number === undefined || tail === undefined) {
      groups.push({ file: name });
      continue;
    }
    const key = JSON.stringify([head, tail]);
    const held = found.get(key) ?? { head, tail, numbers: [] };
    held.numbers.push(number);
    found.set(key, held);
  }
  for (const { head, tail, numbers } of found.values()) {
    let left = numbers;
    while (left.length > 0) {
      const width = Math.min(...left.map((number) => number.length));
      const padded = (number: string) => String(Number(number)).padStart(width, "0") === number;
      const alike = left.filter(padded);
      left = left.filter((number) => !padded(number));
      if (alike.length === 1) {
        groups.push({ file: `${head}${alike[0]}${tail}` });
        continue;
      }
      const frames = alike.map(Number);
      const first = frames.reduce((a, b) => Math.min(a, b));
      const last = frames.reduce((a, b) => Math.max(a, b));
      const missing = last - first + 1 - frames.length;
      groups.push({ file: `${head}${"#".repeat(width)}${tail}`, frames: [first, last], ...(missing > 0 ? { missing } : {}) });
    }
  }
  return groups.sort((a, b) => byName(a.file, b.file));
}

/** One version of something: its files are read when they are asked for. */
interface Version {
  kind: string;
  name: string;
  version?: string;
  files(): Group[];
}

/** The files of a version's folder, however far down (`v001/exr/2048x1080/...`): a version is empty only when it has none. */
function within(dir: string, path: string): Group[] {
  const list = entries(dir);
  const here = sequences(filesOf(list)).map((group) => ({ ...group, file: `${path}/${group.file}` }));
  return [...here, ...foldersOf(list).flatMap((name) => within(join(dir, name), `${path}/${name}`))];
}

/** What came in: `in/<kind>/<name>_v001/`, a folder without a version, or a file by itself. */
function delivered(root: string): Version[] {
  const named = (folder: string, name: string, files: () => Group[]): Version => {
    const kind = folder === "render" || folder === "publish" ? `in/${folder}` : folder; // not the shot's own
    const [, of, version] = VERSIONED.exec(name) ?? [];
    return of === undefined || version === undefined ? { kind, name, files } : { kind, name: of, version, files };
  };
  return foldersOf(entries(join(root, "in"))).flatMap((kind) => {
    const dir = join(root, "in", kind);
    const list = entries(dir);
    return [
      ...foldersOf(list).map((name) => named(kind, name, () => within(join(dir, name), `in/${kind}/${name}`))),
      ...sequences(filesOf(list)).map((group) =>
        named(kind, group.file.replace(/(?:[._]#+)?\.[^.]+$/, "").replace(ONE_FRAME, "$1"), () => [{ ...group, file: `in/${kind}/${group.file}` }]),
      ),
    ];
  });
}

/** What was made: `<kind>/<name>/v001/`, the name as deep as it is (`plates/comfyui`). */
function made(root: string, kind: "render" | "publish", under: readonly string[] = []): Version[] {
  const dir = join(root, kind, ...under);
  return foldersOf(entries(dir)).flatMap((name) => {
    if (VERSION.test(name)) {
      const path = [kind, ...under, name].join("/");
      return [{ kind, name: under.join("/") || kind, version: name, files: () => within(join(dir, name), path) }];
    }
    return under.length < VERSION_DEPTH ? made(root, kind, [...under, name]) : [];
  });
}

const numberOf = (version: string | undefined) => (version === undefined ? -1 : Number(version.slice(1)));

/** Plates first, then the client's elements, what else came in, the renders and what is published. */
function rank(kind: string): number {
  const at = ["plate", "element", "", "render", "publish"].indexOf(kind);
  return at === -1 ? 2 : at;
}

/** The newest version of each thing that has files: a version's folder that is still empty is none. */
function newest(root: string, prefix: string): Pick<ShotReport, "files" | "left_out"> {
  const things = new Map<string, Version[]>();
  // To read a folder by its path is to follow a link that stands in its place.
  const own = (name: string) => lstatSync(join(root, name), { throwIfNoEntry: false })?.isDirectory() === true;
  const all = [...(own("in") ? delivered(root) : []), ...(["render", "publish"] as const).flatMap((kind) => (own(kind) ? made(root, kind) : []))];
  for (const version of all) {
    const key = JSON.stringify([version.kind, version.name]);
    things.set(key, [...(things.get(key) ?? []), version]);
  }
  const files: ShotFile[] = [];
  let leftOut = 0;
  const sorted = [...things.values()].sort(([a], [b]) => rank(a!.kind) - rank(b!.kind) || byName(a!.kind, b!.kind) || byName(a!.name, b!.name));
  for (const versions of sorted) {
    const { kind, name } = versions[0]!;
    versions.sort((a, b) => numberOf(b.version) - numberOf(a.version));
    // By number: one version can have come as several things (a sequence and its movie, a folder and a file).
    for (const number of new Set(versions.map((one) => numberOf(one.version)))) {
      const same = versions.filter((one) => numberOf(one.version) === number);
      const groups = same.flatMap(({ version, files: read }) => read().map((group) => ({ ...group, version })));
      if (groups.length === 0) continue;
      const older = versions.flatMap(({ version }) => (version === undefined || numberOf(version) >= number ? [] : [version]));
      let taken = 0;
      for (const { file, version, ...sequence } of groups) {
        const uri = `${prefix}/${file}`;
        if (taken === MAX_OF_VERSION || files.length === MAX_FILES || !LogicalUri.safeParse(uri).success) {
          leftOut += 1;
          continue;
        }
        taken += 1;
        files.push({
          kind,
          name,
          ...(version === undefined ? {} : { version }),
          uri,
          ...sequence,
          ...(older.length === 0 ? {} : { older: [...new Set(older)].slice(0, MAX_OLDER) }),
        });
      }
      break;
    }
  }
  return { files, left_out: leftOut };
}

/** The shot's own valid record. Why there is none is `readShotFlags`' to say. */
function recordOf(paths: PathResolver, target: ControlTarget, uri: string): ShotRecord | undefined {
  let data: unknown;
  try {
    const file = paths.toHost(uri);
    if (!statSync(file).isFile()) return undefined; // to read a named pipe is to wait for its writer
    data = JSON.parse(readFileSync(file, "utf8"));
  } catch {
    return undefined;
  }
  const parsed = ShotRecord.safeParse(data);
  if (!parsed.success) return undefined;
  const { show, sequence, shot } = parsed.data;
  return show === target.show && sequence === target.sequence && shot === target.shot ? parsed.data : undefined;
}

/** The facts of a record that says `flags`: one replaced between the two reads is not mixed with the other. */
function factsOf(record: ShotRecord | undefined, flags: string[]): ShotReport["record"] {
  if (record === undefined || !isDeepStrictEqual(record.content_flags ?? [], flags)) return undefined;
  const { frames, handles, fps, size } = record;
  return { frames, ...(handles === undefined ? {} : { handles }), fps, size };
}

/** The shot's facts and files; null where the path map leads to no such folder. */
export async function shotReport(paths: PathResolver, target: ControlTarget): Promise<ShotReport | null> {
  const prefix = `shows://${targetText(target)}`;
  const root = paths.toHost(prefix);
  try {
    readdirSync(root);
  } catch (error) {
    const code = (error as NodeJS.ErrnoException).code;
    if (code === "ENOENT" || code === "ENOTDIR") return null;
    throw new ShotError(`cannot read ${root} (${code ?? (error as Error).message})`);
  }
  const read = recordOf(paths, target, `${prefix}/shot.json`);
  // The host's own reading of the flags, and the last, so that this never calls a shot clear that a run would not.
  const flags = await readShotFlags(paths, target);
  const record = factsOf(read, flags.content_flags);
  return {
    ...target,
    ...(record === undefined ? {} : { record }),
    ...(flags.unsaid === undefined || flags.content_flags.length > 0 ? { content_flags: flags.content_flags } : {}),
    ...(flags.unsaid === undefined ? {} : { record_problem: flags.unsaid }),
    ...newest(root, prefix),
  };
}

/** The report for a person: the facts on one line, then a line for each file. */
export function shotLines(report: ShotReport): string[] {
  const { record, content_flags: flags, record_problem: problem } = report;
  const facts = record === undefined ? [] : [`frames ${record.frames.join("-")}`, `${record.fps} fps`, record.size.join("x")];
  const said = flags === undefined ? [] : [`content flags: ${flags.length === 0 ? "none" : flags.join(", ")}`];
  return [
    [targetText(report), ...facts, ...said].join("  "),
    ...(problem === undefined ? [] : [`  runs on local models only: ${flat(problem)}`]),
    ...report.files.map(({ kind, name, version, uri, frames, missing, older }) => {
      const range = frames === undefined ? "" : `  ${frames.join("-")}${missing === undefined ? "" : `, ${missing} missing`}`;
      const before = older === undefined ? "" : `  (before it: ${older.join(", ")})`;
      return flat(`  ${kind}  ${name}${version === undefined ? "" : ` ${version}`}  ${uri}${range}${before}`);
    }),
    ...(report.files.length === 0 ? ["  no plates, elements, renders or published files"] : []),
    ...(report.left_out === 0 ? [] : [`  and ${report.left_out} more, not listed`]),
  ];
}
