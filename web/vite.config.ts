import { cpSync, existsSync, mkdirSync, readdirSync, rmSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig, type Plugin } from "vite";
import solid from "vite-plugin-solid";

const dirname = path.dirname(fileURLToPath(import.meta.url));

// Vite writes the bundle into `web/dist/`; after the rollup stage it is fanned
// out into the Python package (`src/robomp/static/`) so FastAPI serves it:
// `/assets/*` from `static/assets`, `index.html` for every other non-API path.
const outDir = path.resolve(dirname, "dist");
const staticDir = path.resolve(dirname, "..", "src", "robomp", "static");
const PRESERVED_FILES: ReadonlySet<string> = new Set([".gitkeep"]);

// Dev backend: a real `robomp serve` or the mock (`bun run dev:mock`).
const devApi = process.env.ROBOMP_DEV_API ?? "http://127.0.0.1:8080";
const CONFIG_SENTINEL = "__ROBOMP_CONFIG__";

function syncStaticBundle(): Plugin {
  return {
    name: "robomp-sync-static",
    apply: "build",
    closeBundle() {
      if (!existsSync(staticDir)) mkdirSync(staticDir, { recursive: true });
      for (const entry of readdirSync(staticDir)) {
        if (PRESERVED_FILES.has(entry)) continue;
        const target = path.join(staticDir, entry);
        rmSync(target, { recursive: statSync(target).isDirectory(), force: true });
      }
      cpSync(outDir, staticDir, { recursive: true });
    },
  };
}

/**
 * Dev only: fill the `__ROBOMP_CONFIG__` sentinel the way FastAPI does in
 * production, by reading the config the dev backend injects into its own
 * index page (brand, forge URL; no secrets). When the backend is
 * down the sentinel stays and the gate reports it unreachable.
 */
function injectDevConfig(): Plugin {
  return {
    name: "robomp-dev-config",
    apply: "serve",
    async transformIndexHtml(html) {
      try {
        const page = await fetch(`${devApi}/`, { signal: AbortSignal.timeout(1500) }).then((r) => r.text());
        const match = /<script id="robomp-config" type="application\/json">([\s\S]*?)<\/script>/.exec(page);
        if (match && match[1].trim() !== CONFIG_SENTINEL) return html.replace(CONFIG_SENTINEL, match[1]);
      } catch {
        // Backend not up yet; the auth gate offers a retry.
      }
      return html;
    },
  };
}

export default defineConfig({
  plugins: [solid(), injectDevConfig(), syncStaticBundle()],
  base: "/",
  // The vendored design system (`vendor/stencil-ui`) is one ESM file that is
  // regenerated in place: served as it is, a refresh never meets a stale pre-bundle.
  optimizeDeps: { exclude: ["@stencil-hq/ui"] },
  build: {
    outDir,
    emptyOutDir: true,
    target: "es2022",
    sourcemap: false,
    cssCodeSplit: false,
    assetsInlineLimit: 0,
    rollupOptions: {
      output: {
        entryFileNames: "assets/[name]-[hash].js",
        chunkFileNames: "assets/[name]-[hash].js",
        assetFileNames: "assets/[name]-[hash][extname]",
      },
    },
  },
  server: {
    port: 5173,
    strictPort: false,
    // Same origin for the browser: the backend's `robomp_console` cookie
    // (Path=/, no Domain) lands on the Vite origin and rides every proxied
    // /api fetch and EventSource.
    proxy: {
      "/api": { target: devApi, changeOrigin: true },
      "/healthz": devApi,
      "/webhook": devApi,
    },
  },
});
