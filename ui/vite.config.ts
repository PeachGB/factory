import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";
import { factoryBridge } from "./dev/bridge";

export default defineConfig({
  plugins: [react(), factoryBridge()],
  clearScreen: false,
  server: { port: Number(process.env.FACTORY_GRAPH_DEV_PORT ?? 1420), strictPort: true, host: "127.0.0.1" },
  build: { target: "safari17", sourcemap: false },
});
