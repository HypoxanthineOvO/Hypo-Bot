import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { once } from "node:events";
import { createServer } from "node:http";
import { open, truncate, type FileHandle, mkdtemp, mkdir, readFile, readdir, rm, writeFile, appendFile, symlink, chmod } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { createInterface } from "node:readline";
import { setTimeout as delay } from "node:timers/promises";
import { test } from "node:test";
import type { TestContext } from "node:test";
import { fileURLToPath } from "node:url";
import {
  fauxAssistantMessage, fauxProvider, fauxText, fauxToolCall, getCurrentSystemPrompt, getCurrentTools, InMemoryCredentialStore,
} from "@earendil-works/pi-ai";
import type { FauxResponseFactory } from "@earendil-works/pi-ai";
import { ModelRuntime, SessionManager } from "@earendil-works/pi-coding-agent";
import { createHost } from "../src/http.ts";
import { TOOLS_BY_KIND, modelName } from "../src/core-tools.ts";
import { makeSession } from "../src/sdk.ts";
import { workerSkills, workerTools } from "../src/worker-tools.ts";
import { runWorker } from "../src/workers.ts";
import type { WorkerEvent } from "../src/workers.ts";
import { readPrivate } from "../src/files.ts";
import { NodeSession, type NodeSpec } from "../src/nodes.ts";

async function temp(t: TestContext) {
  const root = await mkdtemp(join(tmpdir(), "pihost-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  return root;
}

async function listening(server: ReturnType<typeof createServer>) {
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert(address && typeof address !== "string");
  return `http://127.0.0.1:${address.port}`;
}

async function until<T>(fn: () => Promise<T | false>) {
  for (let n = 0; n < 300; n++) {
    const result = await fn();
    if (result) return result;
    await delay(20);
  }
  assert.fail("Expected sidecar state was not reached");
}

async function models(contextWindow = 32_000, reasoning = false) {
  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const faux = fauxProvider({ provider: "test", models: ["model", "updated"].map(id => (
    { id, contextWindow, maxTokens: 2048, reasoning }
  )) });
  runtime.registerNativeProvider(faux.provider);
  return { runtime, faux };
}

type CoreFixtureCall = { name: string; arguments: { id?: string }; tool_call_id: string; dlv_id: string };
type CoreFixtureReply = { output: unknown; status?: number };
type HostFixtureOptions = {
  coreReply?: (call: CoreFixtureCall) => CoreFixtureReply | Promise<CoreFixtureReply>;
  hostOptions?: Pick<Parameters<typeof createHost>[0], "agyBinary" | "hostEndpoint" | "fallbackModel">;
  reasoning?: boolean;
};

async function fixture(t: TestContext, {
  coreReply = () => ({ output: { ok: true } }), hostOptions, reasoning = false,
}: HostFixtureOptions = {}) {
  const dataDir = await temp(t);
  const calls: CoreFixtureCall[] = [];
  const nodeSecret = randomBytes(32).toString("base64url");
  const core = createServer(async (req, res) => {
    assert.equal(req.url, "/v1/tools/call");
    assert.ok(req.headers.authorization === "Bearer " + nodeSecret);
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const call: CoreFixtureCall = JSON.parse(raw);
    calls.push(call);
    const { output, status = 200 } = await coreReply(call);
    res.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(output));
  });
  const coreEndpoint = await listening(core);
  t.after(() => { core.close(); core.closeAllConnections(); });
  const { runtime, faux } = await models(32_000, reasoning);
  const auth = randomBytes(32).toString("base64url");
  let host: ReturnType<typeof createHost> | undefined;
  let endpoint = "";
  const start = async () => {
    host = createHost({ dataDir, agentDir: dataDir, skillsDir: join(dataDir, "skills"), runtime, commands: {}, auth,
      ...hostOptions });
    endpoint = await listening(host.server);
  };
  const stop = async () => {
    if (!host) return;
    await host.stop();
    await new Promise<void>((resolve) => {
      host!.server.close(() => resolve());
      host!.server.closeAllConnections();
    });
    host = undefined;
  };
  t.after(stop);
  await start();

  async function rpc(path: string, body?: unknown, status = 200) {
    const headers = { authorization: "Bearer " + auth, "content-type": "application/json" };
    const response = await fetch(endpoint + path, { method: body ? "POST" : "GET", headers,
      body: body ? JSON.stringify(body) : undefined });
    assert.equal(response.status, status);
    if (response.headers.get("content-type") === "application/x-ndjson") {
      return (await response.text()).trim().split("\n").map(line => JSON.parse(line));
    }
    return response.json();
  }
  const node: NodeSpec = {
    ref: "pi_" + "b".repeat(32), node_id: "nd_chat", node_kind: "chat", model: "test/model",
    bootstrap: { instructions: "Do the requested task." }, core_endpoint: coreEndpoint, max_steps: 10,
    tools: TOOLS_BY_KIND.director.map(name => ({ name, description: name, parameters: {
      type: "object", properties: {}, additionalProperties: false,
    } })),
  };
  const ensure = async (spec = node, status = 200) => {
    await rpc("/v1/sessions", { ...spec, mode: "node", node_token: nodeSecret }, status);
    return "/v1/sessions/" + spec.ref;
  };
  const submit = (path: string, id: string) =>
    rpc(path + "/deliveries", { delivery: { id, node_id: node.node_id } }, 202);
  const finished = (path: string, id: string) =>
    until(async () => (await rpc(path + "/deliveries/" + id)).status === "finished");
  return { node, dataDir, ensure, submit, finished, rpc, calls, faux, stop, start };
}

const PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a2V8AAAAASUVORK5CYII=";
const imageReadOutput = { item: { id: "fil_fixture", data: { name: "screenshot.png", width: 1, height: 1,
  image: { data: PNG_BASE64, mime_type: "image/png" } } } };

test("native director restores its baseline thinking level after a low voice delivery", async t => {
  const f = await fixture(t, { reasoning: true });
  const levels: unknown[] = [];
  const reply: FauxResponseFactory = (_context, options) => {
    levels.push(options?.reasoning);
    return fauxAssistantMessage("reply");
  };
  f.faux.setResponses([reply, reply]);
  const path = await f.ensure({ ...f.node, node_kind: "director" });
  await f.rpc(path + "/deliveries", {
    delivery: { id: "dlv_voice_low", node_id: f.node.node_id },
    thinking_level: "low",
  }, 202);
  await f.finished(path, "dlv_voice_low");
  await f.submit(path, "dlv_next_text");
  await f.finished(path, "dlv_next_text");
  assert.deepEqual(levels, ["low", "medium"]);
});

test("native node includes instructions once while preserving bootstrap metadata and session reuse", async t => {
  const f = await fixture(t);
  const guide = "Check the source before reporting.";
  const metadata = { node: { id: f.node.node_id, places: ["test-place"] }, tools: ["archive.read"] };
  const bootstrap = { instructions: "Do the requested task.\n" + guide, guides: [guide], ...metadata };
  const spec = { ...f.node, bootstrap, bootstrap_fingerprint: "a".repeat(64) };
  let prompt = "";
  f.faux.setResponses([context => {
    prompt = getCurrentSystemPrompt(context.messages);
    return fauxAssistantMessage("Done");
  }]);
  const path = await f.ensure(spec);
  await f.submit(path, "dlv_bootstrap");
  await f.finished(path, "dlv_bootstrap");

  assert.equal(prompt.split(guide).length, 2);
  assert.ok(prompt.includes(bootstrap.instructions));
  assert.ok(prompt.includes("\n\n" + JSON.stringify(metadata)));
  const saved = JSON.parse(await readFile(join(f.dataDir, "nodes", spec.ref, "session.json"), "utf8"));
  assert.deepEqual(saved.bootstrap, bootstrap);
  assert.equal(saved.bootstrap_fingerprint, spec.bootstrap_fingerprint);
  await f.ensure(spec);
  await f.ensure({ ...spec, bootstrap_fingerprint: "b".repeat(64) }, 409);
});

test("Pi node receives archive.read images as native blocks without base64 in text", async t => {
  const f = await fixture(t, { coreReply: () => ({ output: imageReadOutput }) });
  f.faux.setResponses([
    fauxAssistantMessage([fauxToolCall("archive__read", {})]),
    context => {
      const result = context.messages.find(message => message.role === "toolResult");
      assert.ok(result && !result.isError);
      const [text, image] = result.content;
      assert.deepEqual(image, { type: "image", data: PNG_BASE64, mimeType: "image/png" });
      assert.ok(text.type === "text" && !text.text.includes(PNG_BASE64));
      assert.deepEqual(JSON.parse(text.text).item.data.image,
        { mime_type: "image/png", attached_as_image_block: true });
      return fauxAssistantMessage("Image received");
    },
  ]);
  const path = await f.ensure();
  await f.submit(path, "dlv_image");
  await f.finished(path, "dlv_image");
  const { events } = await f.rpc(path + "/events?after_seq=0");
  assert.ok(events.some((event: { data: { text?: string } }) => event.data.text === "Image received"));
  assert.equal(f.calls[0].name, "archive.read");
});

test("Pi Host tool bridge preserves Core status, code and message and grades callback deadlines", async t => {
  const error = { code: "rate_limited", message: "Core requests are throttled", retryable: true };
  const f = await fixture(t, { coreReply: () => ({ output: error, status: 429 }) });
  const path = await f.ensure();
  const timeout = AbortSignal.timeout;
  const observed: number[] = [];
  t.mock.method(AbortSignal, "timeout", (ms: number) => {
    if (ms === 30_000 || ms === 120_000) observed.push(ms);
    return timeout(ms);
  });
  let bridgeCalls: Promise<unknown[]> | undefined;
  f.faux.setResponses([async () => {
    bridgeCalls = Promise.all(["archive.read", "outbox.send"].map(name =>
      f.rpc(path + "/tool-call", { name, tool_call_id: name }, 429)));
    await bridgeCalls;
    return fauxAssistantMessage("Tool calls completed");
  }]);
  await f.submit(path, "dlv_callback_error");
  await f.finished(path, "dlv_callback_error");
  assert.deepEqual(await bridgeCalls, Array(2).fill({ code: error.code, error: error.message }));
  assert.deepEqual(observed, [30_000, 120_000]);
});

test("MCP bridge lets writes outlast read deadlines and reports HTTP errors as tool errors", { timeout: 10_000 }, async t => {
  const server = createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const { name } = JSON.parse(raw);
    if (name === "task.open") {
      res.writeHead(429).end(JSON.stringify({ error: "fixture limited", code: "rate_limited" }));
      return;
    }
    await delay(700);
    res.end(JSON.stringify({ result: { name } }));
  });
  const endpoint = await listening(server);
  t.after(() => { server.close(); server.closeAllConnections(); });

  const script = fileURLToPath(new URL("../src/core-mcp-bridge.ts", import.meta.url));
  const bridge = spawn(process.execPath, [script], { env: {
    HYPO_BRIDGE_HOST_PORT: new URL(endpoint).port, HYPO_BRIDGE_SESSION_REF: "test-session",
    HYPO_BRIDGE_READ_TIMEOUT_MS: "200",
  } });
  t.after(() => { bridge.kill(); });
  const closed = once(bridge, "close");
  const lines = createInterface({ input: bridge.stdout, crlfDelay: Infinity });
  const calls = ["archive__read", "memory__search", "outbox__send", "task__open"].map((name, id) =>
    JSON.stringify({ jsonrpc: "2.0", id, method: "tools/call", params: { name, arguments: {} } }));
  bridge.stdin.end(calls.join("\n") + "\n");
  const responses = new Map<number, { isError?: boolean; content: { type: string; text: string }[] }>();
  for await (const line of lines) {
    const { id, result } = JSON.parse(line);
    responses.set(id, result);
  }
  assert.deepEqual(await closed, [0, null]);
  assert.equal(responses.size, calls.length);
  for (const id of [0, 1]) {
    assert.equal(responses.get(id)?.isError, true);
    assert.match(responses.get(id)!.content[0].text, /Core tool bridge timed out/);
  }
  assert.deepEqual(responses.get(2), { content: [{ type: "text", text: '{"name":"outbox.send"}' }] });
  const limited = responses.get(3)!;
  assert.equal(limited.isError, true);
  assert.equal(limited.content[0].type, "text");
  assert.deepEqual(JSON.parse(limited.content[0].text), { status: 429, code: "rate_limited", error: "fixture limited" });
});

