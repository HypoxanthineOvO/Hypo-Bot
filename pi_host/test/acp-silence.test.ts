import assert from "node:assert/strict";
import { chmod, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import type { TestContext } from "node:test";
import { AcpNodeSession } from "../src/acp-node.ts";

async function temp(t: TestContext) {
  const root = await mkdtemp(join(tmpdir(), "pihost-acp-silence-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  return root;
}

// A fake ACP agent: `mode` decides how session/prompt behaves; session/load can be made to fail.
async function fakeAgent(dir: string, mode: "silent_after_tool" | "busy_native_tool" | "slow_first" | "ok",
                         loadFails = false) {
  const script = join(dir, "agent.mjs");
  await writeFile(script, `#!${process.execPath}
import { createInterface } from "node:readline";
import { appendFileSync } from "node:fs";
const log = ${JSON.stringify(join(dir, "calls.log"))};
let sid = 0;
const send = msg => process.stdout.write(JSON.stringify(msg) + "\\n");
createInterface({ input: process.stdin, crlfDelay: Infinity }).on("line", line => {
  if (!line.trim()) return;
  const req = JSON.parse(line);
  appendFileSync(log, req.method + "\\n");
  if (req.method === "initialize") send({ jsonrpc: "2.0", id: req.id, result: { protocolVersion: 1, agentCapabilities: { loadSession: true } } });
  else if (req.method === "session/load") {
    if (${loadFails}) send({ jsonrpc: "2.0", id: req.id, error: { message: "session not found" } });
    else send({ jsonrpc: "2.0", id: req.id, result: {} });
  } else if (req.method === "session/new") send({ jsonrpc: "2.0", id: req.id, result: { sessionId: "sid-" + process.pid + "-" + (++sid) } });
  else if (req.method === "session/prompt") {
    const update = u => send({ jsonrpc: "2.0", method: "session/update", params: { update: u } });
    if (${JSON.stringify(mode)} === "ok") {
      update({ sessionUpdate: "agent_message_chunk", content: { type: "text", text: "done" } });
      send({ jsonrpc: "2.0", id: req.id, result: { stopReason: "end_turn" } });
    } else if (${JSON.stringify(mode)} === "slow_first") {
      // Long thinking before the first visible response: no update at all for 700ms.
      setTimeout(() => {
        update({ sessionUpdate: "agent_thought_chunk", content: { type: "text", text: "..." } });
        update({ sessionUpdate: "agent_message_chunk", content: { type: "text", text: "slow but fine" } });
        send({ jsonrpc: "2.0", id: req.id, result: { stopReason: "end_turn" } });
      }, 700);
    } else if (${JSON.stringify(mode)} === "silent_after_tool") {
      update({ sessionUpdate: "tool_call", toolCallId: "t1", title: "outbox__send", status: "pending" });
      update({ sessionUpdate: "tool_call_update", toolCallId: "t1", status: "completed" });
      // ...and then nothing at all, like the 2026-12-09 21:14 incident.
    } else {
      update({ sessionUpdate: "tool_call", toolCallId: "n1", title: "run_command", status: "in_progress" });
      setTimeout(() => {
        update({ sessionUpdate: "tool_call_update", toolCallId: "n1", status: "completed" });
        update({ sessionUpdate: "agent_message_chunk", content: { type: "text", text: "long tool ok" } });
        send({ jsonrpc: "2.0", id: req.id, result: { stopReason: "end_turn" } });
      }, 600);
    }
  }
});
`);
  await chmod(script, 0o700);
  return script;
}

function session(dir: string, binary: string, silenceMs: number, idleMs = 5_000) {
  return new AcpNodeSession({
    ref: "pi_" + "d".repeat(32), dir, modelId: "default", systemPrompt: "test", tools: [],
    hostEndpoint: { authToken: "x".repeat(32), port: 1 },
    provider: { prefix: "fake", binary, args: [], env: {}, legacy: false } as never,
    promptIdleTimeoutMs: idleMs, promptSilenceTimeoutMs: silenceMs, promptMaxTimeoutMs: 20_000,
  });
}

test("ACP turn that goes completely silent after a tool fails within the silence window, not the idle limit", async t => {
  const dir = await temp(t);
  const acp = session(dir, await fakeAgent(dir, "silent_after_tool"), 300, 5_000);
  t.after(() => acp.dispose());
  const started = Date.now();
  await assert.rejects(acp.prompt("hello"), /silent for 300ms/);
  const elapsed = Date.now() - started;
  assert.ok(elapsed < 2_500, `silence detection took ${elapsed}ms`);
  const calls = await readFile(join(dir, "calls.log"), "utf8");
  assert.ok(calls.includes("session/cancel"));
});

test("a long native ACP tool keeps the longer idle budget instead of the silence window", async t => {
  const dir = await temp(t);
  const acp = session(dir, await fakeAgent(dir, "busy_native_tool"), 200, 5_000);
  t.after(() => acp.dispose());
  const turn = await acp.prompt("run the long command");
  assert.equal(turn.text, "long tool ok");
});

test("a Core tool in flight pauses the silence watchdog", async t => {
  const dir = await temp(t);
  const acp = session(dir, await fakeAgent(dir, "silent_after_tool"), 200, 5_000);
  t.after(() => acp.dispose());
  await acp.ensureReady();
  const pending = acp.prompt("call a slow core tool");
  acp.toolStarted();
  const outcome = await Promise.race([pending.then(() => "settled", () => "failed"),
    new Promise(resolve => setTimeout(() => resolve("still running"), 700))]);
  assert.equal(outcome, "still running");
  acp.toolFinished();
  await assert.rejects(pending, /silent for 200ms/);
});

test("a Core tool finishing does not drop a parallel native ACP tool into the silence window", async t => {
  const dir = await temp(t);
  const acp = session(dir, await fakeAgent(dir, "busy_native_tool"), 150, 5_000);
  t.after(() => acp.dispose());
  await acp.ensureReady();
  const pending = acp.prompt("run native and core tools together");
  // Simulate a parallel Core tool finishing while the 600ms native tool is still running.
  await new Promise(resolve => setTimeout(resolve, 60));
  acp.toolStarted();
  acp.toolFinished();
  const turn = await pending;
  assert.equal(turn.text, "long tool ok");
});

test("session generation increases when the saved ACP session cannot be restored", async t => {
  const dir = await temp(t);
  const ok = await fakeAgent(dir, "ok");
  const first = session(dir, ok, 1_000);
  await first.ensureReady();
  assert.equal(first.generation, 1);
  first.dispose();

  const hooks = join(dir, ".agents", "hooks.json");
  const policy = await readFile(hooks, "utf8");
  await writeFile(hooks, "{}");
  const resumed = session(dir, ok, 1_000);
  await resumed.ensureReady();
  assert.equal(await readFile(hooks, "utf8"), policy);
  assert.equal(resumed.generation, 1, "a successful session/load keeps the same memory");
  resumed.dispose();

  const failing = await fakeAgent(dir, "ok", true);
  const rebuilt = session(dir, failing, 1_000);
  t.after(() => rebuilt.dispose());
  await rebuilt.ensureReady();
  assert.equal(rebuilt.generation, 2, "a fresh session/new under the same ref is a new generation");
  const state = JSON.parse(await readFile(join(dir, "acp-state.json"), "utf8"));
  assert.equal(state.generation, 2);
});

test("slow thinking before the first response keeps the idle budget", async t => {
  const dir = await temp(t);
  const acp = session(dir, await fakeAgent(dir, "slow_first"), 200, 5_000);
  t.after(() => acp.dispose());
  const turn = await acp.prompt("think hard");
  assert.equal(turn.text, "slow but fine");
});
