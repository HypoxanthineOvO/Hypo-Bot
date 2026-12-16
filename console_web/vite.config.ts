import { defineConfig, type ProxyOptions, type Plugin } from "vite";
import react from "@vitejs/plugin-react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { parse } from "yaml";

// 地址和令牌来自仓库的演示配置，可用环境变量覆盖；令牌只在代理里加，不进浏览器端代码。
const configDir = resolve(import.meta.dirname, process.env.HYPO_CONFIG_DIR ?? "../config");

function readYaml(name: string): any {
  try {
    return parse(readFileSync(resolve(configDir, name), "utf8")) ?? {};
  } catch {
    return {};
  }
}

const runtime = readYaml("runtime.yaml");
const coreUrl =
  process.env.HYPO_CORE_URL ?? `http://${runtime.host ?? "127.0.0.1"}:${runtime.port ?? 18420}`;
const consoleToken = process.env.HYPO_CONSOLE_TOKEN ?? runtime.console_token ?? "";

type Channel = { id: string; endpoint: string; token: string };
const simOverride = process.env.HYPO_SIM_URL; // 例：http://127.0.0.1:18421
const channels: Channel[] = (readYaml("channels.yaml").channels ?? [])
  // 只有模拟渠道能“扮成别人发消息”；真实渠道（kind: real）不经页面代理
  .filter((c: any) => c.enabled !== false && c.endpoint && c.kind !== "real")
  .map((c: any) => {
    const url = new URL(c.endpoint);
    const endpoint = simOverride ? new URL(url.pathname, simOverride).toString() : c.endpoint;
    const envToken = process.env[`HYPO_TOKEN_${String(c.id).toUpperCase()}`];
    return { id: c.id, endpoint: endpoint.replace(/\/$/, ""), token: envToken ?? c.token ?? "" };
  });

function withToken(target: string, prefix: string, token: string): ProxyOptions {
  const url = new URL(target);
  const basePath = url.pathname.replace(/\/$/, "");
  return {
    target: url.origin,
    changeOrigin: true,
    rewrite: (path) => basePath + path.slice(prefix.length),
    configure: (proxy) => {
      proxy.on("proxyReq", (req) => {
        if (token) req.setHeader("Authorization", `Bearer ${token}`);
      });
      proxy.on("proxyRes", (proxyRes, _req, res) => {
        // 实时流不缓冲；上游断开（如核心停机）时同时断开浏览器这一侧，让页面能发现并重连
        if (String(proxyRes.headers["content-type"] ?? "").startsWith("text/event-stream")) {
          proxyRes.headers["cache-control"] = "no-cache";
          proxyRes.headers["x-accel-buffering"] = "no";
          proxyRes.on("close", () => {
            if (!res.writableEnded) res.destroy();
          });
        }
      });
    },
  };
}

const proxy: Record<string, ProxyOptions> = {
  "/api/core": withToken(coreUrl, "/api/core", consoleToken),
};
for (const c of channels) {
  proxy[`/api/sim/${c.id}`] = withToken(c.endpoint, `/api/sim/${c.id}`, c.token);
}

// 代理只转发页面用到的接口（方法加路径白名单），其余 /api 请求一律 404，不转发。
const ID = "[A-Za-z0-9_-]+";
const REPORT_PATH = "\\d{4}/\\d{2}/\\d{2}/[A-Za-z0-9][A-Za-z0-9._-]{0,119}\\.md";
const CORE_ALLOW: [string, RegExp][] = [
  ["GET", new RegExp(`^/api/core/v1/console/(traces|traces/${ID}|stream|overview|facets|asks|digest|followups|knowledge|architecture|reports|reports/${REPORT_PATH})$`)],
  ["POST", new RegExp(`^/api/core/v1/console/(say|asks/${ID}/answer|knowledge/${ID}/(confirm|reject))$`)],
];
const simIds = channels.map((c) => c.id.replace(/[^A-Za-z0-9_-]/g, "")).join("|");
const SIM_ALLOW: [string, RegExp][] = simIds
  ? [
      ["GET", new RegExp(`^/api/sim/(${simIds})/v1/simulate/presets$`)],
      ["POST", new RegExp(`^/api/sim/(${simIds})/v1/simulate$`)],
    ]
  : [];
const ALLOW = [...CORE_ALLOW, ...SIM_ALLOW, ["GET", /^\/api\/sim-channels$/] as [string, RegExp]];

export function allowed(method: string, url: string): boolean {
  let path: string;
  try {
    path = decodeURIComponent(new URL(url, "http://x").pathname);
  } catch {
    return false;
  }
  if (path.includes("..") || path.includes("//")) return false;
  return ALLOW.some(([m, re]) => m === method && re.test(path));
}

// 浏览器只需要知道有哪些模拟渠道可以用，不需要地址和令牌。
function channelList(): Plugin {
  const handler = (req: any, res: any, next: any) => {
    const url: string = req.url ?? "";
    if (!url.startsWith("/api/") && url !== "/api") return next();
    if (!allowed(req.method ?? "GET", url)) {
      res.statusCode = 404;
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({ code: "not_found", message: "没有这个接口", retryable: false }));
      return;
    }
    if (!url.startsWith("/api/sim-channels")) return next();
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ channels: channels.map((c) => c.id) }));
  };
  return {
    name: "hypo-sim-channels",
    configureServer: (server) => void server.middlewares.use(handler),
    configurePreviewServer: (server) => void server.middlewares.use(handler),
  };
}

const host = process.env.CONSOLE_WEB_HOST ?? "127.0.0.1";
const port = Number(process.env.CONSOLE_WEB_PORT ?? 18422);

export default defineConfig({
  plugins: [react(), channelList()],
  server: { host, port, strictPort: true, proxy },
  preview: { host, port, strictPort: true, proxy },
  build: { outDir: "dist" },
});