test("new model and guide are used with a new bootstrap fingerprint across restarts", async t => {
  const f = await fixture(t);
  const original = { ...f.node, bootstrap_fingerprint: "1".repeat(64) };
  const oldPath = await f.ensure(original);
  await f.ensure(original);
  const updated = { ...original, model: "test/updated", bootstrap: { instructions: "Use the updated guide." },
    bootstrap_fingerprint: "2".repeat(64) };
  await f.ensure(updated, 409);
  await f.rpc(oldPath + "/retire", {});
  updated.ref = "pi_" + "c".repeat(32);
  const path = await f.ensure(updated);
  await f.stop();
  await f.start();
  await f.ensure(updated);
  const saved = JSON.parse(await readFile(join(f.dataDir, "nodes", updated.ref, "session.json"), "utf8"));
  assert.equal(saved.bootstrap_fingerprint, updated.bootstrap_fingerprint);
  assert.equal(saved.model, updated.model);
  f.faux.setResponses([(context, _options, _state, model) => {
    assert.match(JSON.stringify(context.messages.filter(message => message.role === "system")), /Use the updated guide/);
    assert.equal(model.id, "updated");
    return fauxAssistantMessage("Guide applied");
  }]);
  await f.submit(path, "dlv_updated");
  await f.finished(path, "dlv_updated");
  const { events } = await f.rpc(path + "/events?after_seq=0");
  assert.ok(events.some((event: { data: { text?: string } }) => event.data.text === "Guide applied"));
});

test("node tools are scoped and relayed once, deliveries are serialized, and restart restores transcript and cursor", async t => {
  const f = await fixture(t);
  let allowFirst: () => void;
  const hold = new Promise<void>(resolve => { allowFirst = resolve; });
  f.faux.setResponses([
    async context => {
      const names = getCurrentTools(context.messages).map(tool => tool.name);
      assert.deepEqual(new Set(names), new Set(TOOLS_BY_KIND.chat.map(modelName)));
      await hold;
      return fauxAssistantMessage([
        fauxToolCall("bash", { command: "printf disabled" }),
        fauxToolCall("worker__spawn", {}),
        fauxToolCall("archive__search", {}, { id: "call-archive" }),
      ]);
    },
    fauxAssistantMessage("first completed"),
    context => {
      assert.ok(JSON.stringify(context.messages).includes("first completed"));
      return fauxAssistantMessage("second completed");
    },
  ]);
  const path = await f.ensure();
  await Promise.all([f.submit(path, "first"), f.submit(path, "first"), f.submit(path, "second")]);
  assert.equal((await f.rpc(path + "/status")).status, "busy");
  assert.equal((await f.rpc(path + "/deliveries/second")).status, "running");
  allowFirst!();
  await f.finished(path, "second");
  assert.equal(f.faux.state.callCount, 3);
  assert.deepEqual(f.calls, [{ name: "archive.search", tool_call_id: "call-archive", dlv_id: "first", arguments: {} }]);
  const { events } = await f.rpc(path + "/events?after_seq=0");
  assert.deepEqual(events.map((event: { dlv_id: string; type: string }) => [event.dlv_id, event.type]), [
    ["first", "tool_call"], ["first", "assistant_text"], ["first", "turn_end"],
    ["second", "assistant_text"], ["second", "turn_end"],
  ]);

  await f.stop();
  await appendFile(join(f.dataDir, "nodes", f.node.ref, "events.jsonl"), '{"partial":');
  await f.start();
  assert.deepEqual((await f.rpc(path + "/events?after_seq=2")).events, events.slice(2));
  await f.submit(path, "first");
  f.faux.setResponses([context => {
    assert.ok(JSON.stringify(context.messages).includes("second completed"));
    return fauxAssistantMessage("third completed");
  }]);
  await f.submit(path, "third");
  await f.finished(path, "third");
  assert.equal(f.faux.state.callCount, 4);
  const newOutput = (await f.rpc(path + "/events?after_seq=5")).events;
  assert.deepEqual(newOutput.map((event: { seq: number }) => event.seq), [6, 7]);
});

test("cancel reaches the SDK signal and retirement fences and survives restart", async t => {
  const f = await fixture(t);
  let aborted = 0;
  const blocking: FauxResponseFactory = async (_context, options) => {
    try { await delay(10_000, undefined, { signal: options?.signal }); }
    catch { if (options?.signal?.aborted) aborted++; }
    return fauxAssistantMessage("stopped");
  };
  f.faux.setResponses([blocking, blocking]);
  const path = await f.ensure();
  await f.submit(path, "active");
  await until(async () => f.faux.state.callCount === 1);
  assert.equal((await f.rpc(path + "/cancel", { dlv_id: "active" })).status, "cancelled");
  assert.equal(aborted, 1);
  const { events } = await f.rpc(path + "/events");
  assert.equal(events.at(-1).type, "error");
  assert.equal(events.at(-1).data.reason, "cancelled");
  await f.submit(path, "retire-turn");
  await until(async () => f.faux.state.callCount === 2);
  assert.equal((await f.rpc(path + "/retire", {})).retired, true);
  assert.equal(aborted, 2);
  await f.rpc(path + "/status", undefined, 404);
  await f.stop();
  await f.start();
  await f.rpc(path + "/status", undefined, 404);
});

test("step limit stops a delivery before its next tool or inference", async t => {
  const f = await fixture(t);
  f.node.max_steps = 1;
  f.faux.setResponses([
    fauxAssistantMessage(fauxToolCall("archive__search", {})),
    fauxAssistantMessage(fauxToolCall("archive__search", {})),
  ]);
  const path = await f.ensure();
  await f.submit(path, "limited");
  await f.finished(path, "limited");
  const { events } = await f.rpc(path + "/events");
  assert.equal(events.at(-1).data.reason, "step_limit");
  assert.equal(f.calls.length, 1);
  assert.equal(f.faux.state.callCount, 1);
});

test("node accepts an omitted or null step limit and a catalog of 64 tools", async t => {
  const f = await fixture(t);
  delete f.node.max_steps;
  const extraTools = Array.from({ length: 65 - f.node.tools.length }, (_, i) => ({
    name: `extra.${i}`, description: "Fixture tool", parameters: { type: "object" as const },
  }));
  const tools = [...f.node.tools, ...extraTools];
  await f.ensure({ ...f.node, tools }, 400);
  f.node.tools = tools.slice(0, 64);
  await f.ensure({ ...f.node, max_steps: 10001 }, 400);
  const path = await f.ensure();
  await f.ensure({ ...f.node, max_steps: null });
  await f.ensure({ ...f.node, max_steps: 10000 }, 409);
  f.faux.setResponses([
    ...Array.from({ length: 18 }, () => fauxAssistantMessage(fauxToolCall("archive__search", {}))),
    fauxAssistantMessage("done"),
  ]);
  await f.submit(path, "unlimited");
  await f.finished(path, "unlimited");
  const { events } = await f.rpc(path + "/events");
  assert.equal(events.at(-1).type, "turn_end");
  assert.equal(f.calls.length, 18);
});

test("restart marks an interrupted turn terminal and runs the remaining admitted delivery", async t => {
  const f = await fixture(t);
  const path = await f.ensure();
  await f.stop();
  const accepted = (id: string) => ({ type: "accepted", delivery: { id, node_id: f.node.node_id } });
  const log = [accepted("interrupted"), { type: "started", dlv_id: "interrupted" }, accepted("pending")];
  await appendFile(join(f.dataDir, "nodes", f.node.ref, "events.jsonl"), log.map(entry => JSON.stringify(entry)).join("\n") + "\n");
  f.faux.setResponses([fauxAssistantMessage("recovered pending delivery")]);
  await f.start();
  await f.finished(path, "pending");
  const { events } = await f.rpc(path + "/events");
  assert.equal(events[0].dlv_id, "interrupted");
  assert.equal(events[0].data.reason, "interrupted");
  assert.equal(events.at(-1).dlv_id, "pending");
  assert.equal(f.faux.state.callCount, 1);
});

test("restart permits a fresh attempt for the owner's interrupted WeChat reply", async t => {
  const f = await fixture(t);
  const path = await f.ensure();
  await f.stop();
  const reply = {
    id: "wechat-reply", node_id: f.node.node_id, expect: "reply",
    reply_place: "wechat:owner", tags: { from_owner: true }, attempts: 1,
  };
  const journal = join(f.dataDir, "nodes", f.node.ref, "events.jsonl");
  const records = [{ type: "accepted", delivery: reply }, { type: "started", dlv_id: reply.id }];
  await appendFile(journal, records.map(record => JSON.stringify(record) + "\n").join(""));
  await f.start();

  const deliveryPath = path + "/deliveries";
  assert.equal((await f.rpc(deliveryPath + "/" + reply.id)).status, "interrupted");
  await f.rpc(deliveryPath, { delivery: reply }, 202);
  assert.equal((await f.rpc(deliveryPath + "/" + reply.id)).status, "interrupted");

  f.faux.setResponses([
    fauxAssistantMessage(fauxToolCall("outbox__send", {})),
    fauxAssistantMessage("done"),
  ]);
  await f.rpc(deliveryPath, { delivery: { ...reply, attempts: 2 } }, 202);
  await f.finished(path, reply.id);
  const { events } = await f.rpc(path + "/events");
  assert.equal(events[0].data.reason, "interrupted");
  assert.equal(events.at(-1).type, "turn_end");
  assert.equal(events.at(-1).dlv_id, reply.id);
  assert.equal(f.calls.filter(c => c.name === "outbox.send").length, 1);
  assert.equal(f.faux.state.callCount, 2);
});

