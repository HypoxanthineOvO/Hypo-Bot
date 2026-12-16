import { readFileSync } from "node:fs";
import { request as httpRequest } from "node:http";
import { dirname, join } from "node:path";
import { createInterface } from "node:readline";
import { formatAcpMcpToolContent, hasShortCoreToolDeadline } from "./core-tools.ts";

interface BridgeTool {
  name: string;
  description: string;
  parameters: Record<string, unknown>;
}

const toolsFile = process.env.HYPO_BRIDGE_TOOLS_FILE ?? "";
const mediaDir = process.env.HYPO_BRIDGE_MEDIA_DIR || (toolsFile ? join(dirname(toolsFile), "media") : undefined);
const sessionRef = process.env.HYPO_BRIDGE_SESSION_REF ?? "";
const hostSocket = process.env.HYPO_BRIDGE_HOST_SOCKET ?? "";
const hostPort = Number(process.env.HYPO_BRIDGE_HOST_PORT ?? "0");
const hostAuthFile = process.env.HYPO_BRIDGE_HOST_AUTH_FILE ?? "";
const hostAuthEnv = process.env.HYPO_BRIDGE_HOST_AUTH ?? "";
const readTimeoutOverride = Number(process.env.HYPO_BRIDGE_READ_TIMEOUT_MS);
const readTimeout = Number.isSafeInteger(readTimeoutOverride) && readTimeoutOverride > 0 ? readTimeoutOverride : 35_000;
const writeTimeout = 125_000;

const rawTools: BridgeTool[] = toolsFile ? JSON.parse(readFileSync(toolsFile, "utf8")) : [];
const nameMap = new Map<string, string>();
const mcpTools = rawTools.map(tool => {
  const mcpName = tool.name.replace(/\./g, "__");
  nameMap.set(mcpName, tool.name);
  return {
    name: mcpName,
    description: tool.description,
    inputSchema: tool.parameters,
  };
});

function readAuth(): string {
  if (hostAuthEnv) return hostAuthEnv.trim();
  if (hostAuthFile) return readFileSync(hostAuthFile, "utf8").trim();
  return "";
}

function writeMessage(msg: Record<string, unknown>): void {
  process.stdout.write(JSON.stringify(msg) + "\n");
}

function callHostTool(name: string, callId: string, args: unknown): Promise<{ output: unknown; isError?: true }> {
  return new Promise((resolve, reject) => {
    const payload = JSON.stringify({ name, tool_call_id: callId, arguments: args ?? {} });
    const options = {
      ...(hostSocket ? { socketPath: hostSocket } : { host: "127.0.0.1", port: hostPort }),
      path: `/v1/sessions/${encodeURIComponent(sessionRef)}/tool-call`,
      method: "POST",
      headers: {
        authorization: "Bearer " + readAuth(),
        "content-type": "application/json",
        "content-length": Buffer.byteLength(payload),
      },
      timeout: hasShortCoreToolDeadline(name) ? readTimeout : writeTimeout,
    };
    const req = httpRequest(options, res => {
      const chunks: Buffer[] = [];
      res.on("error", reject);
      res.on("data", chunk => chunks.push(Buffer.from(chunk)));
      res.on("end", () => {
        const text = Buffer.concat(chunks).toString("utf8");
        const status = res.statusCode ?? 500;
        const ok = status >= 200 && status < 300;
        let parsed;
        try {
          parsed = JSON.parse(text);
        } catch {
          resolve({ isError: true, output: { status, error: text || `HTTP ${status}` } });
          return;
        }
        resolve(ok ? { output: parsed?.result ?? parsed } : {
          isError: true,
          output: { status, code: parsed?.code, error: parsed?.error ?? parsed?.message ?? `HTTP ${status}` },
        });
      });
    });
    req.on("timeout", () => req.destroy(new Error("Core tool bridge timed out")));
    req.on("error", reject);
    req.end(payload);
  });
}

let seq = 0;
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", async line => {
  const trimmed = line.trim();
  if (!trimmed) return;
  let msg: Record<string, unknown>;
  try {
    msg = JSON.parse(trimmed);
  } catch {
    return;
  }
  const id = msg.id;
  const method = msg.method;
  if (method === "notifications/initialized") return;
  if (method === "initialize") {
    writeMessage({
      jsonrpc: "2.0",
      id,
      result: {
        protocolVersion: "2024-11-05",
        capabilities: { tools: {} },
        serverInfo: { name: "hypo-core-bridge", version: "1.0.0" },
      },
    });
    return;
  }
  if (method === "ping") {
    writeMessage({ jsonrpc: "2.0", id, result: {} });
    return;
  }
  if (method === "tools/list") {
    writeMessage({ jsonrpc: "2.0", id, result: { tools: mcpTools } });
    return;
  }
  if (method === "tools/call") {
    const params = (msg.params ?? {}) as Record<string, unknown>;
    const mcpName = String(params.name ?? "");
    const coreName = nameMap.get(mcpName) ?? mcpName.replace(/__/g, ".");
    const callId = `acp_${Date.now()}_${++seq}`;
    try {
      const { output, isError } = await callHostTool(coreName, callId, params.arguments ?? {});
      writeMessage({
        jsonrpc: "2.0",
        id,
        result: {
          isError,
          content: formatAcpMcpToolContent(output, mediaDir),
        },
      });
    } catch (err) {
      writeMessage({
        jsonrpc: "2.0",
        id,
        result: {
          isError: true,
          content: [{ type: "text", text: JSON.stringify({ error: String(err) }) }],
        },
      });
    }
    return;
  }
  if (id !== undefined) {
    writeMessage({ jsonrpc: "2.0", id, result: {} });
  }
});
