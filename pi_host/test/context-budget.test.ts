import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { createServer } from "node:http";
import { chmod, mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { test } from "node:test";
import type { TestContext } from "node:test";
import {
  fauxAssistantMessage, fauxProvider, getCurrentSystemPrompt, InMemoryCredentialStore,
} from "@earendil-works/pi-ai";
import type { TranscriptContext } from "@earendil-works/pi-ai";
import { ModelRuntime, SessionManager } from "@earendil-works/pi-coding-agent";
import { TOOLS_BY_KIND } from "../src/core-tools.ts";
import { createHost } from "../src/http.ts";
import { NodeSession } from "../src/nodes.ts";
import type { NodeSpec } from "../src/nodes.ts";
import {
  DEFAULT_COMPACTION_KEEP_RECENT_TOKENS, DEFAULT_COMPACTION_RESERVE_TOKENS, DEFAULT_COMPACTION_TRIGGER_TOKENS,
  makeSession, parseCompactionTriggerTokens, resolveCompactionSettings,
} from "../src/sdk.ts";

async function temp(t: TestContext) {
  const root = await mkdtemp(join(tmpdir(), "pihost-budget-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  return root;
}

async function listening(server: ReturnType<typeof createServer>) {
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert(address && typeof address !== "string");
  return `http://127.0.0.1:${address.port}`;
}

function lastUserText(context: TranscriptContext): string {
  const last = context.messages.filter(message => message.role === "user").at(-1);
  if (!last) return "";
  if (typeof last.content === "string") return last.content;
  return last.content
    .filter((part): part is { type: "text"; text: string } => part.type === "text")
    .map(part => part.text)
    .join("");
}

test("resolveCompactionSettings caps 1M models at 350k trigger while preserving small-window defaults", async t => {
  const oneMillion = 1_048_576;
  const cfg1M = resolveCompactionSettings(oneMillion);
  assert.equal(cfg1M.enabled, true);
  assert.equal(cfg1M.reserveTokens, 698_576);
  assert.equal(oneMillion - cfg1M.reserveTokens, DEFAULT_COMPACTION_TRIGGER_TOKENS);
  assert.equal(cfg1M.keepRecentTokens, DEFAULT_COMPACTION_KEEP_RECENT_TOKENS);

  const cfg200k = resolveCompactionSettings(200_000);
  assert.equal(cfg200k.reserveTokens, DEFAULT_COMPACTION_RESERVE_TOKENS);
  assert.equal(cfg200k.keepRecentTokens, DEFAULT_COMPACTION_KEEP_RECENT_TOKENS);

  const cfg128k = resolveCompactionSettings(128_000);
  assert.equal(cfg128k.reserveTokens, DEFAULT_COMPACTION_RESERVE_TOKENS);
  assert.ok(cfg128k.keepRecentTokens > 0 && cfg128k.keepRecentTokens <= Math.floor((128_000 - 16_384) * 0.25));

  const cfgTiny = resolveCompactionSettings(8_192);
  assert.ok(cfgTiny.reserveTokens >= 0 && cfgTiny.reserveTokens < 8_192);
  assert.ok(cfgTiny.keepRecentTokens > 0 && cfgTiny.keepRecentTokens < 8_192 - cfgTiny.reserveTokens);

  const cfgOverride = resolveCompactionSettings(oneMillion, 250_000);
  assert.equal(cfgOverride.reserveTokens, oneMillion - 250_000);
  assert.equal(oneMillion - cfgOverride.reserveTokens, 250_000);

  assert.equal(parseCompactionTriggerTokens("280000"), 280_000);
  assert.equal(parseCompactionTriggerTokens("0"), undefined);
  assert.equal(parseCompactionTriggerTokens("-100"), undefined);
  assert.equal(parseCompactionTriggerTokens("not-a-number"), undefined);

  const root = await temp(t);
  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const faux = fauxProvider({
    provider: "budget",
    models: [
      { id: "large-1m", contextWindow: oneMillion, maxTokens: 8192 },
      { id: "small-128k", contextWindow: 128_000, maxTokens: 4096 },
    ],
  });
  runtime.registerNativeProvider(faux.provider);

  const prevEnv = process.env.HYPO_PI_COMPACTION_TRIGGER_TOKENS;
  delete process.env.HYPO_PI_COMPACTION_TRIGGER_TOKENS;
  t.after(() => {
    if (prevEnv === undefined) delete process.env.HYPO_PI_COMPACTION_TRIGGER_TOKENS;
    else process.env.HYPO_PI_COMPACTION_TRIGGER_TOKENS = prevEnv;
  });

  const largeSession = await makeSession({
    cwd: root, agentDir: root, modelRoute: "budget/large-1m", modelRuntime: runtime,
    sessionManager: SessionManager.inMemory(root), systemPrompt: "Large window test.", tools: [],
  });
  t.after(() => largeSession.dispose());
  const largeCompaction = largeSession.settingsManager.getCompactionSettings(largeSession.model);
  assert.equal(largeCompaction.enabled, true);
  assert.equal(largeCompaction.reserveTokens, 698_576);
  assert.equal(largeSession.model!.contextWindow - largeCompaction.reserveTokens, 350_000);
  assert.equal(largeCompaction.keepRecentTokens, 40_000);

  const smallSession = await makeSession({
    cwd: root, agentDir: root, modelRoute: "budget/small-128k", modelRuntime: runtime,
    sessionManager: SessionManager.inMemory(root), systemPrompt: "Small window test.", tools: [],
  });
  t.after(() => smallSession.dispose());
  const smallCompaction = smallSession.settingsManager.getCompactionSettings(smallSession.model);
  assert.equal(smallCompaction.reserveTokens, 16_384);
  assert.ok(smallCompaction.keepRecentTokens < 40_000);

  process.env.HYPO_PI_COMPACTION_TRIGGER_TOKENS = "260000";
  const envSession = await makeSession({
    cwd: root, agentDir: root, modelRoute: "budget/large-1m", modelRuntime: runtime,
    sessionManager: SessionManager.inMemory(root), systemPrompt: "Env override test.", tools: [],
  });
  t.after(() => envSession.dispose());
  const envCompaction = envSession.settingsManager.getCompactionSettings(envSession.model);
  assert.equal(envCompaction.reserveTokens, oneMillion - 260_000);
  assert.equal(envSession.model!.contextWindow - envCompaction.reserveTokens, 260_000);
});

test("auto-compaction keeps static systemPrompt intact while summarizing conversation history", async t => {
  const root = await temp(t);
  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const faux = fauxProvider({
    provider: "compact",
    models: [{ id: "m1", contextWindow: 2_048, maxTokens: 512 }],
  });
  runtime.registerNativeProvider(faux.provider);

  const fixedPrefix = "FIXED_SYSTEM_PREFIX_DO_NOT_COMPACT\n\n只读技能目录：skill-alpha";
  const manager = SessionManager.create(root, root);
  const session = await makeSession({
    cwd: root, agentDir: root, modelRoute: "compact/m1", modelRuntime: runtime,
    sessionManager: manager, systemPrompt: fixedPrefix, tools: [],
    compaction: { enabled: true, reserveTokens: 1_024, keepRecentTokens: 80 },
  });
  t.after(() => session.dispose());

  let initialSystemPrompt = "";
  let postCompactionSystemPrompt = "";
  let summarizationCalls = 0;
  let summarizationSawSystemPrefix = false;
  const respond = (label: string) => (context: TranscriptContext) => {
    const sys = getCurrentSystemPrompt(context.messages);
    if (sys.includes("context summarization assistant")) {
      summarizationCalls += 1;
      if (lastUserText(context).includes("FIXED_SYSTEM_PREFIX_DO_NOT_COMPACT")) {
        summarizationSawSystemPrefix = true;
      }
      return fauxAssistantMessage("compacted conversation summary");
    }
    if (!initialSystemPrompt) initialSystemPrompt = sys;
    if (summarizationCalls > 0) postCompactionSystemPrompt = sys;
    return fauxAssistantMessage(label);
  };
  faux.setResponses([
    respond("older reply"),
    respond("recent reply " + "padding ".repeat(420)),
    respond("third reply"),
    respond("fourth reply"),
    respond("fifth reply"),
  ]);

  await session.prompt("first turn " + "word ".repeat(160));
  await session.prompt("second turn " + "word ".repeat(160));
  await session.prompt("third turn");
  await session.prompt("fourth turn");

  assert.ok(summarizationCalls >= 1);
  assert.equal(summarizationSawSystemPrefix, false);
  assert.ok(manager.getEntries().some(entry => entry.type === "compaction" &&
    entry.summary.includes("compacted conversation summary")));
  assert.ok(postCompactionSystemPrompt.startsWith(fixedPrefix));
  assert.equal(postCompactionSystemPrompt, initialSystemPrompt);
});

test("NodeSession places skillIndex in systemPrompt once, omits it on unchanged turns, and updates on change", async t => {
  const dir = await temp(t);
  const skillsDir = join(dir, "skills");
  await mkdir(join(skillsDir, "alpha-skill"), { recursive: true });
  await writeFile(join(skillsDir, "alpha-skill", "SKILL.md"),
    "---\nname: alpha-skill\ndescription: Inspect alpha service status\n---\nInstructions\n");

  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const faux = fauxProvider({
    provider: "test",
    models: [{ id: "m1", contextWindow: 1_048_576, maxTokens: 4096 }],
  });
  runtime.registerNativeProvider(faux.provider);

  const seenSystemPrompts: string[] = [];
  const seenUserPrompts: string[] = [];
  faux.setResponses([
    context => {
      seenSystemPrompts.push(getCurrentSystemPrompt(context.messages));
      seenUserPrompts.push(lastUserText(context));
      return fauxAssistantMessage("turn 1 done");
    },
    context => {
      seenSystemPrompts.push(getCurrentSystemPrompt(context.messages));
      seenUserPrompts.push(lastUserText(context));
      return fauxAssistantMessage("turn 2 done");
    },
    context => {
      seenSystemPrompts.push(getCurrentSystemPrompt(context.messages));
      seenUserPrompts.push(lastUserText(context));
      return fauxAssistantMessage("turn 3 done");
    },
    context => {
      seenSystemPrompts.push(getCurrentSystemPrompt(context.messages));
      seenUserPrompts.push(lastUserText(context));
      return fauxAssistantMessage("turn 4 done");
    },
  ]);

  const core = createServer((_req, res) => {
    res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ ok: true }));
  });
  const coreEndpoint = await listening(core);
  t.after(() => { core.close(); core.closeAllConnections(); });

  const auth = randomBytes(24).toString("base64url");
  const host = createHost({
    dataDir: dir, agentDir: dir, skillsDir, runtime, commands: {}, auth,
  });
  const endpoint = await listening(host.server);
  t.after(async () => {
    await host.stop();
    await new Promise<void>(resolve => {
      host.server.close(() => resolve());
      host.server.closeAllConnections();
    });
  });

  const rpc = async (path: string, body?: unknown, expectedStatus = 200) => {
    const response = await fetch(endpoint + path, {
      method: body ? "POST" : "GET",
      headers: { authorization: "Bearer " + auth, "content-type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
    assert.equal(response.status, expectedStatus);
    return response.json() as Promise<Record<string, unknown>>;
  };

  const ref = "pi_" + "e".repeat(32);
  const spec: NodeSpec = {
    ref, node_id: "nd_director", node_kind: "director", model: "test/m1",
    core_endpoint: coreEndpoint,
    bootstrap: { instructions: "Director instructions." },
    tools: TOOLS_BY_KIND.director.map(name => ({
      name, description: name, parameters: { type: "object", properties: {}, additionalProperties: false },
    })),
  };
  await rpc("/v1/sessions", { ...spec, mode: "node", node_token: "node_secret_token_123" });

  // Before any turn, Pi SDK session has not been initialized yet so context_usage is omitted.
  const initialStatus = await rpc(`/v1/sessions/${ref}/status`);
  assert.equal(initialStatus.status, "idle");
  assert.equal(initialStatus.context_usage, undefined);

  const runDelivery = async (id: string, note: string) => {
    await rpc(`/v1/sessions/${ref}/deliveries`, {
      delivery: { id, node_id: "nd_director", note },
    }, 202);
    for (let i = 0; i < 200; i += 1) {
      const d = await rpc(`/v1/sessions/${ref}/deliveries/${id}`);
      if (d.status === "finished") return;
      await delay(20);
    }
    assert.fail(`Delivery ${id} did not finish`);
  };

  // Turn 1: skillIndex in systemPrompt once, NOT in user message.
  await runDelivery("dlv_1", "first message");
  // Turn 2: unchanged skillIndex, NOT in user message.
  await runDelivery("dlv_2", "second message");

  // Add a new skill at runtime so skillIndex changes.
  await mkdir(join(skillsDir, "beta-skill"), { recursive: true });
  await writeFile(join(skillsDir, "beta-skill", "SKILL.md"),
    "---\nname: beta-skill\ndescription: Inspect beta service status\n---\nInstructions\n");

  // Turn 3: skillIndex changed -> injected once with update notice.
  await runDelivery("dlv_3", "third message");
  // Turn 4: unchanged updated skillIndex -> 0 bytes repeated.
  await runDelivery("dlv_4", "fourth message");

  assert.equal(seenSystemPrompts.length, 4);
  assert.equal(seenUserPrompts.length, 4);

  // System prompt contains skillIndex exactly once (initial snapshot).
  assert.ok(seenSystemPrompts[0].includes("只读技能目录"));
  assert.ok(seenSystemPrompts[0].includes("alpha-skill"));
  assert.equal(seenSystemPrompts[0].split("只读技能目录").length, 2);

  // Turns 1 & 2 user prompts have 0 copies of skillIndex.
  assert.ok(!seenUserPrompts[0].includes("只读技能目录"));
  assert.ok(seenUserPrompts[0].startsWith("当前派送：\n"));
  assert.ok(!seenUserPrompts[1].includes("只读技能目录"));
  assert.ok(seenUserPrompts[1].startsWith("当前派送：\n"));

  // Turn 3 user prompt carries the runtime skillIndex update once.
  assert.ok(seenUserPrompts[2].includes("[技能目录已更新"));
  assert.ok(seenUserPrompts[2].includes("beta-skill"));

  // Turn 4 user prompt returns to 0 repetition.
  assert.ok(!seenUserPrompts[3].includes("只读技能目录"));
  assert.ok(!seenUserPrompts[3].includes("beta-skill"));
  assert.ok(seenUserPrompts[3].startsWith("当前派送：\n"));

  // Status endpoint exposes Pi SDK context_usage with { used, size, ratio }.
  const status = await rpc(`/v1/sessions/${ref}/status`);
  assert.equal(status.status, "idle");
  const usage = status.context_usage as { used: number; size: number; ratio: number };
  assert.ok(usage && typeof usage === "object");
  assert.equal(usage.size, 1_048_576);
  assert.ok(Number.isFinite(usage.used) && usage.used > 0);
  assert.equal(usage.ratio, usage.used / usage.size);
  assert.ok(usage.ratio > 0 && usage.ratio < 1);
});

test("NodeSession contextUsage fallback reads latest valid assistant usage when getContextUsage is unavailable", async t => {
  const dir = await temp(t);
  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const spec: NodeSpec = {
    ref: "pi_" + "f".repeat(32),
    node_id: "nd_fallback_usage",
    node_kind: "chat",
    model: "test/m1",
    core_endpoint: "http://127.0.0.1:1",
    bootstrap: { instructions: "test" },
    tools: [],
  };
  const node = new NodeSession(spec, dir, dir, runtime);
  t.after(() => node.stop());

  assert.equal(node.contextUsage, undefined);

  // Inject a minimal session object without getContextUsage to verify fallback calculation.
  (node as unknown as { session: unknown }).session = {
    model: { contextWindow: 1_048_576 },
    dispose() {},
    messages: [
      {
        role: "assistant",
        stopReason: "stop",
        usage: { input: 200_000, output: 10_000, cacheRead: 100_000, cacheWrite: 0, totalTokens: 310_000 },
      },
      {
        role: "assistant",
        stopReason: "error",
        usage: { input: 999_999, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 999_999 },
      },
    ],
  };

  assert.deepEqual(node.contextUsage, {
    used: 310_000,
    size: 1_048_576,
    ratio: 310_000 / 1_048_576,
  });
});

test("ACP session also places skillIndex in systemPrompt once without repeating per turn", async t => {
  const dir = await temp(t);
  const skillsDir = join(dir, "skills");
  await mkdir(join(skillsDir, "acp-skill"), { recursive: true });
  await writeFile(join(skillsDir, "acp-skill", "SKILL.md"),
    "---\nname: acp-skill\ndescription: ACP visible skill\n---\nInstructions\n");

  const promptsLog = join(dir, "acp-prompts.jsonl");
  const systemPromptFile = join(dir, "acp-system.txt");
  const fakeAgy = join(dir, "fake-agy.mjs");
  await writeFile(fakeAgy, `#!${process.execPath}
import { createInterface } from "node:readline";
import { appendFileSync, writeFileSync } from "node:fs";
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", line => {
  if (!line.trim()) return;
  const req = JSON.parse(line);
  if (req.method === "initialize") {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: req.id, result: { protocolVersion: 1 } }) + "\\n");
  } else if (req.method === "session/new") {
    writeFileSync(${JSON.stringify(systemPromptFile)}, req.params._meta.antigravity.systemPrompt.append);
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: req.id, result: { sessionId: "acp-skill-1" } }) + "\\n");
  } else if (req.method === "session/set_model") {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: req.id, result: {} }) + "\\n");
  } else if (req.method === "session/prompt") {
    appendFileSync(${JSON.stringify(promptsLog)}, JSON.stringify(req.params.prompt[0].text) + "\\n");
    process.stdout.write(JSON.stringify({
      jsonrpc: "2.0", method: "session/update",
      params: { sessionId: "acp-skill-1", update: { sessionUpdate: "agent_message_chunk", content: { type: "text", text: "ok" } } },
    }) + "\\n");
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: req.id, result: { stopReason: "end_turn" } }) + "\\n");
  }
});
`);
  await chmod(fakeAgy, 0o700);

  const core = createServer((_req, res) => {
    res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ ok: true }));
  });
  const coreEndpoint = await listening(core);
  t.after(() => { core.close(); core.closeAllConnections(); });

  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const auth = randomBytes(24).toString("base64url");
  const nodeSecret = randomBytes(24).toString("base64url");
  const host = createHost({
    dataDir: dir, agentDir: dir, skillsDir, runtime, commands: {}, auth,
    hostEndpoint: { port: Number(new URL(coreEndpoint).port), authToken: nodeSecret },
    agyBinary: fakeAgy,
  });
  const endpoint = await listening(host.server);
  t.after(async () => {
    await host.stop();
    await new Promise<void>(resolve => {
      host.server.close(() => resolve());
      host.server.closeAllConnections();
    });
  });

  const rpc = async (path: string, body?: unknown, status = 200) => {
    const response = await fetch(endpoint + path, {
      method: body ? "POST" : "GET",
      headers: { authorization: "Bearer " + auth, "content-type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
    assert.equal(response.status, status);
    return response.json() as Promise<Record<string, unknown>>;
  };

  const ref = "pi_" + "9".repeat(32);
  await rpc("/v1/sessions", {
    mode: "node", node_token: nodeSecret, ref, node_id: "nd_acp_skill", node_kind: "chat",
    model: "agy-acp/gemini-4-hydrogen-medium", core_endpoint: coreEndpoint, max_steps: 5,
    bootstrap: { instructions: "ACP instructions." },
    tools: TOOLS_BY_KIND.chat.map(name => ({
      name, description: name, parameters: { type: "object", properties: {}, additionalProperties: false },
    })),
  });

  for (const id of ["dlv_a1", "dlv_a2"]) {
    await rpc(`/v1/sessions/${ref}/deliveries`, { delivery: { id, node_id: "nd_acp_skill" } }, 202);
    for (let i = 0; i < 100; i += 1) {
      const d = await rpc(`/v1/sessions/${ref}/deliveries/${id}`);
      if (d.status === "finished") break;
      await delay(25);
    }
  }

  const { readFile } = await import("node:fs/promises");
  const systemPrompt = await readFile(systemPromptFile, "utf8");
  assert.ok(systemPrompt.includes("只读技能目录"));
  assert.ok(systemPrompt.includes("acp-skill"));

  const prompts = (await readFile(promptsLog, "utf8")).trim().split("\n").map(line => JSON.parse(line) as string);
  assert.equal(prompts.length, 2);
  assert.ok(!prompts[0].includes("只读技能目录"));
  assert.ok(!prompts[1].includes("只读技能目录"));
});
