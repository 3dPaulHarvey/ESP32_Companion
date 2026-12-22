import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { Miniflare, Response as MockResponse } from "miniflare";

const config = JSON.parse(await readFile(new URL("../wrangler.jsonc", import.meta.url), "utf8"));
const productionSource = await readFile(new URL("../src/index.js", import.meta.url), "utf8");
const deviceToken = "0123456789abcdef".repeat(4);
const bridgeToken = "abcdef0123456789".repeat(4);
const origin = "https://companion-fixture--voice-bridge.us-east.modal.run";
const key = "wk-public-test-fixture", secret = "ws-public-test-fixture";
const readyHealth = { ready: true, pipeline: "streaming_xtts_demon_tone", active_sessions: 0 };
const envFixture = {
  DEVICE_AUTH_TOKEN: deviceToken, VOICE_BRIDGE_TOKEN: bridgeToken,
  VOICE_BRIDGE_URL: origin, VOICE_BRIDGE_TRANSPORT: "public",
  VOICE_BRIDGE_MODAL_KEY: key, VOICE_BRIDGE_MODAL_SECRET: secret,
};
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
let serial = 0;

function options(name, source, env, provider, limiter = true) {
  return {
    workers: [{
      dev: { outboundService: { type: "fetcher", handler: provider } },
      config: {
        name, compatibilityDate: config.compatibility_date,
        env: {
          ...(limiter ? { DEVICE_RATE_LIMITER: { type: "durable-object", worker: name, exportName: "DeviceRateLimiter" } } : {}),
          ...Object.fromEntries(Object.entries(env).map(([name, value]) => [name, { type: "json", value }])),
        },
        exports: { DeviceRateLimiter: { type: "durable-object", storage: "sqlite" } },
        manifest: { mainModule: "index.js", modules: { "index.js": { type: "esm", contents: source } } },
      },
    }],
    host: "127.0.0.1", port: 0, cf: false,
  };
}

function make(t, provider, { env = envFixture, constants = {}, limiter = true, fixtureState = false } = {}) {
  let source = productionSource;
  for (const [name, value] of Object.entries(constants)) {
    const pattern = new RegExp(`const ${name} = [0-9]+;`);
    assert.match(source, pattern);
    source = source.replace(pattern, `const ${name} = ${value};`);
  }
  if (fixtureState) {
    // This fixture-only RPC seeds persisted state with no live in-memory owner,
    // as after an isolate restart. It is never written to production source.
    source = source.replace("  admit() {", `  async fixturePreparation(deadline, backend = null) {
      const hash = backend || await preparationBackendKey(this.env);
      this.ctx.storage.sql.exec("INSERT OR REPLACE INTO voice_preparation (id, backend_key, generation, state, deadline, ready_until, cooldown_until) VALUES (1, ?, ?, 'warming', ?, 0, 0)", hash, crypto.randomUUID(), deadline);
      this.voiceProbe = null;
    }

  admit() {`);
  }
  const name = `${config.name}-prepare-${++serial}`;
  const instance = new Miniflare(options(name, source, env, provider, limiter));
  t.after(() => instance.dispose());
  return { instance, reconfigure: replacement => instance.setOptions(options(name, source, replacement, provider, limiter)) };
}

async function prepare(instance, extra = {}) {
  return instance.dispatchFetch("http://localhost/device/prepare", {
    method: "POST", headers: { Authorization: `Bearer ${deviceToken}` }, ...extra,
  });
}

async function assertState(response, status, state, retry) {
  assert.equal(response.status, status);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(response.headers.get("x-companion-revision"), "gemini-session-v1");
  assert.match(response.headers.get("content-type"), /^application\/json/);
  assert.equal(response.headers.get("retry-after"), retry ? String(retry / 1000) : null);
  assert.deepEqual(await response.json(), { state, ...(retry ? { retry_after_ms: retry } : {}) });
}

async function eventuallyReady(instance) {
  for (let i = 0; i < 30; i++) {
    const response = await prepare(instance);
    if (response.status === 200) return assertState(response, 200, "ready");
    await assertState(response, 202, "warming", 2000);
    await sleep(20);
  }
  assert.fail("Preparation did not settle to ready");
}

