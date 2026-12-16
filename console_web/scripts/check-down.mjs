// 验证：核心真的停了，页面显示“实时更新已断开”；核心回来后提示消失。
// 用法（仓库根目录）：node console_web/scripts/check-down.mjs
// 需要核心（现场配置）、模拟渠道和页面服务在运行。端口和目录用 CONSOLE_URL、HYPO_CORE_PORT、HYPO_LIVE_DIR、HYPO_DATA_DIR 指定。
import { chromium } from "playwright";
import { execSync, spawn } from "node:child_process";

const base = process.env.CONSOLE_URL ?? "http://127.0.0.1:18422/";
const corePort = process.env.HYPO_CORE_PORT ?? "18420";
const live = process.env.HYPO_LIVE_DIR ?? "/tmp/hypo-web-live";
const data = process.env.HYPO_DATA_DIR ?? "/tmp/hypo-web-data";
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
await page.goto(base + "#/traces");
await page.waitForTimeout(3000);
const pid = execSync(`ss -ltnp | grep ':${corePort} ' | grep -o 'pid=[0-9]*' | cut -d= -f2`).toString().trim();
execSync(`kill ${pid}`);
const t0 = Date.now();
let shown = 0;
for (let i = 0; i < 90 && !shown; i++) {
  await page.waitForTimeout(1000);
  if (await page.locator(".banner.warn").count()) shown = Math.round((Date.now() - t0) / 1000);
}
console.log(shown ? `核心停止后约 ${shown} 秒出现提示：${await page.locator(".banner.warn").innerText()}` : "没有出现断开提示");
await page.screenshot({ path: "/tmp/hypo-stream-down.png" });
const core = spawn("uv", ["run", "python", "-m", "hypo_agent", "--config-dir", `${live}/config`, "--data-dir", data], { detached: true, stdio: "ignore" });
core.unref();
let gone = 0;
for (let i = 0; i < 60 && !gone; i++) {
  await page.waitForTimeout(1000);
  if (!(await page.locator(".banner.warn").count())) gone = i + 1;
}
console.log(gone ? `核心重启后约 ${gone} 秒提示消失` : "提示没有消失");
await browser.close();
