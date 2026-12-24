import { readFileSync, realpathSync, statSync } from "node:fs";
import { isAbsolute, relative, sep } from "node:path";

function option(name) {
  const i = process.argv.indexOf(name);
  return i < 0 ? undefined : process.argv[i + 1];
}

function deniedReason({ name, args }) {
  if (["schedule", "manage_task"].includes(name))
    return "禁止使用 agy 内置 schedule/manage_task（非持久化内存计时器，会在回合结束后失效）。定时提醒、延后发送或周期巡检必须调用 Core MCP 工具 task.open（传 due，周期任务传 repeat_every_s / repeat_until）或 task.update（更新 due）。";
  if (["invoke_subagent", "define_subagent", "manage_subagents", "run_workflow", "swarm", "send_message"].includes(name))
    return "禁止使用 agy 内置子代理工具。耗时排查或后台执行请调用 Core MCP 工具 worker.spawn。";
  if (name === "ask_question")
    return "禁止使用 agy 终端交互弹窗 ask_question。向用户提问或请示请调用 Core MCP 工具 outbox.send 或 ask.owner。";
  if (process.env.HYPO_EGRESS_SEAL_PORT) {
    if (typeof name === "string" && /^mcp_hypo_core(?:_|$)/i.test(name)) return;
    if (name === "call_mcp_tool") {
      const server = String(args?.ServerName ?? "").replace(/^"|"$/g, "");
      if (/^hypo_core(?:_|$)/i.test(server)) return;
    }
    if (["finish", "update_focus", "update_steps"].includes(name)) return;
    return "L2 评测封口模式已启用（HYPO_EGRESS_SEAL_PORT），所有节点一律仅放行 Core MCP 工具，禁止调用宿主机原生工具。";
  }
  if (option("--node-kind") === "chat") {
    if (typeof name === "string" && /^mcp_hypo_core(?:_|$)/i.test(name)) return;
    if (name === "call_mcp_tool") {
      const server = String(args?.ServerName ?? "").replace(/^"|"$/g, "");
      if (/^hypo_core(?:_|$)/i.test(server)) return;
    }
    if (["finish", "update_focus", "update_steps"].includes(name)) return;
    if (name === "read_file") {
      const path = args?.Path ?? args?.path ?? args?.AbsolutePath ?? args?.TargetFile ?? args?.FilePath ?? args?.file_path;
      const image = /\.(png|jpe?g|webp|gif)$/i;
      if (typeof path === "string" && image.test(path)) {
        const file = realpathSync(path);
        const local = relative(realpathSync(option("--media-dir")), file);
        if (local && local !== ".." && !local.startsWith(".." + sep) && !isAbsolute(local) &&
            image.test(file) && statSync(file).isFile()) return;
      }
      return "聊天节点仅可读取本节点媒体目录中的图片，其他请求请用 route.handoff 转交。";
    }
    return "当前为聊天节点（chat），仅允许 Core MCP、媒体图片读取和内部状态操作；需要更高权限请调用 route.handoff 转交主任或经理。";
  }
  if (name === "run_command" && (args?.IsDaemon === true || args?.IsDaemon === "true"))
    return "前台会话禁止用 run_command(IsDaemon=true) 挂驻留后台进程；长耗时或后台任务请调用 worker.spawn。";
}

let reason;
try {
  reason = deniedReason(JSON.parse(readFileSync(0, "utf8")).toolCall);
} catch {
  reason = "无法核实工具参数或媒体路径，已拒绝本次调用。";
}
process.stdout.write(JSON.stringify(reason ? { decision: "deny", reason } : { decision: "allow" }) + "\n");
