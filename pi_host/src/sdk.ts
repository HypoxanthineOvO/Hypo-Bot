import {
  createAgentSession, DefaultResourceLoader, SettingsManager,
} from "@earendil-works/pi-coding-agent";
import type {
  AgentSession, ModelRuntime, SessionManager, Skill, ToolDefinition,
} from "@earendil-works/pi-coding-agent";
import { splitModelRoute } from "./acp-providers.ts";
import type { ThinkingLevel } from "@earendil-works/pi-agent-core";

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
  compaction?: { enabled: boolean; reserveTokens: number; keepRecentTokens: number };
}

export function classifyInferenceError(value: unknown, defaultCode = "inference_failed"): string {
  // Provider errors may include request bodies, account identifiers and credentials.
  const message = value instanceof Error ? value.message : typeof value === "string" ? value : "";
  if (/\b429\b|rate.limit|too many requests|quota/i.test(message)) return "rate_limited";
  if (/\b503\b|service unavailable|overloaded/i.test(message)) return "upstream_unavailable";
  if (/\b(?:408|504)\b|timeout|timed out|stalled/i.test(message)) return "upstream_timeout";
  if (/\b(?:401|403)\b|unauthorized|authentication|api key|no credentials/i.test(message)) return "upstream_auth";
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
  const settingsManager = SettingsManager.inMemory({
    compaction: options.compaction ?? { enabled: true, reserveTokens: 16_384, keepRecentTokens: 20_000 },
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