test("prepare authenticates and rejects unsupported input before any backend work", async t => {
  let calls = 0;
  const { instance } = make(t, () => { calls++; throw new Error("No request expected"); });
  for (const extra of [{ headers: {} }, { headers: { Authorization: `Bearer ${bridgeToken}` } }]) {
    const response = await prepare(instance, extra);
    assert.equal(response.status, 401);
    await response.arrayBuffer();
  }
  const method = await prepare(instance, { method: "GET" });
  assert.equal(method.status, 405);
  assert.equal(method.headers.get("allow"), "POST");
  await method.arrayBuffer();
  for (const response of [
    await prepare(instance, { body: "{}" }),
    await instance.dispatchFetch("http://localhost/device/prepare?origin=https://other.example", {
      method: "POST", headers: { Authorization: `Bearer ${deviceToken}` },
    }),
  ]) {
    assert.equal(response.status, 400);
    await response.arrayBuffer();
  }
  assert.equal(calls, 0);
});

test("prepare fails closed when the coordinator or voice configuration is missing", async t => {
  let calls = 0;
  const provider = () => { calls++; throw new Error("No request expected"); };
  for (const setup of [
    { limiter: false },
    { env: { DEVICE_AUTH_TOKEN: deviceToken } },
    { env: { ...envFixture, VOICE_BRIDGE_MODAL_SECRET: "invalid" } },
    { env: { ...envFixture, DEVICE_RATE_LIMITER: "invalid" } },
  ]) {
    const { instance } = make(t, provider, setup);
    await assertState(await prepare(instance), 503, "unavailable", 30000);
  }
  assert.equal(calls, 0);
});

test("ten cold preparers share one health request and no conversation credentials", async t => {
  let finish, calls = 0;
  const body = new Promise(resolve => { finish = resolve; });
  const { instance } = make(t, async request => {
    calls++;
    assert.equal(request.url, origin + "/health");
    assert.equal(request.method, "GET");
    assert.equal(request.headers.get("authorization"), `Bearer ${bridgeToken}`);
    assert.equal(request.headers.get("modal-key"), key);
    assert.equal(request.headers.get("modal-secret"), secret);
    assert.equal(request.headers.get("x-goog-api-key"), null);
    await body;
    return MockResponse.json(readyHealth);
  });
  t.after(() => finish());
  const responses = await Promise.all(Array.from({ length: 10 }, () => prepare(instance)));
  for (const response of responses) await assertState(response, 202, "warming", 2000);
  assert.equal(calls, 1);
  finish();
  await eventuallyReady(instance);
  await assertState(await prepare(instance), 200, "ready");
  assert.equal(calls, 1);
});

test("a warm health response uses the bounded fast path and preparation does not spend session quota", async t => {
  let calls = 0;
  const { instance } = make(t, request => {
    calls++;
    assert.equal(request.url, origin + "/health");
    return MockResponse.json(readyHealth);
  });
  for (let i = 0; i < 12; i++) await assertState(await prepare(instance), 200, "ready");
  for (let i = 0; i < 10; i++) {
    const response = await instance.dispatchFetch("http://localhost/device/check", {
      method: "POST", headers: { Authorization: `Bearer ${deviceToken}` },
    });
    assert.equal(response.status, 200);
    await response.arrayBuffer();
  }
  assert.equal(calls, 1);
});

test("expired readiness does not run an idle keepalive and checks again only on demand", async t => {
  let calls = 0;
  const { instance } = make(t, () => { calls++; return MockResponse.json(readyHealth); }, {
    constants: { preparationReadyMs: 80 },
  });
  await assertState(await prepare(instance), 200, "ready");
  await sleep(180);
  assert.equal(calls, 1);
  await assertState(await prepare(instance), 200, "ready");
  assert.equal(calls, 2);
});

