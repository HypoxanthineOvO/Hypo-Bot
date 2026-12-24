import { execSync } from "node:child_process";
import type { NodeKind } from "../src/core-tools.ts";
import assert from "node:assert/strict";
import { chmod, mkdir, mkdtemp, readFile, realpath, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import type { TestContext } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { classifyInferenceError } from "../src/sdk.ts";
import { AcpNodeSession, detectAcpErrorBanner } from "../src/acp-node.ts";
import { AcpProcessHost } from "../src/acp-process.ts";

async function temp(t: TestContext) {
  const root = await mkdtemp(join(tmpdir(), "pihost-acp-shared-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  return root;
}

// A fake multi-session ACP agent. The prompt text decides the behaviour:
//   "slow:<tag>"  -> interleaved updates for <tag>, two tool calls if tag is "alpha", answers after 300ms
//   "hang:<tag>"  -> never answers until session/cancel arrives for that session
//   "crash"       -> the whole process exits
//   anything else -> answers immediately with "echo:<sessionId>"
async function fakeAgent(dir: string) {
  const script = join(dir, "agent.mjs");
  await writeFile(script, `#!${process.execPath}
import { createInterface } from "node:readline";
import { appendFileSync } from "node:fs";
const log = ${JSON.stringify(join(dir, "calls.log"))};
const record = entry => appendFileSync(log, JSON.stringify({ pid: process.pid, ...entry }) + "\\n");
record({ method: "spawn", cwd: process.cwd() });
const sessions = new Map();
const hanging = new Map();
let counter = 0;
const send = msg => process.stdout.write(JSON.stringify(msg) + "\\n");
const update = (sessionId, u) => send({ jsonrpc: "2.0", method: "session/update", params: { sessionId, update: u } });
createInterface({ input: process.stdin, crlfDelay: Infinity }).on("line", line => {
  if (!line.trim()) return;
  const req = JSON.parse(line);
  const p = req.params ?? {};
  const ref = (p.mcpServers?.[0]?.env ?? []).find(item => item.name === "HYPO_BRIDGE_SESSION_REF")?.value;
  record({ method: req.method, sessionId: p.sessionId, cwd: p.cwd, ref });
  if (req.method === "initialize") {
    send({ jsonrpc: "2.0", id: req.id, result: { protocolVersion: 1, agentCapabilities: { loadSession: true } } });
  } else if (req.method === "session/load") {
    if (p.cwd?.endsWith("/load-auth")) {
      send({ jsonrpc: "2.0", id: req.id, error: { message: "UNAUTHENTICATED (code 401): expired" } });
      return;
    }
    if (sessions.has(p.sessionId)) send({ jsonrpc: "2.0", id: req.id, result: {} });
    else send({ jsonrpc: "2.0", id: req.id, error: { message: "session not found" } });
  } else if (req.method === "session/new") {
    if (p.cwd?.endsWith("/logged-out")) {
      send({ jsonrpc: "2.0", id: req.id, error: { message: "You are not logged in" } });
      return;
    }
    const sid = "sid-" + process.pid + "-" + (++counter);
    sessions.set(sid, p.cwd);
    send({ jsonrpc: "2.0", id: req.id, result: { sessionId: sid } });
  } else if (req.method === "session/cancel") {
    const id = hanging.get(p.sessionId);
    if (id !== undefined) {
      hanging.delete(p.sessionId);
      send({ jsonrpc: "2.0", id, result: { stopReason: "cancelled" } });
    }
  } else if (req.method === "session/prompt") {
    const sid = p.sessionId;
    const text = p.prompt[0].text;
    if (!sessions.has(sid)) {
      send({ jsonrpc: "2.0", id: req.id, error: { message: "unknown session" } });
    } else if (text.includes("rpc-auth")) {
      send({ jsonrpc: "2.0", id: req.id, error: { message: "invalid_grant" } });
    } else if (text.includes("banner:")) {
      update(sid, { sessionUpdate: "agent_message_chunk", content: { type: "text", text: text.split("banner:")[1] } });
      send({ jsonrpc: "2.0", id: req.id, result: { stopReason: "end_turn" } });
    } else if (text.includes("crash")) {
      process.exit(3);
    } else if (text.includes("hang:")) {
      hanging.set(sid, req.id);
      update(sid, { sessionUpdate: "agent_message_chunk", content: { type: "text", text: "hanging" } });
    } else if (text.includes("slow:")) {
      const tag = text.slice(text.indexOf("slow:") + 5).trim();
      const used = tag === "alpha" ? 1000 : 2000;
      let step = 0;
      const tick = setInterval(() => {
        step += 1;
        update(sid, { sessionUpdate: "agent_message_chunk", content: { type: "text", text: tag + step + ";" } });
        if (tag === "alpha" && step <= 2) {
          update(sid, { sessionUpdate: "tool_call", toolCallId: "tc-" + sid + "-" + step, title: "x", status: "pending" });
          update(sid, { sessionUpdate: "tool_call_update", toolCallId: "tc-" + sid + "-" + step, status: "completed" });
        }
        if (step === 3) {
          clearInterval(tick);
          update(sid, { sessionUpdate: "usage_update", used, size: 10000 });
          send({ jsonrpc: "2.0", id: req.id, result: { stopReason: "end_turn" } });
        }
      }, 100);
    } else {
      update(sid, { sessionUpdate: "agent_message_chunk", content: { type: "text", text: "echo:" + sid } });
      send({ jsonrpc: "2.0", id: req.id, result: { stopReason: "end_turn" } });
    }
  }
});
`);
  await chmod(script, 0o700);
  return script;
}

async function calls(dir: string): Promise<Array<{ method: string; pid: number; sessionId?: string; cwd?: string; ref?: string }>> {
  const raw = await readFile(join(dir, "calls.log"), "utf8").catch(() => "");
  return raw.split("\n").filter(Boolean).map(line => JSON.parse(line));
}

async function fixture(t: TestContext) {
  const root = await temp(t);
  const binary = await fakeAgent(root);
  const host = new AcpProcessHost();
  t.after(() => host.closeAll());
  const provider = { prefix: "fake", binary, args: [], env: {}, legacy: false };
  const make = async (name: string, maxSteps: number | null = null, nodeKind: NodeKind = "director") => {
    const dir = join(root, "nodes", name);
    await mkdir(dir, { recursive: true });
    const session = new AcpNodeSession({
      ref: "pi_" + name.padEnd(32, name[0]), dir, modelId: "default", systemPrompt: "sys", tools: [], maxSteps, nodeKind,
      hostEndpoint: { authToken: "x".repeat(32), port: 1 },
      provider, processHost: host,
      promptIdleTimeoutMs: 5_000, promptSilenceTimeoutMs: 2_000, promptMaxTimeoutMs: 20_000,
    });
    t.after(() => session.dispose());
    return { session, dir, nodeKind, ref: "pi_" + name.padEnd(32, name[0]) };
  };
  return { root, host, provider, make, director: () => host.get(provider, { nodeKind: "director", dir: root }) };
}

test("ACP isolates roles and chat media directories and reclaims retired chats", async t => {
  const f = await fixture(t);
  const nodes = await Promise.all((["director", "director", "manager", "manager", "chat", "chat"] as const)
    .map((nodeKind, i) => f.make("node" + i, null, nodeKind)));
  await Promise.all(nodes.map(node => node.session.ensureReady()));
  const processes = nodes.map(node => f.host.get(f.provider, node));
  assert.equal(processes[0], processes[1]);
  assert.equal(processes[2], processes[3]);
  assert.equal(new Set(processes).size, 4);
  assert.equal(f.host.size, 4);
  const log = await calls(f.root);
  assert.equal(log.filter(item => item.method === "initialize").length, 4);
  for (const [i, node] of nodes.entries()) {
    const pid = processes[i].pid;
    assert.ok(pid);
    assert.equal(log.find(item => item.method === "session/new" && item.cwd === node.dir)?.pid, pid);
    if (node.nodeKind === "chat") {
      assert.equal(log.find(item => item.method === "spawn" && item.pid === pid)?.cwd, await realpath(node.dir));
    }
  }
  nodes[4].session.dispose();
  assert.equal(processes[4].running, false);
  assert.equal(processes[5].running, true);
  assert.equal(f.host.size, 3);
  f.host.closeAll();
  for (const node of nodes) node.session.dispose();
  assert.equal(f.host.size, 0);
  assert.ok(processes.every(proc => !proc.running));
});

test("two director sessions in different directories share one ACP process and one initialize", async t => {
  const f = await fixture(t);
  const a = await f.make("alpha");
  const b = await f.make("beta");
  await Promise.all([a.session.ensureReady(), b.session.ensureReady()]);
  const ra = await a.session.prompt("hello");
  const rb = await b.session.prompt("hello");
  assert.notEqual(ra.text, rb.text, "each session answers with its own sessionId");

  const log = await calls(f.root);
  assert.equal(log.filter(item => item.method === "spawn").length, 1);
  assert.equal(log.filter(item => item.method === "initialize").length, 1);
  assert.equal(f.director().spawnCount, 1);
  const created = log.filter(item => item.method === "session/new");
  assert.equal(created.length, 2);
  assert.deepEqual(new Set(created.map(item => item.cwd)), new Set([a.dir, b.dir]));
  assert.deepEqual(new Set(created.map(item => item.ref)), new Set([a.ref, b.ref]));
  assert.equal(new Set(log.map(item => item.pid)).size, 1);
  assert.equal(a.session.generation, 1);
  assert.equal(b.session.generation, 1);
});

test("concurrent prompts on the shared process receive only their own updates and tool calls", async t => {
  const f = await fixture(t);
  const a = await f.make("alpha", 1);
  const b = await f.make("beta", 1);
  const [ra, rb] = await Promise.all([a.session.prompt("slow:alpha"), b.session.prompt("slow:beta")]);
  assert.equal(ra.text, "alpha1;alpha2;alpha3;");
  assert.equal(rb.text, "beta1;beta2;beta3;");
  assert.equal(ra.hitStepLimit, true, "alpha's two tool calls exceed its step limit");
  assert.equal(rb.hitStepLimit, false, "alpha's tool calls must not count against beta");
  assert.equal(a.session.getContextUsage()?.used, 1000);
  assert.equal(b.session.getContextUsage()?.used, 2000);

  const log = await calls(f.root);
  const prompts = log.filter(item => item.method === "session/prompt");
  assert.equal(new Set(prompts.map(item => item.sessionId)).size, 2);
  const cancels = log.filter(item => item.method === "session/cancel");
  const alphaSid = prompts.find(item => item.sessionId && cancels.some(c => c.sessionId === item.sessionId))?.sessionId;
  assert.ok(cancels.length >= 1 && cancels.every(item => item.sessionId === alphaSid),
    "the step-limit cancel only targets alpha's session");
});

test("disposing one session cancels only its own turn and leaves the other running", async t => {
  const f = await fixture(t);
  const a = await f.make("alpha");
  const b = await f.make("beta");
  await Promise.all([a.session.ensureReady(), b.session.ensureReady()]);
  const pid = f.director().pid;

  const hanging = a.session.prompt("hang:alpha");
  const running = b.session.prompt("slow:beta");
  await delay(120);
  a.session.dispose();
  await assert.rejects(hanging, /disposed/);
  const rb = await running;
  assert.equal(rb.text, "beta1;beta2;beta3;");

  const shared = f.director();
  assert.equal(shared.pid, pid, "the shared process is not killed");
  assert.equal(shared.spawnCount, 1);
  const again = await b.session.prompt("hello");
  assert.match(again.text, /^echo:sid-/);

  const log = await calls(f.root);
  const cancels = log.filter(item => item.method === "session/cancel");
  assert.equal(cancels.length, 1);
  const betaSid = log.find(item => item.method === "session/prompt" && item.sessionId && again.text.endsWith(item.sessionId))?.sessionId;
  assert.notEqual(cancels[0].sessionId, betaSid);
});

test("a crashed shared process rejects in-flight turns and the next request respawns with a new generation", async t => {
  const f = await fixture(t);
  const a = await f.make("alpha");
  const b = await f.make("beta");
  await Promise.all([a.session.ensureReady(), b.session.ensureReady()]);
  assert.equal(a.session.generation, 1);
  assert.equal(b.session.generation, 1);

  const waiting = b.session.prompt("hang:beta");
  await delay(50);
  await assert.rejects(a.session.prompt("crash"), /exited/);
  await assert.rejects(waiting, /exited/);

  const after = await a.session.prompt("hello");
  assert.match(after.text, /^echo:sid-/);
  const shared = f.director();
  assert.equal(shared.spawnCount, 2);
  assert.equal(a.session.generation, 2, "the old session cannot be restored in the new process");
  const state = JSON.parse(await readFile(join(a.dir, "acp-state.json"), "utf8"));
  assert.equal(state.generation, 2);

  const rb = await b.session.prompt("hello");
  assert.notEqual(rb.text, after.text);
  assert.equal(b.session.generation, 2);
  assert.equal(shared.spawnCount, 2, "both sessions reattach to the same respawned process");

  const log = await calls(f.root);
  assert.equal(log.filter(item => item.method === "spawn").length, 2);
  assert.equal(log.filter(item => item.method === "initialize").length, 2);
});

test("stdin backpressure waits for drain, skips forgotten frames, and never waits for the first prompt reply", async t => {
  const f = await fixture(t);
  const shared = f.director();
  await shared.start();
  const first = await shared.request("session/new", {}).promise;
  const second = await shared.request("session/new", {}).promise;
  const { stdin } = (shared as unknown as { proc: { stdin: import("node:stream").Writable } }).proc;
  const original = stdin.write.bind(stdin);
  const sent: string[] = [];
  t.mock.method(stdin, "write", (line: string) => {
    sent.push(JSON.parse(line).params.sessionId);
    const writable = original(line);
    return sent.length > 1 && writable;
  });
  const prompt = (sessionId: unknown, text: string) =>
    shared.request("session/prompt", { sessionId, prompt: [{ type: "text", text }] }, 3000);
  const hanging = prompt(first.sessionId, "hang:slow");
  const stale = shared.send("session/prompt", { sessionId: "expired" });
  shared.forget(stale.id);
  const quick = prompt(second.sessionId, "quick");
  assert.deepEqual(sent, [first.sessionId]);
  stdin.emit("drain");
  assert.deepEqual(sent, [first.sessionId, second.sessionId]);
  assert.equal((await quick.promise).stopReason, "end_turn");
  shared.notify("session/cancel", { sessionId: first.sessionId });
  assert.equal((await hanging.promise).stopReason, "cancelled");
});

for (const kind of ["director", "manager", "chat"] as const) {
  test(`ACP ${kind} installs a runnable PreToolUse policy`, async t => {
    const f = await fixture(t);
    const { session, dir } = await f.make(kind, null, kind);
    await session.ensureReady();
    const config = JSON.parse(await readFile(join(dir, ".agents", "hooks.json"), "utf8"));
    assert.deepEqual(Object.keys(config), ["hypo-node-policy"]);
    const [rule] = config["hypo-node-policy"].PreToolUse;
    assert.equal(rule.matcher, kind === "chat" ? "*" :
      "^(schedule|manage_task|invoke_subagent|define_subagent|manage_subagents|run_workflow|swarm|send_message|ask_question|run_command)$");
    const [hook] = rule.hooks;
    assert.equal(hook.type, "command");
    assert.equal(hook.timeout, 15);
    const check = (name: string, reason?: RegExp, args = {}) => {
      if (reason && rule.matcher !== "*") assert.match(name, new RegExp(rule.matcher));
      const output = execSync(hook.command, { cwd: dir, encoding: "utf8",
        input: JSON.stringify({ toolCall: { name, args } }) });
      const result = JSON.parse(output);
      assert.equal(output, JSON.stringify(result) + "\n");
      if (reason) {
        assert.match(result.reason, reason);
        assert.deepEqual(result, { decision: "deny", reason: result.reason });
      } else assert.deepEqual(result, { decision: "allow" });
    };
    for (const name of ["schedule", "manage_task"]) check(name, /task.open.*task.update/);
    for (const name of ["invoke_subagent", "define_subagent", "manage_subagents", "run_workflow", "swarm", "send_message"])
      check(name, /worker.spawn/);
    check("ask_question", /outbox.send.*ask.owner/);
    const local = kind === "chat" ? /route.handoff/ : undefined;
    for (const name of ["run_command", "edit_file", "write_file", "write_to_file", "replace_file_content"])
      check(name, local);
    for (const IsDaemon of [true, "true"]) check("run_command", local ?? /worker.spawn/, { IsDaemon });
    check("run_command", local, { IsDaemon: false });
    for (const name of ["finish", "update_focus", "update_steps", "mcp_hypo_core_archive__read",
      "mcp_hypo_core_38d77070_outbox__send"]) check(name);
    for (const ServerName of ["hypo_core", "hypo_core_38d77070", '"hypo_core_38d77070"'])
      check("call_mcp_tool", undefined, { ServerName, ToolName: "archive__read", Arguments: {} });
    for (const ServerName of ["passbridge", "hypo-mail", "hypo-browser", '"hypo_corex"', undefined])
      check("call_mcp_tool", local, { ServerName });
    for (const name of ["list_resources", "read_resource", "mcp_passbridge_list", "mcp_hypo_corex_read",
      "list_dir", "grep_search", "view_file", "search_web", "unknown_tool"]) check(name, local);
    if (kind === "chat") {
      const media = join(dir, "media");
      await mkdir(media);
      const path = join(media, "img.png");
      await writeFile(path, "");
      check("read_file", undefined, { Path: path });
      for (const alias of ["path", "AbsolutePath", "TargetFile", "FilePath", "file_path"])
        check("read_file", undefined, { [alias]: path });
      const jpeg = join(media, "img.JpEg");
      await writeFile(jpeg, "");
      check("read_file", undefined, { Path: jpeg, StartLine: 1, EndLine: 2, ByteOffset: 0 });
      const outside = join(dir, "outside.png");
      await writeFile(outside, "");
      await symlink(outside, join(media, "link.png"));
      for (const Path of [media + "/../acp-state.json", media + "/../outside.png", join(media, "link.png")])
        check("read_file", /route.handoff/, { Path, AbsolutePath: path });
      check("read_file", /route.handoff/, { Path: media + "/../acp-state.json" });
    } else check("read_file");
  });
}

test("ACP error banners are short standalone warnings", () => {
  for (const message of [
    "Authentication expired. Please log back in.",
    "UNAUTHENTICATED (code 401): Request had invalid authentication credentials...",
    "PERMISSION_DENIED (code 403): forbidden",
    "You are not logged into Antigravity.",
    "Please sign in",
    "invalid_grant",
  ]) {
    assert.deepEqual(detectAcpErrorBanner(" ⚠ " + message), { kind: "auth", message });
  }
  for (const message of [
    "INVALID_ARGUMENT (code 400): Request contains an invalid argument.",
    "RESOURCE_EXHAUSTED (code 429): quota exceeded",
  ]) {
    assert.deepEqual(detectAcpErrorBanner("⚠️ " + message), { kind: "provider", message });
  }
  for (const message of ["not logged in", "You are not logged into Antigravity.", "not signed in", "please log in", "please log back in", "Please sign in",
    "UNAUTHENTICATED", "invalid_grant", "PERMISSION_DENIED"]) {
    assert.equal(classifyInferenceError(new Error(message)), "upstream_auth");
  }
  assert.equal(classifyInferenceError(new Error("403 rate limit exceeded")), "rate_limited");
  const banner = "⚠ Authentication expired. Please log back in.";
  for (const reply of [
    "遇到这个提示请重新登录：" + banner,
    banner + "\n\n处理方法如下",
    "⚠ 注意保存",
    "⚠ 该接口返回 403，请检查 token",
    "⚠ 该 API 有 rate limit",
    banner + "x".repeat(1000),
  ]) {
    assert.equal(detectAcpErrorBanner(reply), undefined);
  }
});

test("ACP auth errors during session/load propagate without falling back to session/new", async t => {
  const f = await fixture(t);
  const { session, dir } = await f.make("load-auth");
  await writeFile(join(dir, "acp-state.json"), JSON.stringify({ sessionId: "saved-sid", generation: 2 }));
  const shared = f.director();
  await assert.rejects(session.ensureReady(), /UNAUTHENTICATED/);
  assert.equal(shared.running, false);
  const methods = (await calls(f.root)).map(call => call.method);
  assert.ok(methods.includes("session/load"));
  assert.ok(!methods.includes("session/new"));
});

test("ACP auth errors during session/new and prompt retire the process, provider errors keep it", async t => {
  const f = await fixture(t);
  const loggedOut = await f.make("logged-out");
  const shared = f.director();
  await assert.rejects(loggedOut.session.ensureReady(), /not logged in/);
  assert.equal(shared.running, false);
  const { session } = await f.make("ready");
  await assert.rejects(session.prompt("banner:⚠ INVALID_ARGUMENT (code 400): bad request"), /ACP provider error/);
  assert.equal(shared.running, true);
  const epoch = shared.epoch;
  await assert.rejects(session.prompt("rpc-auth"), /invalid_grant/);
  assert.equal(shared.running, false);
  assert.match((await session.prompt("ok")).text, /^echo:/);
  assert.equal(shared.epoch, epoch + 1);
});

test("ACP expiry lets a busy peer finish before replacing the shared process", async t => {
  const f = await fixture(t);
  const a = await f.make("first");
  const b = await f.make("second");
  await Promise.all([a.session.ensureReady(), b.session.ensureReady()]);
  const shared = f.director();
  const epoch = shared.epoch;
  const slow = b.session.prompt("slow:beta");
  await assert.rejects(a.session.prompt("banner:⚠ Authentication expired."), /ACP authentication error/);
  assert.equal(shared.running, true);
  assert.equal((await slow).text, "beta1;beta2;beta3;");
  await b.session.ensureReady();
  assert.equal(shared.epoch, epoch + 1);
});

test("ACP expiry retires an idle shared process even without a following turn", async t => {
  const f = await fixture(t);
  const a = await f.make("first");
  const b = await f.make("second");
  await Promise.all([a.session.ensureReady(), b.session.ensureReady()]);
  const slow = b.session.prompt("slow:beta");
  await assert.rejects(a.session.prompt("banner:⚠ Authentication expired."), /ACP authentication error/);
  await slow;
  await delay(1_050);
  assert.equal(f.director().running, false);
});
