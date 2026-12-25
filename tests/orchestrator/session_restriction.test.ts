// What an event's own envelope leaves on its session (guardrail 5, spec 6.14): it is only ever
// added to, and the approval of a held call adds no more than it brings itself.
import { describe, expect, test } from "vitest";
import { NOTHING_ASKED, type OwnGovernance, askedWith, restrictedBy, withRestriction } from "../../packages/orchestrator/src/index.ts";

const open: OwnGovernance = { routing_policy: "allow_cloud_escalation", content_flags: [] };
const locked: OwnGovernance = { routing_policy: "local_only", content_flags: [] };
const flagged = (...content_flags: string[]): OwnGovernance => ({ routing_policy: "allow_cloud_escalation", content_flags });

describe("restrictedBy", () => {
  test("an open event restricts nothing, and lifts nothing", () => {
    expect(restrictedBy(undefined, "evt_1", open)).toBeUndefined();
    const had = { event_id: "evt_1", content_flags: ["gore"] };
    expect(restrictedBy(had, "evt_2", open)).toBe(had);
  });

  test("a flag restricts the session whatever the policy says, and so does local_only with none", () => {
    expect(restrictedBy(undefined, "evt_1", flagged("gore"))).toEqual({ event_id: "evt_1", content_flags: ["gore"] });
    expect(restrictedBy(undefined, "evt_1", locked)).toEqual({ event_id: "evt_1", content_flags: [] });
  });

  test("a later event adds its flags, once each, and the first event stays named", () => {
    const had = { event_id: "evt_1", content_flags: ["gore"] };
    expect(restrictedBy(had, "evt_2", flagged("gore", "nudity", "nudity"))).toEqual({ event_id: "evt_1", content_flags: ["gore", "nudity"] });
    expect(had).toEqual({ event_id: "evt_1", content_flags: ["gore"] });
    // Nothing new: the same object, so the host writes nothing.
    expect(restrictedBy(had, "evt_2", flagged("gore"))).toBe(had);
    expect(restrictedBy(had, "evt_2", locked)).toBe(had);
  });

  test("an approval that repeats what the request asked with restricts nothing; what it adds does", () => {
    expect(restrictedBy(undefined, "evt_1", locked, locked)).toBeUndefined();
    const asked: OwnGovernance = { routing_policy: "local_only", content_flags: ["gore"] };
    expect(restrictedBy(undefined, "evt_1", asked, asked)).toBeUndefined();
    expect(restrictedBy(undefined, "evt_1", { ...asked, content_flags: ["gore", "talent_nda"] }, asked)).toEqual({ event_id: "evt_1", content_flags: ["talent_nda"] });
    expect(restrictedBy(undefined, "evt_1", locked, open)).toEqual({ event_id: "evt_1", content_flags: [] });
    // A request asked with flags was local_only by them, whatever its policy field says.
    expect(restrictedBy(undefined, "evt_1", locked, flagged("gore"))).toBeUndefined();
  });
});

describe("askedWith", () => {
  test("what a request carries is joined with what an earlier one did, and never taken away", () => {
    const first = askedWith(open, { routing_policy: "local_only", content_flags: ["gore"] });
    expect(first).toEqual({ routing_policy: "local_only", content_flags: ["gore"] });
    expect(askedWith(first, flagged("nudity", "nudity"))).toEqual({ routing_policy: "local_only", content_flags: ["gore", "nudity"] });
    expect(open).toEqual({ routing_policy: "allow_cloud_escalation", content_flags: [] });
    expect(askedWith(first, open)).toEqual(first);
    expect(askedWith(first, first)).toEqual(first);
  });

  test("until a request is recorded, all that a decision brings is its own", () => {
    expect(restrictedBy(undefined, "evt_1", { routing_policy: "local_only", content_flags: ["gore"] }, NOTHING_ASKED)).toEqual({ event_id: "evt_1", content_flags: ["gore"] });
    expect(askedWith(NOTHING_ASKED, open)).toEqual(NOTHING_ASKED);
  });
});

describe("withRestriction", () => {
  test("a session with none leaves an event as it is", () => {
    expect(withRestriction(open, undefined, "evt_2")).toBe(open);
  });

  test("a restriction locks a later event, adds its flags once each, and names the event it is from", () => {
    const had = { event_id: "evt_1", content_flags: ["gore", "talent_nda"] };
    expect(withRestriction({ ...flagged("nudity", "gore"), shot_record: "why" }, had, "evt_2")).toEqual({
      routing_policy: "local_only",
      content_flags: ["nudity", "gore", "talent_nda"],
      shot_record: "why",
      session_restricted_by: "evt_1",
    });
    expect(withRestriction(open, { event_id: "evt_1", content_flags: [] }, "evt_2")).toEqual({ routing_policy: "local_only", content_flags: [], session_restricted_by: "evt_1" });
  });

  test("the event that restricted the session is not told of itself", () => {
    expect(withRestriction(flagged("gore"), { event_id: "evt_1", content_flags: ["gore"] }, "evt_1")).toEqual({ routing_policy: "local_only", content_flags: ["gore"] });
  });
});
