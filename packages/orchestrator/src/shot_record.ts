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

/** What the string `quoted`, quotes and all, says; nothing where it is no JSON. */
function unquoted(quoted: string): string {
  try {
    return JSON.parse(quoted) as string;
  } catch {
    return "";
  }
}

/**
 * How often the object in `text` has a `content_flags` of its own, and the flags in the lists it
 * gives them. `JSON.parse` keeps the last of several, so an edit that left the old `[]` below a new
 * list would lose the list, and it gives nothing of a text that breaks off after one. What is no
 * flag in a list does not take the others with it.
 */
function flagsIn(text: string): { times: number; flags: string[] } {
  const flags = new Set<string>();
  let times = 0;
  let depth = 0;
  let name = "";
  let named = false; // in the value of a `content_flags`
  let list = false; // and that value is a list
  let from: number | undefined; // where the string being read starts
  for (const { 0: token, index } of text.matchAll(/\\.|["{}[\],:]/g)) {
    if (from !== undefined) {
      if (token !== '"') continue;
      if (depth === 1) name = unquoted(text.slice(from, index + 1));
      if (depth === 2 && list) {
        const flag = ContentFlags.element.safeParse(unquoted(text.slice(from, index + 1)));
        if (flag.success) flags.add(flag.data);
      }
      from = undefined;
    } else if (token === '"') {
      from = index;
    } else if (token === "{" || token === "[") {
      depth += 1;
      if (depth === 2) list = named && token === "[";
    } else if (token === "}" || token === "]") {
      depth -= 1;
    } else if (depth === 1) {
      named = token === ":" && name === "content_flags";
      if (named) times += 1;
    }
  }
  return { times, flags: [...flags] };
}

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
  let text: string;
  try {
    text = bytes.toString("utf8");
  } catch {
    return nothing(`${uri} is not JSON`); // more than a string may hold
  }
  const { times, flags: content_flags } = flagsIn(text);
  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch {
    return { content_flags, unsaid: `${uri} is not JSON` }; // the parser's message quotes the file
  }
  // Decoding puts U+FFFD for what is not UTF-8 and says nothing, so the record can look valid.
  if (!isUtf8(bytes)) return { content_flags, unsaid: `${uri} is not UTF-8` };
  if (times > 1) return { content_flags, unsaid: `${uri} has content_flags more than once` };
  let parsed: ReturnType<typeof ShotRecord.safeParse>;
  try {
    parsed = ShotRecord.safeParse(data);
  } catch {
    // The parser has no limit, but the schema calls itself for each level until the stack is full.
    return { content_flags, unsaid: `${uri} is nested too deeply to be checked` };
  }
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
