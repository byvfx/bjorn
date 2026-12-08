// Run a package's entry point with plain Node: `node --import ./tools/workspace-packages.mjs <file.ts>`.
//
// The workspace packages are not linked into node_modules (a checkout on a network share can't
// hold the links; see pnpm-workspace.yaml), so `@vfx-harness/contracts` resolves only through
// tsconfig.json `paths` and the vitest alias. This hook is the same mapping for Node itself.
import { registerHooks } from "node:module";

const PACKAGES = {
  "@vfx-harness/contracts": new URL("../packages/contracts/src/index.ts", import.meta.url).href,
  "@vfx-harness/cron-bridge": new URL("../packages/cron-bridge/src/index.ts", import.meta.url).href,
  "@vfx-harness/orchestrator": new URL("../packages/orchestrator/src/index.ts", import.meta.url).href,
};

registerHooks({
  resolve(specifier, context, nextResolve) {
    const url = PACKAGES[specifier];
    return url === undefined ? nextResolve(specifier, context) : { url, shortCircuit: true };
  },
});
