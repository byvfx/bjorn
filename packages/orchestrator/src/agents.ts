// agents.json (spec sections 5.6 and 5.9): one agent per DCC, with its models, ceilings and
// sidecar command. The schema checks each entry; this loader checks what a schema cannot.
import { readFileSync } from "node:fs";
import { type AgentEntry, AgentsConfig, type DccKind, WORKFILE_PLACEHOLDERS } from "@vfx-harness/contracts";
import { NO_WORKFILE } from "./app_state.ts";

export class AgentsConfigError extends Error {
  override name = "AgentsConfigError";
}

/** One agent of agents.json, with its name. */
export interface NamedAgent extends AgentEntry {
  name: string;
}

type WorkfilePlaceholder = (typeof WORKFILE_PLACEHOLDERS)[number];
const PLACEHOLDER = new RegExp(`\\{\\{(${WORKFILE_PLACEHOLDERS.join("|")})\\}\\}`, "g");

/**
 * The agent's workfile of a shot (ADR-033): its `workfile` template with the shot's names in
 * place, or undefined for an agent with none. The names are the event's own, so the answer is
 * a path to check like any other: the path map and the sidecar's jail still judge it. Throws
 * where the answer is the state's word for no workfile.
 */
export function agentWorkfile(
  agent: Pick<AgentEntry, "workfile">,
  target: Record<WorkfilePlaceholder, string>,
): string | undefined {
  // The contract leaves no placeholder but its own in a template.
  const filled = agent.workfile?.replace(PLACEHOLDER, (_, name: WorkfilePlaceholder) => target[name]);
  if (filled === NO_WORKFILE) {
    // The state's word for a session without a workfile: taken as a path, the session would
    // run with no scene and no word of why.
    throw new AgentsConfigError(
      `the agent's workfile template fills in to "${NO_WORKFILE}" for ${target.show}/${target.sequence}/${target.shot}: that is the word for a session without a workfile, not a file`,
    );
  }
  return filled;
}

export class Agents {
  readonly #byName: Map<string, NamedAgent>;
  readonly #byDcc: Map<DccKind, NamedAgent>;

  private constructor(byName: Map<string, NamedAgent>, byDcc: Map<DccKind, NamedAgent>) {
    this.#byName = byName;
    this.#byDcc = byDcc;
  }

  /** Parse and check a config: the schema, then one agent per `dcc` (ADR-001). */
  static from(data: unknown): Agents {
    const parsed = AgentsConfig.safeParse(data);
    if (!parsed.success) {
      const where = parsed.error.issues.map((issue) => `${issue.path.join(".") || "(root)"}: ${issue.message}`);
      throw new AgentsConfigError(`agents.json is not valid: ${where.join("; ")}`);
    }
    const byName = new Map<string, NamedAgent>();
    const byDcc = new Map<DccKind, NamedAgent>();
    for (const [name, entry] of Object.entries(parsed.data.agents)) {
      const other = byDcc.get(entry.dcc);
      if (other) {
        throw new AgentsConfigError(`agents.json: ${other.name} and ${name} both drive ${entry.dcc}; a dcc has one agent`);
      }
      if (entry.workfile === NO_WORKFILE) {
        throw new AgentsConfigError(`agents.json: ${name}.workfile is "${NO_WORKFILE}", the word for a session without a workfile, not a file`);
      }
      const agent = { name, ...entry };
      byName.set(name, agent);
      byDcc.set(entry.dcc, agent);
    }
    return new Agents(byName, byDcc);
  }

  static load(file: string): Agents {
    let data: unknown;
    try {
      data = JSON.parse(readFileSync(file, "utf8"));
    } catch (error) {
      throw new AgentsConfigError(`cannot read ${file}: ${(error as Error).message}`);
    }
    return Agents.from(data);
  }

  get(name: string): NamedAgent | undefined {
    return this.#byName.get(name);
  }

  forDcc(dcc: DccKind): NamedAgent | undefined {
    return this.#byDcc.get(dcc);
  }

  all(): NamedAgent[] {
    return [...this.#byName.values()];
  }
}
