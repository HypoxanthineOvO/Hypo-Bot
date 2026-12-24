import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { parseAcpProviders } from "../src/acp-providers.ts";
import { createProviderRuntime } from "../src/provider.ts";
import { classifyInferenceError, usableFallbacks } from "../src/sdk.ts";

const provider = "google-ai-ultra";
const ids = ["gemini-3.5-flash-lite", "gemini-4-carbon", "gemini-4-hydrogen", "gemini-4-neon"];

test("Pi keeps credentials in memory unless a dedicated auth file is selected", async t => {
  const root = await mkdtemp(join(tmpdir(), "pi-auth-"));
  const original = process.env.PI_CODING_AGENT_DIR;
  t.after(async () => {
    if (original === undefined) delete process.env.PI_CODING_AGENT_DIR;
    else process.env.PI_CODING_AGENT_DIR = original;
    await rm(root, { recursive: true, force: true });
  });
  process.env.PI_CODING_AGENT_DIR = root;
  const fixture = JSON.stringify({
    [provider]: { type: "oauth", access: randomUUID(), refresh: randomUUID(), expires: Date.now() + 3600000 },
  });
  await writeFile(join(root, "auth.json"), fixture, { mode: 0o600 });
  for (const path of [undefined, "   "]) {
    const runtime = await createProviderRuntime({ HYPO_PI_AUTH_PATH: path });
    assert.deepEqual(await runtime.listCredentials(), []);
  }

  const path = join(root, "dedicated.json");
  await writeFile(path, fixture, { mode: 0o600 });
  const runtime = await createProviderRuntime({ HYPO_PI_AUTH_PATH: path });
  assert.deepEqual(await runtime.listCredentials(), [{ providerId: provider, type: "oauth" }]);
  assert.deepEqual((await runtime.getAvailable(provider)).map(model => model.id).sort(), ids);
  for (const id of ids) {
    const model = runtime.getModel(provider, id);
    assert.equal(model?.provider, provider);
    assert.equal(model?.api, "google-interactions");
  }
  assert.ok(await runtime.getAuth(provider));
  // Pi logout only updates the local store. Check persistence and the untouched default file.
  await runtime.logout(provider);
  await runtime.settleCredentialWrites();
  assert.deepEqual(Object.keys(JSON.parse(await readFile(path, "utf8"))), []);
  assert.ok((await readFile(join(root, "auth.json"), "utf8")) === fixture);
  await writeFile(path, fixture);
  assert.equal((await runtime.listCredentials()).length, 1);
  await writeFile(path, "{}");
  assert.deepEqual(await runtime.listCredentials(), []);
});

test("Ultra fallback stays within its quota pool and its name cannot be overridden", async () => {
  const runtime = await createProviderRuntime({});
  const primary = provider + "/gemini-4-hydrogen";
  const alternate = provider + "/gemini-4-neon";
  const other = runtime.getModels("google")[0];
  assert.ok(other);
  assert.deepEqual(usableFallbacks(runtime, primary, [
    "google/" + other.id, alternate, primary, provider + "/missing",
  ]), [alternate]);
  assert.deepEqual(usableFallbacks(runtime, "google/" + other.id, [alternate]), []);
  assert.throws(() => parseAcpProviders(JSON.stringify([{ prefix: provider, binary: "acp" }])), /Invalid ACP/);
  await assert.rejects(createProviderRuntime({
    HYPO_PI_COMPAT_PROVIDERS: JSON.stringify([{ name: provider }]),
  }), /provider name is invalid/);
});

test("missing Ultra credentials are classified as an authentication error", () => {
  assert.equal(classifyInferenceError(new Error("No credentials for google-ai-ultra")), "upstream_auth");
});

test("ACP silence and network disconnects keep distinct error categories", () => {
  assert.equal(classifyInferenceError(new Error("ACP session/prompt silent for 45000ms")), "upstream_timeout");
  assert.equal(classifyInferenceError(new Error('Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent": net/http: TLS handshake timeout')), "upstream_timeout");
  assert.equal(classifyInferenceError(new Error('Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": EOF')), "upstream_network");
  assert.equal(classifyInferenceError(new Error("fetch failed: connect ECONNREFUSED 127.0.0.1:18320")), "upstream_network");
  assert.equal(classifyInferenceError(new Error("Unexpected EOF while parsing JSON")), "inference_failed");
});
