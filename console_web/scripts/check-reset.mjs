// 验证：页面开着时后端数据整体换掉，页面能自己恢复实时更新并显示新数据。
// 用法（仓库根目录）：node console_web/scripts/check-reset.mjs
// 需要页面服务在 18422 运行；脚本会调用 prepare-data.sh 重新生成数据。
import { chromium } from "playwright";
import { execSync } from "node:child_process";

const base = process.env.CONSOLE_URL ?? "http://127.0.0.1:18422/";
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
// 记录页面里每次实时流连接的地址和结果
await page.addInitScript(() => {
  const Orig = window.EventSource;
  window.__es = [];
  window.EventSource = class extends Orig {
    constructor(url, init) {
      super(url, init);
      const rec = { at: Date.now(), url: String(url).replace(/^.*\/stream/, "stream").replace(/after=jr_\w+/, "after=<上次位置>"), result: "" };
      window.__es.push(rec);
      this.addEventListener("open", () => (rec.result = "连上"));
      this.addEventListener("error", () => (rec.result ||= "失败"));
    }
  };
});
await page.goto(base + "#/traces");
await page.waitForTimeout(3000);
const firstBefore = await page.locator(".row").first().innerText();
const countBefore = await page.locator(".filter-count").innerText();
const secondBefore = await page.locator(".row").nth(1).innerText();
console.log("之前第二行：", secondBefore.replace(/\n/g, " / "));
console.log("之前：", countBefore, "|", firstBefore.replace(/\n/g, " / "));

const t0 = Date.now();
execSync("bash console_web/scripts/prepare-data.sh", { stdio: "ignore", timeout: 900000 });
console.log(`重新生成数据用了 ${Math.round((Date.now() - t0) / 1000)} 秒`);

// 等页面自己恢复
let banner = "";
for (let i = 0; i < 70; i++) {
  await page.waitForTimeout(1000);
  banner = (await page.locator(".banner.warn").count()) ? await page.locator(".banner.warn").innerText() : "";
  const second = await page.locator(".row").nth(1).innerText().catch(() => "");
  if (!banner && second && second !== secondBefore) {
    console.log(`页面在数据重新生成后约 ${i + 1} 秒显示了新数据`);
    break;
  }
}
await page.waitForTimeout(3000);
const firstAfter = await page.locator(".row").first().innerText();
const countAfter = await page.locator(".filter-count").innerText();
console.log("之后：", countAfter, "|", firstAfter.replace(/\n/g, " / "));
console.log("断开提示：", banner || "无");
const es = await page.evaluate(() => window.__es);
console.log("重新生成数据后的实时流连接：");
for (const s of es.filter((s) => s.at >= t0)) console.log("  ", s.url, s.result || "进行中");
const second = await page.locator(".row").nth(1).innerText();
console.log("第二行：", second.replace(/\n/g, " / "));
await page.screenshot({ path: "/tmp/hypo-reset-after.png" });
await browser.close();
