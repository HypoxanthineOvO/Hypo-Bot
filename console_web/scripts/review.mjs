// 自查截图：按评分标准第 4 节逐个页面状态截图，存到 review/自查/<宽度>/
// 用法：node scripts/review.mjs [宽度...]，默认 1440 1280 1024。需要核心、模拟渠道和本页面服务都在运行。
import { chromium } from "playwright";
import { mkdirSync } from "node:fs";

const base = process.env.CONSOLE_URL ?? "http://127.0.0.1:18422/";
const widths = process.argv.slice(2).map(Number).filter(Boolean);
const sizes = widths.length ? widths : [1440, 1280, 1024];
const H = { 1440: 900, 1280: 800, 1024: 768 };
// 开发时另开一组端口：CONSOLE_URL=http://127.0.0.1:18432/
const api = async (path, init) => (await fetch(base + "api/core/v1/console" + path, init)).json();

const traces = (await api("/traces?limit=100")).items;
const details = await Promise.all(traces.map((t) => api(`/traces/${t.batch.id}`)));
const textOf = (d) => d.events.map((e) => e.content.map((c) => c.text ?? "").join("")).join(" ");
const find = (pred) => details.find(pred)?.batch.id;
const byResult = (r, re) => traces.find((t) => t.result === r && (!re || re.test(t.first_text)))?.batch.id;
const pick = {
  allow: byResult("sent", /^GPU 模拟器咋样了$/) ?? byResult("sent"),
  blocked: byResult("blocked", /付款/) ?? byResult("blocked"),
  ask: byResult("waiting_ask"),
  judge: byResult("waiting_judge"),
  unjudged: traces.find((t) => t.category_name === "未经判断")?.batch.id,
  joined: traces.find((t) => /新成员/.test(t.first_text))?.batch.id,
};
console.log("选中的批次", pick);

