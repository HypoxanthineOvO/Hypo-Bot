import { mkdir, mkdtemp, realpath, stat } from "node:fs/promises";
import { join } from "node:path";
import { SessionManager } from "@earendil-works/pi-coding-agent";
import type { ModelRuntime } from "@earendil-works/pi-coding-agent";
import type { ThinkingLevel } from "@earendil-works/pi-agent-core";
import { classifyInferenceError, failedInference, makeSession, parseFallbackModels, usableFallbacks } from "./sdk.ts";
import type { FallbackOptions } from "./sdk.ts";
import { dynamicDraftTool, workerDynamicSkills, workerSkills, workerTimeoutMs, workerTools } from "./worker-tools.ts";
import { assertDynamicSkillsRoot } from "./dynamic-skills.ts";
import type { OfficeCommand, WorkerMode } from "./worker-tools.ts";

export interface WorkerRequest {
  mode: WorkerMode;
  model: string;
  prompt: string;
  input_dir?: string;
  max_steps?: number | null;
  timeout_s?: number | null;
  thinking_level?: ThinkingLevel;
  owner_context: boolean;
  requested_dynamic_skills?: string[];
}
export type WorkerEvent = { type: "progress"; step: number; note: string } |
  { type: "result"; status: "done" | "timed_out" | "failed"; text: string; steps: number; reason?: string; error?: string };

const WORKER_READ_ONLY_TOOLS = new Set(["read", "load_dynamic_skill"]);

export function workerError(value: unknown): string {
  return classifyInferenceError(value, "worker_failed");
}

interface WorkerHost {
  dataDir: string; agentDir: string; skillsDir: string; dynamicSkillsDir?: string;
  runtime: ModelRuntime; commands: Record<string, OfficeCommand>;
}

// Direct callers may still supply the legacy singular option.
export function runWorker(
  request: WorkerRequest, { fallbackModel, fallbackModels, ...host }: WorkerHost & FallbackOptions,
  signal: AbortSignal, emit: (event: WorkerEvent) => void,
): Promise<void> {
  return runConfiguredWorker(request, {
    ...host, fallbackModels: parseFallbackModels(fallbackModels, fallbackModel),
  }, signal, emit);
}

