// config/path_map.json: logical URIs to host paths and back (spec 6.6, 5.9).
import { fileURLToPath } from "node:url";
import { PathMap } from "@vfx-harness/contracts";
import { describe, expect, test } from "vitest";
import { PathMapError, PathResolver, currentPlatform } from "../../packages/orchestrator/src/index.ts";

const CONFIG = fileURLToPath(new URL("../../packages/orchestrator/config/path_map.json", import.meta.url));

const map: PathMap = {
  roots: {
    shows: { linux: "/shows", wsl2: "/mnt/z/shows", win32: "Z:/shows", remote_serverless: "/mnt/shows" },
    scratch: { linux: "/tmp/vfx-harness-scratch/", win32: "C:\\Temp\\vfx-harness-scratch" },
    shows_hi: { linux: "/shows/hi" },
  },
};

describe("PathResolver", () => {
  test("the shipped config/path_map.json is a valid path_map.v1", () => {
    const resolver = PathResolver.load(CONFIG, "linux");
    expect(resolver.toHost("shows://TEST_SHOW/sq010/sh010")).toBe("/shows/TEST_SHOW/sq010/sh010");
  });

  test.each([
    ["linux", "/shows/TEST_SHOW/sq010/sh010/plate.exr"],
    ["wsl2", "/mnt/z/shows/TEST_SHOW/sq010/sh010/plate.exr"],
    ["win32", "Z:/shows/TEST_SHOW/sq010/sh010/plate.exr"],
    ["remote_serverless", "/mnt/shows/TEST_SHOW/sq010/sh010/plate.exr"],
  ] as const)("resolves a logical URI on %s", (platform, host) => {
    const resolver = new PathResolver(map, platform);
    const uri = "shows://TEST_SHOW/sq010/sh010/plate.exr";
    expect(resolver.toHost(uri)).toBe(host);
    expect(resolver.toLogical(host)).toBe(uri);
  });

  test("a root's own URI is its mount, and trailing slashes don't double up", () => {
    const resolver = new PathResolver(map, "linux");
    expect(resolver.toHost("shows://")).toBe("/shows");
    expect(resolver.toHost("scratch://a/")).toBe("/tmp/vfx-harness-scratch/a/");
    expect(new PathResolver({ roots: { all: { linux: "/" } } }, "linux").toHost("all://etc")).toBe("/etc");
    expect(new PathResolver({ roots: { c: { win32: "C:/" } } }, "win32").toHost("c://")).toBe("C:/");
  });

  test("Windows paths go back to URIs whatever their case and slashes", () => {
    const resolver = new PathResolver(map, "win32");
    expect(resolver.toLogical("z:\\SHOWS\\TEST_SHOW\\a.exr")).toBe("shows://TEST_SHOW/a.exr");
    expect(resolver.toLogical("C:/Temp/vfx-harness-scratch/x")).toBe("scratch://x");
  });

  test("the longest mount wins, and a path under no root has no URI", () => {
    const resolver = new PathResolver(map, "linux");
    expect(resolver.toLogical("/shows/hi/a")).toBe("shows_hi://a");
    expect(resolver.toLogical("/showsX/a")).toBeNull();
    // On Linux a backslash is part of a name, not a separator: no logical URI can hold it.
    expect(resolver.toLogical("/shows/hi/a\\b.exr")).toBeNull();
    expect(resolver.toLogical("/etc/passwd")).toBeNull();
  });

  test("refuses what is not a logical URI, an unknown root and a root not mounted here", () => {
    const resolver = new PathResolver(map, "wsl2");
    expect(() => resolver.toHost("shows://TEST_SHOW/../../etc")).toThrow(PathMapError);
    expect(() => resolver.toHost("/shows/TEST_SHOW")).toThrow(PathMapError);
    expect(() => resolver.toHost("plates://a")).toThrow(/no root named plates/);
    expect(() => resolver.toHost("shows_hi://a")).toThrow(/no mount on wsl2/);
  });

  test("hostPaths: every logical URI of a known root in a call's params, at any depth, and nothing else", () => {
    const resolver = new PathResolver(map, "win32");
    const params = {
      ops: [
        { op: "export", target: "/obj/fx1", output_uri: "shows://TEST_SHOW/sq010/sh010/publish/fx.usd", frame_range: [1001, 1010] },
        { op: "queue_workflow", workflow_uri: "scratch://wf.json", input_plates: { bg: "shows://TEST_SHOW/bg.exr" } },
      ],
      untouched: ["/shows/TEST_SHOW/a.exr", "plates://a", "shows://TEST_SHOW/../../etc", "shows:/x", 7, null, true],
    };
    expect(resolver.hostPaths(params)).toEqual({
      ops: [
        { op: "export", target: "/obj/fx1", output_uri: "Z:/shows/TEST_SHOW/sq010/sh010/publish/fx.usd", frame_range: [1001, 1010] },
        { op: "queue_workflow", workflow_uri: "C:\\Temp\\vfx-harness-scratch/wf.json", input_plates: { bg: "Z:/shows/TEST_SHOW/bg.exr" } },
      ],
      untouched: params.untouched,
    });
    expect(resolver.hostPaths("shows://TEST_SHOW")).toBe("Z:/shows/TEST_SHOW");
    // A known root with no mount here cannot be sent: it throws, as toHost does.
    expect(() => new PathResolver(map, "wsl2").hostPaths({ a: "shows_hi://x" })).toThrow(/no mount on wsl2/);
  });

  test("the jail: every root mounted here when allowed_roots is absent", () => {
    const resolver = new PathResolver(map, "win32");
    expect(resolver.allowedRoots()).toEqual(["Z:/shows", "C:\\Temp\\vfx-harness-scratch"]);
    expect(resolver.publishPrefixes()).toEqual(["*/publish/*"]);
    expect(resolver.sidecarFlags()).toEqual([
      "--allowed-root",
      "Z:/shows",
      "--allowed-root",
      "C:\\Temp\\vfx-harness-scratch",
      "--publish-prefix",
      "*/publish/*",
    ]);
  });

  test("the jail: allowed_roots and publish globs as given, logical roots resolved", () => {
    const resolver = new PathResolver(
      {
        ...map,
        allowed_roots: ["shows://TEST_SHOW", "scratch://"],
        immutable_publish_prefixes: ["shows://*/publish/*", "*/delivery/*"],
      },
      "linux",
    );
    expect(resolver.allowedRoots()).toEqual(["/shows/TEST_SHOW", "/tmp/vfx-harness-scratch"]);
    expect(resolver.publishPrefixes()).toEqual(["/shows/*/publish/*", "*/delivery/*"]);
  });

  test("an invalid map is refused when loaded", () => {
    expect(() => new PathResolver({ roots: {} } as PathMap, "linux")).toThrow();
  });
});

describe("currentPlatform", () => {
  test("names WSL2 apart from Linux, and has no answer for macOS", () => {
    expect(currentPlatform("win32", "10.0", {})).toBe("win32");
    expect(currentPlatform("linux", "6.6.0-generic", {})).toBe("linux");
    expect(currentPlatform("linux", "5.15.167.4-microsoft-standard-WSL2", {})).toBe("wsl2");
    expect(currentPlatform("linux", "6.6.0", { WSL_DISTRO_NAME: "Ubuntu" })).toBe("wsl2");
    expect(() => currentPlatform("darwin", "24.0.0", {})).toThrow(PathMapError);
  });
});
