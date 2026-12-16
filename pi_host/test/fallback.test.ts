import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { createServer } from "node:http";
import { chmod, mkdtemp, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { setTimeout as delay } from "node:timers/promises";
import { test } from "node:test";
import type { TestContext } from "node:test";
import {
  fauxAssistantMessage, fauxProvider, fauxToolCall, InMemoryCredentialStore,
} from "@earendil-works/pi-ai";
import type { TranscriptContext } from "@earendil-works/pi-ai";
import { ModelRuntime } from "@earendil-works/pi-coding-agent";
import { TOOLS_BY_KIND } from "../src/core-tools.ts";
import { createHost } from "../src/http.ts";
import { createProviderRuntime } from "../src/provider.ts";
import { parseFallbackModels, usableFallbacks } from "../src/sdk.ts";
import { runWorker } from "../src/workers.ts";
import type { WorkerEvent } from "../src/workers.ts";

async function temp(t: TestContext) {
  const root = await mkdtemp(join(tmpdir(), "pihost-fb-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  return root;
}

async function listening(server: ReturnType<typeof createServer>) {
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert(address && typeof address !== "string");
  return `http://127.0.0.1:${address.port}`;
}

function userPromptText(context: TranscriptContext): string {
  const userMessages = context.messages.filter(m => m.role === "user");
  const last = userMessages.at(-1);
  if (!last) return "";
  if (typeof last.content === "string") return last.content;
  return last.content
    .filter((part): part is { type: "text"; text: string } => part.type === "text")
    .map(part => part.text)
    .join("");
}

test("usableFallbacks excludes primary, ACP routes, and unregistered models, and deduplicates in order", async () => {
  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  for (const [provider, id] of [
    ["openai-compatible", "gpt-6.1-terra"],
    ["anthropic-compatible", "claude-sonnet-5-5"],
    ["example-relay", "deepseek-v4.1-flash"],
    ["bigmodel-cn", "glm-5.3-flash"],
  ]) {
    runtime.registerNativeProvider(fauxProvider({
      provider, models: [{ id, contextWindow: 32_000, maxTokens: 2048 }],
    }).provider);
  }
  const routes = parseFallbackModels(
    "agy-acp/gemini-4-hydrogen-medium,anthropic-compatible/claude-sonnet-5-5,openai-compatible/gpt-6.1-terra," +
    "example-relay/deepseek-v4.1-flash,example-relay/deepseek-v4.1-flash,missing/model,bigmodel-cn/glm-5.3-flash",
  );
  assert.deepEqual(
    usableFallbacks(runtime, "openai-compatible/gpt-6.1-terra", routes),
    ["anthropic-compatible/claude-sonnet-5-5", "example-relay/deepseek-v4.1-flash", "bigmodel-cn/glm-5.3-flash"],
  );
  assert.deepEqual(
    usableFallbacks(runtime, "agy-acp/gemini-4-hydrogen-medium", routes),
    ["anthropic-compatible/claude-sonnet-5-5", "openai-compatible/gpt-6.1-terra", "example-relay/deepseek-v4.1-flash", "bigmodel-cn/glm-5.3-flash"],
  );
});

test("createProviderRuntime registers configured HYPO_PI_COMPAT_PROVIDERS and skips missing credentials", async t => {
  const dir = await temp(t);
  const keyFile = join(dir, "compat.key");
  await writeFile(keyFile, "sk-file-compat-secret\n");
  await chmod(keyFile, 0o600);

  const runtime = await createProviderRuntime({
    HYPO_PI_ALLOW_NO_CPA: "1",
    EXAMPLE_RELAY_TEST_KEY: "sk-env-example-relay-secret",
    HYPO_PI_COMPAT_PROVIDERS: JSON.stringify([
      {
        name: "example-relay",
        api: "openai-completions",
        base_url: "https://api.example.test/v1",
        api_key_env: "EXAMPLE_RELAY_TEST_KEY",
        models: ["deepseek-v4.1-flash"],
        context_window: 131072,
        max_tokens: 16384,
      },
      {
        name: "minimax-cn",
        api: "openai-completions",
        base_url: "https://api.minimaxi.com/v1",
        api_key_file: keyFile,
        models: ["MiniMax-M3.1-Flash"],
      },
      {
        name: "unconfigured-optional",
        api: "openai-completions",
        base_url: "https://example.invalid/v1",
        api_key_env: "NONEXISTENT_COMPAT_KEY",
        models: ["demo-model"],
      },
    ]),
  });

  const deepseek = runtime.getModel("example-relay", "deepseek-v4.1-flash");
  assert.ok(deepseek);
  assert.equal(deepseek.api, "openai-completions");
  assert.equal(deepseek.baseUrl, "https://api.example.test/v1");
  assert.deepEqual(deepseek.compat, {
    supportsDeveloperRole: false,
    supportsStore: false,
    maxTokensField: "max_tokens",
  });
  assert.ok(runtime.getModel("minimax-cn", "MiniMax-M3.1-Flash"));
  assert.equal(runtime.getModel("unconfigured-optional", "demo-model"), undefined);
});

test("NodeSession walks ordered fallback chain and injects owner failure disclosure into prompt", async t => {
  const dir = await temp(t);
  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const primary = fauxProvider({ provider: "primary", models: [{ id: "m0", contextWindow: 32_000, maxTokens: 2048 }] });
  const fb1 = fauxProvider({ provider: "openai-compatible", models: [{ id: "gpt-6.1-terra", contextWindow: 32_000, maxTokens: 2048 }] });
  const fb2 = fauxProvider({ provider: "example-relay", models: [{ id: "deepseek-v4.1-flash", contextWindow: 32_000, maxTokens: 2048 }] });
  runtime.registerNativeProvider(primary.provider);
  runtime.registerNativeProvider(fb1.provider);
  runtime.registerNativeProvider(fb2.provider);

  const seenPrompts: string[] = [];
  primary.setResponses([fauxAssistantMessage("", { stopReason: "error", errorMessage: "429 Too Many Requests" })]);
  fb1.setResponses([fauxAssistantMessage("", { stopReason: "error", errorMessage: "503 Service Unavailable" })]);
  fb2.setResponses([context => {
    seenPrompts.push(userPromptText(context));
    return fauxAssistantMessage("主模型限流，已切换到 deepseek 回复");
  }]);

  const core = createServer((_req, res) => {
    res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ ok: true }));
  });
  const coreUrl = await listening(core);
  t.after(() => { core.close(); core.closeAllConnections(); });

  const auth = randomBytes(24).toString("base64url");
  const sock = join(dir, "host.sock");
  const host = createHost({
    dataDir: dir,
    agentDir: dir,
    skillsDir: join(dir, "skills"),
    runtime,
    commands: {},
    auth,
    fallbackModel: "openai-compatible/gpt-6.1-terra",
    fallbackModels: [
      "anthropic-compatible/claude-sonnet-5-5",
      "openai-compatible/gpt-6.1-terra",
      "example-relay/deepseek-v4.1-flash",
    ],
  });
  await new Promise<void>(resolve => host.server.listen(sock, resolve));
  t.after(async () => { await host.stop(); host.server.close(); });

  const rpc = async (method: string, path: string, body?: unknown) => {
    const { request } = await import("node:http");
    return new Promise<{ status: number; data: Record<string, unknown> }>((resolve, reject) => {
      const payload = body === undefined ? undefined : JSON.stringify(body);
      const r = request({
        socketPath: sock, path, method,
        headers: {
          authorization: "Bearer " + auth,
          ...(payload ? { "content-type": "application/json", "content-length": Buffer.byteLength(payload) } : {}),
        },
      }, res => {
        const chunks: Buffer[] = [];
        res.on("data", c => chunks.push(Buffer.from(c)));
        res.on("end", () => resolve({ status: res.statusCode ?? 0, data: JSON.parse(Buffer.concat(chunks).toString("utf8")) }));
      });
      r.on("error", reject);
      if (payload) r.end(payload); else r.end();
    });
  };

  const ref = "pi_" + "a".repeat(32);
  const created = await rpc("POST", "/v1/sessions", {
    mode: "node", ref, node_id: "nd_director", node_kind: "director",
    model: "primary/m0", core_endpoint: coreUrl, node_token: "node_token_chain",
    bootstrap: { instructions: "test" },
    tools: TOOLS_BY_KIND.director.map(name => ({ name, description: name, parameters: { type: "object" } })),
  });
  assert.equal(created.status, 200);
  const submitted = await rpc("POST", `/v1/sessions/${ref}/deliveries`, {
    delivery: { id: "dlv_fb_chain", node_id: "nd_director", expect: "reply" },
  });
  assert.equal(submitted.status, 202);

  let events: Array<Record<string, unknown>> = [];
  for (let i = 0; i < 300; i++) {
    const res = await rpc("GET", `/v1/sessions/${ref}/events?after_seq=0`);
    assert.equal(res.status, 200);
    events = (res.data.events as Array<Record<string, unknown>>) ?? [];
    if (events.some(e => e.type === "turn_end" || e.type === "error")) break;
    await delay(30);
  }
  assert.deepEqual(events.map(e => e.type), ["assistant_text", "turn_end"]);
  assert.equal((events[0].data as Record<string, unknown>).text, "主模型限流，已切换到 deepseek 回复");
  assert.equal(seenPrompts.length, 1);
  assert.match(seenPrompts[0], /\[系统降级提示\]/);
  assert.match(seenPrompts[0], /primary\/m0/);
  assert.match(seenPrompts[0], /rate_limited/);
  assert.match(seenPrompts[0], /example-relay\/deepseek-v4\.1-flash/);
});

