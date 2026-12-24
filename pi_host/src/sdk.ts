import {
  createAgentSession, DefaultResourceLoader, SettingsManager,
} from "@earendil-works/pi-coding-agent";
import type {
  AgentSession, ModelRuntime, SessionManager, Skill, ToolDefinition,
} from "@earendil-works/pi-coding-agent";
import { splitModelRoute } from "./acp-providers.ts";
import type { ThinkingLevel } from "@earendil-works/pi-agent-core";

export const DEFAULT_COMPACTION_TRIGGER_TOKENS = 350_000;
export const DEFAULT_COMPACTION_RESERVE_TOKENS = 16_384;
export const DEFAULT_COMPACTION_KEEP_RECENT_TOKENS = 40_000;

export interface CompactionConfig {
  enabled: boolean;
  reserveTokens: number;
  keepRecentTokens: number;
}

export interface SessionOptions {
  cwd: string;
  agentDir: string;
  modelRoute: string;
  modelRuntime: ModelRuntime;
  sessionManager: SessionManager;
  systemPrompt: string;
  tools: ToolDefinition[];
  skills?: Skill[];
  thinkingLevel?: ThinkingLevel;
  compaction?: CompactionConfig;
  compactionTriggerTokens?: number;
}

export function parseCompactionTriggerTokens(value: string | undefined): number | undefined {
  if (!value) return undefined;
  const parsed = Number(value);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : undefined;
}

export function resolveCompactionSettings(
  contextWindow: number,
  targetTriggerTokens?: number,
  keepRecentTokens = DEFAULT_COMPACTION_KEEP_RECENT_TOKENS,
): CompactionConfig {
  const trigger = typeof targetTriggerTokens === "number" && Number.isSafeInteger(targetTriggerTokens) && targetTriggerTokens > 0
    ? targetTriggerTokens
    : DEFAULT_COMPACTION_TRIGGER_TOKENS;
  const desiredKeepRecent = Number.isSafeInteger(keepRecentTokens) && keepRecentTokens > 0
    ? keepRecentTokens
    : DEFAULT_COMPACTION_KEEP_RECENT_TOKENS;
  const safeWindow = typeof contextWindow === "number" && Number.isFinite(contextWindow) && contextWindow > 0
    ? Math.floor(contextWindow)
    : 0;
  const defaultReserve = DEFAULT_COMPACTION_RESERVE_TOKENS;
  if (safeWindow <= 0) {
    return { enabled: true, reserveTokens: defaultReserve, keepRecentTokens: desiredKeepRecent };
  }
  const reserveTokens = safeWindow > trigger + defaultReserve
    ? Math.max(defaultReserve, safeWindow - trigger)
    : (safeWindow > defaultReserve ? defaultReserve : Math.floor(safeWindow * 0.25));
  const effectiveTrigger = Math.max(0, safeWindow - reserveTokens);
  const cappedKeepRecent = effectiveTrigger > 0
    ? Math.min(desiredKeepRecent, Math.max(1, Math.floor(effectiveTrigger * 0.25)))
    : desiredKeepRecent;
  return {
    enabled: true,
    reserveTokens,
    keepRecentTokens: cappedKeepRecent,
  };
}

export function classifyInferenceError(value: unknown, defaultCode = "inference_failed"): string {
  // Provider errors may include request bodies, account identifiers and credentials.
  const message = value instanceof Error ? value.message : typeof value === "string" ? value : "";
  if (/unauthenticated|invalid_grant|authentication expired|^ACP authentication error:|not (?:logged|signed) in|please (?:log (?:back )?in|sign in)/i.test(message)) return "upstream_auth";
  if (/\b429\b|rate.limit|too many requests|quota/i.test(message)) return "rate_limited";
  if (/\b503\b|service unavailable|overloaded/i.test(message)) return "upstream_unavailable";
  if (/\b(?:408|504)\b|timeout|timed out|stalled|silent for \d+ms/i.test(message)) return "upstream_timeout";
  if (/\b(?:401|403)\b|unauthorized|authentication|permission_denied|api key|no credentials/i.test(message)) return "upstream_auth";
  if (/(?:^|:\s*)eof\b|econnreset|econnrefused|etimedout|socket hang up|tls handshake|fetch failed|connection closed|broken pipe/i.test(message)) {
    return "upstream_network";
  }
  if (/model route is unavailable/i.test(message)) return "model_unavailable";
  return defaultCode;
}

export interface FallbackOptions {
  fallbackModel?: string;
  fallbackModels?: string | readonly string[];
}

export function parseFallbackModels(rawList?: string | readonly string[], single?: string): string[] {
  const parts = rawList?.length ? (typeof rawList === "string" ? rawList.split(",") : rawList) : [single ?? ""];
  return [...new Set(parts.map(item => item.trim()).filter(Boolean))];
}

export function usableFallback(runtime: ModelRuntime, primary: string, route?: string): string | undefined {
  if (!route || route === primary) {
    return undefined;
  }
  const model = splitModelRoute(route);
  // Nodes and workers share this list. Keep the Ultra quota pool isolated in both directions.
  if (primary.startsWith("google-ai-ultra/") !== (model?.[0] === "google-ai-ultra")) return undefined;
  return model && runtime.getModel(...model) ? route : undefined;
}

export function usableFallbacks(
  runtime: ModelRuntime, primary: string, routes?: readonly string[],
): string[] {
  const result: string[] = [];
  const seen = new Set<string>();
  for (const route of routes ?? []) {
    const valid = usableFallback(runtime, primary, route);
    if (valid && !seen.has(valid)) {
      seen.add(valid);
      result.push(valid);
    }
  }
  return result;
}

export async function makeSession(options: SessionOptions): Promise<AgentSession> {
  const { cwd, agentDir, modelRuntime, modelRoute, sessionManager, systemPrompt, skills = [] } = options;
  const resolved = splitModelRoute(modelRoute);
  const model = resolved && modelRuntime.getModel(...resolved);
  if (!model) throw new Error("Pi Host model route is unavailable");
  const compaction = options.compaction ?? resolveCompactionSettings(
    model.contextWindow,
    options.compactionTriggerTokens ?? parseCompactionTriggerTokens(process.env.HYPO_PI_COMPACTION_TRIGGER_TOKENS),
  );
  const settingsManager = SettingsManager.inMemory({
    compaction,
    enableSkillCommands: false,
  });
  const resourceLoader = new DefaultResourceLoader({
    cwd, agentDir, settingsManager, systemPrompt,
    noExtensions: true, noSkills: true, noContextFiles: true, noPromptTemplates: true, noThemes: true,
    skillsOverride: () => ({ skills, diagnostics: [] }),
  });
  await resourceLoader.reload();
  const { session } = await createAgentSession({
    cwd, agentDir, settingsManager, resourceLoader, modelRuntime, model, sessionManager,
    thinkingLevel: options.thinkingLevel, noTools: "builtin",
    tools: options.tools.map(tool => tool.name), customTools: options.tools,
  });
  session.agent.toolExecution = "sequential";
  return session;
}

export function failedInference(session: AgentSession): boolean {
  const last = session.messages.findLast(message => message.role === "assistant");
  return !last || last.stopReason === "error" || last.stopReason === "aborted";
}