test("restart retries interrupted pre-tool addressed group IM reply but skips chime-in and post-tool turns", async t => {
  const f = await fixture(t);
  const path = await f.ensure();
  await f.stop();
  const groupMention = {
    id: "group-mention", node_id: f.node.node_id, expect: "reply",
    reply_place: "wechat:10000000004@chatroom", tags: { from_owner: false, to_assistant: true }, attempts: 1,
  };
  const chimeIn = {
    id: "chime-in", node_id: f.node.node_id, expect: "reply",
    reply_place: "wechat:10000000004@chatroom", tags: { from_owner: false, to_assistant: false }, attempts: 1,
  };
  const usedToolReply = {
    id: "post-tool-reply", node_id: f.node.node_id, expect: "reply",
    reply_place: "wechat:10000000004@chatroom", tags: { from_owner: false, to_assistant: true }, attempts: 1,
  };
  const journal = join(f.dataDir, "nodes", f.node.ref, "events.jsonl");
  const records = [
    { type: "accepted", delivery: groupMention },
    { type: "started", dlv_id: groupMention.id },
    { type: "accepted", delivery: chimeIn },
    { type: "started", dlv_id: chimeIn.id },
    { type: "accepted", delivery: usedToolReply },
    { type: "started", dlv_id: usedToolReply.id },
    {
      type: "event",
      event: { seq: 1, session_ref: f.node.ref, dlv_id: usedToolReply.id, type: "tool_call", data: { tool_call_id: "c1" } },
    },
  ];
  await appendFile(journal, records.map(record => JSON.stringify(record) + "\n").join(""));
  await f.start();

  const deliveryPath = path + "/deliveries";
  assert.equal((await f.rpc(deliveryPath + "/" + groupMention.id)).status, "interrupted");
  assert.equal((await f.rpc(deliveryPath + "/" + chimeIn.id)).status, "finished");
  assert.equal((await f.rpc(deliveryPath + "/" + usedToolReply.id)).status, "finished");

  f.faux.setResponses([
    fauxAssistantMessage(fauxToolCall("outbox__send", {})),
    fauxAssistantMessage("done"),
  ]);
  await f.rpc(deliveryPath, { delivery: { ...groupMention, attempts: 2 } }, 202);
  await f.finished(path, groupMention.id);
  const { events } = await f.rpc(path + "/events");
  assert.equal(events.at(-1).type, "turn_end");
  assert.equal(events.at(-1).dlv_id, groupMention.id);
  assert.equal(f.calls.filter(c => c.name === "outbox.send").length, 1);
  assert.equal(f.faux.state.callCount, 2);
});

test("restart retries interrupted read-only IM reply and task deliveries", async t => {
  const f = await fixture(t);
  const path = await f.ensure();
  await f.stop();
  const readOnlyReply = {
    id: "readonly-reply", node_id: f.node.node_id, expect: "reply",
    reply_place: "wechat:10000000004@chatroom", tags: { from_owner: false, to_assistant: true }, attempts: 1,
  };
  const readOnlyTask = {
    id: "readonly-task", node_id: f.node.node_id, expect: "task", attempts: 1,
  };
  const sideEffectTask = {
    id: "sideeffect-task", node_id: f.node.node_id, expect: "task", attempts: 1,
  };
  const journal = join(f.dataDir, "nodes", f.node.ref, "events.jsonl");
  const records = [
    { type: "accepted", delivery: readOnlyReply },
    { type: "started", dlv_id: readOnlyReply.id },
    {
      type: "event",
      event: {
        seq: 1, session_ref: f.node.ref, dlv_id: readOnlyReply.id, type: "tool_call",
        data: { name: "context.messages", tool_call_id: "ro1" },
      },
    },
    { type: "accepted", delivery: readOnlyTask },
    { type: "started", dlv_id: readOnlyTask.id },
    {
      type: "event",
      event: {
        seq: 2, session_ref: f.node.ref, dlv_id: readOnlyTask.id, type: "tool_call",
        data: { name: "context__notices", tool_call_id: "ro2" },
      },
    },
    { type: "accepted", delivery: sideEffectTask },
    { type: "started", dlv_id: sideEffectTask.id },
    {
      type: "event",
      event: {
        seq: 3, session_ref: f.node.ref, dlv_id: sideEffectTask.id, type: "tool_call",
        data: { name: "outbox.send", tool_call_id: "rw1" },
      },
    },
  ];
  await appendFile(journal, records.map(record => JSON.stringify(record) + "\n").join(""));
  await f.start();

  const deliveryPath = path + "/deliveries";
  assert.equal((await f.rpc(deliveryPath + "/" + readOnlyReply.id)).status, "interrupted");
  assert.equal((await f.rpc(deliveryPath + "/" + readOnlyTask.id)).status, "interrupted");
  assert.equal((await f.rpc(deliveryPath + "/" + sideEffectTask.id)).status, "finished");

  f.faux.setResponses([
    fauxAssistantMessage(fauxToolCall("outbox__send", {})),
    fauxAssistantMessage("done"),
    fauxAssistantMessage("recovered read-only task"),
  ]);
  await f.rpc(deliveryPath, { delivery: { ...readOnlyReply, attempts: 2 } }, 202);
  await f.finished(path, readOnlyReply.id);
  await f.rpc(deliveryPath, { delivery: { ...readOnlyTask, attempts: 2 } }, 202);
  await f.finished(path, readOnlyTask.id);
  const { events } = await f.rpc(path + "/events");
  assert.equal(events.at(-1).type, "turn_end");
  assert.equal(events.at(-1).dlv_id, readOnlyTask.id);
  assert.equal(f.faux.state.callCount, 3);
});

test("native compaction persists a summary when the configured threshold is crossed", async t => {
  const root = await temp(t);
  const { runtime, faux } = await models(2048);
  const manager = SessionManager.create(root, root);
  const session = await makeSession({
    cwd: root, agentDir: root, modelRoute: "test/model", modelRuntime: runtime, sessionManager: manager,
    systemPrompt: "Test compaction.", tools: [],
    compaction: { enabled: true, reserveTokens: 1024, keepRecentTokens: 80 },
  });
  t.after(() => session.dispose());
  const reply = fauxAssistantMessage("recent answer " + "context ".repeat(380));
  faux.setResponses([
    fauxAssistantMessage("older message"),
    reply,
    fauxAssistantMessage("durable compaction summary"),
    fauxAssistantMessage("continuing after compaction"),
  ]);
  await session.prompt("old request " + "word ".repeat(160));
  await session.prompt("second request " + "word ".repeat(160));
  await session.prompt("third request");
  assert.ok(manager.getEntries().some(entry => entry.type === "compaction" &&
    entry.summary.includes("durable compaction summary")));
});

test("worker loads skills dynamically and opens host bash while guarding destructive commands", async t => {
  const root = await temp(t);
  for (const name of ["humanities-ta", "tencent-docs", "x-browser"]) {
    await mkdir(join(root, name));
    await writeFile(join(root, name, "SKILL.md"), `---\nname: ${name}\ndescription: test skill\n---\nInstructions\n`);
  }
  const skills = workerSkills(root);
  assert.deepEqual(skills.map(skill => skill.name).sort(), ["humanities-ta", "tencent-docs", "x-browser"]);
  const workspace = join(root, "drafts");
  await mkdir(workspace);
  const readonly = workerTools("readonly", workspace, undefined, skills, {}, false);
  assert.match(readonly.usage, /非本人任务不可调用凭据工具/);
  assert.doesNotMatch(readonly.usage, /passbridge|hypo-vault/i);
  assert.deepEqual(readonly.tools.map(tool => tool.name), ["read", "bash"]);
  const writeable = workerTools("office_write", workspace, undefined, skills, {}, true);
  assert.deepEqual(writeable.tools.map(tool => tool.name), ["read", "bash", "edit", "write"]);
  await symlink(join(root, "x-browser"), join(workspace, "redirect"));
  const { runtime, faux } = await models();
  const session = await makeSession({
    cwd: workspace, agentDir: root, modelRoute: "test/model", modelRuntime: runtime,
    sessionManager: SessionManager.inMemory(workspace), systemPrompt: "worker test",
    tools: writeable.tools, skills,
  });
  t.after(() => session.dispose());
  faux.setResponses([
    fauxAssistantMessage([
      fauxToolCall("write", { path: "draft.txt", content: "host draft" }),
      fauxToolCall("write", { path: "redirect/SKILL.md", content: "invalid" }),
      fauxToolCall("write", { path: join(root, "workspace.txt"), content: "workspace edit" }),
      fauxToolCall("write", { path: join(root, "secrets.json"), content: "invalid" }),
      fauxToolCall("read", { path: join(root, "x-browser/SKILL.md") }),
      fauxToolCall("bash", { command: "cat draft.txt" }),
    ]),
    context => {
      const results = context.messages.filter(message => message.role === "toolResult");
      assert.deepEqual(results.map(message => message.isError), [false, true, false, true, false, false]);
      assert.ok(JSON.stringify(results.at(-1)).includes("host draft"));
      return fauxAssistantMessage("verified");
    },
  ]);
  await session.prompt("Work in the draft directory");
  assert.equal(session.getLastAssistantText(), "verified");
  assert.equal(await readFile(join(workspace, "draft.txt"), "utf8"), "host draft");
  assert.equal(await readFile(join(root, "workspace.txt"), "utf8"), "workspace edit");
});

test("office operations parse quoted JSON without a shell and destructive bash is blocked", async t => {
  const root = await temp(t);
  const { runtime, faux } = await models();
  const adapter = { argv: ["/usr/bin/printf", "%s"] as [string, string], description: "fixture", public: true };
  const { tools } = workerTools("readonly", root, undefined, [], {
    lookup: { ...adapter, effect: "read" }, change: { ...adapter, effect: "office_write" },
  }, false);
  const session = await makeSession({
    cwd: root, agentDir: root, modelRoute: "test/model", modelRuntime: runtime,
    sessionManager: SessionManager.inMemory(root), systemPrompt: "worker test", tools,
  });
  t.after(() => session.dispose());
  faux.setResponses([
    fauxAssistantMessage([
      fauxToolCall("bash", { command: `office lookup --args '{"cell":"课表!B2"}'` }),
      fauxToolCall("bash", { command: `office change '{"cell":"课表!B2"}'` }),
      fauxToolCall("bash", { command: "echo host-bash-ok" }),
      fauxToolCall("bash", { command: "rm -rf /" }),
    ]),
    context => {
      const results = context.messages.filter(message => message.role === "toolResult");
      assert.deepEqual(results.map(message => message.isError), [false, true, false, true]);
      assert.ok(JSON.stringify(results[0]).includes("课表!B2"));
      assert.ok(JSON.stringify(results[2]).includes("host-bash-ok"));
      return fauxAssistantMessage("verified");
    },
  ]);
  await session.prompt("Read the fixture");
  assert.equal(session.getLastAssistantText(), "verified");
});

test("worker Bash filters non-owner PassBridge and legacy Vault access", async t => {
  const f = await fixture(t);
  const env = {
    XDG_RUNTIME_DIR: f.dataDir,
    HYPO_VAULT_CONFIG: "fixture-config",
    HYPO_VAULT_STATE_DIR: "fixture-state",
  };
  const keys = [...Object.keys(env), "HYPO_VAULT_HARNESS"];
  const saved = Object.fromEntries(keys.map(key => [key, process.env[key]]));
  t.after(() => {
    for (const key of keys) {
      if (saved[key] === undefined) delete process.env[key];
      else process.env[key] = saved[key];
    }
  });
  Object.assign(process.env, env);
  delete process.env.HYPO_VAULT_HARNESS;

  const fixtureCommands = ["passbridge", "hypo-vault"].map(command => join(f.dataDir, command));
  await Promise.all(fixtureCommands.map(path =>
    writeFile(path, "#!/bin/sh\nprintf '%s\\n' \"$HYPO_VAULT_HARNESS\"\n", { mode: 0o700 })));
  const rpc = (owner_context: boolean) => f.rpc("/v1/workers/run", {
    mode: "readonly", model: "test/model", prompt: "check fixture", timeout_s: 5, owner_context,
  });
  const inspectEnv = `printf '%s|%s|%s|%s' "\${XDG_RUNTIME_DIR-unset}" "\${HYPO_VAULT_CONFIG-unset}" ` +
    `"\${HYPO_VAULT_STATE_DIR-unset}" "\${HYPO_VAULT_HARNESS-unset}"`;
  for (const owner of [false, true]) {
    let checked = false;
    f.faux.setResponses([
      fauxAssistantMessage([
        fauxToolCall("bash", { command: inspectEnv }),
        ...fixtureCommands.map(path => fauxToolCall("bash", { command: `"${path}" status` })),
      ]),
      context => {
        const results = context.messages.filter(message => message.role === "toolResult");
        assert.deepEqual(results.map(message => message.isError), [false, !owner, !owner]);
        assert.ok(JSON.stringify(results[0]).includes(owner
          ? `${f.dataDir}|fixture-config|fixture-state|hypo-agent-worker` : "unset|unset|unset|unset"));
        for (const result of results.slice(1)) {
          assert.ok(JSON.stringify(result).includes(owner
            ? "hypo-agent-worker" : "Vault access is disabled in non-owner context"));
        }
        checked = true;
        return fauxAssistantMessage("verified");
      },
    ]);
    const events = await rpc(owner);
    assert.equal(events.at(-1).text, "verified");
    assert.ok(checked);
  }
});

