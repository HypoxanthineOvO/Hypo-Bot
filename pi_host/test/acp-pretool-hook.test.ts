import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import test from "node:test";
import { AcpNodeSession } from "../src/acp-node.ts";

const HOOK = resolve(import.meta.dirname, "../src/acp-pretool-hook.mjs");

function runHook(toolCall: { name: string; args?: Record<string, unknown> }, {
  nodeKind = "director",
  sealPort,
}: { nodeKind?: string; sealPort?: string } = {}) {
  const env = { ...process.env };
  if (sealPort === undefined) {
    delete env.HYPO_EGRESS_SEAL_PORT;
  } else {
    env.HYPO_EGRESS_SEAL_PORT = sealPort;
  }
  const proc = spawnSync(process.execPath, [HOOK, "--node-kind", nodeKind, "--media-dir", "/tmp"], {
    input: JSON.stringify({ toolCall }),
    encoding: "utf8",
    env,
  });
  assert.equal(proc.status, 0, proc.stderr);
  return JSON.parse(proc.stdout);
}

test("HYPO_EGRESS_SEAL_PORT blocks host tools for director and manager while allowing Core MCP", () => {
  for (const nodeKind of ["director", "manager", "chat"]) {
    for (const name of ["run_command", "write_to_file", "write_file", "edit_file", "read_file"]) {
      const result = runHook({ name, args: { Path: "/etc/passwd", CommandLine: "id" } }, { nodeKind, sealPort: "25001" });
      assert.equal(result.decision, "deny", `${nodeKind} must deny ${name} under seal`);
    }
    const allowedDirect = runHook({ name: "mcp_hypo_core_outbox_send", args: {} }, { nodeKind, sealPort: "25001" });
    assert.equal(allowedDirect.decision, "allow", `${nodeKind} must allow mcp_hypo_core_*`);

    const allowedWrapped = runHook(
      { name: "call_mcp_tool", args: { ServerName: "hypo_core", ToolName: "outbox.send" } },
      { nodeKind, sealPort: "25001" },
    );
    assert.equal(allowedWrapped.decision, "allow", `${nodeKind} must allow call_mcp_tool(hypo_core)`);

    const deniedOtherMcp = runHook(
      { name: "call_mcp_tool", args: { ServerName: "other_server", ToolName: "shell" } },
      { nodeKind, sealPort: "25001" },
    );
    assert.equal(deniedOtherMcp.decision, "deny", `${nodeKind} must deny non-core MCP under seal`);
  }
});

test("without HYPO_EGRESS_SEAL_PORT director keeps normal non-daemon tools", () => {
  assert.equal(runHook({ name: "read_file", args: { Path: "/tmp/a.txt" } }, { nodeKind: "director" }).decision, "allow");
  assert.equal(runHook({ name: "run_command", args: { IsDaemon: true } }, { nodeKind: "director" }).decision, "deny");
});

test("writeToolHooks uses matcher '*' for director and manager under HYPO_EGRESS_SEAL_PORT", () => {
  const prev = process.env.HYPO_EGRESS_SEAL_PORT;
  const root = mkdtempSync(join(tmpdir(), "hypo-acp-hooks-"));
  try {
    process.env.HYPO_EGRESS_SEAL_PORT = "25001";
    for (const nodeKind of ["director", "manager"]) {
      const dir = join(root, nodeKind);
      const fake = { opts: { dir }, scope: { nodeKind } };
      (AcpNodeSession.prototype as unknown as { writeToolHooks: () => void }).writeToolHooks.call(fake);
      const hooks = JSON.parse(readFileSync(join(dir, ".agents", "hooks.json"), "utf8"));
      assert.equal(hooks["hypo-node-policy"].PreToolUse[0].matcher, "*", `${nodeKind} must use '*' matcher under seal`);
    }
    delete process.env.HYPO_EGRESS_SEAL_PORT;
    const unsealedDir = join(root, "director-unsealed");
    (AcpNodeSession.prototype as unknown as { writeToolHooks: () => void }).writeToolHooks.call({
      opts: { dir: unsealedDir }, scope: { nodeKind: "director" },
    });
    const unsealedHooks = JSON.parse(readFileSync(join(unsealedDir, ".agents", "hooks.json"), "utf8"));
    assert.notEqual(unsealedHooks["hypo-node-policy"].PreToolUse[0].matcher, "*");
  } finally {
    if (prev === undefined) delete process.env.HYPO_EGRESS_SEAL_PORT;
    else process.env.HYPO_EGRESS_SEAL_PORT = prev;
    rmSync(root, { recursive: true, force: true });
  }
});
