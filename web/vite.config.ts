import { svelte } from "@sveltejs/vite-plugin-svelte";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [svelte()],
  // Under vitest only: resolve Svelte's client (browser) runtime so component
  // tests can mount() into jsdom — the node condition would pick the server
  // entry, which cannot mount. Builds are untouched.
  resolve: process.env.VITEST ? { conditions: ["browser"] } : undefined,
  server: {
    proxy: {
      "/api": "http://127.0.0.1:8080",
    },
  },
  test: {
    // DOMPurify needs a real DOM.
    environment: "jsdom",
    include: ["src/**/*.test.ts"],
  },
});
