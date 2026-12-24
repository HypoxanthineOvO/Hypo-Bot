import { createServer } from "node:http";
import type { IncomingMessage, ServerResponse } from "node:http";
import { timingSafeEqual } from "node:crypto";
import { isAbsolute } from "node:path";
import type { ModelRuntime } from "@earendil-works/pi-coding-agent";
import type { ThinkingLevel } from "@earendil-works/pi-agent-core";
import type { AcpProvider } from "./acp-providers.ts";
import type { AcpEndpointInfo } from "./acp-node.ts";
import { CoreToolError, NodeSessions, safeId, SESSION_REF } from "./nodes.ts";
import type { Delivery, NodeSpec } from "./nodes.ts";
import { TOOLS_BY_KIND } from "./core-tools.ts";
import { parseFallbackModels } from "./sdk.ts";
import type { FallbackOptions } from "./sdk.ts";
import { runConfiguredWorker, workerError } from "./workers.ts";
import type { WorkerRequest } from "./workers.ts";
import { frontendSkillIndex } from "./worker-tools.ts";
import type { OfficeCommand } from "./worker-tools.ts";
import {
  archiveDynamicSkill, ensureDynamicSkillsRoot, DynamicSkillError, listDynamicSkillIndex, loadDynamicSkill,
  publishDynamicSkillVersion, rollbackDynamicSkill, validateSkillName,
} from "./dynamic-skills.ts";

interface Host extends FallbackOptions {
  dataDir: string;
  agentDir: string;
  skillsDir: string;
  dynamicSkillsDir?: string;
  runtime: ModelRuntime;
  commands: Record<string, OfficeCommand>;
  auth: string;
  hostEndpoint?: AcpEndpointInfo;
  compactionTriggerTokens?: number;
  agyBinary?: string;
  acpProviders?: AcpProvider[];
  promptIdleTimeoutMs?: number;
  promptSilenceTimeoutMs?: number;
  promptMaxTimeoutMs?: number;
}

class HttpError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function respond(res: ServerResponse, status: number, data: unknown): void {
  res.writeHead(status, { "content-type": "application/json", "cache-control": "no-store" });
  res.end(JSON.stringify(data));
}

async function body(req: IncomingMessage): Promise<Record<string, unknown>> {
  let size = 0;
  const chunks: Buffer[] = [];
  for await (const chunk of req) {
    size += chunk.length;
    if (size > 2 * 1024 * 1024) throw new HttpError(413, "Pi Host request is too large");
    chunks.push(chunk);
  }
  try {
    const value = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error();
    return value;
  } catch {
    throw new HttpError(400, "Pi Host requires a JSON object");
  }
}

function validCore(value: unknown): boolean {
  return typeof value === "string" && /^http:\/\/127\.0\.0\.1:[0-9]{1,5}$/.test(value) &&
    Number(value.split(":").at(-1)) > 0 && Number(value.split(":").at(-1)) <= 65_535;
}

function positiveInt(value: unknown, max: number): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 1 && value <= max;
}

function nodeSpec(raw: Record<string, unknown>): NodeSpec {
  const spec = raw as unknown as NodeSpec;
  if (typeof spec.ref !== "string" || !SESSION_REF.test(spec.ref) || !safeId(spec.node_id) ||
      !Object.hasOwn(TOOLS_BY_KIND, spec.node_kind) || typeof spec.model !== "string" ||
      !validCore(spec.core_endpoint) || typeof spec.bootstrap?.instructions !== "string" ||
      (spec.bootstrap_fingerprint !== undefined &&
        (typeof spec.bootstrap_fingerprint !== "string" || !/^[a-f0-9]{64}$/.test(spec.bootstrap_fingerprint))) ||
      (spec.max_steps != null && !positiveInt(spec.max_steps, 10000)) ||
      !Array.isArray(spec.tools) || spec.tools.length > 64 ||
      spec.tools.some(tool => !tool || typeof tool.name !== "string" || typeof tool.description !== "string" ||
        tool.parameters?.type !== "object") ||
      new Set(spec.tools.map(tool => tool.name)).size !== spec.tools.length) {
    throw new HttpError(400, "Invalid Pi node session");
  }
  const { ref, node_id, node_kind, model, core_endpoint, bootstrap, tools, max_steps, bootstrap_fingerprint } = spec;
  return { ref, node_id, node_kind, model, core_endpoint, bootstrap, tools, max_steps, bootstrap_fingerprint };
}

