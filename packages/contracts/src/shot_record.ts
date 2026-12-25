// shot.json v1 (spec sections 6.11 and 6.14, ADR-048): a shot's facts, its camera data and the
// tracking gate a person sets. Mirrors shot_record.v1.json definition for definition.
import { z } from "zod";
import { FrameRange, JsonObject, NonEmptyString, NonNegativeInt, Timestamp, boundedInt, patternOf } from "./common.ts";
import { ContentFlags } from "./event_envelope.ts";
import { LogicalUri } from "./path_map.ts";

const FILE = "shot_record.v1.json";

export const Token = z.string().regex(patternOf(FILE, "Token"));

/** A name that is one folder of the record's own path: a segment of a `LogicalUri`. */
export const PathSegment = z.string().regex(patternOf(FILE, "PathSegment"));

/** `[width, height]` of the plate in pixels. */
export const Size = z.tuple([boundedInt(1, 1_000_000), boundedInt(1, 1_000_000)]);
export type Size = z.infer<typeof Size>;

/** A length in millimetres: a focal length or a sensor's side. */
export const Millimetres = z.number().gt(0).max(100_000);

export const CameraSource = z.enum(["camera_report", "exr_header", "delivered_camera", "lens_grid", "person", "estimate"]);
export type CameraSource = z.infer<typeof CameraSource>;

export const Camera = z.strictObject({
  lens_mm: Millimetres.optional(),
  sensor_width_mm: Millimetres.optional(),
  sensor_height_mm: Millimetres.optional(),
  /** Width over height of one pixel: 2 for a 2x anamorphic plate read unsqueezed. */
  pixel_aspect: z.number().gt(0).max(10).optional(),
  source: CameraSource.optional(),
});
export type Camera = z.infer<typeof Camera>;

export const ShotType = z.enum(["cg_addition", "full_cg", "2_5d", "other"]);
export type ShotType = z.infer<typeof ShotType>;

export const CameraMove = z.enum(["locked_off", "nodal", "pan_tilt", "free", "other"]);
export type CameraMove = z.infer<typeof CameraMove>;

export const GeometryNeed = z.enum(["supplied", "to_build", "not_needed"]);
export type GeometryNeed = z.infer<typeof GeometryNeed>;

/** Something the shot has. Present means it is there; `uri` says where, when known. */
export const Input = z.strictObject({
  uri: LogicalUri.optional(),
  note: NonEmptyString.optional(),
});
export type Input = z.infer<typeof Input>;

/** An input left out is one the shot does not have. */
export const Inputs = z.strictObject({
  plate: Input.optional(),
  lens_grid: Input.optional(),
  survey: Input.optional(),
  set_photos: Input.optional(),
  scan: Input.optional(),
  geometry: Input.optional(),
});
export type Inputs = z.infer<typeof Inputs>;

/** What a tool measured and suggests: shown beside the person's choice, never put in its place. */
export const Suggestion = z
  .strictObject({
    shot_type: ShotType.optional(),
    camera_move: CameraMove.optional(),
    geometry: GeometryNeed.optional(),
    by: Token,
    at: Timestamp,
    evidence: JsonObject.refine((held) => Object.keys(held).length > 0, "evidence holds something").optional(),
  })
  .superRefine((said, ctx) => {
    if ([said.shot_type, said.camera_move, said.geometry, said.evidence].every((value) => value === undefined)) {
      ctx.addIssue({ code: "custom", message: "a suggestion holds a choice or its evidence" });
    }
  });
export type Suggestion = z.infer<typeof Suggestion>;

export const Gate = z
  .strictObject({
    set_by: NonEmptyString,
    set_at: Timestamp,
    shot_type: ShotType,
    camera_move: CameraMove,
    /** The focal length changes during the shot. Left out: it does not. */
    zoom: z.boolean().optional(),
    geometry: GeometryNeed,
    inputs: Inputs,
    note: NonEmptyString.optional(),
  })
  .superRefine((gate, ctx) => {
    if ((gate.shot_type === "other" || gate.camera_move === "other") && gate.note === undefined) {
      ctx.addIssue({ code: "custom", message: "a choice of other needs a note", path: ["note"] });
    }
  });
export type Gate = z.infer<typeof Gate>;

export const ShotRecord = z.strictObject({
  show: PathSegment,
  sequence: PathSegment,
  shot: PathSegment,
  /** The first and the last frame, handles included. */
  frames: FrameRange,
  /** How many of `frames` at each end are handles. 0: there are none. Left out: nobody has said. */
  handles: NonNegativeInt.optional(),
  /** Frames a second: 24, 25, 23.976. */
  fps: z.number().gt(0).max(1000),
  size: Size,
  /** The OCIO config, as a path relative to the record or a logical URI. */
  colour_config: NonEmptyString.optional(),
  /** `[]`: a person said that none applies. Left out: nobody has said, so the shot is treated as a flagged one. */
  content_flags: ContentFlags.optional(),
  camera: Camera.optional(),
  /** Left out: no person has looked at the shot yet, whatever a tool suggested. */
  gate: Gate.optional(),
  /** A tool's suggestion for the gate, there before a person sets it or after. */
  suggested: Suggestion.optional(),
});
export type ShotRecord = z.infer<typeof ShotRecord>;
