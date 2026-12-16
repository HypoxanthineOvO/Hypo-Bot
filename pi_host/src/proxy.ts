import { EventEmitter } from "node:events";
import { createRequire } from "node:module";

export function piProxyOptions(env: NodeJS.ProcessEnv) {
  const proxy = env.HYPO_PI_PROXY?.trim();
  const httpProxy = proxy || env.HTTP_PROXY?.trim() || env.http_proxy?.trim() || "";
  const httpsProxy = proxy || env.HTTPS_PROXY?.trim() || env.https_proxy?.trim() || "";
  if (!httpProxy && !httpsProxy) return undefined;

  const noProxy = ["127.0.0.1", "localhost", "::1", env.NO_PROXY, env.no_proxy]
    .filter(Boolean).join(",");
  return { httpProxy, httpsProxy, noProxy };
}

export function configurePiProxy(env = process.env): boolean {
  const options = piProxyOptions(env);
  if (!options) return false;

  // Loading undici can itself register a global dispatcher.
  const undici: typeof import("undici") = createRequire(import.meta.url)("undici");
  const dispatcher = new undici.EnvHttpProxyAgent({
    ...options,
    allowH2: false,
    proxyTunnel: true,
    bodyTimeout: 300_000,
    headersTimeout: 300_000,
  });
  // Interrupted bodies still reject on read. Avoid an uncaught EventEmitter error.
  EventEmitter.prototype.on.call(dispatcher, "error", () => {});
  undici.setGlobalDispatcher(dispatcher);
  undici.install?.();
  return true;
}
