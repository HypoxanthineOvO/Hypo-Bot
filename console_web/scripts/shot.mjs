// 用法：node scripts/shot.mjs <url-hash> <输出文件> [宽度] [高度]
import { chromium } from "playwright";
const [hash = "", out = "/tmp/shot.png", w = "1440", h = "900"] = process.argv.slice(2);
const base = process.env.CONSOLE_URL ?? "http://127.0.0.1:18422/";
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: +w, height: +h } });
await page.goto(base + hash);
await page.waitForTimeout(+(process.env.WAIT ?? 2500));
if (process.env.FULL) await page.addStyleTag({ content: ".app{height:auto!important}.page{overflow:visible!important}" });
await page.screenshot({ path: out, fullPage: !!process.env.FULL });
const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
if (overflow) console.log("横向溢出");
await browser.close();
