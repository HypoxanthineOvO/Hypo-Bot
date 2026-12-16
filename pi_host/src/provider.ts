import { existsSync } from "node:fs";
import { InMemoryCredentialStore } from "@earendil-works/pi-ai";
import { ModelRuntime } from "@earendil-works/pi-coding-agent";
import { readPrivate } from "./files.ts";

function validHttpUrl(raw: string): string {
  const url = new URL(raw);
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new Error("Pi Host provider URL is invalid");
  }
  return url.toString().replace(/\/$/, "");
}

function parseModelIds(raw: string): string[] {
  const ids = raw.split(",").map(id => id.trim()).filter(Boolean);
  if (ids.length === 0 || ids.some(id => !/^[a-zA-Z0-9_.-]+$/.test(id))) {
    throw new Error("Pi Host model ID is invalid");
  }
  return ids;
}

function configuredKey(value: string | undefined, file: string | undefined): string | undefined {
  const key = value?.trim() || (file ? readPrivate(file).trim() : undefined);
  if (key && /\s/.test(key)) throw new Error("Pi Host provider credential is invalid");
  return key;
}

function parsePositiveInt(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 ? value : fallback;
}

interface RawCompatProvider {
  name?: unknown;
  api?: unknown;
  base_url?: unknown;
  api_key_env?: unknown;
  api_key_file?: unknown;
  models?: unknown;
  reasoning?: unknown;
  context_window?: unknown;
  max_tokens?: unknown;
}

function resolveCompatKey(entry: RawCompatProvider, env: NodeJS.ProcessEnv): string | undefined {
  if (typeof entry.api_key_env === "string" && entry.api_key_env.trim()) {
    const val = env[entry.api_key_env.trim()]?.trim();
    if (val) return val;
  }
  if (typeof entry.api_key_file === "string" && entry.api_key_file.trim()) {
    const path = entry.api_key_file.trim();
    if (existsSync(path)) {
      const val = readPrivate(path).trim();
      if (val) return val;
    }
  }
  return undefined;
}

async function registerCompatProviders(runtime: ModelRuntime, env: NodeJS.ProcessEnv): Promise<void> {
  const raw = env.HYPO_PI_COMPAT_PROVIDERS?.trim();
  if (!raw) return;
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    throw new Error("Pi Host compat providers configuration must be valid JSON");
  }
  if (!Array.isArray(parsed)) {
    throw new Error("Pi Host compat providers configuration must be a JSON array");
  }
  for (const item of parsed) {
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      throw new Error("Pi Host compat provider entry is invalid");
    }
    const entry = item as RawCompatProvider;
    if (typeof entry.name !== "string" || !/^[a-zA-Z0-9_-]{1,64}$/.test(entry.name) ||
        ["openai-compatible", "anthropic-compatible", "agy-acp", "google-ai-ultra"].includes(entry.name)) {
      throw new Error("Pi Host compat provider name is invalid");
    }
    const api = entry.api === undefined ? "openai-completions" : entry.api;
    if (api !== "openai-completions" && api !== "openai-responses") {
      throw new Error("Pi Host compat provider api is invalid");
    }
    if (typeof entry.base_url !== "string" || !Array.isArray(entry.models) ||
        entry.models.some(id => typeof id !== "string")) {
      throw new Error("Pi Host compat provider models or URL is invalid");
    }
    const baseUrl = validHttpUrl(entry.base_url);
    const modelIds = parseModelIds((entry.models as string[]).join(","));
    const key = resolveCompatKey(entry, env);
    if (!key) {
      console.warn(`Skipping Pi compat provider without credential: ${entry.name}`);
      continue;
    }
    if (/\s/.test(key)) {
      throw new Error(`Pi Host compat provider credential is invalid: ${entry.name}`);
    }
    const reasoning = Boolean(entry.reasoning);
    const contextWindow = parsePositiveInt(entry.context_window, 128_000);
    const maxTokens = parsePositiveInt(entry.max_tokens, 16_384);
    runtime.registerProvider(entry.name, {
      api,
      baseUrl,
      models: modelIds.map(id => ({
        id,
        name: id,
        reasoning,
        input: ["text"],
        contextWindow,
        maxTokens,
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
        ...(api === "openai-completions"
          ? { compat: { supportsDeveloperRole: false, supportsStore: false, maxTokensField: "max_tokens" as const } }
          : {}),
      })),
    });
    await runtime.setRuntimeApiKey(entry.name, key);
  }
}

export async function createProviderRuntime(env: NodeJS.ProcessEnv = process.env): Promise<ModelRuntime> {
  const authPath = env.HYPO_PI_AUTH_PATH?.trim();
  const runtime = await ModelRuntime.create({
    // Pi uses its writable AuthStorage for authPath. Never let it default to the user's store.
    ...(authPath ? { authPath } : { credentials: new InMemoryCredentialStore(), refreshOnCreate: false }),
    modelsPath: null,
  });

  const codexUrl = env.HYPO_PI_CPA_BASE_URL;
  const codexKey = codexUrl && configuredKey(env.HYPO_PI_CPA_API_KEY, env.HYPO_PI_CPA_KEY_FILE);
  if (codexUrl && codexKey) {
    const codexBaseUrl = validHttpUrl(codexUrl);
    const codexModels = parseModelIds(env.HYPO_PI_CPA_MODELS ?? "gpt-6.3-astra,gpt-6.2-sol,gpt-6.1-terra");
    runtime.registerProvider("openai-compatible", {
      api: "openai-responses",
      baseUrl: codexBaseUrl,
      models: codexModels.map(id => ({
        id, name: id, reasoning: true, input: ["text"],
        contextWindow: 272_000, maxTokens: 32_768,
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      })),
    });
    await runtime.setRuntimeApiKey("openai-compatible", codexKey);
  }

  const claudeUrl = env.HYPO_PI_CLAUDE_BASE_URL;
  const claudeKey = claudeUrl && configuredKey(env.HYPO_PI_CLAUDE_API_KEY, env.HYPO_PI_CLAUDE_KEY_FILE);
  if (claudeUrl && claudeKey) {
    const claudeBaseUrl = validHttpUrl(claudeUrl).replace(/\/v1$/, "");
    const claudeModels = parseModelIds(
      env.HYPO_PI_CLAUDE_MODELS ?? "claude-sonnet-5-5,claude-opus-5-5,claude-fable-5-2,claude-haiku-5-5,claude-sonnet-4-6",
    );
    runtime.registerProvider("anthropic-compatible", {
      api: "anthropic-messages",
      baseUrl: claudeBaseUrl,
      models: claudeModels.map(id => ({
        id, name: id, reasoning: true, input: ["text", "image"],
        contextWindow: 200_000, maxTokens: 32_768,
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      })),
    });
    await runtime.setRuntimeApiKey("anthropic-compatible", claudeKey);
  }

  await registerCompatProviders(runtime, env);
  return runtime;
}
