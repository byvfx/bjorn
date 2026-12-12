// `harness where <file>` (ADR-040): the agent whose workfile of a shot a file is, and the shot.
// A panel in a DCC knows the file it has open and nothing else; agents.json says where each
// agent's workfile of a shot is (ADR-033), so the file's own path names the shot.
import { type DccKind, WORKFILE_PLACEHOLDERS } from "@vfx-harness/contracts";
import { realpathSync } from "node:fs";
import { type NamedAgent, type PathResolver, shotSessionId } from "@vfx-harness/orchestrator";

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

const LOGICAL = /^[a-z0-9_]+:\/\//;
const PLACEHOLDER = new RegExp(`\\{\\{(${WORKFILE_PLACEHOLDERS.join("|")})\\}\\}`, "g");
const literal = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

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
 * The agents whose workfile template `file` (a host path) fits, each with the shot it names.
 * A template that is a logical URI is held against the file's URI under the path map; one that
 * is a host path against the path itself. On Windows a path compares without case and with
 * either slash; the names come out as the file's path spells them.
 */
export function whereIs(file: string, agents: readonly NamedAgent[], resolver: PathResolver): Where[] {
  const win32 = resolver.platform === "win32";
  const path = win32 ? file.replace(/\\/g, "/") : file;
  const uri = resolver.toLogical(file);
  const found: Where[] = [];
  for (const agent of agents) {
    if (agent.workfile === undefined) continue;
    const logical = LOGICAL.test(agent.workfile);
    const subject = logical ? uri : path;
    if (subject === null) continue;
    const template = !logical && win32 ? agent.workfile.replace(/\\/g, "/") : agent.workfile;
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
 * `whereIs` of a file as the disk spells it. On Windows a path opens whatever its case, and a
 * DCC reports it as it was typed: `shows\synth` would name a show "synth", and a run for it a
 * second session beside SYNTH's. So the names are taken from the file's real path when it is
 * there and still fits (a mapped drive's real path may be a server's, under no root), and from
 * the path as given otherwise.
 */
export function whereOnDisk(file: string, agents: readonly NamedAgent[], resolver: PathResolver): Where[] {
  let real: string;
  try {
    real = realpathSync.native(file);
  } catch {
    return whereIs(file, agents, resolver);
  }
  const found = whereIs(real, agents, resolver);
  return found.length > 0 ? found : whereIs(file, agents, resolver);
}

export const whereLine = (where: Where): string =>
  `${where.agent} (${where.dcc}) ${where.show}/${where.sequence}/${where.shot}  ${where.workfile}  session ${where.session_id}`;
