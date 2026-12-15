import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";
import { discoverBackendTarget } from "./scripts/backend-target.mjs";

// Drone Video Platform — satu frontend multi-halaman.
// Sources disajikan langsung oleh FastAPI dari frontend/sources/index.html.
// Semua halaman menggunakan API same-origin; hanya Vite development yang memakai proxy.
const PACKAGE = JSON.parse(readFileSync(resolve(process.cwd(), "package.json"), "utf8"));
const EXPECTED_VERSION = String(PACKAGE.version || "");


export default defineConfig(async ({ command }) => {
  // A production build is a deterministic frontend compilation. It must not
  // depend on a running backend process, local port discovery, or API health.
  const backendTarget = command === "serve"
    ? await discoverBackendTarget({ expectedVersion: EXPECTED_VERSION })
    : null;
  return {
    plugins: [react(), tailwindcss()],
    server: {
      host: "localhost",
      port: 5173,
      strictPort: true,
      proxy: backendTarget ? {
        "/api": {
          target: backendTarget,
          changeOrigin: true,
          ws: true,
          configure(proxy) {
            proxy.on("error", (error, _request, response) => {
              if (response && "writeHead" in response && !response.headersSent) {
                response.writeHead(502, { "Content-Type": "application/json; charset=utf-8" });
                response.end(JSON.stringify({
                  detail: `Backend Drone Video Platform tidak merespons di ${backendTarget}. Pastikan backend aktif atau atur VITE_BACKEND_URL.`,
                  code: "DVP_BACKEND_PROXY_UNAVAILABLE",
                }));
              }
              console.error(`[DVP] API proxy error (${backendTarget}):`, error.message);
            });
          },
        },
      } : undefined,
    },
    build: {
      outDir: "dist",
      emptyOutDir: true,
      rollupOptions: {
        input: {
          main: resolve(process.cwd(), "index.html"),
          downloader: resolve(process.cwd(), "downloader/index.html"),
          analysis: resolve(process.cwd(), "analysis/index.html"),
          trimmer: resolve(process.cwd(), "trimmer/index.html"),
          compiler: resolve(process.cwd(), "compiler/index.html"),
        },
      },
    },
  };
});