test("worker read uses PNG, JPEG, GIF and WebP magic bytes for native image content", async t => {
  const root = await temp(t);
  const { runtime, faux } = await models();
  const { tools } = workerTools("readonly", root, undefined, [], {}, false);
  const fixtures = [
    { name: "png.bin", mimeType: "image/png", bytes: Buffer.from(PNG_BASE64, "base64") },
    { name: "jpeg.bin", mimeType: "image/jpeg", bytes: Buffer.from("ffd8ffe00002ffd9", "hex") },
    { name: "gif.jpg", mimeType: "image/gif", bytes: Buffer.from("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7", "base64") },
    { name: "webp.bin", mimeType: "image/webp", bytes: Buffer.from("524946460400000057454250", "hex") },
  ];
  for (const { name, bytes } of fixtures) await writeFile(join(root, name), bytes);
  await writeFile(join(root, "plain.png"), "just text");
  const session = await makeSession({
    cwd: root, agentDir: root, modelRoute: "test/model", modelRuntime: runtime,
    sessionManager: SessionManager.inMemory(root), systemPrompt: "worker image test", tools,
  });
  t.after(() => session.dispose());
  faux.setResponses([
    fauxAssistantMessage([...fixtures.map(({ name }) => fauxToolCall("read", { path: name })),
      fauxToolCall("read", { path: "plain.png" })]),
    context => {
      const results = context.messages.filter(message => message.role === "toolResult");
      assert.equal(results.length, 5);
      assert.ok(results.every(result => !result.isError));
      fixtures.forEach(({ mimeType, bytes }, index) => {
        assert.deepEqual(results[index].content.find(block => block.type === "image"),
          { type: "image", mimeType, data: bytes.toString("base64") });
      });
      assert.deepEqual(results[4].content, [{ type: "text", text: "just text" }]);
      return fauxAssistantMessage("Images received");
    },
  ]);
  await session.prompt("Read the fixtures");
  assert.equal(session.getLastAssistantText(), "Images received");
});

test("worker writes environment templates but blocks real environment files", async t => {
  const dir = await temp(t);
  const worker = workerTools("office_write", dir, undefined, [], {}, true);
  assert.match(worker.usage, /passbridge env/);
  const write = worker.tools.find(tool => tool.name === "write")!;
  const save = (path: string) => write.execute("call", { path, content: "fixture" }, undefined, undefined,
    { sessionManager: SessionManager.inMemory(dir) } as never);
  for (const path of [".env.example", ".env.sample", ".env.template"]) {
    await save(path);
    assert.equal(await readFile(join(dir, path), "utf8"), "fixture");
  }
  for (const path of [".env", ".env.local", ".env.example.local", ".ssh/.env.sample"]) {
    await assert.rejects(save(path), /Cannot write sensitive credentials/);
  }
});

test("worker bash only schedules an explicit command timeout", async t => {
  const dir = await temp(t);
  const bash = workerTools("readonly", dir, undefined, [], {}, false).tools.find(tool => tool.name === "bash")!;
  const timers = t.mock.method(globalThis, "setTimeout");
  const execute = (command: string, timeout?: number) =>
    bash.execute("call", { command, timeout }, undefined, undefined, { sessionManager: SessionManager.inMemory(dir) } as never);
  assert.match(JSON.stringify(await execute("printf finished")), /finished/);
  assert.equal(timers.mock.calls.some(call => call.arguments[1] === 120_000), false);
  assert.match(JSON.stringify(await execute("sleep 0.05; printf survived", 9_999_999)), /survived/);
  assert.equal(timers.mock.calls.some(call => call.arguments[1] === 9_999_999_000), false);
  await execute("true", 7201);
  assert.ok(timers.mock.calls.some(call => call.arguments[1] === 7_201_000));
  assert.match(JSON.stringify(await execute("sleep 5", 0.05)), /exited with code 137/);
});

test("worker progress is streamed and step and time limits abort its provider", async t => {
  const dataDir = await temp(t);
  const { runtime, faux } = await models();
  const host = { dataDir, agentDir: dataDir, skillsDir: join(dataDir, "skills"), runtime, commands: {} };
  const signal = new AbortController().signal;
  const events: WorkerEvent[] = [];
  const request = { mode: "readonly" as const, model: "test/model", prompt: "check",
    max_steps: 1, timeout_s: 3, owner_context: false };
  faux.setResponses([
    fauxAssistantMessage([fauxText("已核对路径"), fauxToolCall("read", { path: "unavailable.txt" })], { stopReason: "toolUse" }),
    fauxAssistantMessage("should not run"),
  ]);
  await runWorker(request, host, signal, event => events.push(event));
  assert.equal(events[0].type, "progress");
  assert.deepEqual(events.at(-1), { type: "result", status: "timed_out", reason: "step_limit", text: "已核对路径", steps: 1 });
  assert.equal(faux.state.callCount, 1);

  faux.setResponses([
    fauxAssistantMessage(fauxToolCall("read", { path: "unavailable.txt" })),
    fauxAssistantMessage("completed without a cap"),
  ]);
  await runWorker({ ...request, max_steps: null, timeout_s: null }, host, signal, event => events.push(event));
  assert.deepEqual(events.at(-1), { type: "result", status: "done", text: "completed without a cap", steps: 2 });

  let aborted = false;
  faux.setResponses([
    fauxAssistantMessage([fauxText("已开始读取"), fauxToolCall("read", { path: "unavailable.txt" })], { stopReason: "toolUse" }),
    async (_context, options) => {
      try { await delay(5_000, undefined, { signal: options?.signal }); }
      catch { aborted = options?.signal?.aborted ?? false; }
      return fauxAssistantMessage("stopped");
    },
  ]);
  await runWorker({ ...request, max_steps: null, timeout_s: 1 }, host, signal, event => events.push(event));
  assert.ok(aborted);
  assert.deepEqual(events.at(-1), { type: "result", status: "timed_out", reason: "timeout", text: "已开始读取", steps: 2 });
});

test("worker ignores a timeout that would overflow a Node timer", async t => {
  const f = await fixture(t);
  f.faux.setResponses([async () => {
    await delay(50);
    return fauxAssistantMessage("completed");
  }]);
  const events = await f.rpc("/v1/workers/run", {
    mode: "readonly", model: "test/model", prompt: "check", timeout_s: 9_999_999, owner_context: false,
  });
  assert.deepEqual(events.at(-1), { type: "result", status: "done", text: "completed", steps: 1 });
});

test("worker HTTP accepts optional step limits and optional positive timeouts", async t => {
  const f = await fixture(t);
  const url = "/v1/workers/run";
  const request = { mode: "readonly", model: "test/model", prompt: "check", timeout_s: 7200, owner_context: false };
  for (const timeout_s of [0, -1, 1.5, "3"]) await f.rpc(url, { ...request, timeout_s }, 400);
  await f.rpc(url, { ...request, max_steps: 10001 }, 400);
  for (const [max_steps, timeout_s] of [[undefined, undefined], [null, null], [10000, 7201]]) {
    f.faux.setResponses([fauxAssistantMessage("done")]);
    const events = await f.rpc(url, { ...request, max_steps, timeout_s });
    assert.deepEqual(events.at(-1), { type: "result", status: "done", text: "done", steps: 1 });
  }
});

test("worker streams short intermediate assistant milestones through HTTP", async t => {
  const f = await fixture(t);
  const check = () => fauxToolCall("read", { path: "unavailable.txt" });
  const toolUse = { stopReason: "toolUse" } as const;
  f.faux.setResponses([
    fauxAssistantMessage([fauxText("  已查到异常目录\n"), check(), fauxText(" 接下来核对来源 ")], toolUse),
    fauxAssistantMessage([fauxText('{"summary":"结构化结果"}'), check()], toolUse),
    fauxAssistantMessage([fauxText("日志如下 ```text sample```"), check()], toolUse),
    fauxAssistantMessage([fauxText("日志".repeat(71)), check()], toolUse),
    fauxAssistantMessage("这是一条最终结果"),
  ]);
  const events: WorkerEvent[] = await f.rpc("/v1/workers/run", {
    mode: "readonly", model: "test/model", prompt: "check", timeout_s: 3, owner_context: false,
  });
  const notes = events.filter(event => event.type === "progress" && !event.note.startsWith("Pi 正在"));
  assert.deepEqual(notes, [{ type: "progress", step: 1, note: "已查到异常目录 接下来核对来源" }]);
  assert.deepEqual(events.at(-1), { type: "result", status: "done", text: "这是一条最终结果", steps: 5 });
});

test("worker reports a safe upstream error category", async t => {
  const dataDir = await temp(t);
  const { runtime, faux } = await models();
  const host = { dataDir, agentDir: dataDir, skillsDir: join(dataDir, "skills"), runtime, commands: {} };
  faux.setResponses([fauxAssistantMessage("", { stopReason: "error", errorMessage: "503 upstream payload" })]);
  const events: WorkerEvent[] = [];
  await runWorker({ mode: "readonly", model: "test/model", prompt: "check", max_steps: 2, timeout_s: 3,
    owner_context: false }, host, new AbortController().signal, event => events.push(event));
  const result = events.at(-1);
  assert.ok(result?.type === "result" && result.steps >= 1);
  assert.deepEqual(result, { type: "result", status: "failed", reason: "inference_failed",
    error: "upstream_unavailable", text: "", steps: result.steps });
});

test("provider credential reader accepts owner mode 600 and refuses shared files or symlinks", async t => {
  const root = await temp(t);
  const path = join(root, "private");
  const value = randomBytes(32).toString("base64url");
  await writeFile(path, value, { mode: 0o600 });
  assert.ok(readPrivate(path) === value);
  await chmod(path, 0o640);
  assert.throws(() => readPrivate(path));
  await chmod(path, 0o600);
  const link = join(root, "alias");
  await symlink(path, link);
  assert.throws(() => readPrivate(link));
});

function imageEvent(...fileIds: string[]) {
  return { content: fileIds.map(file_id => ({ type: "image", file_id })) };
}

