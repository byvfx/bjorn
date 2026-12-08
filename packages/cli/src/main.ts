// `pnpm harness <command> ...` (plain Node with tools/workspace-packages.mjs, which resolves the
// @vfx-harness packages to their sources). See cli.ts for the commands.
import { harness } from "./cli.ts";

process.exitCode = await harness(process.argv.slice(2));
