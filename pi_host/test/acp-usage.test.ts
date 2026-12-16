import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { createServer } from "node:http";
import { chmod, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import type { TestContext } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { InMemoryCredentialStore } from "@earendil-works/pi-ai";
import { ModelRuntime } from "@earendil-works/pi-coding-agent";
import { createHost } from "../src/http.ts";
import { TOOLS_BY_KIND } from "../src/core-tools.ts";
import type { NodeSpec } from "../src/nodes.ts";

async function temp(t: TestContext) {
  const root = await mkdtemp(join(tmpdir(), "pihost-acp-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  return root;
}

async function listening(server: ReturnType<typeof createServer>) {
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert(address && typeof address !== "string");
  return `http://127.0.0.1:${address.port}`;
}

test("ACP node captures usage_update and exposes context_usage on status", async t => {
  const dataDir = await temp(t);
  const fakeAgy = join(dataDir, "fake-agy.mjs");
  await writeFile(fakeAgy, `#!${process.execPath}
import { createInterface } from "node:readline";
import { writeFileSync } from "node:fs";
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", line => {
  if (!line.trim()) return;
  const req = JSON.parse(line);
  if (req.method === "initialize") {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: req.id, result: { protocolVersion: 1 } }) + "\\n");
  } else if (req.method === "session/new") {
    writeFileSync(new URL("./system-prompt.txt", import.meta.url), req.params._meta.antigravity.systemPrompt.append);
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: req.id, result: { sessionId: "acp-sess-1" } }) + "\\n");
  } else if (req.method === "session/set_model") {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: req.id, result: {} }) + "\\n");
  } else if (req.method === "session/prompt") {
    process.stdout.write(JSON.stringify({
      jsonrpc: "2.0", method: "session/update",
      params: { sessionId: "acp-sess-1", update: { sessionUpdate: "agent_message_chunk", content: { type: "text", text: "ok" } } },
    }) + "\\n");
    process.stdout.write(JSON.stringify({
      jsonrpc: "2.0", method: "session/update",
      params: { sessionId: "acp-sess-1", update: { sessionUpdate: "usage_update", used: 64000, size: 100000 } },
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
  const auth = randomBytes(32).toString("base64url");
  const nodeSecret = randomBytes(32).toString("base64url");
  const host = createHost({
    dataDir, agentDir: dataDir, skillsDir: join(dataDir, "skills"), runtime, commands: {}, auth,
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

  const rpc = async (path: string, body?: unknown) => {
    const response = await fetch(endpoint + path, {
      method: body ? "POST" : "GET",
      headers: { authorization: "Bearer " + auth, "content-type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
    assert.equal(response.status, path.endsWith("/deliveries") ? 202 : 200);
    return response.json() as Promise<Record<string, unknown>>;
  };

  const guide = "Verify evidence first.";
  const metadata = { node: { id: "nd_acp", places: ["test-place"] }, tools: ["context.messages"] };
  const spec: NodeSpec = {
    ref: "pi_" + "c".repeat(32),
    node_id: "nd_acp",
    node_kind: "chat",
    model: "agy-acp/gemini-4-hydrogen-medium",
    bootstrap: { instructions: "Test ACP usage tracking.\n" + guide, guides: [guide], ...metadata },
    core_endpoint: coreEndpoint,
    max_steps: 10,
    tools: TOOLS_BY_KIND.chat.map(name => ({
      name, description: name, parameters: { type: "object", properties: {}, additionalProperties: false },
    })),
  };

  await rpc("/v1/sessions", { ...spec, mode: "node", node_token: nodeSecret });
  await rpc(`/v1/sessions/${spec.ref}/deliveries`, { delivery: { id: "dlv_1", node_id: "nd_acp" } });

  for (let i = 0; i < 100; i++) {
    const d = await rpc(`/v1/sessions/${spec.ref}/deliveries/dlv_1`);
    if (d.status === "finished") break;
    await delay(30);
  }
  const status = await rpc(`/v1/sessions/${spec.ref}/status`);
  assert.equal(status.status, "idle");
  const usage = status.context_usage as Record<string, unknown>;
  assert.equal(usage.used, 64000);
  assert.equal(usage.size, 100000);
  assert.equal(usage.ratio, 0.64);
  assert.equal(typeof usage.updated_at, "string");
  const prompt = await readFile(join(dataDir, "system-prompt.txt"), "utf8");
  assert.equal(prompt.split(guide).length, 2);
  assert.ok(prompt.includes("hypo_core MCP"));
  assert.ok(prompt.endsWith(JSON.stringify(metadata)));
});

test("configured ACP uses executable arguments, environment, and standard model selection", async t => {
  const { AcpNodeSession } = await import("../src/acp-node.ts");
  const { parseAcpProviders, resolveAcpRoute } = await import("../src/acp-providers.ts");
  const { createProviderRuntime } = await import("../src/provider.ts");
  const directory = await temp(t);
  const script = join(directory, "agent.mjs");
  await writeFile(script, `
import assert from "node:assert/strict";
import { createInterface } from "node:readline";
assert.equal(process.argv[2], "--stdio");
assert.equal(process.env.TEST_ACP_OPTION, "configured");
const rl = createInterface({ input: process.stdin });
rl.on("line", line => {
  const req = JSON.parse(line);
  let result = {};
  if (req.method === "initialize") {
    result = { protocolVersion: 1 };
  } else if (req.method === "session/new") {
    assert.equal(req.params._meta, undefined);
    assert.equal(req.params.mcpServers[0].name, "hypo_core");
    result = { sessionId: "configured-session",
      configOptions: [{ id: "select-model", category: "model", currentValue: "old-model" }] };
  } else if (req.method === "session/set_config_option") {
    assert.deepEqual(req.params, { sessionId: "configured-session", configId: "select-model", value: "model/new" });
  } else if (req.method === "session/prompt") {
    assert.equal(req.params.prompt[0].text, "Configured system instructions.\\n\\nCurrent delivery");
    console.log(JSON.stringify({ jsonrpc: "2.0", method: "session/update",
      params: { sessionId: "configured-session", update: {
        sessionUpdate: "agent_message_chunk", content: { type: "text", text: "processed" },
      } },
    }));
    result = { stopReason: "end_turn" };
  } else {
    assert.fail(req.method);
  }
  console.log(JSON.stringify({ jsonrpc: "2.0", id: req.id, result }));
});
`);
  const providers = parseAcpProviders(JSON.stringify([{
    prefix: "external-acp/", binary: process.execPath, args: [script, "--stdio"], env: { TEST_ACP_OPTION: "configured" },
  }]));
  const route = resolveAcpRoute("external-acp/model/new", providers);
  assert.ok(route);
  const runtime = await createProviderRuntime({});
  for (const standard of ["openai", "anthropic", "google"]) {
    assert.ok(runtime.getModels(standard).length > 0);
  }
  const session = new AcpNodeSession({
    ...route, ref: "fixture", dir: directory, tools: [], hostEndpoint: { port: 1 },
    systemPrompt: "Configured system instructions.",
  });
  t.after(() => session.dispose());
  assert.deepEqual(await session.prompt("Current delivery"), { text: "processed", hitStepLimit: false });
});
