// The content flags of a shot's record (`shot.json`, spec section 6.14, ADR-048), joined into the
// governance of every run for the shot (guardrail 5). They are added to the envelope's and never
// take one away. Only `content_flags` in a valid record of this shot is a person's word: a record
// that leaves them out, that is not there, that cannot be read or that is not valid says nothing,
// and the shot is then treated as a flagged one (user, 2026-12-24).
import { isUtf8 } from "node:buffer";
import { constants } from "node:fs";
import { open } from "node:fs/promises";
import { isDeepStrictEqual } from "node:util";
import { ContentFlags, PathSegment, type Pipeline, ShotRecord, effectiveRoutingPolicy } from "@vfx-harness/contracts";
import type { RouteGovernance } from "./llm_routing.ts";
import { PathMapError, type PathResolver } from "./path_map.ts";

/** What a shot's record says of its content flags. */
export interface ShotFlags {
  /** The flags read, an invalid record's too where they can be told. */
  content_flags: string[];
  /** Why the record is no person's word on the flags: the shot is a flagged one, whatever `content_flags` holds. */
  unsaid?: string;
}

type Shot = Pick<Pipeline, "show" | "sequence" | "shot">;

/** The issues of an invalid record a reason names. */
const MAX_ISSUES = 3;

/**
 * Every value the object in `text`, which is JSON, gives its own `content_flags`. `JSON.parse`
 * keeps the last of several, so an edit that left the old `[]` below a new list would lose the list.
 */
function flagLists(text: string): unknown[] {
  const lists: unknown[] = [];
  let depth = 0;
  let name = "";
  let quoted: number | undefined; // where the string being read starts
  let from: number | undefined; // where the value of a `content_flags` being read starts
  for (const { 0: token, index } of text.matchAll(/\\.|["{}[\],:]/g)) {
    if (quoted !== undefined) {
      if (token !== '"') continue;
      if (depth === 1) name = text.slice(quoted, index + 1);
      quoted = undefined;
      continue;
    }
    if (token === '"') quoted = index;
    if (token === "}" || token === "]") depth -= 1;
    if (from !== undefined && (depth === 0 || (depth === 1 && token === ","))) {
      lists.push(JSON.parse(text.slice(from, index)));
      from = undefined;
    }
    if (token === "{" || token === "[") depth += 1;
    if (token === ":" && depth === 1 && JSON.parse(name) === "content_flags") from = index + 1;
  }
  return lists;
}

/** The flags in `lists`, which may not be valid: one that is none does not take the others with it. */
const flagsIn = (lists: unknown[]): string[] => [
  ...new Set(lists.flatMap((list) => (Array.isArray(list) ? list.filter((flag): flag is string => ContentFlags.element.safeParse(flag).success) : []))),
];

/**
 * Read the flags of `shot`'s record, found through the path map. Never throws: what keeps the
 * record from being read is in `unsaid`, which names places in the file and no value of it.
 */
export async function readShotFlags(paths: PathResolver | undefined, shot: Shot | undefined): Promise<ShotFlags> {
  const read = await readOnce(paths, shot);
  if (read.unsaid !== undefined) return read;
  // A file written over while it is read can come out as half of each, so a person's word is one
  // that is there twice.
  const again = await readOnce(paths, shot);
  if (isDeepStrictEqual(read, again)) return read;
  return {
    content_flags: [...new Set([...read.content_flags, ...again.content_flags])],
    unsaid: again.unsaid ?? "the shot's record changed while it was read",
  };
}

async function readOnce(paths: PathResolver | undefined, shot: Shot | undefined): Promise<ShotFlags> {
  const nothing = (unsaid: string): ShotFlags => ({ content_flags: [], unsaid });
  if (shot === undefined) return nothing("the event was admitted without its shot, so its record cannot be found");
  const names = [shot.show, shot.sequence, shot.shot];
  // Each name is one folder of the record's path: `..` or a slash in one would name another shot's.
  if (!names.every((name) => PathSegment.safeParse(name).success)) return nothing("the shot's names are no folder names, so it has no record");
  const uri = `shows://${names.join("/")}/shot.json`;
  if (paths === undefined) return nothing(`there is no path map to find ${uri} by`);
  let bytes: Buffer;
  try {
    // Opening a named pipe waits for a writer, and the session would wait with it, unless it is
    // asked not to. Windows has no such flag, and no pipe in a folder.
    const file = await open(paths.toHost(uri), constants.O_RDONLY | (constants.O_NONBLOCK ?? 0));
    try {
      if (!(await file.stat()).isFile()) return nothing(`${uri} is no file`);
      bytes = await file.readFile();
    } finally {
      await file.close();
    }
  } catch (error) {
    if (error instanceof PathMapError) return nothing(`${uri} has no path here (${error.message})`);
    const code = (error as NodeJS.ErrnoException).code ?? "unknown";
    return nothing(code === "ENOENT" ? `${uri} is not there` : `${uri} cannot be read (${code})`);
  }
  let data: unknown;
  let lists: unknown[];
  try {
    const text = bytes.toString("utf8"); // throws on more than a string may hold
    data = JSON.parse(text);
    lists = flagLists(text);
  } catch {
    return nothing(`${uri} is not JSON`); // the parser's message quotes the file
  }
  const content_flags = flagsIn(lists);
  // Decoding puts U+FFFD for what is not UTF-8 and says nothing, so the record can look valid.
  if (!isUtf8(bytes)) return { content_flags, unsaid: `${uri} is not UTF-8` };
  if (lists.length > 1) return { content_flags, unsaid: `${uri} has content_flags more than once` };
  const parsed = ShotRecord.safeParse(data);
  if (!parsed.success) {
    const issues = parsed.error.issues.slice(0, MAX_ISSUES).map((issue) => issue.path.join(".") || issue.code);
    return { content_flags, unsaid: `${uri} is not a valid shot record (${issues.join(", ")})` };
  }
  const record = parsed.data;
  if (record.show !== shot.show || record.sequence !== shot.sequence || record.shot !== shot.shot) {
    // Copied from another shot: its `[]` is a person's word on that one.
    return { content_flags, unsaid: `${uri} is the record of another shot` };
  }
  if (record.content_flags === undefined) return nothing(`${uri} has no content_flags: nobody has said what applies to the shot`);
  return { content_flags };
}

/** `governance` with what the shot's record says joined in: more flags or a tighter policy, never less. */
export function withShotFlags(governance: RouteGovernance, shot: ShotFlags): RouteGovernance {
  const content_flags = [...new Set([...governance.content_flags, ...shot.content_flags])];
  if (shot.unsaid !== undefined) return { routing_policy: "local_only", content_flags, shot_record: shot.unsaid };
  return { routing_policy: effectiveRoutingPolicy({ routing_policy: governance.routing_policy, content_flags }), content_flags };
}