test("NodeSession stops fallback chain if an earlier fallback invoked a side-effecting tool", async t => {
  const dir = await temp(t);
  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const primary = fauxProvider({ provider: "primary", models: [{ id: "m0", contextWindow: 32_000, maxTokens: 2048 }] });
  const fb1 = fauxProvider({ provider: "fb1", models: [{ id: "m1", contextWindow: 32_000, maxTokens: 2048 }] });
  const fb2 = fauxProvider({ provider: "fb2", models: [{ id: "m2", contextWindow: 32_000, maxTokens: 2048 }] });
  runtime.registerNativeProvider(primary.provider);
  runtime.registerNativeProvider(fb1.provider);
  runtime.registerNativeProvider(fb2.provider);

  primary.setResponses([fauxAssistantMessage("", { stopReason: "error", errorMessage: "503 unavailable" })]);
  fb1.setResponses([
    fauxAssistantMessage([fauxToolCall("commentary__say", { text: "正在查", stage: "start" })], { stopReason: "toolUse" }),
    fauxAssistantMessage("", { stopReason: "error", errorMessage: "503 mid-turn" }),
  ]);
  fb2.setResponses([fauxAssistantMessage("should never run")]);

  const core = createServer((_req, res) => {
    res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ status: "sent" }));
  });
  const coreUrl = await listening(core);
  t.after(() => { core.close(); core.closeAllConnections(); });

  const auth = randomBytes(24).toString("base64url");
  const sock = join(dir, "host.sock");
  const host = createHost({
    dataDir: dir, agentDir: dir, skillsDir: join(dir, "skills"), runtime, commands: {}, auth,
    fallbackModels: ["fb1/m1", "fb2/m2"],
  });
  await new Promise<void>(resolve => host.server.listen(sock, resolve));
  t.after(async () => { await host.stop(); host.server.close(); });

  const rpc = async (method: string, path: string, body?: unknown) => {
    const { request } = await import("node:http");
    return new Promise<{ status: number; data: Record<string, unknown> }>((resolve, reject) => {
      const payload = body === undefined ? undefined : JSON.stringify(body);
      const r = request({
        socketPath: sock, path, method,
        headers: {
          authorization: "Bearer " + auth,
          ...(payload ? { "content-type": "application/json", "content-length": Buffer.byteLength(payload) } : {}),
        },
      }, res => {
        const chunks: Buffer[] = [];
        res.on("data", c => chunks.push(Buffer.from(c)));
        res.on("end", () => resolve({ status: res.statusCode ?? 0, data: JSON.parse(Buffer.concat(chunks).toString("utf8")) }));
      });
      r.on("error", reject);
      if (payload) r.end(payload); else r.end();
    });
  };

  const ref = "pi_" + "c".repeat(32);
  const created = await rpc("POST", "/v1/sessions", {
    mode: "node", ref, node_id: "nd_director", node_kind: "director",
    model: "primary/m0", core_endpoint: coreUrl, node_token: "node_token_guard",
    bootstrap: { instructions: "test" },
    tools: ["commentary.say"].map(name => ({ name, description: name, parameters: { type: "object" } })),
  });
  assert.equal(created.status, 200);
  const submitted = await rpc("POST", `/v1/sessions/${ref}/deliveries`, {
    delivery: { id: "dlv_fb_guard", node_id: "nd_director", expect: "reply" },
  });
  assert.equal(submitted.status, 202);

  let events: Array<Record<string, unknown>> = [];
  for (let i = 0; i < 300; i++) {
    const res = await rpc("GET", `/v1/sessions/${ref}/events?after_seq=0`);
    assert.equal(res.status, 200);
    events = (res.data.events as Array<Record<string, unknown>>) ?? [];
    if (events.some(e => e.type === "turn_end" || e.type === "error")) break;
    await delay(30);
  }
  assert.deepEqual(events.map(e => e.type), ["tool_call", "error"]);
  assert.equal((events[1].data as Record<string, unknown>).reason, "inference_failed");
  assert.equal(fb2.state.callCount, 0);
});