test("invalid health and redirects enter cooldown without forwarding private credentials", async t => {
  for (const value of [
    { ...readyHealth, ready: false }, { ...readyHealth, pipeline: "unknown" },
    { ...readyHealth, active_sessions: 11 }, { ...readyHealth, active_sessions: 1.5 },
    { ready: true },
  ]) {
    let calls = 0;
    const { instance } = make(t, request => {
      calls++;
      assert.equal(request.url, origin + "/health");
      return MockResponse.json(value);
    });
    await assertState(await prepare(instance), 503, "unavailable", 30000);
    await assertState(await prepare(instance), 503, "unavailable", 30000);
    assert.equal(calls, 1);
  }
  let calls = 0;
  const { instance } = make(t, request => {
    calls++;
    assert.equal(request.url, origin + "/health");
    return new MockResponse(null, { status: 302, headers: { Location: "https://elsewhere.example/steal" } });
  });
  await assertState(await prepare(instance), 503, "unavailable", 30000);
  assert.equal(calls, 1);
});

test("a stalled health request is bounded and failure cooldown prevents repeated GPU wake attempts", async t => {
  const { instance } = make(t, async () => {
    await sleep(250);
    return MockResponse.json(readyHealth);
  }, { constants: { preparationTimeoutMs: 80, preparationFastPathMs: 10 } });
  await assertState(await prepare(instance), 202, "warming", 2000);
  await sleep(120);
  await assertState(await prepare(instance), 503, "unavailable", 30000);
  await sleep(200);
  await assertState(await prepare(instance), 503, "unavailable", 30000);
});

test("poll and health-start limits are separate and persist outside the session budget", async t => {
  let calls = 0;
  const { instance } = make(t, () => { calls++; return MockResponse.json(readyHealth); }, {
    constants: { preparationPollLimit: 3 },
  });
  for (let i = 0; i < 3; i++) await assertState(await prepare(instance), 200, "ready");
  const limited = await prepare(instance);
  assert.equal(limited.status, 429);
  const retry = Number(limited.headers.get("retry-after"));
  assert.ok(retry >= 1 && retry <= 60);
  assert.deepEqual(await limited.json(), { state: "unavailable", retry_after_ms: retry * 1000 });
  assert.equal(calls, 1);

  let starts = 0;
  const second = make(t, () => { starts++; return MockResponse.json(readyHealth); }, {
    constants: { preparationStartLimit: 1, preparationReadyMs: 20 },
  }).instance;
  await assertState(await prepare(second), 200, "ready");
  await sleep(50);
  const startLimited = await prepare(second);
  assert.equal(startLimited.status, 429);
  await startLimited.arrayBuffer();
  assert.equal(starts, 1);
});

test("persisted warming without an owner resumes only its original absolute deadline", async t => {
  let calls = 0;
  const { instance } = make(t, () => { calls++; return MockResponse.json(readyHealth); }, { fixtureState: true });
  const namespace = await instance.getDurableObjectNamespace("DEVICE_RATE_LIMITER");
  const coordinator = namespace.getByName("esp32-companion-control:development-device:v1");
  await coordinator.fixturePreparation(Date.now() + 5000);
  await assertState(await prepare(instance), 200, "ready");
  assert.equal(calls, 1);
  await coordinator.fixturePreparation(Date.now() - 1);
  await assertState(await prepare(instance), 503, "unavailable", 30000);
  assert.equal(calls, 1);
});

test("a backend or credential change cannot reuse stored readiness from a prior deployment", async t => {
  const requests = [];
  const secondOrigin = "https://replacement-fixture--voice-bridge.us-east.modal.run";
  const { instance, reconfigure } = make(t, request => {
    requests.push({ url: request.url, secret: request.headers.get("modal-secret") });
    return MockResponse.json(readyHealth);
  });
  await assertState(await prepare(instance), 200, "ready");
  await reconfigure({ ...envFixture, VOICE_BRIDGE_URL: secondOrigin, VOICE_BRIDGE_MODAL_SECRET: "ws-second-public-fixture" });
  await assertState(await prepare(instance), 200, "ready");
  assert.deepEqual(requests, [
    { url: origin + "/health", secret },
    { url: secondOrigin + "/health", secret: "ws-second-public-fixture" },
  ]);
});
