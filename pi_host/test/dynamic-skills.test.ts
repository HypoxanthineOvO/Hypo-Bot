import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import {
  existsSync, linkSync, lstatSync, mkdirSync, readFileSync, readlinkSync, renameSync, rmdirSync, symlinkSync, unlinkSync,
  writeFileSync,
} from "node:fs";
import { mkdtemp, readdir, rm } from "node:fs/promises";
import { homedir, tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { test } from "node:test";
import type { TestContext } from "node:test";
import {
  fauxAssistantMessage, fauxProvider, fauxToolCall, getCurrentTools, InMemoryCredentialStore,
} from "@earendil-works/pi-ai";
import { ModelRuntime } from "@earendil-works/pi-coding-agent";
import {
  archiveDynamicSkill, assertDynamicSkillsRoot, draftDynamicSkill, listDynamicSkillIndex, loadDynamicSkill,
  publishDynamicSkillVersion, restoreDynamicSkill, rollbackDynamicSkill, validateSkillMarkdown,
  validateSkillName,
} from "../src/dynamic-skills.ts";
import { frontendSkillIndex } from "../src/worker-tools.ts";
import { createHost } from "../src/http.ts";

async function temp(t: TestContext) {
  const directory = await mkdtemp(join(tmpdir(), "pihost-dynamic-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  return directory;
}

function files(name: string, version: string) {
  return {
    "SKILL.md": `---\nname: ${name}\ndescription: "Checks the status for ${version}."\n---\n\nPrivate manual ${version}.\n`,
    "references/details.txt": `Reference material ${version}`,
  };
}

test("publishes immutable versions and switches the current symlink with rename", async t => {
  const root = join(await temp(t), "dynamic");
  const pointer = join(root, "status", "current");
  assert.deepEqual(listDynamicSkillIndex(root), []);
  assert.equal(existsSync(root), false);
  assert.equal(publishDynamicSkillVersion(root, "status", "v1.0", files("status", "v1")).previous_version, null);
  assert.equal(readlinkSync(pointer), "versions/v1.0");
  const originalInode = lstatSync(pointer).ino;
  const revision = publishDynamicSkillVersion(root, "status", "v2", files("status", "v2"));
  assert.deepEqual([revision.previous_version, revision.current_version], ["v1.0", "v2"]);
  assert.equal(readlinkSync(pointer), "versions/v2");
  assert.notEqual(lstatSync(pointer).ino, originalInode);
  assert.throws(() => publishDynamicSkillVersion(root, "status", "v1.0", files("status", "changed")), /already exists/);
  assert.equal(loadDynamicSkill(root, "status").content, files("status", "v2")["SKILL.md"]);

  const result = rollbackDynamicSkill(root, "status");
  assert.deepEqual([result.current_version, result.previous_version], ["v1.0", "v2"]);
  assert.equal(readlinkSync(pointer), "versions/v1.0");
  const loaded = loadDynamicSkill(root, "status");
  assert.deepEqual(loaded.files, ["SKILL.md", "references/details.txt"]);
  assert.equal(loaded.content, files("status", "v1")["SKILL.md"]);
  assert.equal(loaded.use_count, 2);
  assert.ok(loaded.last_used_at);
  assert.deepEqual(listDynamicSkillIndex(root), [{
    name: "status", description: "Checks the status for v1.", version: "v1.0", last_used_at: loaded.last_used_at,
    use_count: 2, skill_dir: join(root, "status", "versions", "v1.0"),
  }]);

  writeFileSync(join(root, "status", "versions", "v2", "SKILL.md"), "# Damaged");
  assert.throws(() => rollbackDynamicSkill(root, "status"), /frontmatter/);
  assert.equal(readlinkSync(pointer), "versions/v1.0");
});

test("rejects invalid manifests and paths including current, skill and auxiliary links", async t => {
  const outer = await temp(t);
  const root = join(outer, "dynamic");
  const outsideFile = join(outer, "outside");
  writeFileSync(outsideFile, files("status", "outside")["SKILL.md"]);
  for (const name of ["", "../status", "_archived", "a/b", "bad\n", "A", "a".repeat(65)]) {
    assert.equal(validateSkillName(name), false);
  }
  assert.throws(() => validateSkillMarkdown("---\nname: status\ndescription: 42\n---", "status"), /description/);
  assert.throws(() => validateSkillMarkdown("---\nname: status\ndescription: one\ndescription: two\n---", "status"), /YAML/);
  assert.equal(validateSkillMarkdown("\uFEFF---\r\nname: on\r\ndescription: >-\r\n  First line\r\n  second line\r\n---\r\nManual", "on").description,
    "First line second line");
  const valid = files("status", "v1");
  for (const path of ["../outside", "/absolute", "references/../../outside", "references\\outside", "references//notes"]) {
    assert.throws(() => publishDynamicSkillVersion(root, "status", "v1", { ...valid, [path]: "bad" }), /file path/);
  }
  assert.throws(() => publishDynamicSkillVersion(root, "status", "../v1", valid), /version/);
  assert.throws(() => listDynamicSkillIndex(join(outer, "Hypo-Skills")), /protected/);
  assert.throws(() => assertDynamicSkillsRoot(join(outer, "pub", "sub"), join(outer, "pub")), /protected/);
  assert.equal(assertDynamicSkillsRoot(join(outer, "data-real", "dynamic-skills"), join(outer, "pub")),
    join(outer, "data-real", "dynamic-skills"));
  assert.throws(() => listDynamicSkillIndex(join(homedir(), ".agents", "skills")), /protected/);
  const rootAlias = join(outer, "alias");
  symlinkSync(outer, rootAlias);
  assert.throws(() => listDynamicSkillIndex(join(rootAlias, "missing")), /symlinks/);

  publishDynamicSkillVersion(root, "status", "v1", valid);
  const skill = join(root, "status");
  const pointer = join(skill, "current");
  unlinkSync(pointer);
  symlinkSync("../../", pointer);
  assert.deepEqual(listDynamicSkillIndex(root), []);
  assert.throws(() => loadDynamicSkill(root, "status"), /target/);
  unlinkSync(pointer);
  symlinkSync("versions/alias", pointer);
  symlinkSync(outer, join(skill, "versions", "alias"));
  assert.throws(() => loadDynamicSkill(root, "status"), /directory/);

  unlinkSync(pointer);
  symlinkSync("versions/v1", pointer);
  const dir = join(skill, "versions", "v1");
  const side = join(dir, "escape");
  symlinkSync(outsideFile, side);
  assert.throws(() => loadDynamicSkill(root, "status"), /link/);
  unlinkSync(side);
  linkSync(outsideFile, side);
  assert.throws(() => loadDynamicSkill(root, "status"), /link/);
  unlinkSync(side);
  const markdown = join(dir, "SKILL.md");
  unlinkSync(markdown);
  symlinkSync(outsideFile, markdown);
  assert.deepEqual(listDynamicSkillIndex(root), []);
  assert.throws(() => loadDynamicSkill(root, "status"), /file/);
  symlinkSync(skill, join(root, "alias"));
  assert.throws(() => archiveDynamicSkill(root, "alias", "retire"), /directory/);
  assert.equal(readFileSync(outsideFile, "utf8"), files("status", "outside")["SKILL.md"]);
});

test("moves the complete skill into an archive and restores its relative pointer", async t => {
  const root = await temp(t);
  publishDynamicSkillVersion(root, "status", "v1", files("status", "v1"));
  publishDynamicSkillVersion(root, "status", "v2", files("status", "v2"));
  const record = archiveDynamicSkill(root, "status", "retired");
  const archived = join(root, "_archived", record.archive_name);
  assert.deepEqual(listDynamicSkillIndex(root), []);
  assert.equal(existsSync(join(root, "status")), false);
  assert.equal(readlinkSync(join(archived, "current")), "versions/v2");
  assert.equal(readFileSync(join(archived, "versions", "v1", "SKILL.md"), "utf8"), files("status", "v1")["SKILL.md"]);
  assert.deepEqual(JSON.parse(readFileSync(join(archived, ".archive.json"), "utf8")), record);
  assert.throws(() => restoreDynamicSkill(root, "../status"), /archive name/);
  assert.equal(restoreDynamicSkill(root, record.archive_name).name, "status");
  assert.equal(existsSync(archived), false);
  assert.equal(rollbackDynamicSkill(root, "status").current_version, "v1");
});

test("a failed publication retains the active version and allows a retry", async t => {
  const root = await temp(t);
  const dir = join(root, "status");
  const meta = join(dir, "meta.json");
  const backup = join(dir, "metadata.backup");
  publishDynamicSkillVersion(root, "status", "v1", files("status", "v1"));
  renameSync(meta, backup);
  mkdirSync(meta);
  assert.throws(() => publishDynamicSkillVersion(root, "status", "v2", files("status", "v2")), /metadata path/);
  assert.equal(readlinkSync(join(dir, "current")), "versions/v1");
  assert.equal(existsSync(join(dir, "versions", "v2")), false);
  rmdirSync(meta);
  renameSync(backup, meta);
  assert.equal(publishDynamicSkillVersion(root, "status", "v2", files("status", "v2")).previous_version, "v1");
});

async function fixture(t: TestContext, enabled = true) {
  const dataDir = await temp(t);
  const root = join(dataDir, "dynamic");
  const runtime = await ModelRuntime.create({
    credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
  });
  const faux = fauxProvider({ provider: "test", models: [{ id: "model", contextWindow: 32_000, maxTokens: 2048 }] });
  runtime.registerNativeProvider(faux.provider);
  const auth = randomBytes(32).toString("base64url");
  const host = createHost({ dataDir, agentDir: dataDir, skillsDir: join(dataDir, "shared"),
    runtime, commands: {}, auth, dynamicSkillsDir: enabled ? root : undefined });
  await new Promise<void>(resolve => host.server.listen(0, "127.0.0.1", resolve));
  const address = host.server.address();
  assert(address && typeof address !== "string");
  const endpoint = `http://127.0.0.1:${address.port}`;
  t.after(async () => {
    await host.stop();
    await new Promise<void>(resolve => host.server.close(() => resolve()));
  });
  async function request(path: string, options: { body?: unknown; authenticated?: boolean; status?: number; method?: string } = {}) {
    const { body, authenticated = true, status = 200, method = body === undefined ? "GET" : "POST" } = options;
    const response = await fetch(endpoint + path, {
      method,
      headers: { "content-type": "application/json", ...(authenticated ? { authorization: "Bearer " + auth } : {}) },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const content = await response.text();
    assert.equal(response.status, status, content);
    return content;
  }
  return { root, faux, request, endpoint, dataDir };
}

const catalog = "/v1/dynamic-skills";

test("dynamic skill HTTP routes require Bearer authorization and apply changes immediately", async t => {
  const { request } = await fixture(t);
  for (const path of [catalog, catalog + "/status", catalog + "/status/publish", catalog + "/status/rollback", catalog + "/status/archive"]) {
    await request(path, { authenticated: false, status: 401, method: path.split("/").length === 5 ? "POST" : "GET" });
  }
  assert.deepEqual(JSON.parse(await request(catalog)), { skills: [] });
  await request(catalog + "/status", { status: 404 });
  await request(catalog + "/%2e%2e%2foutside", { status: 400 });
  for (const version of ["v1", "v2"]) {
    await request(catalog + "/status/publish", { body: { version, files: files("status", version) }, status: 201 });
  }
  await request(catalog + "/status/publish", { body: { version: "bad", files: [] }, status: 400 });
  assert.equal(JSON.parse(await request(catalog + "/status")).use_count, 1);
  assert.equal(JSON.parse(await request(catalog + "/status/rollback", { method: "POST" })).current_version, "v1");
  assert.equal(JSON.parse(await request(catalog)).skills[0].version, "v1");
  assert.equal(JSON.parse(await request(catalog + "/status/archive", { body: { reason: "retired" } })).reason, "retired");
  assert.deepEqual(JSON.parse(await request(catalog)), { skills: [] });
});

const worker = { mode: "readonly", model: "test/model", prompt: "Check", max_steps: 6, timeout_s: 5, owner_context: false };

test("workers load private task copies on demand and the next worker sees new versions", async t => {
  const { root, faux, request, endpoint, dataDir } = await fixture(t);
  const ref = "pi_" + "a".repeat(32);
  const node = "/v1/sessions/" + ref;
  await request("/v1/sessions", { body: {
    ref, mode: "node", node_id: "nd_director", node_kind: "director", model: "test/model",
    core_endpoint: endpoint, bootstrap: { instructions: "Persistent director" }, max_steps: 6,
    tools: [], node_token: randomBytes(32).toString("base64url"),
  } });
  const run = async (body: unknown = worker, status = 200) =>
    await request("/v1/workers/run", { body, status });
  const result = (output: string) => JSON.parse(output.trim().split("\n").at(-1)!);
  let snapshot = "";
  let archived = "";
  publishDynamicSkillVersion(root, "status", "v1", files("status", "v1"));
  faux.setResponses([
    context => {
      const prompt = JSON.stringify(context.messages.filter(message => message.role === "system"));
      assert.match(prompt, /Checks the status for v1/);
      assert.doesNotMatch(prompt, /Private manual|references\/details|skill_dir/);
      assert.ok(getCurrentTools(context.messages).some(tool => tool.name === "load_dynamic_skill"));
      assert.ok(!getCurrentTools(context.messages).some(tool => tool.name === "draft_dynamic_skill"));
      return fauxAssistantMessage(fauxToolCall("load_dynamic_skill", { name: "status" }));
    },
    context => {
      const message = context.messages.findLast(item => item.role === "toolResult");
      assert.ok(message && !message.isError && message.content[0].type === "text");
      const data = JSON.parse(message.content[0].text);
      assert.equal(data.content, files("status", "v1")["SKILL.md"]);
      snapshot = data.skill_dir;
      assert.equal(dirname(dirname(snapshot)), join(dataDir, "worker-drafts"));
      assert.equal(lstatSync(join(snapshot, "SKILL.md")).mode & 0o777, 0o400);
      archived = archiveDynamicSkill(root, "status", "archive during a worker task").archive_name;
      return fauxAssistantMessage(fauxToolCall("read", { path: join(snapshot, data.files[1]) }));
    },
    context => {
      const message = context.messages.findLast(item => item.role === "toolResult");
      assert.ok(message && !message.isError && message.content[0].type === "text");
      assert.equal(message.content[0].text, "Reference material v1");
      return fauxAssistantMessage("Read v1");
    },
  ]);
  assert.equal(result(await run()).text, "Read v1");
  assert.ok(snapshot);
  assert.equal(existsSync(snapshot), false);
  assert.deepEqual(listDynamicSkillIndex(root), []);
  restoreDynamicSkill(root, archived);
  assert.equal(listDynamicSkillIndex(root)[0].use_count, 1);

  publishDynamicSkillVersion(root, "status", "v2", files("status", "v2"));
  faux.setResponses([context => {
    const prompt = JSON.stringify(context.messages.filter(message => message.role === "system"));
    assert.match(prompt, /Checks the status for v2/);
    assert.doesNotMatch(prompt, /Checks the status for v1|Private manual/);
    assert.match(prompt, /<location>[^<]*worker-drafts\/dynamic-skills-[^<]+\/SKILL.md<\/location>/);
    return fauxAssistantMessage("Loaded v2");
  }]);
  assert.equal(result(await run({ ...worker, requested_dynamic_skills: ["status", "status"] })).text, "Loaded v2");
  assert.equal(listDynamicSkillIndex(root)[0].use_count, 2);
  assert.deepEqual((await readdir(join(dataDir, "worker-drafts"))).filter(item => item.startsWith("dynamic-skills-")), []);
  await run({ ...worker, requested_dynamic_skills: ["../status"] }, 400);

  const shared = join(dataDir, "shared", "lookup");
  mkdirSync(shared, { recursive: true });
  writeFileSync(join(shared, "SKILL.md"), files("lookup", "static")["SKILL.md"]);
  faux.setResponses([context => {
    assert.ok(!getCurrentTools(context.messages).some(tool => ["load_dynamic_skill", "draft_dynamic_skill", "read", "bash"].includes(tool.name)));
    const delivery = JSON.stringify(context.messages.findLast(message => message.role === "user"));
    assert.doesNotMatch(delivery, /worker\.spawn|Checks the status|Private manual|references|skill_dir|use_count|SKILL\.md|worker-drafts/);
    const prompt = JSON.stringify(context.messages.filter(message => message.role === "system"));
    assert.match(prompt, /worker\.spawn/);
    assert.match(prompt, /Checks the status for static/);
    assert.match(prompt, /Checks the status for v2/);
    assert.doesNotMatch(prompt, /load_dynamic_skill|Private manual|references|skill_dir|use_count|SKILL\.md|worker-drafts/);
    return fauxAssistantMessage("Node stayed isolated");
  }]);
  await request(node + "/deliveries", { body: { delivery: { id: "dlv_dynamic", node_id: "nd_director" } }, status: 202 });
  let events = "";
  for (let i = 0; i < 100; i++) {
    events = await request(node + "/events");
    if (events.includes("Node stayed isolated") || events.includes('"type":"error"')) break;
    await delay(20);
  }
  assert.match(events, /Node stayed isolated/);
  assert.equal(listDynamicSkillIndex(root)[0].use_count, 2);
});

test("unconfigured hosts keep the previous worker tools and omit dynamic routes", async t => {
  const { request, faux, root } = await fixture(t, false);
  await request(catalog, { status: 404 });
  faux.setResponses([context => {
    assert.deepEqual(getCurrentTools(context.messages).map(tool => tool.name), ["read", "bash"]);
    return fauxAssistantMessage("unchanged");
  }]);
  const output = await request("/v1/workers/run", { body: { ...worker, requested_dynamic_skills: ["status"] } });
  assert.match(output, /"text":"unchanged"/);
  assert.equal(existsSync(root), false);
});

test("worker experience stays private until the reviewed payload is published", async t => {
  const { root, dataDir, faux, request } = await fixture(t);
  assert.ok(lstatSync(root).isDirectory());
  const shared = join(dataDir, "shared");
  let draft = "";
  faux.setResponses([
    fauxAssistantMessage(fauxToolCall("draft_dynamic_skill", {
      name: "verify", description: "Check availability", procedure: "Open the page", acceptance: "See expected content",
    })),
    context => {
      const message = context.messages.findLast(item => item.role === "toolResult");
      assert.ok(message && !message.isError && message.content[0].type === "text");
      const receipt = JSON.parse(message.content[0].text);
      assert.equal(receipt.published, false);
      draft = receipt.draft;
      return fauxAssistantMessage("pending review");
    },
  ]);
  const output = await request("/v1/workers/run", { body: { ...worker, mode: "office_write", owner_context: true } });
  assert.match(output, /pending review/);
  assert.deepEqual(JSON.parse(await request(catalog)), { skills: [] });
  assert.equal(frontendSkillIndex(shared, root), "");
  const body = JSON.parse(readFileSync(join(root, ".drafts", draft), "utf8"));
  const published = JSON.parse(await request(catalog + "/verify/publish", { body, status: 201 }));
  assert.equal(published.current_version, body.version);
  assert.match(frontendSkillIndex(shared, root), /Check availability/);
  assert.doesNotMatch(frontendSkillIndex(shared, root), /Open the page|See expected content/);
  const manual = JSON.parse(await request(catalog + "/verify")).content;
  assert.match(manual, /做法\nOpen the page/);
  assert.match(manual, /验收要点\nSee expected content/);
});

test("a large static catalog leaves room for current dynamic skills within the prompt budget", async t => {
  const dir = await temp(t);
  const shared = join(dir, "shared");
  const root = join(dir, "dynamic");
  for (let i = 0; i < 40; i++) {
    const name = "entry-" + i;
    mkdirSync(join(shared, name), { recursive: true });
    writeFileSync(join(shared, name, "SKILL.md"), files(name, "a".repeat(160))["SKILL.md"]);
  }
  publishDynamicSkillVersion(root, "status", "v1", files("status", "dynamic"));
  const index = frontendSkillIndex(shared, root);
  assert.ok(index.length <= 4096);
  assert.match(index, /entry-0/);
  assert.match(index, /Checks the status for dynamic/);
  assert.match(index, /已截断/);
  assert.doesNotMatch(index, /a{121}|Private manual/);
});

test("drafts reject missing acceptance criteria and linked storage", async t => {
  const dir = await temp(t);
  const root = join(dir, "dynamic");
  assert.throws(() => draftDynamicSkill(root, "verify", "Check", "Open", "  "), /acceptance/);
  mkdirSync(root);
  symlinkSync(dir, join(root, ".drafts"));
  assert.throws(() => draftDynamicSkill(root, "verify", "Check", "Open", "Success"), /directory/);
  assert.deepEqual(await readdir(dir), ["dynamic"]);
});