async function acpImageFixture(t: TestContext, {
  supportsImages = true, rejectPrompts, coreReply = () => ({ output: imageReadOutput }),
}: { supportsImages?: boolean; rejectPrompts?: "images" | "all" | "auth"; coreReply?: HostFixtureOptions["coreReply"] } = {}) {
  const dir = await temp(t);
  const fakeAgy = join(dir, "fake-agy-images.mjs");
  const logPath = join(dir, "prompts.jsonl");
  await writeFile(fakeAgy, `#!/usr/bin/env node
import { appendFileSync, existsSync } from "node:fs";
import { createInterface } from "node:readline";
const logPath = ${JSON.stringify(logPath)};
const expired = ${rejectPrompts === "auth"} && !existsSync(logPath);
const agentCapabilities = ${JSON.stringify(supportsImages ? { promptCapabilities: { image: true } } : {})};
const send = msg => process.stdout.write(JSON.stringify({ jsonrpc: "2.0", ...msg }) + "\\n");
createInterface({ input: process.stdin, crlfDelay: Infinity }).on("line", line => {
  const { id, method, params } = JSON.parse(line);
  if (method === "initialize") {
    send({ id, result: { protocolVersion: 1, agentCapabilities } });
  } else if (method === "session/load") {
    send({ id, error: { code: -32602, message: "session not found" } });
  } else if (method === "session/new") {
    send({ id, result: { sessionId: "image_test_session" } });
  } else if (method === "session/set_model") {
    send({ id, result: {} });
  } else if (method === "session/prompt") {
    const captured = params.prompt.map(block => block.type === "image" && block.data.length > 1024
      ? { type: block.type, mimeType: block.mimeType, bytes: Buffer.from(block.data, "base64").length }
      : block);
    appendFileSync(logPath, JSON.stringify(captured) + "\\n");
    if (${rejectPrompts === "all"} || (${rejectPrompts === "images"} && params.prompt.some(block => block.type === "image"))) {
      send({ id, error: { code: -32602, message: "prompt rejected" } });
      return;
    }
    send({ method: "session/update", params: { update: {
      sessionUpdate: "agent_message_chunk", content: { type: "text", text: expired ? "⚠ Authentication expired. Please log back in." : "ACP turn completed" },
    } } });
    send({ id, result: { stopReason: "end_turn" } });
  }
});
`, { mode: 0o700 });
  const f = await fixture(t, { coreReply, hostOptions: { agyBinary: fakeAgy, hostEndpoint: {}, fallbackModel: "test/model" } });
  const fallbackPrompts: string[] = [];
  f.faux.setResponses([context => {
    fallbackPrompts.push(JSON.stringify(context.messages.at(-1)?.content));
    return fauxAssistantMessage("Cross-provider fallback");
  }]);
  const path = await f.ensure({ ...f.node, model: "agy-acp/image-test" });
  const submit = async (events: unknown[], context?: unknown) => {
    const delivery = { id: "dlv_direct_image", node_id: f.node.node_id, events, context };
    await f.rpc(path + "/deliveries", { delivery }, 202);
    return delivery;
  };
  const finish = async (id: string) => {
    await f.finished(path, id);
    return (await f.rpc(path + "/events?after_seq=0")).events;
  };
  const prompts = async () => (await readFile(logPath, "utf8")).trim().split("\n").map(line => JSON.parse(line));
  return { calls: f.calls, rpc: f.rpc, path, submit, finish, prompts, fallbackPrompts, nodeDir: join(f.dataDir, "nodes", f.node.ref) };
}

const acpDeliveryText = (delivery: unknown) => "当前派送：\n" + JSON.stringify(delivery);
const attachedImageNote = (labels: string) =>
  `\n\n[随本条派送已直接附带以下图片，画面已进入视觉上下文，无需重复调用 archive.read 或 read_file 查看：${labels}]`;
const pngPromptBlock = { type: "image", data: PNG_BASE64, mimeType: "image/png" };

test("ACP chat only advertises its Core tools even with a director catalog", async t => {
  const f = await acpImageFixture(t);
  const delivery = await f.submit([]);
  await f.finish(delivery.id);
  const tools = JSON.parse(await readFile(join(f.nodeDir, "tools.json"), "utf8"));
  assert.deepEqual(tools.map((tool: { name: string }) => tool.name).sort(), [...TOOLS_BY_KIND.chat].sort());
  const hooks = JSON.parse(await readFile(join(f.nodeDir, ".agents", "hooks.json"), "utf8"));
  assert.match(hooks["hypo-node-policy"].PreToolUse[0].hooks[0].command, /--node-kind chat /);
});

test("ACP prompts attach only current delivery images in first-seen order", async t => {
  const f = await acpImageFixture(t, { coreReply: ({ arguments: args }) => ({
    output: args.id === "fil_fixture" ? imageReadOutput : { image: { data: PNG_BASE64, mime_type: "image/png" } },
  }) });
  const delivery = await f.submit([
    null, { content: {} }, { content: [null, { type: "file", file_id: "fil_document" }] },
    imageEvent("../unsafe", "fil_fixture"), imageEvent("fil_fixture", "fil_top"),
  ], { recent_messages: [imageEvent("fil_previous")] });
  const events = await f.finish(delivery.id);

  assert.deepEqual(f.calls, ["fil_fixture", "fil_top"].map((id, index) => ({
    name: "archive.read", tool_call_id: `prefetch_${delivery.id}_${index}`, dlv_id: delivery.id, arguments: { id },
  })));
  assert.deepEqual(await f.prompts(), [[{
    type: "text", text: acpDeliveryText(delivery) + attachedImageNote("fil_fixture（screenshot.png）、fil_top"),
  }, pngPromptBlock, pngPromptBlock]]);
  assert.equal(events.at(-1).type, "turn_end");
});

test("ACP without prompt image capability skips Core prefetch", async t => {
  const f = await acpImageFixture(t, { supportsImages: false });
  const delivery = await f.submit([imageEvent("fil_fixture")]);
  const events = await f.finish(delivery.id);

  assert.deepEqual(f.calls, []);
  assert.deepEqual(await f.prompts(), [[{ type: "text", text: acpDeliveryText(delivery) }]]);
  assert.equal(events.at(-1).type, "turn_end");
});

test("ACP prefetch skips GIFs, denied reads and oversized images and reads at most four unique IDs", async t => {
  const oversized = Buffer.alloc(2 * 1024 * 1024 + 1).toString("base64");
  const f = await acpImageFixture(t, { coreReply: ({ arguments: args }) => {
    if (args.id === "fil_gif") return { output: { image: { data: PNG_BASE64, mime_type: "image/gif" } } };
    if (args.id === "fil_denied") return { status: 403, output: { code: "forbidden", message: "File is not visible" } };
    if (args.id === "fil_oversized") return { output: { image: { data: oversized, mime_type: "image/png" } } };
    return { output: imageReadOutput };
  } });
  const delivery = await f.submit([imageEvent("fil_gif", "fil_denied", "fil_gif", "fil_oversized", "fil_fixture", "fil_fifth")]);
  const events = await f.finish(delivery.id);

  assert.deepEqual(f.calls.map(call => call.arguments.id), ["fil_gif", "fil_denied", "fil_oversized", "fil_fixture"]);
  assert.deepEqual(await f.prompts(), [[{
    type: "text",
    text: acpDeliveryText(delivery) + attachedImageNote("fil_fixture（screenshot.png）")
      + "\n[以下图片超过轻量预览体积上限未直接内联：fil_oversized]",
  }, pngPromptBlock]]);
  assert.equal(events.at(-1).type, "turn_end");
});

test("ACP prefetch stops at the decoded aggregate image budget", async t => {
  const bytes = 2 * 1024 * 1024;
  const data = Buffer.alloc(bytes).toString("base64");
  const f = await acpImageFixture(t, { coreReply: ({ arguments: args }) => {
    if (args.id === "fil_jpeg") return { output: { image: { data, mime_type: "image/jpeg" } } };
    if (args.id === "fil_webp") return { output: { image: { data, mime_type: "image/webp" } } };
    if (args.id === "fil_third") return { output: { image: { data, mime_type: "image/png" } } };
    return { output: imageReadOutput };
  } });
  const delivery = await f.submit([imageEvent("fil_jpeg", "fil_webp", "fil_third", "fil_fixture")]);
  const events = await f.finish(delivery.id);

  assert.deepEqual(f.calls.map(call => call.arguments.id), ["fil_jpeg", "fil_webp", "fil_third", "fil_fixture"]);
  assert.deepEqual(await f.prompts(), [[{
    type: "text", text: acpDeliveryText(delivery) + attachedImageNote("fil_jpeg、fil_webp、fil_third"),
  }, { type: "image", mimeType: "image/jpeg", bytes }, { type: "image", mimeType: "image/webp", bytes }, { type: "image", mimeType: "image/png", bytes }]]);
  assert.equal(events.at(-1).type, "turn_end");
});

test("ACP expiry on an image skips text retry, falls back and recovers on a fresh process", async t => {
  const f = await acpImageFixture(t, { rejectPrompts: "auth" });
  const delivery = await f.submit([imageEvent("fil_fixture")]);
  const events = await f.finish(delivery.id);
  const prompts = await f.prompts();
  assert.equal(prompts.length, 1);
  assert.deepEqual(prompts[0][1], pngPromptBlock);
  assert.deepEqual(events.map((event: { type: string }) => event.type), ["tool_call", "assistant_text", "turn_end"]);
  assert.equal(events[1].data.text, "Cross-provider fallback");
  assert.match(f.fallbackPrompts[0], /原因：upstream_auth/);

  const id = "dlv_after_login";
  await f.rpc(f.path + "/deliveries", { delivery: { id, node_id: delivery.node_id } }, 202);
  const recovered = await f.finish(id);
  assert.equal(recovered.at(-2).data.text, "ACP turn completed");
  assert.equal(recovered.at(-1).type, "turn_end");
  assert.equal(f.fallbackPrompts.length, 1);
});

test("ACP retries rejected image prompts once in text after read-only prefetch", async t => {
  const f = await acpImageFixture(t, { rejectPrompts: "images" });
  const delivery = await f.submit([imageEvent("fil_fixture")]);
  const events = await f.finish(delivery.id);

  assert.deepEqual(f.calls.map(call => call.name), ["archive.read"]);
  assert.deepEqual(await f.prompts(), [[{
    type: "text", text: acpDeliveryText(delivery) + attachedImageNote("fil_fixture（screenshot.png）"),
  }, pngPromptBlock], [{ type: "text", text: acpDeliveryText(delivery) }]]);
  assert.deepEqual(events.map((event: { type: string }) => event.type), ["tool_call", "assistant_text", "turn_end"]);
  assert.equal(events[1].data.text, "ACP turn completed");
});

test("ACP uses cross-provider fallback after both the image prompt and its text retry fail", async t => {
  const f = await acpImageFixture(t, { rejectPrompts: "all" });
  const delivery = await f.submit([imageEvent("fil_fixture")]);
  const events = await f.finish(delivery.id);

  assert.deepEqual(f.calls.map(call => call.name), ["archive.read"]);
  assert.deepEqual(await f.prompts(), [[{
    type: "text", text: acpDeliveryText(delivery) + attachedImageNote("fil_fixture（screenshot.png）"),
  }, pngPromptBlock], [{ type: "text", text: acpDeliveryText(delivery) }]]);
  assert.equal(events.at(-2).data.text, "Cross-provider fallback");
  assert.equal(events.at(-1).type, "turn_end");
});

test("ACP cancellation interrupts in-flight image prefetch and skips the prompt", { timeout: 8_000 }, async t => {
  const reply = Promise.withResolvers<CoreFixtureReply>();
  t.after(() => reply.resolve({ output: imageReadOutput }));
  const f = await acpImageFixture(t, { coreReply: () => reply.promise });
  const delivery = await f.submit([imageEvent("fil_fixture", "fil_next")]);
  await until(async () => f.calls.length > 0);

  assert.deepEqual(await f.rpc(f.path + "/cancel", { dlv_id: delivery.id }), { status: "cancelled" });
  const events = await f.finish(delivery.id);
  assert.deepEqual(f.calls.map(call => call.arguments.id), ["fil_fixture"]);
  await assert.rejects(f.prompts(), { code: "ENOENT" });
  assert.equal(events.at(-1).type, "error");
  assert.equal(events.at(-1).data.reason, "cancelled");
});

