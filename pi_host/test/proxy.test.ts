import assert from "node:assert/strict";
import { test } from "node:test";
import * as undici from "undici";
import { configurePiProxy, piProxyOptions } from "../src/proxy.ts";

test("without a proxy Pi leaves fetch and the dispatcher unchanged", () => {
  const dispatcher = undici.getGlobalDispatcher();
  const fetch = globalThis.fetch;
  assert.equal(configurePiProxy({}), false);
  assert.equal(configurePiProxy({ HYPO_PI_PROXY: " ", NO_PROXY: "*" }), false);
  assert.equal(undici.getGlobalDispatcher(), dispatcher);
  assert.equal(globalThis.fetch, fetch);
});

test("HYPO_PI_PROXY overrides both protocol proxies and installs undici fetch", () => {
  const proxy = "http://127.0.0.1:18320";
  const env = { HYPO_PI_PROXY: " " + proxy + " ", HTTP_PROXY: "invalid", HTTPS_PROXY: "invalid" };
  const options = piProxyOptions(env);
  assert.equal(options?.httpProxy, proxy);
  assert.equal(options?.httpsProxy, proxy);
  assert.equal(configurePiProxy(env), true);
  assert.ok(undici.getGlobalDispatcher() instanceof undici.EnvHttpProxyAgent);
  assert.equal(globalThis.fetch, undici.fetch);
});

test("protocol proxies preserve NO_PROXY entries alongside loopback addresses", () => {
  const options = piProxyOptions({
    HYPO_PI_PROXY: " ",
    http_proxy: "http://proxy.test:80",
    HTTPS_PROXY: "http://proxy.test:443",
    NO_PROXY: ".internal.test",
    no_proxy: "service.test:8080",
  });
  assert.deepEqual(options, {
    httpProxy: "http://proxy.test:80",
    httpsProxy: "http://proxy.test:443",
    noProxy: "127.0.0.1,localhost,::1,.internal.test,service.test:8080",
  });
});
