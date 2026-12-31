import path from "node:path";
import { defineConfig } from "vitest/config";

// The logic of `src/lib` without a browser. What a person sees and does is Playwright's (`e2e/`).
export default defineConfig({
  resolve: { alias: { "@": path.resolve(__dirname, "src") } },
  test: { include: ["src/lib/**/*.test.ts"], environment: "node", restoreMocks: true, unstubGlobals: true },
});
