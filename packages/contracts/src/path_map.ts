// path_map.json v1 (spec sections 6.6 and 5.9). Mirrors path_map.v1.json definition for
// definition.
import { z } from "zod";
import { NonEmptyString, patternOf } from "./common.ts";

const FILE = "path_map.v1.json";

export const Token = z.string().regex(patternOf(FILE, "Token"));

export const Platform = z.enum(["linux", "wsl2", "win32", "remote_serverless"]);
export type Platform = z.infer<typeof Platform>;

/** `<root>://<path relative to the root>`. */
export const LogicalUri = z.string().regex(patternOf(FILE, "LogicalUri"));

export const RootMounts = z
  .strictObject({
    linux: NonEmptyString.optional(),
    wsl2: NonEmptyString.optional(),
    win32: NonEmptyString.optional(),
    remote_serverless: NonEmptyString.optional(),
  })
  .refine((mounts) => Object.keys(mounts).length > 0, { message: "a root names at least one platform" });
export type RootMounts = z.infer<typeof RootMounts>;

/** The write-once globs when `immutable_publish_prefixes` is absent. */
export const DEFAULT_PUBLISH_PREFIXES = ["*/publish/*"] as const;

export const PathMap = z.strictObject({
  roots: z
    .record(Token, RootMounts)
    .refine((roots) => Object.keys(roots).length > 0, { message: "at least one root" }),
  /** The jail, as logical URIs. Absent: every root in `roots`. */
  allowed_roots: z.array(LogicalUri).optional(),
  /** Absent: `DEFAULT_PUBLISH_PREFIXES`. */
  immutable_publish_prefixes: z.array(NonEmptyString).optional(),
});
export type PathMap = z.infer<typeof PathMap>;