test("agy-acp node session bridges Core MCP tools via host.sock and persists ACP session id", async t => {
  const dir = await temp(t);
  const { runtime } = await models();
  const largeImage = Buffer.alloc(8193, 42);
  const largeImageReadOutput = { item: { id: "fil_large", data: {
    image: { data: largeImage.toString("base64"), mime_type: "image/png" },
  } } };
  const coreCalls: Record<string, unknown>[] = [];
  const coreServer = createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const call = JSON.parse(raw);
    coreCalls.push(call);
    const output = call.name === "archive.read"
      ? (call.arguments.id === "fil_large" ? largeImageReadOutput : imageReadOutput)
      : { ok: true };
    res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(output));
  });
  const coreUrl = await listening(coreServer);
  t.after(() => { coreServer.close(); coreServer.closeAllConnections(); });
  const fakeAgy = join(dir, "fake-agy.mjs");
  await writeFile(fakeAgy, `#!/usr/bin/env node
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { dirname, join } from "node:path";
import { createInterface } from "node:readline";
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
let bridge = null;
let mediaDir;
let bridgeId = 1;
const bridgeWait = new Map();
function sendBridge(msg) {
  bridge.stdin.write(JSON.stringify(msg) + "\\n");
}
function rpcBridge(method, params) {
  const id = bridgeId++;
  return new Promise((resolve, reject) => {
    bridgeWait.set(id, { resolve, reject });
    sendBridge({ jsonrpc: "2.0", id, method, params });
  });
}
let chosenModel = "";
rl.on("line", async line => {
  if (!line.trim()) return;
  const msg = JSON.parse(line);
  const { id, method, params } = msg;
  if (method === "initialize") {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: { protocolVersion: 1 } }) + "\\n");
  } else if (method === "session/new") {
    const srv = params.mcpServers[0];
    mediaDir = srv.env.find(item => item.name === "HYPO_BRIDGE_MEDIA_DIR")?.value;
    assert.equal(mediaDir, join(params.cwd, "media"));
    const env = { ...process.env };
    for (const item of srv.env || []) env[item.name] = item.value;
    bridge = spawn(srv.command, srv.args, { env, stdio: ["pipe", "pipe", "pipe"] });
    const brl = createInterface({ input: bridge.stdout, crlfDelay: Infinity });
    brl.on("line", bl => {
      if (!bl.trim()) return;
      const bmsg = JSON.parse(bl);
      const w = bridgeWait.get(bmsg.id);
      if (w) { bridgeWait.delete(bmsg.id); w.resolve(bmsg.result); }
    });
    await rpcBridge("initialize", { protocolVersion: "2024-11-05" });
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: { sessionId: "acp_sid_test_1" } }) + "\\n");
  } else if (method === "session/set_model") {
    chosenModel = params.modelId;
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: {} }) + "\\n");
  } else if (method === "session/prompt") {
    const tools = await rpcBridge("tools/list", {});
    const res = await rpcBridge("tools/call", { name: "outbox__send", arguments: { text: "hello from " + chosenModel } });
    const read = await rpcBridge("tools/call", { name: "archive__read", arguments: { id: "fil_fixture" } });
    const [metadata, image] = read.content;
    const nativeImage = image?.type === "image" && image.mimeType === "image/png" && image.data === "${PNG_BASE64}"
      && !metadata.text.includes(image.data) && JSON.parse(metadata.text).item.data.image.attached_as_image_block;
    const largeRead = await rpcBridge("tools/call", { name: "archive__read", arguments: { id: "fil_large" } });
    const staged = JSON.parse(largeRead.content[0].text).item.data.image;
    const stagedImage = !largeRead.isError && largeRead.content.length === 1 && largeRead.content[0].type === "text"
      && staged.attached_as_image_block === false && staged.image_not_loaded === true && dirname(staged.local_path) === mediaDir;
    process.stdout.write(JSON.stringify({
      jsonrpc: "2.0", method: "session/update",
      params: { update: { sessionUpdate: "agent_message_chunk", content: { type: "text", text: "done:" + chosenModel + ":" + tools.tools.length + ":" + res.content[0].text + ":native_image=" + nativeImage + ":staged_image=" + stagedImage } } }
    }) + "\\n");
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: { stopReason: "end_turn" } }) + "\\n");
  }
});
`, { mode: 0o700 });

  const auth = randomBytes(24).toString("base64url");
  const sock = join(dir, "host.sock");
  const host = createHost({
    dataDir: dir, agentDir: dir, skillsDir: join(dir, "skills"), runtime, commands: {}, auth,
    hostEndpoint: { socketPath: sock, authToken: auth },
    agyBinary: fakeAgy,
  });
  await new Promise<void>(resolve => host.server.listen(sock, resolve));
  t.after(async () => { await host.stop(); host.server.close(); });

  const req = async (method: string, path: string, body?: unknown) => {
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

  const ref = "pi_eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee";
  const created = await req("POST", "/v1/sessions", {
    mode: "node", ref, node_id: "nd_director", node_kind: "director",
    model: "agy-acp/gemini-4-hydrogen-high", core_endpoint: coreUrl,
    node_token: "node_token_acp", bootstrap: { instructions: "test" },
    tools: ["outbox.send", "archive.read"].map(name => ({ name, description: name, parameters: { type: "object" } })),
    max_steps: 6,
  });
  assert.equal(created.status, 200);
  const sub = await req("POST", `/v1/sessions/${ref}/deliveries`, {
    delivery: { id: "dlv_acp_1", node_id: "nd_director", expect: "reply" },
  });
  assert.equal(sub.status, 202);
  let events: Array<Record<string, unknown>> = [];
  for (let i = 0; i < 60; i++) {
    const res = await req("GET", `/v1/sessions/${ref}/events?after_seq=0`);
    events = (res.data.events as Array<Record<string, unknown>>) ?? [];
    if (events.some(e => e.type === "turn_end" || e.type === "error")) break;
    await delay(50);
  }
  assert.deepEqual(events.map(e => e.type), ["tool_call", "tool_call", "tool_call", "assistant_text", "turn_end"]);
  assert.deepEqual(coreCalls.map(call => call.name), ["outbox.send", "archive.read", "archive.read"]);
  assert.equal((events[3].data as Record<string, unknown>).text,
    'done:gemini-4-hydrogen-high:2:{"ok":true}:native_image=true:staged_image=true');
  const stagedDir = join(dir, "nodes", ref, "media");
  const stagedFiles = await readdir(stagedDir);
  assert.equal(stagedFiles.length, 1);
  assert.deepEqual(await readFile(join(stagedDir, stagedFiles[0])), largeImage);
});

test("worker automatically falls back to fallbackModel when primary provider returns 503", async t => {
  const dataDir = await temp(t);
  const { runtime, faux } = await models();
  const badFaux = fauxProvider({ provider: "badprov", models: [{ id: "bad", contextWindow: 32_000, maxTokens: 2048 }] });
  runtime.registerNativeProvider(badFaux.provider);
  badFaux.setResponses([fauxAssistantMessage("", { stopReason: "error", errorMessage: "503 overloaded" })]);
  faux.setResponses([fauxAssistantMessage("recovered via fallback")]);

  const host = {
    dataDir, agentDir: dataDir, skillsDir: join(dataDir, "skills"),
    runtime, commands: {}, fallbackModel: "test/model",
  };
  const events: WorkerEvent[] = [];
  await runWorker({
    mode: "readonly", model: "badprov/bad", prompt: "check",
    max_steps: 2, timeout_s: 5, owner_context: false,
  }, host, new AbortController().signal, event => events.push(event));
  const result = events.at(-1);
  assert.equal(result?.type, "result");
  assert.equal(result.status, "done");
  assert.equal(result.text, "recovered via fallback");
});

test("worker accepts a registered fallback regardless of model family", async t => {
  const dataDir = await temp(t);
  const { runtime, faux } = await models();
  const fallback = fauxProvider({
    provider: "fixture", models: [{ id: "claude-fixture", contextWindow: 32_000, maxTokens: 2048 }],
  });
  runtime.registerNativeProvider(fallback.provider);
  faux.setResponses([fauxAssistantMessage("", { stopReason: "error", errorMessage: "503 overloaded" })]);
  fallback.setResponses([fauxAssistantMessage("recovered via Anthropic fallback")]);

  const events: WorkerEvent[] = [];
  await runWorker({
    mode: "readonly", model: "test/model", prompt: "check",
    max_steps: 2, timeout_s: 5, owner_context: false,
  }, {
    dataDir, agentDir: dataDir, skillsDir: join(dataDir, "skills"), runtime, commands: {},
    fallbackModel: "fixture/claude-fixture",
  }, new AbortController().signal, event => events.push(event));
  const result = events.at(-1);
  assert.equal(result?.type, "result");
  assert.equal(result.status, "done");
  assert.equal(result.text, "recovered via Anthropic fallback");
});

test("ACP node skips text retry and fallbackModel after a side-effecting tool runs with images", async t => {
  const dir = await temp(t);
  const { runtime, faux } = await models();
  faux.setResponses([fauxAssistantMessage("unexpected fallback replay")]);
  const coreCalls: Record<string, unknown>[] = [];
  const coreServer = createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const call = JSON.parse(raw);
    coreCalls.push(call);
    const output = call.name === "archive.read" ? imageReadOutput : { status: "sent" };
    res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(output));
  });
  const coreUrl = await listening(coreServer);
  t.after(() => { coreServer.close(); coreServer.closeAllConnections(); });

  const fakeAgy = join(dir, "fake-agy-fail-after-tool.mjs");
  await writeFile(fakeAgy, `#!/usr/bin/env node
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
let bridge = null;
let bridgeId = 1;
const bridgeWait = new Map();
function rpcBridge(method, params) {
  const id = bridgeId++;
  return new Promise((resolve, reject) => {
    bridgeWait.set(id, { resolve, reject });
    bridge.stdin.write(JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\\n");
  });
}
rl.on("line", async line => {
  if (!line.trim()) return;
  const { id, method, params } = JSON.parse(line);
  if (method === "initialize") {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: {
      protocolVersion: 1, agentCapabilities: { promptCapabilities: { image: true } },
    } }) + "\\n");
  } else if (method === "session/new") {
    const srv = params.mcpServers[0];
    const env = { ...process.env };
    for (const item of srv.env || []) env[item.name] = item.value;
    bridge = spawn(srv.command, srv.args, { env, stdio: ["pipe", "pipe", "pipe"] });
    createInterface({ input: bridge.stdout, crlfDelay: Infinity }).on("line", bl => {
      if (!bl.trim()) return;
      const bmsg = JSON.parse(bl);
      const w = bridgeWait.get(bmsg.id);
      if (w) { bridgeWait.delete(bmsg.id); w.resolve(bmsg.result); }
    });
    await rpcBridge("initialize", { protocolVersion: "2024-11-05" });
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: { sessionId: "acp_sid_tool_1" } }) + "\\n");
  } else if (method === "session/set_model") {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: {} }) + "\\n");
  } else if (method === "session/prompt") {
    await rpcBridge("tools/call", { name: "commentary__say", arguments: { text: "正在查", stage: "start" } });
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, error: { code: -32000, message: "stream stalled" } }) + "\\n");
  }
});
`, { mode: 0o700 });

  const auth = randomBytes(24).toString("base64url");
  const sock = join(dir, "host.sock");
  const host = createHost({
    dataDir: dir, agentDir: dir, skillsDir: join(dir, "skills"), runtime, commands: {}, auth,
    hostEndpoint: { socketPath: sock, authToken: auth },
    fallbackModel: "test/model",
    agyBinary: fakeAgy,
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

  const ref = "pi_" + "f".repeat(32);
  await rpc("POST", "/v1/sessions", {
    mode: "node", ref, node_id: "nd_director", node_kind: "director",
    model: "agy-acp/gemini-4-hydrogen-high", core_endpoint: coreUrl,
    node_token: "node_token_acp_fail", bootstrap: { instructions: "test" },
    tools: ["archive.read", "commentary.say", "task.list"].map(name => ({ name, description: name, parameters: { type: "object" } })),
    max_steps: 6,
  });
  await rpc("POST", `/v1/sessions/${ref}/deliveries`, {
    delivery: { id: "dlv_acp_used_tool", node_id: "nd_director", expect: "reply", events: [imageEvent("fil_fixture")] },
  });
  let events: Array<Record<string, unknown>> = [];
  for (let i = 0; i < 60; i++) {
    const res = await rpc("GET", `/v1/sessions/${ref}/events?after_seq=0`);
    events = (res.data.events as Array<Record<string, unknown>>) ?? [];
    if (events.some(e => e.type === "turn_end" || e.type === "error")) break;
    await delay(50);
  }
  assert.deepEqual(events.map(e => e.type), ["tool_call", "tool_call", "error"]);
  assert.equal((events[2].data as Record<string, unknown>).reason, "inference_failed");
  assert.deepEqual(coreCalls.map(call => call.name), ["archive.read", "commentary.say"]);
});

