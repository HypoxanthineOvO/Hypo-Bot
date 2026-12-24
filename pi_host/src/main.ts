import { randomBytes } from "node:crypto";
import { chmodSync, existsSync, lstatSync, readFileSync, unlinkSync } from "node:fs";
import { createConnection } from "node:net";
import { dirname, join, resolve } from "node:path";
import { homedir } from "node:os";
import { privateDirectory, readPrivate, writePrivate } from "./files.ts";
import { parseAcpProviders } from "./acp-providers.ts";
import { createHost } from "./http.ts";
import { createProviderRuntime } from "./provider.ts";
import { configurePiProxy } from "./proxy.ts";
import { parseCompactionTriggerTokens } from "./sdk.ts";
import { officeCommands } from "./worker-tools.ts";

async function removeStaleSocket(path: string): Promise<void> {
  if (!existsSync(path)) return;
  if (!lstatSync(path).isSocket()) throw new Error("Invalid Pi Host socket");
  const stale = await new Promise<boolean>(resolveStale => {
    const socket = createConnection(path);
    socket.once("connect", () => { socket.destroy(); resolveStale(false); });
    socket.once("error", error => resolveStale((error as NodeJS.ErrnoException).code === "ECONNREFUSED"));
  });
  if (!stale) throw new Error("Pi Host socket is already in use");
  unlinkSync(path);
}

function positiveMs(value: string | undefined): number | undefined {
  const parsed = Number(value);
  return value && Number.isSafeInteger(parsed) && parsed > 0 ? parsed : undefined;
}

async function main(): Promise<void> {
  const env = process.env;
  configurePiProxy(env);
  const dataDir = resolve(env.HYPO_PI_SESSIONS_DIR ?? "data/pi-sessions");
  const agentDir = join(dataDir, "agent");
  privateDirectory(dataDir);
  privateDirectory(agentDir);
  const address = env.HYPO_PI_SOCKET ?? (env.HYPO_PI_PORT ? undefined : join(dataDir, "host.sock"));
  const port = Number(env.HYPO_PI_PORT);
  if (address) {
    privateDirectory(dirname(address));
    await removeStaleSocket(address);
  } else if (!Number.isSafeInteger(port) || port < 1 || port > 65_535) {
    throw new Error("Invalid Pi Host listen port");
  }
  const keyFile = join(dataDir, "host.key");
  if (!env.HYPO_PI_HOST_TOKEN && !existsSync(keyFile)) writePrivate(keyFile, randomBytes(32).toString("base64url"));
  const auth = env.HYPO_PI_HOST_TOKEN ?? readPrivate(keyFile).trim();
  if (!/^[a-zA-Z0-9_-]{32,256}$/.test(auth)) throw new Error("Invalid Pi Host authorization configuration");
  const runtime = await createProviderRuntime();
  const commands = officeCommands(env.HYPO_PI_OFFICE_COMMANDS_FILE ? readFileSync(env.HYPO_PI_OFFICE_COMMANDS_FILE, "utf8") : "{}");
  const { server, stop } = createHost({
    dataDir, agentDir, runtime, commands, auth,
    skillsDir: env.HYPO_PI_SKILLS_DIR ?? join(homedir(), ".agents/skills"),
    dynamicSkillsDir: env.HYPO_PI_DYNAMIC_SKILLS_DIR,
    fallbackModel: env.HYPO_PI_FALLBACK_MODEL,
    fallbackModels: env.HYPO_PI_FALLBACK_MODELS,
    compactionTriggerTokens: parseCompactionTriggerTokens(env.HYPO_PI_COMPACTION_TRIGGER_TOKENS),
    agyBinary: env.HYPO_PI_AGY_BINARY,
    acpProviders: parseAcpProviders(env.HYPO_PI_ACP_PROVIDERS),
    promptIdleTimeoutMs: positiveMs(env.HYPO_PI_ACP_IDLE_MS),
    promptSilenceTimeoutMs: positiveMs(env.HYPO_PI_ACP_SILENCE_MS),
    hostEndpoint: {
      socketPath: address,
      port: address ? undefined : port,
      authFile: existsSync(keyFile) ? keyFile : undefined,
      authToken: existsSync(keyFile) ? undefined : auth,
    },
  });
  const listen = address ? { path: address } : { port, host: "127.0.0.1" };
  await new Promise<void>((ready, reject) => {
    server.once("error", reject);
    server.listen(listen, ready);
  });
  if (address) chmodSync(address, 0o600);
  let stopping = false;
  const shutdown = async () => {
    if (stopping) return;
    stopping = true;
    const stopped = stop();
    server.close();
    server.closeAllConnections();
    await stopped;
    await runtime.settleCredentialWrites();
    process.exit(0);
  };
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);
  console.log("Pi Host is ready");
}

process.umask(0o077);
main().catch(() => {
  console.error("Pi Host startup failed. Check the private data directory, listener and provider configuration.");
  process.exitCode = 1;
});
