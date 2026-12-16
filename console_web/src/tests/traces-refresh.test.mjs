import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import { chromium } from "playwright";
import { createServer } from "vite";

const root = fileURLToPath(new URL("../../", import.meta.url));

test("Traces publishes each page while live notifications keep arriving", { timeout: 15_000 }, async () => {
  const server = await createServer({ root, configFile: false, plugins: [react()], server: { host: "127.0.0.1", port: 0 } });
  let browser;
  try {
    await server.listen();
    browser = await chromium.launch();
    const page = await browser.newPage();
    await page.addInitScript(() => {
      window.EventSource = class extends EventTarget {
        constructor() {
          super();
          window.fixtureStream = this;
        }
        close() {}
      };
      window.emitJournal = () => window.fixtureStream.dispatchEvent(new MessageEvent("journal", {
        data: JSON.stringify({ trace_id: "bat_live", action: "accept" }),
      }));
    });

    const requests = [];
    let inflight = 0;
    let peak = 0;
    let detailRequests = 0;
    let running = true;
    await page.route("**/api/sim-channels", (route) => route.fulfill({ json: { channels: [] } }));
    await page.route("**/api/core/v1/console/**", async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname.endsWith("/traces")) {
        peak = Math.max(peak, ++inflight);
        const start = Promise.withResolvers();
        requests.push({ before: url.searchParams.get("before"), release: start.resolve });
        const number = requests.length;
        if (running) await start.promise;
        inflight--;
        await route.fulfill({ json: {
          items: [{
            batch: { id: `bat_${number}`, opened_at: "2026-12-03T00:00:00Z" },
            first_text: `批次结果 ${number}`, result: "record_only", person_ids: [], node_ids: [], steps: [],
          }, {
            batch: { id: "bat_attachment", opened_at: "2026-12-02T00:00:00Z" },
            first_text: "", result: "record_only", person_names: ["附件测试"], person_ids: [], node_ids: [],
          }],
          next_before: number === 1 ? "bat_1" : null,
        } });
      } else if (url.pathname.endsWith("/overview")) {
        await route.fulfill({ json: { modules: [], adapters: [], runtime: { ok: true } } });
      } else {
        if (url.pathname.includes("/traces/")) detailRequests++;
        await route.fulfill({ json: { items: [] } });
      }
    });
    const waitForRequests = async (count) => {
      const end = Date.now() + 3_000;
      while (requests.length < count && Date.now() < end)
        await new Promise((resolve) => setTimeout(resolve, 20));
      assert.equal(requests.length, count);
    };

    try {
      await page.goto(`${server.resolvedUrls.local[0]}#/traces?compose=say`);
      await waitForRequests(1);
      await page.evaluate(() => { window.fixtureTimer = setInterval(window.emitJournal, 60); });

      // Several debounced notifications arrive before the first request resolves.
      await page.waitForTimeout(850);
      assert.equal(requests.length, 1);
      requests[0].release();
      await waitForRequests(2);
      await page.getByRole("button", { name: /批次结果 1/ }).waitFor();
      await page.getByRole("button", { name: "查看更早批次" }).waitFor();

      await page.waitForTimeout(450);
      assert.equal(requests.length, 2);
      await page.evaluate(() => clearInterval(window.fixtureTimer));
      requests[1].release();
      await page.getByRole("button", { name: /批次结果 2/ }).waitFor();

      assert.equal(peak, 1);
      assert.equal(detailRequests, 0);
      assert.ok(requests.every((request) => request.before === null));
    } finally {
      running = false;
      for (const request of requests) request.release();
      await page.close();
    }
  } finally {
    await browser?.close();
    await server.close();
  }
});

test("Traces keeps explicit bat from query even when absent from page 1", { timeout: 15_000 }, async () => {
  const server = await createServer({ root, configFile: false, plugins: [react()], server: { host: "127.0.0.1", port: 0 } });
  let browser;
  try {
    await server.listen();
    browser = await chromium.launch();
    const page = await browser.newPage();
    await page.addInitScript(() => {
      window.EventSource = class extends EventTarget { close() {} };
    });
    const detailCalls = [];
    await page.route("**/api/sim-channels", (route) => route.fulfill({ json: { channels: [] } }));
    await page.route("**/api/core/v1/console/**", async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname.endsWith("/traces")) {
        await route.fulfill({ json: {
          items: [{ batch: { id: "bat_1", opened_at: "2026-12-03T00:00:00Z" }, first_text: "首页第一批", result: "record_only", person_ids: [], node_ids: [], steps: [] }],
          next_before: "bat_1",
        } });
      } else if (url.pathname.endsWith("/overview")) {
        await route.fulfill({ json: { modules: [], adapters: [], runtime: { ok: true } } });
      } else if (url.pathname.includes("/traces/")) {
        detailCalls.push(url.pathname.split("/").pop());
        await route.fulfill({ json: {
          batch: { id: "bat_101", opened_at: "2026-12-01T00:00:00Z", status: "closed", event_ids: [], place_key: "internal", config_version: 1 },
          events: [], journal: [], asks: [], sends: [], deliveries: [], cap_calls: [], tasks: [], result: "record_only",
        } });
      } else {
        await route.fulfill({ json: { items: [] } });
      }
    });
    try {
      await page.goto(`${server.resolvedUrls.local[0]}#/traces?bat=bat_101`);
      await page.getByRole("button", { name: /首页第一批/ }).waitFor();
      await page.waitForTimeout(100);
      assert.ok(page.url().includes("bat=bat_101"), page.url());
      assert.deepEqual(detailCalls, ["bat_101"]);
    } finally {
      await page.close();
    }
  } finally {
    await browser?.close();
    await server.close();
  }
});
