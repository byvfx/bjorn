// `config/path_map.json`: logical URIs (`shows://TEST_SHOW/sq010/sh010`) to host paths and back,
// per platform (spec sections 6.6 and 5.9).
import { readFileSync } from "node:fs";
import { release } from "node:os";
import { DEFAULT_PUBLISH_PREFIXES, LogicalUri, PathMap, type Platform } from "@vfx-harness/contracts";

export class PathMapError extends Error {
  override name = "PathMapError";
}

const URI = /^([a-z0-9_]+):\/\/(.*)$/s;

/**
 * The path_map platform this process runs on. Linux under WSL2 is `wsl2`. macOS has no column
 * in path_map.json: pass the platform explicitly there.
 */
export function currentPlatform(
  platform: NodeJS.Platform = process.platform,
  kernel: string = release(),
  env: NodeJS.ProcessEnv = process.env,
): Platform {
  if (platform === "win32") return "win32";
  if (platform === "linux") {
    return env.WSL_DISTRO_NAME || /microsoft/i.test(kernel) ? "wsl2" : "linux";
  }
  throw new PathMapError(`path_map.json has no platform for ${platform}; name one`);
}

function joinMount(mount: string, relative: string): string {
  return `${mount.endsWith("/") ? mount : `${mount}/`}${relative}`;
}

export class PathResolver {
  readonly map: PathMap;
  readonly platform: Platform;

  constructor(map: PathMap, platform: Platform = currentPlatform()) {
    this.map = PathMap.parse(map);
    this.platform = platform;
  }

  static load(file: string, platform?: Platform): PathResolver {
    return new PathResolver(PathMap.parse(JSON.parse(readFileSync(file, "utf8"))), platform);
  }

  /** The mount of `root` on this platform, without a trailing slash unless it is `/` or `C:/`. */
  mount(root: string): string {
    const mounts = this.map.roots[root];
    if (mounts === undefined) throw new PathMapError(`no root named ${root} in path_map.json`);
    const mount = mounts[this.platform];
    if (mount === undefined) throw new PathMapError(`root ${root} has no mount on ${this.platform}`);
    const stripped = mount.replace(/[/\\]+$/, "");
    // `/` and `C:/` keep theirs: without it one is empty and the other drive-relative.
    return stripped === "" || /^[A-Za-z]:$/.test(stripped) ? `${stripped}/` : stripped;
  }

  /** `shows://TEST_SHOW/sh010` → `Z:/shows/TEST_SHOW/sh010` on win32. */
  toHost(uri: string): string {
    if (!LogicalUri.safeParse(uri).success) throw new PathMapError("not a logical URI");
    const [, root = "", rest = ""] = URI.exec(uri) ?? [];
    const mount = this.mount(root);
    const relative = rest.replace(/^\/+/, "");
    return relative === "" ? mount : joinMount(mount, relative);
  }

  /**
   * `value` with every string in it that is a logical URI of one of these roots made a host path
   * (`toHost`), at any depth: what the orchestrator sends a sidecar, whose jail sees host paths
   * only (6.6). Any other string, a URI of an unknown root included, is left as it is.
   */
  hostPaths<T>(value: T): T {
    const walk = (item: unknown): unknown => {
      if (typeof item === "string") {
        const root = URI.exec(item)?.[1];
        const known = root !== undefined && Object.hasOwn(this.map.roots, root);
        return known && LogicalUri.safeParse(item).success ? this.toHost(item) : item;
      }
      if (Array.isArray(item)) return item.map(walk);
      if (item !== null && typeof item === "object") {
        return Object.fromEntries(Object.entries(item).map(([key, inner]) => [key, walk(inner)]));
      }
      return item;
    };
    return walk(value) as T;
  }

  /**
   * The logical URI of a host path, under the root whose mount holds it (the longest, when
   * mounts nest), or `null` when no root does. Windows paths compare without case and with
   * either slash. Elsewhere a backslash is part of a name, which no logical URI may hold.
   */
  toLogical(hostPath: string): string | null {
    const win32 = this.platform === "win32";
    if (!win32 && hostPath.includes("\\")) return null;
    const slashed = (s: string): string => (win32 ? s.replace(/\\/g, "/") : s);
    const fold = (s: string): string => (win32 ? slashed(s).toLowerCase() : s);
    const path = slashed(hostPath);
    const folded = fold(hostPath);
    let best: { root: string; length: number } | null = null;
    for (const [root, mounts] of Object.entries(this.map.roots)) {
      if (mounts[this.platform] === undefined) continue;
      const mount = fold(this.mount(root)).replace(/\/+$/, "");
      const inside = folded === mount || folded.startsWith(`${mount}/`);
      if (inside && (best === null || mount.length > best.length)) {
        best = { root, length: mount.length };
      }
    }
    if (best === null) return null;
    const uri = `${best.root}://${path.slice(best.length).replace(/^\/+/, "")}`;
    return LogicalUri.safeParse(uri).success ? uri : null;
  }

  /** The jail's roots as host paths: `allowed_roots`, or every root mounted here. */
  allowedRoots(): string[] {
    const uris =
      this.map.allowed_roots ??
      Object.entries(this.map.roots)
        .filter(([, mounts]) => mounts[this.platform] !== undefined)
        .map(([root]) => `${root}://`);
    return uris.map((uri) => this.toHost(uri));
  }

  /**
   * The write-once globs. A glob that starts with a logical root (`shows://*\/publish/*`) has
   * the root's mount put in its place; any other glob is passed on as written.
   */
  publishPrefixes(): string[] {
    const globs = this.map.immutable_publish_prefixes ?? [...DEFAULT_PUBLISH_PREFIXES];
    return globs.map((glob) => {
      const match = URI.exec(glob);
      if (match === null) return glob;
      const [, root = "", rest = ""] = match;
      return joinMount(this.mount(root), rest.replace(/^\/+/, ""));
    });
  }

  /** The Section 6.1 jail flags for a sidecar on this platform (ADR-022). */
  sidecarFlags(): string[] {
    return [
      ...this.allowedRoots().flatMap((root) => ["--allowed-root", root]),
      ...this.publishPrefixes().flatMap((glob) => ["--publish-prefix", glob]),
    ];
  }
}