test("runWorker walks multi-model fallbackModels chain after primary and first fallback fail", async t => {
  const dataDir = await temp(t);
  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const p0 = fauxProvider({ provider: "p0", models: [{ id: "m0", contextWindow: 32_000, maxTokens: 2048 }] });
  const p1 = fauxProvider({ provider: "p1", models: [{ id: "m1", contextWindow: 32_000, maxTokens: 2048 }] });
  const p2 = fauxProvider({ provider: "p2", models: [{ id: "m2", contextWindow: 32_000, maxTokens: 2048 }] });
  runtime.registerNativeProvider(p0.provider);
  runtime.registerNativeProvider(p1.provider);
  runtime.registerNativeProvider(p2.provider);

  p0.setResponses([fauxAssistantMessage("", { stopReason: "error", errorMessage: "429 limit" })]);
  p1.setResponses([fauxAssistantMessage("", { stopReason: "error", errorMessage: "503 down" })]);
  p2.setResponses([fauxAssistantMessage("worker recovered via p2")]);

  const events: WorkerEvent[] = [];
  await runWorker({
    mode: "readonly", model: "p0/m0", prompt: "check",
    max_steps: 2, timeout_s: 5, owner_context: false,
  }, {
    dataDir, agentDir: dataDir, skillsDir: join(dataDir, "skills"), runtime, commands: {},
    fallbackModel: "p1/m1",
    fallbackModels: ["p1/m1", "p2/m2"],
  }, new AbortController().signal, event => events.push(event));

  const result = events.at(-1);
  assert.equal(result?.type, "result");
  assert.equal(result.status, "done");
  assert.equal(result.text, "worker recovered via p2");
});

