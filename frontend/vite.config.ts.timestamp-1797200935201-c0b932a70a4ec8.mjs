// vite.config.ts
import { defineConfig } from "file:///mnt/D/workspace/onx-manager/frontend/node_modules/vite/dist/node/index.js";
import react from "file:///mnt/D/workspace/onx-manager/frontend/node_modules/@vitejs/plugin-react/dist/index.js";
import tailwindcss from "file:///mnt/D/workspace/onx-manager/frontend/node_modules/@tailwindcss/vite/dist/index.mjs";
import path from "path";
var __vite_injected_original_dirname = "/mnt/D/workspace/onx-manager/frontend";
var backendPort = process.env.ONX_BACKEND_PORT || "8000";
var backendHttp = `http://localhost:${backendPort}`;
var backendWs = `ws://localhost:${backendPort}`;
var vite_config_default = defineConfig({
  plugins: [react(), tailwindcss()],
  build: {
    emptyOutDir: false
  },
  resolve: {
    alias: {
      "@": path.resolve(__vite_injected_original_dirname, "src")
    }
  },
  server: {
    proxy: {
      "/ws": { target: backendWs, ws: true },
      "/api": { target: backendHttp },
      "/health": { target: backendHttp },
      "/docs": { target: backendHttp },
      "/openapi.json": { target: backendHttp }
    }
  }
});
export {
  vite_config_default as default
};
//# sourceMappingURL=data:application/json;base64,ewogICJ2ZXJzaW9uIjogMywKICAic291cmNlcyI6IFsidml0ZS5jb25maWcudHMiXSwKICAic291cmNlc0NvbnRlbnQiOiBbImNvbnN0IF9fdml0ZV9pbmplY3RlZF9vcmlnaW5hbF9kaXJuYW1lID0gXCIvbW50L0Qvd29ya3NwYWNlL29ueC1tYW5hZ2VyL2Zyb250ZW5kXCI7Y29uc3QgX192aXRlX2luamVjdGVkX29yaWdpbmFsX2ZpbGVuYW1lID0gXCIvbW50L0Qvd29ya3NwYWNlL29ueC1tYW5hZ2VyL2Zyb250ZW5kL3ZpdGUuY29uZmlnLnRzXCI7Y29uc3QgX192aXRlX2luamVjdGVkX29yaWdpbmFsX2ltcG9ydF9tZXRhX3VybCA9IFwiZmlsZTovLy9tbnQvRC93b3Jrc3BhY2Uvb254LW1hbmFnZXIvZnJvbnRlbmQvdml0ZS5jb25maWcudHNcIjtpbXBvcnQgeyBkZWZpbmVDb25maWcgfSBmcm9tIFwidml0ZVwiO1xuaW1wb3J0IHJlYWN0IGZyb20gXCJAdml0ZWpzL3BsdWdpbi1yZWFjdFwiO1xuaW1wb3J0IHRhaWx3aW5kY3NzIGZyb20gXCJAdGFpbHdpbmRjc3Mvdml0ZVwiO1xuaW1wb3J0IHBhdGggZnJvbSBcInBhdGhcIjtcblxuY29uc3QgYmFja2VuZFBvcnQgPSBwcm9jZXNzLmVudi5PTlhfQkFDS0VORF9QT1JUIHx8IFwiODAwMFwiO1xuY29uc3QgYmFja2VuZEh0dHAgPSBgaHR0cDovL2xvY2FsaG9zdDoke2JhY2tlbmRQb3J0fWA7XG5jb25zdCBiYWNrZW5kV3MgPSBgd3M6Ly9sb2NhbGhvc3Q6JHtiYWNrZW5kUG9ydH1gO1xuXG5leHBvcnQgZGVmYXVsdCBkZWZpbmVDb25maWcoe1xuICBwbHVnaW5zOiBbcmVhY3QoKSwgdGFpbHdpbmRjc3MoKV0sXG4gIGJ1aWxkOiB7XG4gICAgZW1wdHlPdXREaXI6IGZhbHNlLFxuICB9LFxuICByZXNvbHZlOiB7XG4gICAgYWxpYXM6IHtcbiAgICAgIFwiQFwiOiBwYXRoLnJlc29sdmUoX19kaXJuYW1lLCBcInNyY1wiKSxcbiAgICB9LFxuICB9LFxuICBzZXJ2ZXI6IHtcbiAgICBwcm94eToge1xuICAgICAgXCIvd3NcIjogeyB0YXJnZXQ6IGJhY2tlbmRXcywgd3M6IHRydWUgfSxcbiAgICAgIFwiL2FwaVwiOiB7IHRhcmdldDogYmFja2VuZEh0dHAgfSxcbiAgICAgIFwiL2hlYWx0aFwiOiB7IHRhcmdldDogYmFja2VuZEh0dHAgfSxcbiAgICAgIFwiL2RvY3NcIjogeyB0YXJnZXQ6IGJhY2tlbmRIdHRwIH0sXG4gICAgICBcIi9vcGVuYXBpLmpzb25cIjogeyB0YXJnZXQ6IGJhY2tlbmRIdHRwIH0sXG4gICAgfSxcbiAgfSxcbn0pO1xuIl0sCiAgIm1hcHBpbmdzIjogIjtBQUFpUyxTQUFTLG9CQUFvQjtBQUM5VCxPQUFPLFdBQVc7QUFDbEIsT0FBTyxpQkFBaUI7QUFDeEIsT0FBTyxVQUFVO0FBSGpCLElBQU0sbUNBQW1DO0FBS3pDLElBQU0sY0FBYyxRQUFRLElBQUksb0JBQW9CO0FBQ3BELElBQU0sY0FBYyxvQkFBb0IsV0FBVztBQUNuRCxJQUFNLFlBQVksa0JBQWtCLFdBQVc7QUFFL0MsSUFBTyxzQkFBUSxhQUFhO0FBQUEsRUFDMUIsU0FBUyxDQUFDLE1BQU0sR0FBRyxZQUFZLENBQUM7QUFBQSxFQUNoQyxPQUFPO0FBQUEsSUFDTCxhQUFhO0FBQUEsRUFDZjtBQUFBLEVBQ0EsU0FBUztBQUFBLElBQ1AsT0FBTztBQUFBLE1BQ0wsS0FBSyxLQUFLLFFBQVEsa0NBQVcsS0FBSztBQUFBLElBQ3BDO0FBQUEsRUFDRjtBQUFBLEVBQ0EsUUFBUTtBQUFBLElBQ04sT0FBTztBQUFBLE1BQ0wsT0FBTyxFQUFFLFFBQVEsV0FBVyxJQUFJLEtBQUs7QUFBQSxNQUNyQyxRQUFRLEVBQUUsUUFBUSxZQUFZO0FBQUEsTUFDOUIsV0FBVyxFQUFFLFFBQVEsWUFBWTtBQUFBLE1BQ2pDLFNBQVMsRUFBRSxRQUFRLFlBQVk7QUFBQSxNQUMvQixpQkFBaUIsRUFBRSxRQUFRLFlBQVk7QUFBQSxJQUN6QztBQUFBLEVBQ0Y7QUFDRixDQUFDOyIsCiAgIm5hbWVzIjogW10KfQo=