function workerRequest(raw: Record<string, unknown>, dynamicSkillsDir?: string): WorkerRequest {
  const request = raw as unknown as WorkerRequest;
  if (!["readonly", "office_write"].includes(request.mode) || typeof request.model !== "string" ||
      typeof request.owner_context !== "boolean" ||
      typeof request.prompt !== "string" || !request.prompt ||
      (request.max_steps != null && !positiveInt(request.max_steps, 10000)) ||
      (request.timeout_s != null && (!Number.isInteger(request.timeout_s) || request.timeout_s < 1)) ||
      (request.input_dir !== undefined && (typeof request.input_dir !== "string" || !isAbsolute(request.input_dir))) ||
      (request.thinking_level !== undefined && !["low", "medium", "high", "xhigh"].includes(request.thinking_level)) ||
      (dynamicSkillsDir && request.requested_dynamic_skills !== undefined &&
        (!Array.isArray(request.requested_dynamic_skills) || !request.requested_dynamic_skills.every(validateSkillName)))) {
    throw new HttpError(400, "Invalid Pi worker request");
  }
  return request;
}

export function createHost({ fallbackModel, fallbackModels, ...options }: Host) {
  const host = { ...options, fallbackModels: parseFallbackModels(fallbackModels, fallbackModel) };
  const dynamicSkillsDir = host.dynamicSkillsDir ? ensureDynamicSkillsRoot(host.dynamicSkillsDir, host.skillsDir) : undefined;
  const nodes = new NodeSessions(host.dataDir, host.agentDir, host.runtime, {
    skillIndex: () => frontendSkillIndex(host.skillsDir, dynamicSkillsDir),
    hostEndpoint: host.hostEndpoint,
    fallbackModels: host.fallbackModels,
    compactionTriggerTokens: host.compactionTriggerTokens,
    agyBinary: host.agyBinary,
    acpProviders: host.acpProviders,
    promptIdleTimeoutMs: host.promptIdleTimeoutMs,
    promptSilenceTimeoutMs: host.promptSilenceTimeoutMs,
    promptMaxTimeoutMs: host.promptMaxTimeoutMs,
  });
  const auth = Buffer.from("Bearer " + host.auth);
  const workers = new Map<AbortController, Promise<void>>();
  let stopping = false;
  const server = createServer(async (req, res) => {
    try {
      const url = new URL(req.url ?? "/", "http://localhost");
      const path = url.pathname.split("/").slice(1);
      const method = req.method;
      if (stopping) throw new HttpError(503, "Pi Host is shutting down");
      if (method === "GET" && url.pathname === "/health") return respond(res, 200, { ok: true, backend: "pi" });
      const supplied = Buffer.from(req.headers.authorization ?? "");
      if (supplied.length !== auth.length || !timingSafeEqual(supplied, auth)) {
        throw new HttpError(401, "Pi Host authorization required");
      }
      if (dynamicSkillsDir && path[0] === "v1" && path[1] === "dynamic-skills") {
        if (method === "GET" && path.length === 2) {
          return respond(res, 200, { skills: listDynamicSkillIndex(dynamicSkillsDir) });
        }
        if (!validateSkillName(path[2])) throw new HttpError(400, "Invalid dynamic skill name");
        const name = path[2];
        if (method === "GET" && path.length === 3) return respond(res, 200, loadDynamicSkill(dynamicSkillsDir, name));
        if (method === "POST" && path.length === 4) {
          if (path[3] === "rollback") return respond(res, 200, rollbackDynamicSkill(dynamicSkillsDir, name));
          if (path[3] === "publish" || path[3] === "archive") {
            const raw = await body(req);
            if (stopping) throw new HttpError(503, "Pi Host is shutting down");
            if (path[3] === "archive") return respond(res, 200, archiveDynamicSkill(dynamicSkillsDir, name, raw.reason as string));
            return respond(res, 201, publishDynamicSkillVersion(dynamicSkillsDir, name, raw.version as string,
              raw.files as Record<string, string>));
          }
        }
        throw new HttpError(404, "Route not found");
      }
      if (method === "POST" && url.pathname === "/v1/workers/run") {
        const request = workerRequest(await body(req), dynamicSkillsDir);
        if (stopping) throw new HttpError(503, "Pi Host is shutting down");
        const stop = new AbortController();
        res.on("close", () => stop.abort());
        res.writeHead(200, { "content-type": "application/x-ndjson", "cache-control": "no-store" });
        res.flushHeaders();
        const run = runConfiguredWorker(request, host, stop.signal, event => {
          if (!res.destroyed) res.write(JSON.stringify(event) + "\n");
        });
        workers.set(stop, run);
        try {
          await run;
        } catch (error) {
          if (!res.destroyed) res.write(JSON.stringify({
            type: "result", status: "failed", text: "", steps: 0, error: workerError(error),
          }) + "\n");
        } finally {
          workers.delete(stop);
        }
        return res.end();
      }
      if (path[0] !== "v1" || path[1] !== "sessions") throw new HttpError(404, "Route not found");
      if (method === "POST" && path.length === 2) {
        const raw = await body(req);
        if (stopping) throw new HttpError(503, "Pi Host is shutting down");
        const spec = nodeSpec(raw);
        if (raw.mode !== "node" || typeof raw.node_token !== "string" || !safeId(raw.node_token)) {
          throw new HttpError(400, "Invalid Pi node authorization");
        }
        const session = nodes.ensure(spec, raw.node_token);
        if (!session || session.retired || session.spec.node_id !== spec.node_id) throw new HttpError(409, "Session was retired or belongs to another node");
        if (session.spec.bootstrap_fingerprint !== spec.bootstrap_fingerprint ||
            session.spec.model !== spec.model || session.spec.bootstrap.instructions !== spec.bootstrap.instructions ||
            (session.spec.max_steps ?? null) !== (spec.max_steps ?? null)) throw new HttpError(409, "Pi session bootstrap changed");
        return respond(res, 200, { session_ref: spec.ref });
      }

      const [,, ref, action, id] = path;
      const session = SESSION_REF.test(ref ?? "") ? nodes.get(ref) : undefined;
      if (!session || session.retired) throw new HttpError(404, "Session not found");
      if (method === "GET" && action === "status" && path.length === 4) {
        const lastActivity = session.lastActivity;
        return respond(res, 200, {
          status: session.status,
          ...(session.contextUsage ? { context_usage: session.contextUsage } : {}),
          ...(lastActivity !== undefined ? { idle_ms: Math.max(0, Date.now() - lastActivity) } : {}),
        });
      }
      if (method === "POST" && action === "warm" && path.length === 4) {
        return respond(res, 200, { generation: await session.warm() });
      }
      if (method === "GET" && action === "events" && path.length === 4) {
        const after = Number(url.searchParams.get("after_seq") ?? "0");
        if (!Number.isSafeInteger(after) || after < 0) throw new HttpError(400, "Invalid event cursor");
        const events = await session.events(after);
        if (!events) throw new HttpError(409, "Event history is shorter than the supplied cursor");
        return respond(res, 200, { events });
      }
      if (action === "deliveries") {
        if (method === "GET" && path.length === 5 && safeId(id)) return respond(res, 200, { status: await session.has(id) });
        if (method === "POST" && path.length === 4) {
          const raw = await body(req);
          if (stopping) throw new HttpError(503, "Pi Host is shutting down");
          const delivery = raw.delivery as Delivery;
          if (!safeId(delivery?.id) || delivery.node_id !== session.spec.node_id ||
              (raw.recovery_note !== undefined && typeof raw.recovery_note !== "string") ||
              (raw.thinking_level !== undefined && !["low", "medium", "high", "xhigh"].includes(raw.thinking_level as string)) ||
              (raw.generation !== undefined && !(Number.isSafeInteger(raw.generation) && (raw.generation as number) >= 0))) {
            throw new HttpError(400, "Invalid delivery for this node session");
          }
          if (session.retired) throw new HttpError(404, "Session not found");
          await session.submit(delivery, raw.recovery_note as string | undefined, raw.thinking_level as ThinkingLevel | undefined,
            raw.generation as number | undefined);
          return respond(res, 202, { accepted: true });
        }
      }
      if (method === "POST" && action === "cancel" && path.length === 4) {
        const raw = await body(req);
        if (!safeId(raw.dlv_id)) throw new HttpError(400, "Invalid delivery ID");
        return respond(res, 200, { status: await session.cancel(raw.dlv_id) });
      }
      if (method === "POST" && action === "retire" && path.length === 4) {
        await nodes.retire(session);
        return respond(res, 200, { retired: true });
      }
      if (method === "POST" && action === "tool-call" && path.length === 4) {
        const raw = await body(req);
        if (typeof raw.name !== "string" || typeof raw.tool_call_id !== "string") {
          throw new HttpError(400, "Invalid Core tool bridge call");
        }
        const result = await session.invoke(raw.name, raw.tool_call_id, raw.arguments ?? {});
        return respond(res, 200, { result });
      }
      throw new HttpError(404, "Route not found");
    } catch (error) {
      if (res.headersSent) return res.end();
      if (error instanceof CoreToolError) return respond(res, error.status, { error: error.message, code: error.code });
      if (error instanceof HttpError || error instanceof DynamicSkillError) return respond(res, error.status, { error: error.message });
      respond(res, 500, { error: "Pi Host operation failed" });
    }
  });
  server.keepAliveTimeout = 65_000;
  server.headersTimeout = 66_000;
  return {
    server,
    async stop() {
      stopping = true;
      for (const controller of workers.keys()) controller.abort();
      await Promise.allSettled([nodes.stop(), ...workers.values()]);
    },
  };
}
