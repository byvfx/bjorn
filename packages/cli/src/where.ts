// `harness where <file>` (ADR-040): the agent whose workfile of a shot a file is, and the shot.
// A panel in a DCC knows the file it has open and nothing else; agents.json says where each
// agent's workfile of a shot is (ADR-033), so the file's own path names the shot.
import { type DccKind, LogicalUri, WORKFILE_PLACEHOLDERS } from "@vfx-harness/contracts";
import { existsSync, readdirSync } from "node:fs";
import { type NamedAgent, PathMapError, type PathResolver, shotSessionId } from "@vfx-harness/orchestrator";

/** What a file is to the harness. */
export interface Where {
  agent: string;
  dcc: DccKind;
  show: string;
  sequence: string;
  shot: string;
  /** The file as the agent's template names it: a logical URI, or a host path. */
  workfile: string;
  /** The agent's own session of the shot, where a run of a recipe for it goes. */
  session_id: string;
}

const LOGICAL = /^([a-z0-9_]+):\/\//;
const PLACEHOLDER = new RegExp(`\\{\\{(${WORKFILE_PLACEHOLDERS.join("|")})\\}\\}`, "g");
const literal = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
/**
 * A path or a URI without its `.` segments. The contract takes a template with one
 * (`shows://./{{show}}`), the file it fills in to is the same file, and no DCC names its open
 * file with one. `..` stays: a logical URI has none, and a path with one is not judged here.
 */
const withoutDots = (text: string) => text.replace(/(^|\/)(?:\.\/)+/g, "$1").replace(/\/\.$/, "");

/**
 * A template as a pattern over a path: each placeholder is one name between slashes, and one
 * that comes twice must be the same name both times (`{{shot}}/layout/{{shot}}_layout.blend`).
 */
function pattern(template: string, foldCase: boolean): RegExp {
  const seen = new Set<string>();
  let source = "";
  let at = 0;
  for (const match of template.matchAll(PLACEHOLDER)) {
    const name = match[1]!;
    source += literal(template.slice(at, match.index));
    source += seen.has(name) ? `\\k<${name}>` : `(?<${name}>[^/]+)`;
    seen.add(name);
    at = match.index + match[0].length;
  }
  return new RegExp(`^${source}${literal(template.slice(at))}$`, foldCase ? "i" : "");
}

/**
 * `file` as a logical URI of `root`, or null when that root's mount does not hold it (or the
 * root has no mount here). The path map's own `toLogical` answers with the innermost root; a
 * template names its root, and the file is held against that one.
 */
function uriUnder(root: string, file: string, resolver: PathResolver): string | null {
  let mount: string;
  try {
    mount = resolver.mount(root);
  } catch (error) {
    if (error instanceof PathMapError) return null;
    throw error;
  }
  const win32 = resolver.platform === "win32";
  if (!win32 && file.includes("\\")) return null;
  const path = win32 ? file.replace(/\\/g, "/") : file;
  const fold = (text: string) => (win32 ? text.toLowerCase() : text);
  // The file's path comes here without its `.` segments: the mount is held the same way.
  const base = withoutDots(win32 ? mount.replace(/\\/g, "/") : mount).replace(/\/+$/, "");
  if (fold(path) !== fold(base) && !fold(path).startsWith(`${fold(base)}/`)) return null;
  const uri = `${root}://${path.slice(base.length).replace(/^\/+/, "")}`;
  return LogicalUri.safeParse(uri).success ? uri : null;
}

/**
 * The agents whose workfile template `file` (a host path) fits, each with the shot it names.
 * A template that is a logical URI is held against the file's URI under the template's own
 * root; one that is a host path against the path itself. On Windows a path compares without
 * case and with either slash; the names come out as the file's path spells them.
 */
export function whereIs(file: string, agents: readonly NamedAgent[], resolver: PathResolver): Where[] {
  const win32 = resolver.platform === "win32";
  const path = withoutDots(win32 ? file.replace(/\\/g, "/") : file);
  const found: Where[] = [];
  for (const agent of agents) {
    if (agent.workfile === undefined) continue;
    const root = LOGICAL.exec(agent.workfile)?.[1];
    const subject = root === undefined ? path : uriUnder(root, path, resolver);
    if (subject === null) continue;
    const template = withoutDots(root === undefined && win32 ? agent.workfile.replace(/\\/g, "/") : agent.workfile);
    const names = pattern(template, win32).exec(subject)?.groups;
    if (names === undefined) continue;
    const { show, sequence, shot } = names;
    // A template need not name all three; a file that does not say its shot is no shot's.
    if (show === undefined || sequence === undefined || shot === undefined) continue;
    found.push({
      agent: agent.name,
      dcc: agent.dcc,
      show,
      sequence,
      shot,
      workfile: subject,
      session_id: shotSessionId(agent.dcc, { show, sequence, shot }),
    });
  }
  return found;
}

/**
 * `file` with each of its names as the folder that holds it spells it. A name that is not
 * listed there but exists (a short name such as `RUNNER~1`) stays as given, and from the
 * first name that does not exist the rest does. Nothing is resolved: a mapped drive, a
 * junction or a link on the way stays the name it was reached by, which is the one the path
 * map knows.
 */
function asOnDisk(file: string): string {
  const parts = file.split(/[\\/]/);
  // `C:` or `\\server\share` is where the folders start.
  const start = parts[0] === "" && parts[1] === "" ? 4 : 1;
  let prefix = parts.slice(0, start).join("/");
  for (let at = start; at < parts.length; at += 1) {
    const name = parts[at]!;
    if (name === "") continue;
    let listed: string[];
    try {
      listed = readdirSync(`${prefix}/`);
    } catch {
      return [prefix, ...parts.slice(at)].join("/");
    }
    const spelled = listed.includes(name) ? name : listed.find((entry) => entry.toLowerCase() === name.toLowerCase());
    if (spelled === undefined && !existsSync(`${prefix}/${name}`)) return [prefix, ...parts.slice(at)].join("/");
    prefix = `${prefix}/${spelled ?? name}`;
  }
  return prefix;
}

/**
 * `whereIs` of a file with its names as the disk spells them. On Windows a path opens whatever
 * its case, and a DCC reports it as it was typed: `shows\synth` would name a show "synth", and
 * a run for it a second session beside SYNTH's. So there each name of the path is looked up in
 * its folder first.
 */
export function whereOnDisk(file: string, agents: readonly NamedAgent[], resolver: PathResolver): Where[] {
  return whereIs(resolver.platform === "win32" ? asOnDisk(file) : file, agents, resolver);
}

export const whereLine = (where: Where): string =>
  `${where.agent} (${where.dcc}) ${where.show}/${where.sequence}/${where.shot}  ${where.workfile}  session ${where.session_id}`;
