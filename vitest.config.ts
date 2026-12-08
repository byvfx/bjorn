import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

export default defineConfig({
  resolve: {
    // The same alias as `paths` in tsconfig.json: no workspace link in node_modules (see
    // pnpm-workspace.yaml).
    alias: {
      "@vfx-harness/contracts": fileURLToPath(
        new URL("./packages/contracts/src/index.ts", import.meta.url),
      ),
      "@vfx-harness/cron-bridge": fileURLToPath(
        new URL("./packages/cron-bridge/src/index.ts", import.meta.url),
      ),
      "@vfx-harness/orchestrator": fileURLToPath(
        new URL("./packages/orchestrator/src/index.ts", import.meta.url),
      ),
    },
  },
  test: {
    include: ["tests/**/*.test.ts", "packages/**/*.test.ts"],
    testTimeout: 20_000,
  },
});