test("ACP node safely falls back to fallbackModel when failing after only read-only tools", async t => {
  const dir = await temp(t);
  const { runtime, faux } = await models();
  faux.setResponses([fauxAssistantMessage("recovered via fallback after task.list")]);
  const coreCalls: Record<string, unknown>[] = [];
  const coreServer = createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const call = JSON.parse(raw);
    coreCalls.push(call);
    res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ tasks: [] }));
  });
  const coreUrl = await listening(coreServer);
  t.after(() => { coreServer.close(); coreServer.closeAllConnections(); });

  const fakeAgy = join(dir, "fake-agy-fail-readonly.mjs");
  await writeFile(fakeAgy, `#!/usr/bin/env node
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
let bridge = null;
let bridgeId = 1;
const bridgeWait = new Map();
function rpcBridge(method, params) {
  const id = bridgeId++;
  return new Promise((resolve, reject) => {
    bridgeWait.set(id, { resolve, reject });
    bridge.stdin.write(JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\\n");
  });
}
rl.on("line", async line => {
  if (!line.trim()) return;
  const { id, method, params } = JSON.parse(line);
  if (method === "initialize") {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: { protocolVersion: 1 } }) + "\\n");
  } else if (method === "session/new") {
    const srv = params.mcpServers[0];
    const env = { ...process.env };
    for (const item of srv.env || []) env[item.name] = item.value;
    bridge = spawn(srv.command, srv.args, { env, stdio: ["pipe", "pipe", "pipe"] });
    createInterface({ input: bridge.stdout, crlfDelay: Infinity }).on("line", bl => {
      if (!bl.trim()) return;
      const bmsg = JSON.parse(bl);
      const w = bridgeWait.get(bmsg.id);
      if (w) { bridgeWait.delete(bmsg.id); w.resolve(bmsg.result); }
    });
    await rpcBridge("initialize", { protocolVersion: "2024-11-05" });
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: { sessionId: "acp_sid_ro_1" } }) + "\\n");
  } else if (method === "session/set_model") {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: {} }) + "\\n");
  } else if (method === "session/prompt") {
    await rpcBridge("tools/call", { name: "task__list", arguments: {} });
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, error: { code: -32000, message: "primary error" } }) + "\\n");
  }
});
`, { mode: 0o700 });

  const auth = randomBytes(24).toString("base64url");
  const sock = join(dir, "host.sock");
  const host = createHost({
    dataDir: dir, agentDir: dir, skillsDir: join(dir, "skills"), runtime, commands: {}, auth,
    hostEndpoint: { socketPath: sock, authToken: auth },
    fallbackModel: "test/model",
    agyBinary: fakeAgy,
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

  const ref = "pi_" + "1".repeat(32);
  await rpc("POST", "/v1/sessions", {
    mode: "node", ref, node_id: "nd_director", node_kind: "director",
    model: "agy-acp/gemini-4-hydrogen-high", core_endpoint: coreUrl,
    node_token: "node_token_acp_ro", bootstrap: { instructions: "test" },
    tools: ["commentary.say", "task.list"].map(name => ({ name, description: name, parameters: { type: "object" } })),
    max_steps: 6,
  });
  await rpc("POST", `/v1/sessions/${ref}/deliveries`, {
    delivery: { id: "dlv_acp_ro_only", node_id: "nd_director", expect: "reply" },
  });
  let events: Array<Record<string, unknown>> = [];
  for (let i = 0; i < 60; i++) {
    const res = await rpc("GET", `/v1/sessions/${ref}/events?after_seq=0`);
    events = (res.data.events as Array<Record<string, unknown>>) ?? [];
    if (events.some(e => e.type === "turn_end" || e.type === "error")) break;
    await delay(50);
  }
  assert.deepEqual(events.map(e => e.type), ["tool_call", "assistant_text", "turn_end"]);
  assert.equal((events[1].data as Record<string, unknown>).text, "recovered via fallback after task.list");
  assert.equal(coreCalls.length, 1);
  assert.equal(coreCalls[0].name, "task.list");
});

test("ACP session extends prompt past promptIdleTimeoutMs on activity and cancels when truly idle", async t => {
  const dir = await temp(t);
  const { runtime } = await models();
  const coreServer = createServer((_req, res) => {
    res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ ok: true }));
  });
  const coreUrl = await listening(coreServer);
  t.after(() => { coreServer.close(); coreServer.closeAllConnections(); });

  const cancels: string[] = [];
  const fakeAgy = join(dir, "fake-agy-idle.mjs");
  await writeFile(fakeAgy, `#!/usr/bin/env node
import { createInterface } from "node:readline";
import { appendFileSync } from "node:fs";
const logFile = ${JSON.stringify(join(dir, "acp-calls.log"))};
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
let promptCount = 0;
rl.on("line", line => {
  if (!line.trim()) return;
  const { id, method } = JSON.parse(line);
  if (method === "initialize") {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: { protocolVersion: 1 } }) + "\\n");
  } else if (method === "session/new") {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: { sessionId: "acp_sid_idle" } }) + "\\n");
  } else if (method === "session/set_model") {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: {} }) + "\\n");
  } else if (method === "session/cancel") {
    appendFileSync(logFile, "cancel\\n");
  } else if (method === "session/prompt") {
    promptCount += 1;
    if (promptCount === 1) {
      // Emit periodic session/update heartbeats past 120ms idle limit, finishing at 210ms.
      for (const ms of [50, 100, 150]) {
        setTimeout(() => {
          process.stdout.write(JSON.stringify({
            jsonrpc: "2.0", method: "session/update",
            params: { update: { sessionUpdate: "agent_thought_chunk", content: { type: "text", text: "thinking" } } },
          }) + "\\n");
        }, ms);
      }
      setTimeout(() => {
        process.stdout.write(JSON.stringify({
          jsonrpc: "2.0", method: "session/update",
          params: { update: { sessionUpdate: "agent_message_chunk", content: { type: "text", text: "survived past idle" } } },
        }) + "\\n");
        process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result: { stopReason: "end_turn" } }) + "\\n");
      }, 210);
    }
    // Second prompt stays completely silent to trigger idle timeout + session/cancel.
  }
});
`, { mode: 0o700 });

  const auth = randomBytes(24).toString("base64url");
  const sock = join(dir, "host.sock");
  const host = createHost({
    dataDir: dir, agentDir: dir, skillsDir: join(dir, "skills"), runtime, commands: {}, auth,
    hostEndpoint: { socketPath: sock, authToken: auth },
    agyBinary: fakeAgy,
    promptIdleTimeoutMs: 120,
    promptMaxTimeoutMs: 600,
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

  const ref = "pi_" + "2".repeat(32);
  await rpc("POST", "/v1/sessions", {
    mode: "node", ref, node_id: "nd_director", node_kind: "director",
    model: "agy-acp/gemini-4-hydrogen-medium", core_endpoint: coreUrl,
    node_token: "node_token_acp_idle", bootstrap: { instructions: "test" },
    tools: ["task.list"].map(name => ({ name, description: name, parameters: { type: "object" } })),
    max_steps: 6,
  });

  await rpc("POST", `/v1/sessions/${ref}/deliveries`, {
    delivery: { id: "dlv_active_1", node_id: "nd_director", expect: "reply" },
  });
  let events: Array<Record<string, unknown>> = [];
  for (let i = 0; i < 60; i++) {
    const res = await rpc("GET", `/v1/sessions/${ref}/events?after_seq=0`);
    events = (res.data.events as Array<Record<string, unknown>>) ?? [];
    if (events.some(e => e.type === "turn_end" && e.dlv_id === "dlv_active_1")) break;
    await delay(30);
  }
  assert.ok(events.some(e => e.dlv_id === "dlv_active_1" && e.type === "assistant_text" &&
    (e.data as Record<string, unknown>).text === "survived past idle"));

  await rpc("POST", `/v1/sessions/${ref}/deliveries`, {
    delivery: { id: "dlv_silent_2", node_id: "nd_director", expect: "reply" },
  });
  for (let i = 0; i < 60; i++) {
    const res = await rpc("GET", `/v1/sessions/${ref}/events?after_seq=0`);
    events = (res.data.events as Array<Record<string, unknown>>) ?? [];
    if (events.some(e => e.type === "error" && e.dlv_id === "dlv_silent_2")) break;
    await delay(30);
  }
  assert.ok(events.some(e => e.dlv_id === "dlv_silent_2" && e.type === "error"));
  await until(async () => {
    try {
      const log = await readFile(join(dir, "acp-calls.log"), "utf8");
      if (log.includes("cancel")) return cancels.push("cancel");
    } catch { /* ignore */ }
    return false;
  });
  assert.ok(cancels.includes("cancel"));
});

// Intercept the real async file sync, leaving the HTTP server and all other journals live.
async function watchJournalSync(t: TestContext, path: string, before: (count: number) => Promise<void>) {
  const sample = await open(path, "a", 0o600);
  const proto: FileHandle = Object.getPrototypeOf(sample);
  const { dev, ino } = await sample.stat();
  await sample.close();
  const sync = proto.sync;
  let count = 0;
  t.mock.method(proto, "sync", async function (this: FileHandle) {
    const file = await this.stat();
    if (file.dev === dev && file.ino === ino) await before(++count);
    await sync.call(this);
  });
  return () => count;
}

test("a blocked acceptance fences duplicates but another ref finishes, with two syncs per text turn", async t => {
  const f = await fixture(t);
  const slow = await f.ensure();
  const fast = await f.ensure({ ...f.node, ref: "pi_" + "c".repeat(32) });
  const journal = join(f.dataDir, "nodes", f.node.ref, "events.jsonl");
  const pause = Promise.withResolvers<void>();
  const syncs = await watchJournalSync(t, journal, async n => { if (n === 1) await pause.promise; });
  f.faux.setResponses([fauxAssistantMessage("fast"), fauxAssistantMessage("slow")]);
  let accepted = 0;
  const submit = () => f.submit(slow, "same").then(() => accepted++);
  const original = submit();
  await until(async () => syncs() === 1);
  const duplicate = submit();
  try {
    await f.submit(fast, "other");
    await f.finished(fast, "other");
    assert.equal(accepted, 0);
    assert.equal(f.faux.state.callCount, 1);
    assert.equal((await f.rpc(fast + "/events")).events[0].data.text, "fast");
  } finally {
    pause.resolve();
  }
  await Promise.all([original, duplicate]);
  await f.finished(slow, "same");
  assert.equal(accepted, 2);
  assert.equal(syncs(), 2);
  const records = (await readFile(journal, "utf8")).trim().split("\n").map(line => JSON.parse(line));
  assert.deepEqual(records.map(r => r.event?.type ?? r.type), ["accepted", "started", "assistant_text", "turn_end"]);
});