export async function runConfiguredWorker(
  request: WorkerRequest, host: WorkerHost & { fallbackModels: readonly string[] },
  signal: AbortSignal, emit: (event: WorkerEvent) => void,
): Promise<void> {
  const duration = workerTimeoutMs(request.timeout_s);
  const timer = duration === undefined ? undefined : AbortSignal.timeout(duration);
  const abort = timer ? AbortSignal.any([signal, timer]) : signal;
  const root = join(host.dataDir, "worker-drafts");
  await mkdir(root, { mode: 0o700, recursive: true });
  const drafts = await mkdtemp(join(root, "task-"));
  const inputDir = request.input_dir ? await realpath(request.input_dir) : undefined;
  if (inputDir && !(await stat(inputDir)).isDirectory()) throw new Error("Pi Worker input directory is invalid");
  const dynamicReadRoots: string[] = [];
  let onDynamicRoot = (dir: string) => { dynamicReadRoots.push(dir); };
  const dynamic = host.dynamicSkillsDir ?
    workerDynamicSkills(assertDynamicSkillsRoot(host.dynamicSkillsDir, host.skillsDir), root, dir => onDynamicRoot(dir)) : undefined;
  try {
    const skills = workerSkills(host.skillsDir);
    const { tools, usage, allowReadRoot } = workerTools(request.mode, drafts, inputDir, skills, host.commands, request.owner_context);
    for (const dir of dynamicReadRoots) allowReadRoot(dir);
    onDynamicRoot = allowReadRoot;
    if (dynamic) {
      tools.push(dynamic.tool);
      for (const name of new Set(request.requested_dynamic_skills)) skills.push(dynamic.skill(name));
    }
    const draftRoot = request.mode === "office_write" ? host.dynamicSkillsDir : undefined;
    if (draftRoot) tools.push(dynamicDraftTool(draftRoot));
    const policy = request.mode === "readonly" ?
      "本任务为排查/只读模式：可以直接使用 bash 执行各类排查命令（curl、ssh 只读检查、systemctl status、journalctl、git、python3 及已安装 Skill/CLI），只核对资料和提出改动建议，不要删除数据或重启/修改生产服务。" :
      "本任务获准在任务授权范围内直接使用 bash 和办公工具执行操作及编辑文件。";
    const systemPrompt = [
      "你是 Hypo-Agent 的一次性后台子员工，具备完整的本机 bash、文件读取和已安装技能能力，可直接完成排查与日常办公任务。",
      policy,
      "禁止删除项目或生产数据、花钱、修改核心密码/鉴权或泄露秘密。普通可逆故障直接修复；高风险核心上线或重启须当前部署的授权人确认。仅使用已登记且获授权的机器与凭据来源。",
      "子员工通过任务回告交付结果，直接给事实和结论，不要堆叠免责声明。",
      "若任务耗时较长，可在真正切阶段或定位关键发现时顺手输出一句 30 字内的自然人话进展（不要报步数或贴命令），平时静默执行。",
      "改配置、权限、涉及他人或超出请求范围的副作用，先核对事项负责人或主人的授权。部署、修改、重启或停用后按用户实际访问路径验收，仅局部验证时说明范围。",
      ...(draftRoot ? ["办完可复用任务或复盘踩坑后，用 draft_dynamic_skill 保存脱敏草稿，写明适用场景、做法和验收要点。在任务报告 report_markdown 附上草稿文件名和待审状态，不自行发布，不写入主人规则，不含私聊、身份或凭据。"] : []),
      usage,
      ...(dynamic?.prompt ? [dynamic.prompt] : []),
    ].join("\n");

    const candidates = [request.model, ...usableFallbacks(host.runtime, request.model, host.fallbackModels)];

    let totalSteps = 0;
    let lastError = "worker_failed";
    let usedSideEffectingTool = false;
    for (let i = 0; i < candidates.length; i += 1) {
      if (usedSideEffectingTool) {
        emit({ type: "result", status: "failed", text: "", steps: totalSteps, reason: "inference_failed", error: lastError });
        return;
      }
      const modelRoute = candidates[i];
      let session: Awaited<ReturnType<typeof makeSession>> | undefined;
      let unsubscribe: (() => void) | undefined;
      let steps = 0;
      let limited = false;
      let lastText = "";
      const emitTimeout = () => emit({
        type: "result", status: "timed_out", text: session?.getLastAssistantText() || lastText,
        steps: totalSteps, reason: limited ? "step_limit" : "timeout",
      });
      let inferenceError: string | undefined;
      const stop = () => { void session?.abort().catch(() => {}); };
      abort.addEventListener("abort", stop, { once: true });
      try {
        session = await makeSession({
          cwd: drafts, agentDir: host.agentDir, modelRuntime: host.runtime, modelRoute,
          sessionManager: SessionManager.inMemory(drafts), tools, skills, thinkingLevel: request.thinking_level ?? "low",
          systemPrompt,
        });
        unsubscribe = session.subscribe(event => {
          if (event.type === "turn_start") {
            if (request.max_steps != null && steps >= request.max_steps) {
              limited = true;
              stop();
            } else {
              steps += 1;
              totalSteps += 1;
              emit({ type: "progress", step: totalSteps, note: "Pi 正在处理任务" });
            }
          } else if (event.type === "tool_execution_start") {
            if (!WORKER_READ_ONLY_TOOLS.has(event.toolName)) usedSideEffectingTool = true;
            if (!limited && !abort.aborted) {
              const skill = event.toolName === "read" && skills.find(item => item.filePath === event.args?.path);
              const note = skill ? `Pi 正在读取 ${skill.name} 技能` : `Pi 正在执行 ${event.toolName}`;
              emit({ type: "progress", step: totalSteps, note });
            }
          } else if (event.type === "message_end" && event.message.role === "assistant") {
            if (event.message.stopReason === "error") {
              const error = workerError(event.message.errorMessage);
              if (error !== "worker_failed") inferenceError = error;
            } else if (event.message.stopReason === "toolUse" && Array.isArray(event.message.content)) {
              const raw = event.message.content.flatMap(part =>
                part?.type === "text" && typeof part.text === "string" ? [part.text] : []).join(" ");
              if (raw.trim()) lastText = raw;
              const note = raw.replace(/\s+/g, " ").trim();
              if (note.length >= 6 && note.length <= 140 && !note.includes("```") && !note.startsWith("{")) {
                emit({ type: "progress", step: totalSteps, note });
              }
            }
          }
        });
        const promptText = i === 0
          ? request.prompt
          : `[系统降级提示] 主模型（${request.model}）当前不可用（原因：${lastError}），已自动切换至备用模型（${modelRoute}）执行本任务。\n\n${request.prompt}`;
        if (!abort.aborted) await session.prompt(promptText, { expandPromptTemplates: false });
        if (timer?.aborted || limited) {
          emitTimeout();
          return;
        }
        if (!signal.aborted && !failedInference(session)) {
          emit({ type: "result", status: "done", text: session.getLastAssistantText() ?? "", steps: totalSteps });
          return;
        }
        const last = session.messages.findLast(message => message.role === "assistant");
        lastError = signal.aborted ? "interrupted" : inferenceError ?? workerError(last?.errorMessage);
      } catch (error) {
        if (timer?.aborted || limited) {
          emitTimeout();
          return;
        }
        lastError = signal.aborted ? "interrupted" : inferenceError ?? workerError(error);
      } finally {
        abort.removeEventListener("abort", stop);
        unsubscribe?.();
        session?.dispose();
      }
      if (signal.aborted || usedSideEffectingTool || i + 1 >= candidates.length) {
        emit({ type: "result", status: "failed", text: "", steps: totalSteps, reason: "inference_failed", error: lastError });
        return;
      }
      emit({ type: "progress", step: totalSteps, note: `主模型异常（${lastError}），自动切换备选模型重试` });
    }
  } finally {
    dynamic?.dispose();
  }
}
