import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { fileURLToPath, URL } from "node:url";

// Dev: Vite serves the SPA on :5173 and proxies /api -> uvicorn on :8000
// (MERLIN_API overrides it, e.g. a scratch API on a DB copy).
// Prod: FastAPI serves the built bundle as static files (same origin, no proxy).
export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  server: {
    proxy: {
      "/api": {
        target: process.env.MERLIN_API ?? "http://localhost:8000",
        changeOrigin: true,
      },
    },
  },
});
