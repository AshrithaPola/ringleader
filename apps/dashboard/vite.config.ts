/**
 * Dev server for the operator dashboard (D30). /api/warehouse/* is proxied to the post-call
 * warehouse API (D38) and the rest of /api/* to the gateway's admin API (read-only but for
 * staged-rollout decisions, D46). The proxy
 * adds the admin token on the server side, so the token is never in the browser or the bundle.
 *
 *   ADMIN_TOKEN=... GATEWAY_URL=http://localhost:8100 WAREHOUSE_API_URL=http://localhost:8200 npm run dev
 */
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

const gateway = process.env.GATEWAY_URL ?? "http://localhost:8100";
const warehouse = process.env.WAREHOUSE_API_URL ?? "http://127.0.0.1:8200";
const token = process.env.ADMIN_TOKEN ?? "";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    host: "127.0.0.1",
    proxy: {
      // More specific first: Vite matches proxy keys in order.
      "/api/warehouse": {
        target: warehouse,
        rewrite: (path) => path.replace(/^\/api/, ""),
        headers: { Authorization: `Bearer ${token}` },
      },
      "/api": {
        target: gateway,
        rewrite: (path) => path.replace(/^\/api/, ""),
        headers: { Authorization: `Bearer ${token}` },
      },
    },
  },
  test: { environment: "jsdom" },
});
