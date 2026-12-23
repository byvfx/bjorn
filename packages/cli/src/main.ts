// `pnpm bjorn <command> ...` (plain Node with tools/workspace-packages.mjs, which resolves the
// @vfx-harness packages to their sources). See cli.ts for the commands.
import { bjorn } from "./cli.ts";

process.exitCode = await bjorn(process.argv.slice(2));
