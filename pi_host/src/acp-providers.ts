import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export interface AcpProvider {
  prefix: string;
  binary: string;
  args: string[];
  env: Record<string, string>;
  legacy?: boolean;
}

const PREFIX = /^[a-zA-Z0-9][a-zA-Z0-9_.-]*$/;
const STANDARD_PROVIDERS = new Set([
  "openai", "anthropic", "google", "gemini", "google-ai-ultra", "openai-compatible", "anthropic-compatible",
]);

export function parseAcpProviders(raw?: string): AcpProvider[] {
  if (!raw) return [];
  const parsed: unknown = JSON.parse(raw);
  if (!Array.isArray(parsed)) throw new Error("ACP providers require a JSON array");
  const seen = new Set<string>();
  return parsed.map(entry => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) {
      throw new Error("Invalid ACP provider");
    }
    const rawPrefix = typeof entry.prefix === "string" ? entry.prefix.replace(/\/$/, "") : "";
    const args: unknown = entry.args ?? [];
    const env: unknown = entry.env ?? {};
    if (!PREFIX.test(rawPrefix) || seen.has(rawPrefix) || STANDARD_PROVIDERS.has(rawPrefix) ||
        typeof entry.binary !== "string" || !entry.binary.trim() || entry.binary.includes("\0") ||
        !Array.isArray(args) || !args.every(arg => typeof arg === "string" && !arg.includes("\0")) ||
        !env || typeof env !== "object" || Array.isArray(env) ||
        !Object.entries(env).every(([key, value]) =>
          /^[A-Za-z_][A-Za-z0-9_]*$/.test(key) && typeof value === "string" && !value.includes("\0"))) {
      throw new Error("Invalid ACP provider configuration");
    }
    seen.add(rawPrefix);
    return { prefix: rawPrefix, binary: entry.binary, args, env: env as Record<string, string> };
  });
}

export function splitModelRoute(route: string): [string, string] | undefined {
  const slash = route.indexOf("/");
  if (slash < 1 || slash === route.length - 1) return undefined;
  return [route.slice(0, slash), route.slice(slash + 1)];
}

export function resolveAcpRoute(route: string, providers: readonly AcpProvider[] = [], agyBinary?: string) {
  const model = splitModelRoute(route);
  if (!model) return undefined;
  const [prefix, modelId] = model;
  const configured = providers.find(item => item.prefix === prefix);
  if (configured) return { provider: configured, modelId };
  if (prefix !== "agy-acp") return undefined;
  const local = join(homedir(), ".local/bin/agy");
  const provider: AcpProvider = {
    prefix,
    binary: agyBinary ?? (existsSync(local) ? local : "agy"),
    args: ["acp", "--dangerously-skip-permissions", "--include-default-customizations=false", "--disable-telemetry"],
    env: {},
    legacy: true,
  };
  return { provider, modelId };
}

export function acpEnvironment(provider: AcpProvider): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...process.env, ...provider.env };
  // The host authorization and other providers' configuration do not belong in child environments.
  delete env.HYPO_PI_HOST_TOKEN;
  delete env.HYPO_PI_AUTH_PATH;
  delete env.HYPO_PI_ACP_PROVIDERS;
  if (provider.legacy) {
    delete env.SSH_CONNECTION;
    delete env.SSH_CLIENT;
    delete env.SSH_TTY;
  }
  return env;
}
