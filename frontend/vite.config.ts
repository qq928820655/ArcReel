import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "path";

export default defineConfig({
    plugins: [react(), tailwindcss()],
    resolve: {
        alias: { "@": path.resolve(__dirname, "src") },
        extensions: [".mjs", ".mts", ".ts", ".tsx", ".js", ".jsx", ".json"],
    },
    server: {
        host: "0.0.0.0",
        port: 5173,
        // 线上预览经 *.monkeycode-ai.live 域名反代到本机端口：不加进白名单，vite 的 host
        // 校验会以 403 Blocked request 拒绝所有资源，前端整页停在「加载中」。
        allowedHosts: [".monkeycode-ai.live"],
        proxy: {
            "/api": {
                target: "http://127.0.0.1:1241",
                changeOrigin: true,
            },
            "/mcp": {
                target: "http://127.0.0.1:1241",
                changeOrigin: true,
            },
            "/agent-installation-guide.md": {
                target: "http://127.0.0.1:1241",
                changeOrigin: true,
            },
        },
    },
    build: {
        outDir: "dist",
        emptyOutDir: true,
    },
    // `vite preview` 与 dev server 的 host 校验各自独立：线上预览由 preview 起服，
    // 必须同样放行 *.monkeycode-ai.live，否则公网域名访问整页 403。
    preview: {
        host: "0.0.0.0",
        port: 4173,
        allowedHosts: [".monkeycode-ai.live"],
        proxy: {
            "/api": {
                target: "http://127.0.0.1:1241",
                changeOrigin: true,
            },
            "/mcp": {
                target: "http://127.0.0.1:1241",
                changeOrigin: true,
            },
            "/agent-installation-guide.md": {
                target: "http://127.0.0.1:1241",
                changeOrigin: true,
            },
        },
    },
});
