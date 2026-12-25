// What an event's own envelope leaves on its session (guardrail 5, spec section 6.14): once the
// session has taken up an event with a content flag, or one routed `local_only`, every later run
// of it is restricted too, for good (user, 2026-12-24). A session keeps one transcript and one
// scene, and a compaction clears neither: it leaves the event's record in the summary, and what
// the event did in the scene, for the next event to read.
import { type RoutingPolicy, effectiveRoutingPolicy } from "@vfx-harness/contracts";
import type { RouteGovernance } from "./llm_routing.ts";

/** The two governance fields of an envelope that restrict it. */
export type OwnGovernance = { routing_policy: RoutingPolicy; content_flags: string[] };

/** What a held call's requests have asked with before the first one is made. */
export const NOTHING_ASKED: Readonly<OwnGovernance> = Object.freeze({ routing_policy: "allow_cloud_escalation", content_flags: [] });

/**
 * What a request nothing else is known of is taken to have asked with. Each request of a shot with
 * no record is `local_only`, so that alone is not its decision's own; a flag is, since it may
 * have been the event's.
 */
export const ASKED_UNKNOWN: Readonly<OwnGovernance> = Object.freeze({ routing_policy: "local_only", content_flags: [] });

/** Kept with the session's turns: nothing takes it away. */
export type SessionRestriction = {
  /** The first event that restricted the session: what a person looks up when a run stays local. */
  event_id: string;
  /** The flags of every event that did; empty when each was only `local_only`. */
  content_flags: string[];
};

/**
 * The session's restriction once it has taken up an event with `own` governance: `had` as it was
 * when the event adds nothing to it, `undefined` while no event has restricted the session.
 *
 * `asked` is for the decision on a held call, whose envelope repeats what this host put into the
 * request: only what the decision adds to it is its own. The held call's event restricted the
 * session itself if it had something to; the rest is what the shot's record said when the request
 * was made, which is read at each use and kept nowhere.
 */
export function restrictedBy(
  had: SessionRestriction | undefined,
  eventId: string,
  own: Readonly<OwnGovernance>,
  asked?: Readonly<OwnGovernance>,
): SessionRestriction | undefined {
  const locked = effectiveRoutingPolicy(own) === "local_only" && (asked === undefined || effectiveRoutingPolicy(asked) !== "local_only");
  const flags = own.content_flags.filter((flag) => asked?.content_flags.includes(flag) !== true);
  if (!locked && flags.length === 0) return had;
  const fresh = flags.filter((flag) => had?.content_flags.includes(flag) !== true);
  if (had !== undefined && fresh.length === 0) return had;
  return { event_id: had?.event_id ?? eventId, content_flags: [...new Set([...(had?.content_flags ?? []), ...fresh])] };
}

/**
 * What a held call's requests have asked with once one with `sent` goes out, `asked` being what
 * earlier ones did: the decision answers one of them, and nothing says which.
 */
export function askedWith(asked: Readonly<OwnGovernance>, sent: Readonly<{ routing_policy: RoutingPolicy; content_flags: readonly string[] }>): OwnGovernance {
  const locked = sent.routing_policy === "local_only" || asked.routing_policy === "local_only";
  return { routing_policy: locked ? "local_only" : "allow_cloud_escalation", content_flags: [...new Set([...asked.content_flags, ...sent.content_flags])] };
}

/** The governance of event `eventId` with its session's restriction joined in: more flags and a lock, never less. */
export function withRestriction(
  governance: RouteGovernance,
  restriction: Readonly<SessionRestriction> | undefined,
  eventId: string,
): RouteGovernance {
  if (restriction === undefined) return governance;
  return {
    ...governance,
    routing_policy: "local_only",
    content_flags: [...new Set([...governance.content_flags, ...restriction.content_flags])],
    // An event is not told of itself: its own envelope says it.
    ...(restriction.event_id === eventId ? {} : { session_restricted_by: restriction.event_id }),
  };
}
