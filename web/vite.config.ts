import { existsSync, readdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { svelte } from "@sveltejs/vite-plugin-svelte";
import type { Plugin } from "vite";
import { defineConfig } from "vitest/config";

/* The notices of every package whose code is in the bundle, beside it: their
 * licences ask for that, and minifying drops the comments that said so. */
function notices(): Plugin {
  return {
    name: "notices",
    generateBundle(_options, bundle) {
      const roots = new Set<string>();
      for (const chunk of Object.values(bundle)) {
        if (chunk.type !== "chunk") continue;
        for (const [id, module] of Object.entries(chunk.modules)) {
          const file = id.replace(/^\0/, "").split("?")[0];
          if (!file.includes("/node_modules/") || module.renderedLength === 0) continue;
          let at = dirname(file);
          while (!existsSync(join(at, "package.json")) || !("version" in pkg(at))) at = dirname(at);
          roots.add(at);
        }
      }
      const parts = [...roots].sort().map((root) => {
        const { name, version, license } = pkg(root);
        const file = readdirSync(root).find((entry) => /^licen[cs]e(\.|$)/i.test(entry));
        if (file === undefined) this.error(`${name} ships no licence file`);
        return `${name} ${version} (${license})\n\n${readFileSync(join(root, file), "utf8").trim()}\n`;
      });
      const rule = `\n${"-".repeat(72)}\n\n`;
      this.emitFile({ type: "asset", fileName: "LICENSES.txt", source: parts.join(rule) });
    },
  };
}

function pkg(root: string): { name?: string; version?: string; license?: string } {
  return JSON.parse(readFileSync(join(root, "package.json"), "utf8"));
}

export default defineConfig({
  plugins: [svelte(), notices()],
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