const words = new Set();
const browser = await chromium.launch();
for (const w of sizes) {
  const dir = `review/自查/${w}`;
  mkdirSync(dir, { recursive: true });
  const page = await browser.newPage({ viewport: { width: w, height: H[w] ?? 900 } });
  const shot = async (hash, name, opts = {}) => {
    await page.goto(base + hash);
    await page.reload();
    await page.waitForTimeout(opts.wait ?? 3000);
    if (opts.before) await opts.before(page);
    if (opts.full) await page.addStyleTag({ content: ".app{height:auto!important}.page,.pane,.list{overflow:visible!important}" });
    await page.screenshot({ path: `${dir}/${name}.png`, fullPage: !!opts.full });
    const text = await page.evaluate(() => document.body.innerText);
    for (const m of text.match(/[A-Za-z][A-Za-z0-9_.:-]*/g) ?? []) words.add(m);
    const lower = (text.match(/\b[a-z][a-z_]{2,}\b/g) ?? []).filter((x) => x !== "txt");
    if (lower.length) console.log(`${w} ${name}: 出现英文词 ${[...new Set(lower)].join(" ")}`);
    const ids = text.match(/\b(bat|snd|evt|ask|dlv|cap|tsk|jr|nd|ps|obj|qt|fil)_[0-9A-Za-z]+/g);
    if (ids) console.log(`${w} ${name}: 出现内部标识 ${[...new Set(ids)].join(" ")}`);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
    if (overflow) console.log(`${w} ${name}: 横向溢出`);
  };
  await shot("", "00-architecture");
  await shot("", "00b-architecture-full", { full: true });
  // 未解决问题非零时的样子：在浏览器里改写接口返回（不改 modules.yaml），只用于自查截图
  await page.route("**/api/core/v1/console/architecture", async (route) => {
    const res = await route.fetch();
    const body = await res.json();
    for (const m of body.modules) if (m.id === "B3") m.bug_count = 2;
    for (const m of body.modules) if (m.id === "E1") m.bug_count = 1;
    await route.fulfill({ response: res, json: body });
  });
  await shot("", "00d-architecture-bugs");
  await page.unrouteAll({ behavior: "ignoreErrors" });
  await shot("#/traces", "01-traces-all");
  // 从架构图点一块进日志（按“部分”筛选）
  await shot("", "00c-architecture-to-log", {
    before: async (p) => {
      await p.locator(".arch-mod", { hasText: "辨事" }).first().click();
      await p.waitForTimeout(2000);
    },
  });
  const cat = (await api("/facets")).categories.find((c) => c.id === "question")?.id ?? "";
  await shot(`#/traces?category=${cat}&result=sent`, "02-traces-filtered");
  await shot("#/traces", "02b-traces-filter-pending", {
    before: async (p) => {
      await p.route("**/api/core/v1/console/traces?**", async (route) => {
        await new Promise((r) => setTimeout(r, 3000));
        await route.continue().catch(() => undefined);
      });
      await p.locator("label.filter", { has: p.locator(".filter-label", { hasText: /^人$/ }) }).locator("select").selectOption({ label: "学弟小王" });
      await p.waitForTimeout(600);
    },
  });
  await page.unrouteAll({ behavior: "ignoreErrors" });
  if (pick.allow) await shot(`#/traces?bat=${pick.allow}`, "03-detail-allow");
  if (pick.allow) await shot(`#/traces?bat=${pick.allow}`, "03b-detail-allow-long", { full: true });
  // 经过里点开判断、出口、能力调用三种步骤；路线上点“总机”
  if (pick.allow) await shot(`#/traces?bat=${pick.allow}`, "03c-detail-steps-open", {
    full: true,
    before: async (p) => {
      for (const name of ["辨事", "权限检查", "业务系统"]) {
        const row = p.locator(".step", { has: p.locator(".step-name", { hasText: name }) }).locator(".step-data:not([disabled])").first();
        if (await row.count()) await row.click();
      }
      const stop = p.locator(".stop-btn", { hasText: "总机" }).first();
      if (await stop.count()) await stop.click();
      await p.waitForTimeout(500);
    },
  });
  // 点开认人、辨事、归属、分流四种（判断与分流的全部数据）
  if (pick.allow) await shot(`#/traces?bat=${pick.allow}`, "03d-detail-judge-open", {
    full: true,
    before: async (p) => {
      await p.waitForTimeout(1500);
      for (const name of ["认人", "辨事", "归属", "分流"]) {
        const row = p.locator(".step", { has: p.locator(".step-name", { hasText: name }) }).locator(".step-data:not([disabled])").first();
        if (await row.count()) await row.click();
      }
      await p.waitForTimeout(400);
    },
  });
  if (pick.allow) await shot(`#/traces?bat=${pick.allow}`, "03e-detail-all-records", {
    full: true,
    before: async (p) => {
      await p.getByLabel("显示全部记录").check();
      await p.waitForTimeout(400);
    },
  });
  if (pick.blocked) await shot(`#/traces?bat=${pick.blocked}`, "04-detail-blocked");
  if (pick.ask) await shot(`#/traces?bat=${pick.ask}`, "05-detail-waiting-ask");
  if (pick.judge) await shot(`#/traces?bat=${pick.judge}`, "06-detail-judge-down");
  if (pick.unjudged) await shot(`#/traces?bat=${pick.unjudged}`, "13-detail-unjudged", { full: true });
  if (pick.joined) await shot(`#/traces?bat=${pick.joined}`, "14-detail-member-joined", { full: true });
  const changeAsk = (await api("/asks?status=open")).items.find((x) => x.change);
  if (changeAsk) await shot(`#/asks?ask=${changeAsk.code}`, "15-ask-guide-change");
  await shot("#/asks", "07a-asks-open");
  if (process.env.ANSWER === "1" && w === sizes[0]) {
    // 在页面上答复一条请示，再看请示列表和关联批次
    await shot("#/asks", "07b-asks-answered", {
      before: async (p) => {
        // 答复卡住文件发送的那条请示（选项里有“同意”）
        const card = p.locator("article.ask", { has: p.locator("dt", { hasText: "卡住的动作" }) }).filter({ has: p.locator(".choice", { hasText: /^同意$/ }) }).first();
        await card.locator(".choice", { hasText: /^同意$/ }).click();
        await card.getByLabel("备注（可不填）").fill("只发这一份");
        await card.getByRole("button", { name: "提交答复" }).click();
        await p.waitForTimeout(3000);
        await p.getByRole("tab", { name: /全部/ }).click();
        await p.waitForTimeout(800);
      },
    });
    if (pick.ask) await shot(`#/traces?bat=${pick.ask}`, "07c-batch-after-answer");
  } else {
    await shot("#/asks?show=all", "07b-asks-all");
  }
  await shot("#/digest", "08-digest-preview");
  const send = process.env.SEND !== "0" && w === sizes[0];
  await shot("#/traces?compose=say", "09a-console-say", {
    before: async (p) => {
      if (!send) return;
      await p.getByLabel("内容").fill("帮我记一下明天下午三点开组会");
      await p.getByRole("button", { name: "发送" }).click();
      await p.waitForTimeout(2500);
    },
  });
  await shot("#/traces?compose=sim", "09b-simulate-channel", {
    before: async (p) => {
      if (!send) return;
      await p.locator("label.field", { has: p.locator(".field-label", { hasText: /^渠道$/ }) }).locator("select").selectOption({ label: "QQ·助手" });
      await p.waitForTimeout(800);
      await p.getByLabel("场所").selectOption({ label: "GPU 项目群" });
      await p.getByLabel("扮成谁").selectOption({ label: "学弟小王" });
      await p.getByLabel("内容").fill("模拟器这周能跑完校准吗");
      await p.getByRole("button", { name: "发送" }).click();
      await p.waitForTimeout(4000);
    },
  });
  await shot("#/arch", "10-overview", { full: true });
  await shot("#/traces?category=chat&person=ps_00000000000000000000000003", "11a-empty");
  // 加载态：拖慢接口
  await page.route("**/api/core/v1/console/traces?**", async (route) => {
    await new Promise((r) => setTimeout(r, 4000));
    await route.continue().catch(() => undefined);
  });
  await page.goto(base + `#/traces?node=${(await api("/facets")).nodes.at(-1)?.id ?? ""}`);
  await page.reload();
  await page.waitForTimeout(600);
  await page.screenshot({ path: `${dir}/11b-loading.png` });
  await page.unrouteAll({ behavior: "ignoreErrors" });
  // 出错态：接口和实时流都断开
  await page.route("**/api/core/**", (route) => route.fulfill({ status: 502, body: "" }));
  await page.goto(base + "#/traces");
  await page.reload();
  await page.waitForTimeout(2500);
  await page.screenshot({ path: `${dir}/11c-error.png` });
  await page.unroute("**/api/core/**");
  // 只有实时流断开
  await page.route("**/api/core/v1/console/stream**", (route) => route.fulfill({ status: 502, body: "" }));
  await page.goto(base + "#/traces");
  await page.reload();
  await page.waitForTimeout(2500);
  await page.screenshot({ path: `${dir}/11d-stream-down.png` });
  await page.unroute("**/api/core/v1/console/stream**");
  await page.close();
}
await browser.close();
console.log("页面上出现的西文词：", [...words].sort().join(" "));