test("a failed acceptance cannot acknowledge a duplicate or start inference, and restart repairs a torn tail", async t => {
  const f = await fixture(t);
  const path = await f.ensure();
  const journal = join(f.dataDir, "nodes", f.node.ref, "events.jsonl");
  await watchJournalSync(t, journal, async n => { if (n === 1) throw new Error("injected sync failure"); });
  const delivery = { node_id: f.node.node_id, id: "failed", attempts: 1, expect: "task" };
  await f.rpc(path + "/deliveries", { delivery }, 500);
  await f.rpc(path + "/deliveries", { delivery }, 500);
  assert.equal(f.faux.state.callCount, 0);
  await f.stop();
  await appendFile(journal, '{"type":"event","event":');
  await f.start();
  assert.equal((await f.rpc(path + "/deliveries/failed")).status, "interrupted");
  f.faux.setResponses([fauxAssistantMessage("retried")]);
  await f.rpc(path + "/deliveries", { delivery: { ...delivery, attempts: 2 } }, 202);
  await f.finished(path, delivery.id);
  const { events } = await f.rpc(path + "/events");
  assert.deepEqual(events.map((e: { seq: number }) => e.seq), [1, 2, 3]);
  assert.equal(f.faux.state.callCount, 1);
});

test("a write tool waits for sync, a failed terminal sync stays private, and recovery never repeats the effect", async t => {
  const f = await fixture(t);
  const path = await f.ensure();
  const journal = join(f.dataDir, "nodes", f.node.ref, "events.jsonl");
  const pause = Promise.withResolvers<void>();
  const syncs = await watchJournalSync(t, journal, async n => {
    if (n === 2) await pause.promise;
    if (n === 3) throw new Error("injected terminal sync failure");
  });
  f.faux.setResponses([
    fauxAssistantMessage(fauxToolCall("outbox__send", {}, { id: "write" })),
    fauxAssistantMessage("sent"),
  ]);
  const delivery = { id: "effect", node_id: f.node.node_id, expect: "task", attempts: 1 };
  await f.rpc(path + "/deliveries", { delivery }, 202);
  try {
    await until(async () => syncs() === 2);
    assert.equal(f.calls.length, 0);
  } finally {
    pause.resolve();
  }
  await until(async () => syncs() === 3);
  assert.equal(f.calls.length, 1);
  await f.rpc(path + "/deliveries/effect", undefined, 500);
  await f.rpc(path + "/events", undefined, 500);
  await f.stop();
  // Simulate losing the unsynced final batch at crash.
  const bytes = await readFile(journal);
  await truncate(journal, bytes.indexOf('\n', bytes.indexOf('"tool_call"')) + 1);
  await f.start();
  await f.finished(path, delivery.id);
  await f.rpc(path + "/deliveries", { delivery: { ...delivery, attempts: 2 } }, 202);
  const { events } = await f.rpc(path + "/events");
  assert.deepEqual(events.map((e: { type: string }) => e.type), ["tool_call", "error"]);
  assert.equal(events[1].data.reason, "interrupted");
  assert.deepEqual((await f.rpc(path + "/events?after_seq=1")).events, events.slice(1));
  assert.equal(f.calls.length, 1);
  assert.equal(f.faux.state.callCount, 2);
});

test("multi-page UTF-8 history is read from disk and retired refs skip their full history on startup", async t => {
  const f = await fixture(t);
  const path = await f.ensure();
  const journal = join(f.dataDir, "nodes", f.node.ref, "events.jsonl");
  await f.stop();
  const records: unknown[] = [];
  for (let n = 0; n < 130; n++) {
    const id = "id-" + n;
    records.push({ type: "accepted", delivery: { id, node_id: f.node.node_id, body: "中文" } },
      { type: "started", dlv_id: id });
    for (const type of ["assistant_text", "turn_end"]) {
      records.push({ type: "event", event: { seq: 2 * n + (type === "turn_end" ? 2 : 1),
        dlv_id: id, session_ref: f.node.ref, type, data: type === "turn_end" ? {} : { text: "正文" + n } } });
    }
  }
  await appendFile(journal, records.map(r => JSON.stringify(r) + "\n").join(""));
  await f.start();
  await f.finished(path, "id-129");
  assert.equal((await f.rpc(path + "/events")).events.length, 256);
  const page = (await f.rpc(path + "/events?after_seq=256")).events;
  assert.equal(page.length, 4);
  assert.equal(page[0].data.text, "正文128");
  assert.equal(page[3].seq, 260);
  await f.rpc(path + "/events?after_seq=261", undefined, 409);
  await f.rpc(path + "/retire", {});
  await f.stop();
  // Parsing even the config of this retired ref would now fail.
  await writeFile(join(f.dataDir, "nodes", f.node.ref, "session.json"), "unreadable retired config");
  await f.start();
  await f.rpc(path + "/status", undefined, 404);
  await f.ensure(f.node, 409);
});

test("queued cancellation behind a slow terminal sync is ordered and never reaches the model", async t => {
  const root = await temp(t);
  const { runtime, faux } = await models();
  const node = new NodeSession({
    ref: "pi_" + "d".repeat(32), node_id: "chat", node_kind: "chat", model: "test/model",
    bootstrap: { instructions: "test" }, core_endpoint: "http://127.0.0.1:1", tools: [],
  }, root, root, runtime);
  t.after(() => node.stop());
  const pause = Promise.withResolvers<void>();
  const syncs = await watchJournalSync(t, join(root, "events.jsonl"), async n => {
    if (n === 2) await pause.promise;
  });
  faux.setResponses([fauxAssistantMessage("first"), fauxAssistantMessage("last")]);
  const submit = (id: string) => node.submit({ id, node_id: "chat", text: "prompt", attempts: 1 });
  await submit("first");
  await until(async () => syncs() === 2);
  let finished = false;
  const status = node.has("first").then(result => { finished = true; return result; });
  const queued = Promise.all([submit("second"), submit("third"), node.cancel("second")]);
  try {
    await delay(10);
    assert.equal(node.status, "busy");
    assert.equal(finished, false);
    assert.equal(syncs(), 2);
    assert.equal(faux.state.callCount, 1);
  } finally {
    pause.resolve();
  }
  assert.equal(await status, "finished");
  assert.equal((await queued)[2], "cancelled");
  await until(async () => await node.has("third") === "finished");
  assert.equal(faux.state.callCount, 2);
  const events = await node.events(0);
  assert.deepEqual(events?.map(e => e.seq), [1, 2, 3, 4, 5]);
  assert.deepEqual(events?.map(e => e.dlv_id), ["first", "first", "second", "third", "third"]);
  assert.equal(events?.[2].data.reason, "cancelled");
  for (const state of node["deliveries"].values()) assert.deepEqual(state, { state: "finished", attempts: 1 });
});

test("a failed write-tool journal sync prevents the Core call", async t => {
  const f = await fixture(t);
  const path = await f.ensure();
  const syncs = await watchJournalSync(t, join(f.dataDir, "nodes", f.node.ref, "events.jsonl"), async n => {
    if (n === 2) throw new Error("injected write marker sync failure");
  });
  f.faux.setResponses([
    fauxAssistantMessage(fauxToolCall("outbox__send", {}, { id: "write" })),
    fauxAssistantMessage("tool failed"),
  ]);
  await f.submit(path, "no-effect");
  await until(async () => syncs() === 2);
  await f.rpc(path + "/deliveries/no-effect", undefined, 500);
  await f.stop();
  assert.equal(f.calls.length, 0);
});

test("missing outbox.send on required reply triggers one-shot nudge and delivers reply", async t => {
  const f = await fixture(t);
  const path = await f.ensure();
  const seenPrompts: string[] = [];
  f.faux.setResponses([
    context => {
      seenPrompts.push(JSON.stringify(context.messages.at(-1)));
      return fauxAssistantMessage("仅写了普通文本，忘了调 outbox.send");
    },
    context => {
      seenPrompts.push(JSON.stringify(context.messages.at(-1)));
      return fauxAssistantMessage(fauxToolCall("outbox__send", {}));
    },
    fauxAssistantMessage("已补发"),
  ]);
  await f.rpc(path + "/deliveries", {
    delivery: { id: "missing-reply-1", node_id: f.node.node_id, expect: "reply", reply_place: "wechat:owner" },
  }, 202);
  await f.finished(path, "missing-reply-1");
  const { events } = await f.rpc(path + "/events");
  assert.equal(events.at(-1).type, "turn_end");
  assert.equal(f.calls.filter(c => c.name === "outbox.send").length, 1);
  assert.equal(seenPrompts.length, 2);
  assert.match(seenPrompts[1], /系统提醒/);
  assert.match(seenPrompts[1], /wechat:owner/);
});

test("missing outbox.send nudge fires at most once and skips comms, chime-in, recovery, and handoff turns", async t => {
  const f = await fixture(t);
  const path = await f.ensure();
  f.faux.setResponses([
    fauxAssistantMessage("忘了调 outbox.send"),
    fauxAssistantMessage("核实后确实无需回复"),
    fauxAssistantMessage("comms 文本直出"),
    fauxAssistantMessage("chime-in 保持静默"),
    fauxAssistantMessage("已有 recovery_note 不重复催发"),
    fauxAssistantMessage(fauxToolCall("route__handoff", {})),
    fauxAssistantMessage("已转交处理"),
  ]);
  await f.rpc(path + "/deliveries", {
    delivery: { id: "still-silent", node_id: f.node.node_id, expect: "reply", reply_place: "wechat:owner" },
  }, 202);
  await f.finished(path, "still-silent");
  assert.equal(f.faux.state.callCount, 2);

  await f.rpc(path + "/deliveries", {
    delivery: { id: "comms-reply", node_id: f.node.node_id, expect: "reply", reply_place: "comms:inq_1" },
  }, 202);
  await f.finished(path, "comms-reply");
  assert.equal(f.faux.state.callCount, 3);

  await f.rpc(path + "/deliveries", {
    delivery: {
      id: "chime-reply", node_id: f.node.node_id, expect: "reply",
      reply_place: "wechat:100@chatroom", optional_chime_in: true,
    },
  }, 202);
  await f.finished(path, "chime-reply");
  assert.equal(f.faux.state.callCount, 4);

  await f.rpc(path + "/deliveries", {
    delivery: { id: "recovery-reply", node_id: f.node.node_id, expect: "reply", reply_place: "wechat:owner" },
    recovery_note: "此前已提出发送申请",
  }, 202);
  await f.finished(path, "recovery-reply");
  assert.equal(f.faux.state.callCount, 5);

  await f.rpc(path + "/deliveries", {
    delivery: { id: "handoff-reply", node_id: f.node.node_id, expect: "reply", reply_place: "wechat:owner" },
  }, 202);
  await f.finished(path, "handoff-reply");
  assert.equal(f.calls.filter(c => c.name === "route.handoff").length, 1);
  assert.equal(f.faux.state.callCount, 7);
});