test("runWorker stops fallback chain after side-effecting write tool and handles missing primary route", async t => {
  const dataDir = await temp(t);
  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const p1 = fauxProvider({ provider: "p1", models: [{ id: "m1", contextWindow: 32_000, maxTokens: 2048 }] });
  const p2 = fauxProvider({ provider: "p2", models: [{ id: "m2", contextWindow: 32_000, maxTokens: 2048 }] });
  runtime.registerNativeProvider(p1.provider);
  runtime.registerNativeProvider(p2.provider);

  p1.setResponses([
    fauxAssistantMessage([fauxToolCall("write", { path: "note.txt", content: "once\n" })], { stopReason: "toolUse" }),
    fauxAssistantMessage("", { stopReason: "error", errorMessage: "503 after write" }),
  ]);
  p2.setResponses([fauxAssistantMessage("should never run after write")]);

  const events: WorkerEvent[] = [];
  await runWorker({
    mode: "office_write", model: "missing/primary", prompt: "write note",
    max_steps: 4, timeout_s: 5, owner_context: true,
  }, {
    dataDir, agentDir: dataDir, skillsDir: join(dataDir, "skills"), runtime, commands: {},
    fallbackModels: ["p1/m1", "p2/m2"],
  }, new AbortController().signal, event => events.push(event));

  const result = events.at(-1);
  assert.equal(result?.type, "result");
  assert.equal(result.status, "failed");
  assert.equal(p2.state.callCount, 0);

  // When primary is unregistered and fallback succeeds without side-effecting tools, worker completes via fallback.
  const okRuntime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const okFb = fauxProvider({ provider: "ok", models: [{ id: "fb", contextWindow: 32_000, maxTokens: 2048 }] });
  okRuntime.registerNativeProvider(okFb.provider);
  okFb.setResponses([fauxAssistantMessage("recovered from missing primary")]);
  const events2: WorkerEvent[] = [];
  await runWorker({
    mode: "readonly", model: "missing/primary", prompt: "check",
    max_steps: 2, timeout_s: 5, owner_context: false,
  }, {
    dataDir, agentDir: dataDir, skillsDir: join(dataDir, "skills"), runtime: okRuntime, commands: {},
    fallbackModels: ["ok/fb"],
  }, new AbortController().signal, event => events2.push(event));
  const res2 = events2.at(-1);
  assert.equal(res2?.type, "result");
  assert.equal(res2.status, "done");
  assert.equal(res2.text, "recovered from missing primary");
});

