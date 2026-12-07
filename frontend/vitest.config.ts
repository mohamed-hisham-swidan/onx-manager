import { defineConfig } from "vitest/config";
import path from "path";

export default defineConfig({
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "src"),
    },
  },
  test: {
    globals: true,
    environment: "jsdom",
    environmentMatchGlobs: [
      // Pure token/ratchet/channel/parser/utility tests run in Node without jsdom (P1-38).
      // storageKeys.test.ts stays in jsdom because it exercises browser Storage behavior.
      ["src/tokens/contrast.test.ts", "node"],
      ["src/tokens/graphiteNeutrality.test.ts", "node"],
      ["src/tokens/overlayRatchet.test.ts", "node"],
      ["src/tokens/paletteRatchet.test.ts", "node"],
      ["src/tokens/skinNeutrality.test.ts", "node"],
      ["src/tokens/skinValidator.test.ts", "node"],
      ["src/tokens/tokenClassExistence.test.ts", "node"],
      ["src/websocket/channels.test.ts", "node"],
      ["src/server_manager/components/console/consoleLogParser.test.ts", "node"],
      ["src/server_manager/data/platforms.test.ts", "node"],
      ["src/server_manager/utils/accessAddress.test.ts", "node"],
      ["src/server_manager/utils/format.test.ts", "node"],
      ["src/server_manager/utils/formatUpgradeStatus.test.ts", "node"],
      ["src/server_manager/utils/motd.test.ts", "node"],
      ["src/server_manager/utils/serverCapabilities.test.ts", "node"],
      ["src/server_manager/utils/serverMode.test.ts", "node"],
      ["src/server_manager/utils/telemetryAdapter.test.ts", "node"],
      ["src/server_manager/utils/versionMatching.test.ts", "node"],
    ],
    include: ["src/**/*.test.ts", "src/**/*.test.tsx"],
    setupFiles: ["src/test-setup.ts"],
    env: {
      TZ: "Africa/Cairo",
    },
    testTimeout: 30000,
  },
});