test("NodeSession reuses legacy pi-fallback.jsonl when model_change matches active fallback route", async t => {
  const dir = await temp(t);
  const { mkdir } = await import("node:fs/promises");
  const ref = "pi_" + "d".repeat(32);
  const nodeDir = join(dir, "nodes", ref);
  await mkdir(nodeDir, { recursive: true, mode: 0o700 });
  await writeFile(join(nodeDir, "pi-fallback.jsonl"), [
    JSON.stringify({ type: "session", version: 3, id: "legacy-fb-1", timestamp: "2026-11-28T00:00:00.000Z", cwd: nodeDir }),
    JSON.stringify({ type: "model_change", id: "mc1", parentId: null, timestamp: "2026-11-28T00:00:00.001Z", provider: "openai-compatible", modelId: "gpt-6.1-terra" }),
    JSON.stringify({ type: "message", id: "m1", parentId: "mc1", timestamp: "2026-11-28T00:00:01.000Z", message: { role: "user", content: "legacy prompt context" } }),
  ].join("\n") + "\n", { mode: 0o600 });

  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const primary = fauxProvider({ provider: "primary", models: [{ id: "m0", contextWindow: 32_000, maxTokens: 2048 }] });
  const fb = fauxProvider({ provider: "openai-compatible", models: [{ id: "gpt-6.1-terra", contextWindow: 32_000, maxTokens: 2048 }] });
  runtime.registerNativeProvider(primary.provider);
  runtime.registerNativeProvider(fb.provider);

  const seenHistoryTexts: string[] = [];
  primary.setResponses([fauxAssistantMessage("", { stopReason: "error", errorMessage: "503 down" })]);
  fb.setResponses([context => {
    for (const msg of context.messages) {
      if (typeof msg.content === "string") seenHistoryTexts.push(msg.content);
      else seenHistoryTexts.push(msg.content.filter((p): p is { type: "text"; text: string } => p.type === "text").map(p => p.text).join(""));
    }
    return fauxAssistantMessage("reused legacy fallback session");
  }]);

  const core = createServer((_req, res) => {
    res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ ok: true }));
  });
  const coreUrl = await listening(core);
  t.after(() => { core.close(); core.closeAllConnections(); });

  const auth = randomBytes(24).toString("base64url");
  const sock = join(dir, "host.sock");
  const host = createHost({
    dataDir: dir, agentDir: dir, skillsDir: join(dir, "skills"), runtime, commands: {}, auth,
    fallbackModels: ["openai-compatible/gpt-6.1-terra"],
  });
  await new Promise<void>(resolve => host.server.listen(sock, resolve));
  t.after(async () => { await host.stop(); host.server.close(); });

  const rpc = async (method: string, path: string, body?: unknown) => {
    const { request } = await import("node:http");
    return new Promise<{ status: number; data: Record<string, unknown> }>((resolve, reject) => {
      const payload = body === undefined ? undefined : JSON.stringify(body);
      const r = request({
        socketPath: sock, path, method,
        headers: {
          authorization: "Bearer " + auth,
          ...(payload ? { "content-type": "application/json", "content-length": Buffer.byteLength(payload) } : {}),
        },
      }, res => {
        const chunks: Buffer[] = [];
        res.on("data", c => chunks.push(Buffer.from(c)));
        res.on("end", () => resolve({ status: res.statusCode ?? 0, data: JSON.parse(Buffer.concat(chunks).toString("utf8")) }));
      });
      r.on("error", reject);
      if (payload) r.end(payload); else r.end();
    });
  };

  await rpc("POST", "/v1/sessions", {
    mode: "node", ref, node_id: "nd_director", node_kind: "director",
    model: "primary/m0", core_endpoint: coreUrl, node_token: "node_token_legacy",
    bootstrap: { instructions: "test" },
    tools: TOOLS_BY_KIND.director.map(name => ({ name, description: name, parameters: { type: "object" } })),
  });
  await rpc("POST", `/v1/sessions/${ref}/deliveries`, {
    delivery: { id: "dlv_legacy_fb", node_id: "nd_director", expect: "reply" },
  });

  let events: Array<Record<string, unknown>> = [];
  for (let i = 0; i < 300; i++) {
    const res = await rpc("GET", `/v1/sessions/${ref}/events?after_seq=0`);
    events = (res.data.events as Array<Record<string, unknown>>) ?? [];
    if (events.some(e => e.type === "turn_end" || e.type === "error")) break;
    await delay(30);
  }
  assert.deepEqual(events.map(e => e.type), ["assistant_text", "turn_end"]);
  assert.ok(seenHistoryTexts.some(text => text.includes("legacy prompt context")));
});

test("fallback inputs accept legacy singles and ordered lists at the boundary", () => {
  assert.deepEqual(parseFallbackModels(undefined, "  p/a  "), ["p/a"]);
  assert.deepEqual(parseFallbackModels([], "p/a"), ["p/a"]);
  assert.deepEqual(parseFallbackModels([" p/b ", "p/a", "p/b", ""], "p/c"), ["p/b", "p/a"]);
  assert.deepEqual(parseFallbackModels(" p/b, p/a, p/b, ", "p/c"), ["p/b", "p/a"]);
});
