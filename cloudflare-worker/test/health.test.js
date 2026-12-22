import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { request as httpRequest } from "node:http";
import { after, test } from "node:test";
import { Miniflare, Response as MockResponse, WebSocketPair } from "miniflare";

const config = JSON.parse(await readFile(new URL("../wrangler.jsonc", import.meta.url), "utf8"));
const source = await readFile(new URL(`../${config.main}`, import.meta.url), "utf8");
// Public test fixture, not the credential from .dev.vars.
const testToken = "0123456789abcdef".repeat(4);
function makeWorker(env = {}, withRateLimit = true, suffix = "", provider = () => {
  throw new Error("Unexpected outbound request in a local test");
}) {
  const workerName = config.name + suffix;
  const rateEnv = withRateLimit ? {
    DEVICE_RATE_LIMITER: { type: "durable-object", worker: workerName, exportName: "DeviceRateLimiter" },
  } : {};
  return new Miniflare({
    workers: [{
      dev: { outboundService: { type: "fetcher", handler: provider } },
      config: {
        name: workerName,
        compatibilityDate: config.compatibility_date,
        env: { ...rateEnv, ...env },
        exports: { DeviceRateLimiter: { type: "durable-object", storage: "sqlite" } },
        manifest: {
          mainModule: "index.js",
          modules: { "index.js": { type: "esm", contents: source } },
        },
      },
    }],
    host: "127.0.0.1",
    port: 0,
    cf: false,
  });
}
const worker = makeWorker({ DEVICE_AUTH_TOKEN: { type: "json", value: testToken } });
const unconfiguredWorker = makeWorker();
const malformedConfigWorker = makeWorker({ DEVICE_AUTH_TOKEN: { type: "json", value: `"${testToken}"` } });
const noLimiterWorker = makeWorker({ DEVICE_AUTH_TOKEN: { type: "json", value: testToken } }, false);
const invalidLimiterWorker = makeWorker({
  DEVICE_AUTH_TOKEN: { type: "json", value: testToken },
  DEVICE_RATE_LIMITER: { type: "json", value: "invalid" },
});
const limitedWorker = makeWorker(
  { DEVICE_AUTH_TOKEN: { type: "json", value: testToken } }, true,
  "-burst",
);
const parallelWorker = makeWorker({ DEVICE_AUTH_TOKEN: { type: "json", value: testToken } }, true, "-parallel");
after(() => Promise.all([
  worker, unconfiguredWorker, malformedConfigWorker, noLimiterWorker, invalidLimiterWorker, limitedWorker, parallelWorker,
].map(instance => instance.dispose())));

test("GET /health returns service status as noncached JSON in workerd", async () => {
  const response = await worker.dispatchFetch("http://localhost/health");
  assert.equal(response.status, 200);
  assert.match(response.headers.get("content-type"), /^application\/json/);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(response.headers.get("x-companion-revision"), "gemini-session-v1");
  assert.deepEqual(await response.json(), {
    status: "ok",
    service: "esp32-companion",
    api_version: 1,
  });
});

test("HEAD /health returns status and headers with an empty body", async () => {
  const response = await worker.dispatchFetch("http://localhost/health", { method: "HEAD" });
  assert.equal(response.status, 200);
  assert.match(response.headers.get("content-type"), /^application\/json/);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(await response.text(), "");
});

test("unsupported methods on /health return 405 and advertise allowed methods", async () => {
  for (const method of ["POST", "PUT", "DELETE", "OPTIONS"]) {
    const response = await worker.dispatchFetch("http://localhost/health", { method });
    assert.equal(response.status, 405, method);
    assert.equal(response.headers.get("allow"), "GET, HEAD");
    assert.deepEqual(await response.json(), { error: "method_not_allowed" });
  }
});

test("unknown routes return 404", async () => {
  for (const path of ["/", "/health/", "/not-found"]) {
    for (const method of ["GET", "POST"]) {
      const response = await worker.dispatchFetch(`http://localhost${path}`, { method });
      assert.equal(response.status, 404, `${method} ${path}`);
      assert.deepEqual(await response.json(), { error: "not_found" });
    }
  }
});

test("POST /device/check accepts the correct bearer token without returning it", async () => {
  for (const scheme of ["Bearer", "bearer"]) {
    const response = await worker.dispatchFetch("http://localhost/device/check", {
      method: "POST",
      headers: { Authorization: `${scheme} ${testToken}` },
    });
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("cache-control"), "no-store");
    assert.deepEqual(await response.json(), { authenticated: true });
  }
});

test("missing, incorrect and malformed credentials all get the same 401", async () => {
  for (const authorization of [
    null,
    `Bearer f${testToken.slice(1)}`,
    `Bearer ${testToken.slice(0, -1)}0`,
    `Bearer ${testToken.slice(1)}`,
    `Bearer ${testToken}0`,
    `Basic ${testToken}`,
    `Bearer ${testToken}, Bearer ${testToken}`,
    `Bearer ${testToken.toUpperCase()}`,
    "Bearer invalid",
  ]) {
    const response = await worker.dispatchFetch("http://localhost/device/check", {
      method: "POST",
      headers: authorization ? { Authorization: authorization } : {},
    });
    assert.equal(response.status, 401);
    assert.equal(response.headers.get("cache-control"), "no-store");
    assert.equal(response.headers.get("www-authenticate"), 'Bearer realm="esp32-companion"');
    assert.deepEqual(await response.json(), { error: "unauthorized" });
  }
});

test("a token in a query string or request body does not authenticate", async () => {
  for (const path of ["/device/check", `/device/check?token=${testToken}`]) {
    const response = await worker.dispatchFetch(`http://localhost${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: testToken }),
    });
    assert.equal(response.status, 401);
    assert.deepEqual(await response.json(), { error: "unauthorized" });
  }
});

test("missing or malformed server configuration fails closed, with health still available", async () => {
  for (const instance of [unconfiguredWorker, malformedConfigWorker]) {
    const response = await instance.dispatchFetch("http://localhost/device/check", {
      method: "POST",
      headers: { Authorization: `Bearer ${testToken}` },
    });
    assert.equal(response.status, 503);
    assert.equal(response.headers.get("cache-control"), "no-store");
    assert.deepEqual(await response.json(), { error: "service_unavailable" });
    const healthResponse = await instance.dispatchFetch("http://localhost/health");
    assert.equal(healthResponse.status, 200);
    await healthResponse.arrayBuffer();
  }
});

test("the device check requires POST and advertises that method", async () => {
  for (const method of ["GET", "HEAD", "PUT", "DELETE", "OPTIONS"]) {
    const response = await worker.dispatchFetch("http://localhost/device/check", { method });
    assert.equal(response.status, 405, method);
    assert.equal(response.headers.get("allow"), "POST");
    assert.equal(response.headers.get("cache-control"), "no-store");
    if (method === "HEAD") assert.equal(await response.text(), "");
    else assert.deepEqual(await response.json(), { error: "method_not_allowed" });
  }
});

test("a missing or invalid limiter fails closed after authentication while health stays public", async () => {
  for (const instance of [noLimiterWorker, invalidLimiterWorker]) {
    const response = await instance.dispatchFetch("http://localhost/device/check", {
      method: "POST", headers: { Authorization: `Bearer ${testToken}` },
    });
    assert.equal(response.status, 503);
    assert.equal(response.headers.get("cache-control"), "no-store");
    assert.deepEqual(await response.json(), { error: "service_unavailable" });
    const unauthorized = await instance.dispatchFetch("http://localhost/device/check", { method: "POST" });
    assert.equal(unauthorized.status, 401);
    await unauthorized.arrayBuffer();
    const healthy = await instance.dispatchFetch("http://localhost/health");
    assert.equal(healthy.status, 200);
    await healthy.arrayBuffer();
  }
});

test("device quota ignores bad credentials, enforces 429, and leaves health available", async () => {
  for (let i = 0; i < 12; ++i) {
    const response = await limitedWorker.dispatchFetch("http://localhost/device/check", {
      method: "POST", headers: { Authorization: `Bearer f${testToken.slice(1)}` },
    });
    assert.equal(response.status, 401);
    await response.arrayBuffer();
  }
  for (let i = 0; i < 10; ++i) {
    const response = await limitedWorker.dispatchFetch(`http://localhost/device/check?attempt=${i}`, {
      method: "POST", headers: { Authorization: `Bearer ${testToken}` },
    });
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), { authenticated: true });
  }
  for (let i = 0; i < 2; ++i) {
    const response = await limitedWorker.dispatchFetch(`http://localhost/device/check?different=${i}`, {
      method: "POST", headers: { Authorization: `Bearer ${testToken}` },
    });
    assert.equal(response.status, 429);
    assert.ok(/^[1-9][0-9]?$/.test(response.headers.get("retry-after")));
    assert.ok(Number(response.headers.get("retry-after")) <= 60);
    assert.equal(response.headers.get("cache-control"), "no-store");
    assert.deepEqual(await response.json(), { error: "rate_limited" });
  }
  const unauthorized = await limitedWorker.dispatchFetch("http://localhost/device/check", { method: "POST" });
  assert.equal(unauthorized.status, 401);
  await unauthorized.arrayBuffer();
  const healthy = await limitedWorker.dispatchFetch("http://localhost/health");
  assert.equal(healthy.status, 200);
  await healthy.arrayBuffer();
});

test("parallel authenticated requests share one atomic admission budget", async () => {
  const responses = await Promise.all(Array.from({ length: 20 }, (_, i) =>
    parallelWorker.dispatchFetch(`http://localhost/device/check?parallel=${i}`, {
      method: "POST", headers: { Authorization: `Bearer ${testToken}` },
    })));
  assert.equal(responses.filter(response => response.status === 200).length, 10);
  assert.equal(responses.filter(response => response.status === 429).length, 10);
  for (const response of responses) await response.arrayBuffer();
});

const fixtureKey = "fixture-gemini-api-key-never-valid";
const fixtureTemporaryToken = "auth_tokens/public-test-fixture-not-a-credential";
const authHeaders = { Authorization: `Bearer ${testToken}` };

function sessionWorker(t, provider, env = {}, withRateLimit = true) {
  const instance = makeWorker({
    DEVICE_AUTH_TOKEN: { type: "json", value: testToken },
    GEMINI_API_KEY: { type: "json", value: fixtureKey },
    ...env,
  }, withRateLimit, "-session", provider);
  t.after(() => instance.dispose());
  return instance;
}

async function assertSessionError(response, status, error) {
  assert.equal(response.status, status);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.deepEqual(await response.json(), { error });
}

test("session setup requires POST and authentication before any provider call", async t => {
  let calls = 0;
  const instance = sessionWorker(t, () => { calls++; throw new Error("Must not call provider"); });
  for (const method of ["GET", "HEAD", "PUT", "OPTIONS"]) {
    const response = await instance.dispatchFetch("http://localhost/device/session", { method });
    assert.equal(response.status, 405);
    assert.equal(response.headers.get("allow"), "POST");
    await response.arrayBuffer();
  }
  for (const headers of [{}, { Authorization: `Bearer f${testToken.slice(1)}` }]) {
    const response = await instance.dispatchFetch("http://localhost/device/session", { method: "POST", headers });
    assert.equal(response.headers.get("www-authenticate"), 'Bearer realm="esp32-companion"');
    await assertSessionError(response, 401, "unauthorized");
  }
  assert.equal(calls, 0);
});

test("missing provider key or limiter fails closed without an outbound request", async t => {
  let calls = 0;
  const provider = () => { calls++; throw new Error("Must not call provider"); };
  for (const value of [null, "", "short", ` ${fixtureKey}`]) {
    const instance = sessionWorker(t, provider, { GEMINI_API_KEY: { type: "json", value } });
    await assertSessionError(await instance.dispatchFetch("http://localhost/device/session", {
      method: "POST", headers: authHeaders,
    }), 503, "service_unavailable");
  }
  const noLimiter = sessionWorker(t, provider, {}, false);
  await assertSessionError(await noLimiter.dispatchFetch("http://localhost/device/session", {
    method: "POST", headers: authHeaders,
  }), 503, "service_unavailable");
  assert.equal(calls, 0);
});

test("one-use five-minute token locks the full REST setup and returns only approved fields", async t => {
  const before = Date.now();
  let issued;
  const instance = sessionWorker(t, async request => {
    assert.equal(request.url, "https://generativelanguage.googleapis.com/v1beta/auth_tokens");
    assert.equal(request.method, "POST");
    assert.equal(request.headers.get("x-goog-api-key"), fixtureKey);
    assert.equal(request.headers.get("authorization"), null);
    issued = await request.json();
    return MockResponse.json({ name: fixtureTemporaryToken, secretExtra: fixtureKey, uses: 0 });
  });
  const response = await instance.dispatchFetch("http://localhost/device/session?model=ignored", {
    method: "POST", headers: authHeaders, body: JSON.stringify({ model: "another-model", uses: 0, tools: ["ignored"] }),
  });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("cache-control"), "no-store");
  const result = await response.json();
  assert.deepEqual(Object.keys(result).sort(), ["token", "model", "expires_at", "new_session_expires_at", "websocket_url"].sort());
  assert.equal(result.token, fixtureTemporaryToken);
  assert.equal(result.model, "models/gemini-3.8-live");
  assert.equal(result.websocket_url, "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContentConstrained");
  assert.equal(new URL(result.websocket_url).search, "");
  assert.equal(result.expires_at, issued.expireTime);
  assert.equal(result.new_session_expires_at, issued.newSessionExpireTime);
  assert.equal(Date.parse(issued.expireTime) - Date.parse(issued.newSessionExpireTime), 240000);
  assert.ok(Date.parse(issued.newSessionExpireTime) >= before + 60000);
  assert.ok(Date.parse(issued.newSessionExpireTime) <= Date.now() + 60000);
  assert.equal(issued.uses, 1);
  assert.equal(issued.fieldMask, undefined);
  assert.equal(issued.liveConnectConstraints, undefined);
  assert.deepEqual(issued.bidiGenerateContentSetup, {
    model: "models/gemini-3.8-live",
    generationConfig: { responseModalities: ["AUDIO"], maxOutputTokens: 256 },
    systemInstruction: { parts: [{ text: "You are a friendly robot companion. Speak English and keep replies to one or two short sentences." }] },
    outputAudioTranscription: {},
  });
  assert.ok(!JSON.stringify(result).includes(fixtureKey));
});

test("a private character instruction is trimmed and locked into the audio session", async t => {
  const instruction = "You are a fictional observatory guide.\nAnswer briefly, with dry wit.";
  let issued;
  const instance = sessionWorker(t, async request => {
    issued = await request.json();
    return MockResponse.json({ name: fixtureTemporaryToken });
  }, { CHARACTER_SYSTEM_INSTRUCTION: { type: "json", value: `  ${instruction}\n` } });
  const response = await instance.dispatchFetch("http://localhost/device/session?character=ignored", {
    method: "POST", headers: authHeaders,
    body: JSON.stringify({ systemInstruction: "Client text must not replace the character." }),
  });
  assert.equal(response.status, 200);
  assert.deepEqual(issued.bidiGenerateContentSetup, {
    model: "models/gemini-3.8-live",
    generationConfig: { responseModalities: ["AUDIO"], maxOutputTokens: 256 },
    systemInstruction: { parts: [{ text: instruction }] },
    outputAudioTranscription: {},
  });
  assert.equal(issued.fieldMask, undefined);
  const result = await response.json();
  assert.deepEqual(Object.keys(result).sort(), ["token", "model", "expires_at", "new_session_expires_at", "websocket_url"].sort());
  assert.ok(!JSON.stringify(result).includes(instruction));
});

test("invalid character configuration fails closed before contacting the provider", async t => {
  let calls = 0;
  const provider = () => { calls++; throw new Error("Must not call provider"); };
  for (const value of [null, 42, {}, "", " \r\n\t", "text\u0000hidden", "x".repeat(5001), "é".repeat(2501)]) {
    const instance = sessionWorker(t, provider, { CHARACTER_SYSTEM_INSTRUCTION: { type: "json", value } });
    await assertSessionError(await instance.dispatchFetch("http://localhost/device/session", {
      method: "POST", headers: authHeaders,
    }), 503, "service_unavailable");
  }
  assert.equal(calls, 0);
});

test("character instructions accept the 5000-byte UTF-8 boundary", async t => {
  const instruction = "é".repeat(2500);
  let calls = 0;
  const instance = sessionWorker(t, async request => {
    calls++;
    const issued = await request.json();
    assert.equal(issued.bidiGenerateContentSetup.systemInstruction.parts[0].text, instruction);
    return MockResponse.json({ name: fixtureTemporaryToken });
  }, { CHARACTER_SYSTEM_INSTRUCTION: { type: "json", value: instruction } });
  const response = await instance.dispatchFetch("http://localhost/device/session", {
    method: "POST", headers: authHeaders,
  });
  assert.equal(response.status, 200);
  await response.arrayBuffer();
  assert.equal(calls, 1);
});

test("session issuance and device checks share the same ten-request budget", async t => {
  let calls = 0;
  const instance = sessionWorker(t, () => {
    calls++;
    return MockResponse.json({ name: fixtureTemporaryToken });
  });
  for (let i = 0; i < 10; ++i) {
    const path = i % 2 ? "/device/session" : "/device/check";
    const response = await instance.dispatchFetch(`http://localhost${path}`, { method: "POST", headers: authHeaders });
    assert.equal(response.status, 200);
    await response.arrayBuffer();
  }
  for (const path of ["/device/session", "/device/check"]) {
    const response = await instance.dispatchFetch(`http://localhost${path}`, { method: "POST", headers: authHeaders });
    assert.ok(Number(response.headers.get("retry-after")) >= 1);
    await assertSessionError(response, 429, "rate_limited");
  }
  assert.equal(calls, 5);
});

test("provider rejection and quota failures expose no provider body or key", async t => {
  let providerStatus;
  const instance = sessionWorker(t, () => new MockResponse(fixtureKey, { status: providerStatus }));
  for (providerStatus of [400, 401, 403, 429, 500]) {
    const response = await instance.dispatchFetch("http://localhost/device/session", { method: "POST", headers: authHeaders });
    assert.equal(response.headers.get("x-companion-provider-status"), String(providerStatus));
    if (providerStatus === 429) {
      assert.equal(response.headers.get("retry-after"), "60");
      await assertSessionError(response, 429, "provider_rate_limited");
    } else {
      await assertSessionError(response, 502, "provider_unavailable");
    }
  }
});

test("bad, oversized and credential-echoing provider responses fail closed", async t => {
  let providerResponse;
  const instance = sessionWorker(t, () => providerResponse);
  const cases = [
    new MockResponse("not JSON", { headers: { "Content-Type": "application/json" } }),
    new MockResponse(JSON.stringify({ name: fixtureTemporaryToken })),
    MockResponse.json(null),
    MockResponse.json({}),
    MockResponse.json({ name: "too-short" }),
    MockResponse.json({ name: "invalid token with whitespace" }),
    MockResponse.json({ name: fixtureKey }),
    MockResponse.json({ name: "x".repeat(8193) }),
    MockResponse.json({ name: fixtureTemporaryToken, huge: "x".repeat(16385) }),
  ];
  for (providerResponse of cases) {
    await assertSessionError(await instance.dispatchFetch("http://localhost/device/session", {
      method: "POST", headers: authHeaders,
    }), 502, "provider_unavailable");
  }
});

test("provider redirects cannot forward the API key to another origin", async t => {
  let calls = 0;
  const instance = sessionWorker(t, request => {
    calls++;
    assert.equal(new URL(request.url).origin, "https://generativelanguage.googleapis.com");
    return new MockResponse(null, { status: 302, headers: { Location: "https://example.org/never-follow" } });
  });
  await assertSessionError(await instance.dispatchFetch("http://localhost/device/session", {
    method: "POST", headers: authHeaders,
  }), 502, "provider_unavailable");
  assert.equal(calls, 1);
});

test("an unresponsive provider times out without returning its error details", { timeout: 15000 }, async t => {
  const instance = sessionWorker(t, async () => {
    await new Promise(resolve => setTimeout(resolve, 11000));
    return MockResponse.json({ name: fixtureTemporaryToken });
  });
  const started = Date.now();
  await assertSessionError(await instance.dispatchFetch("http://localhost/device/session", {
    method: "POST", headers: authHeaders,
  }), 504, "provider_timeout");
  assert.ok(Date.now() - started < 13000);
});

const fixtureBridgeOrigin = "https://voice-fixture.trycloudflare.com";
const fixtureBridgeToken = "bc".repeat(32);
const fixtureTicket = "cd".repeat(32);
const bridgeEnv = {
  VOICE_BRIDGE_URL: { type: "json", value: fixtureBridgeOrigin },
  VOICE_BRIDGE_TOKEN: { type: "json", value: fixtureBridgeToken },
};

// Miniflare's dispatchFetch uses a WebSocket client for Upgrade requests. For
// expected HTTP rejections, use HTTP directly so no unaccepted socket remains
// alive during fixture shutdown.
async function rejectedUpgrade(instance, path, headers = {}) {
  const url = new URL(path, await instance.ready);
  return new Promise((resolve, reject) => {
    const request = httpRequest(url, { headers: { Upgrade: "websocket", Connection: "Upgrade", ...headers } }, response => {
      const chunks = [];
      response.on("data", chunk => chunks.push(chunk));
      response.on("error", reject);
      response.on("end", () => resolve(new MockResponse(Buffer.concat(chunks), {
        status: response.statusCode, headers: response.headers,
      })));
    });
    request.on("error", reject);
    request.end();
  });
}

test("bridge session keeps provider credentials on the server and returns only a one-use ticket", async t => {
  const calls = [];
  let registered;
  let issued;
  const instance = sessionWorker(t, async request => {
    calls.push(request.url);
    if (request.url === "https://generativelanguage.googleapis.com/v1beta/auth_tokens") {
      issued = await request.json();
      assert.equal(request.headers.get("x-goog-api-key"), fixtureKey);
      return MockResponse.json({ name: fixtureTemporaryToken });
    }
    assert.equal(request.url, `${fixtureBridgeOrigin}/sessions`);
    assert.equal(request.method, "POST");
    assert.equal(request.headers.get("authorization"), `Bearer ${fixtureBridgeToken}`);
    assert.equal(request.headers.get("x-goog-api-key"), null);
    registered = await request.json();
    return MockResponse.json({ ticket: fixtureTicket });
  }, bridgeEnv);
  const response = await instance.dispatchFetch("http://localhost/device/session?voice=client-override", {
    method: "POST", headers: authHeaders,
    body: JSON.stringify({ voice_bridge_url: "https://untrusted.example", token: testToken }),
  });
  assert.equal(response.status, 200);
  const session = await response.json();
  assert.deepEqual(Object.keys(session).sort(), ["token", "model", "expires_at", "new_session_expires_at", "websocket_url"].sort());
  assert.equal(calls.length, 2);
  assert.deepEqual(registered, {
    token: fixtureTemporaryToken,
    model: "models/gemini-3.8-live",
    expires_at: issued.expireTime,
    new_session_expires_at: issued.newSessionExpireTime,
    websocket_url: "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContentConstrained",
  });
  assert.equal(session.token, fixtureTicket);
  assert.equal(session.websocket_url, "wss://esp32-companion-control.stiener.workers.dev/device/voice");
  for (const secret of [fixtureKey, fixtureBridgeToken, fixtureTemporaryToken, testToken]) {
    assert.ok(!JSON.stringify(session).includes(secret));
  }
});

test("partial, unsafe or reused bridge configuration fails before obtaining a Gemini token", async t => {
  let calls = 0;
  const provider = () => { calls++; throw new Error("No outbound request expected"); };
  const cases = [
    { VOICE_BRIDGE_URL: bridgeEnv.VOICE_BRIDGE_URL },
    { VOICE_BRIDGE_TOKEN: bridgeEnv.VOICE_BRIDGE_TOKEN },
    ...[null, "", "http://voice.example", "https://voice.example/path", "https://voice.example?x=1",
      "https://voice.example#fragment", "https://user:pass@voice.example", "https://voice.example:8443",
      "https://127.0.0.1", "https://localhost", "https://dev.localhost", " https://voice.example"].map(value => ({
      ...bridgeEnv, VOICE_BRIDGE_URL: { type: "json", value },
    })),
    ...[null, "", fixtureBridgeToken.toUpperCase(), "short", testToken].map(value => ({
      ...bridgeEnv, VOICE_BRIDGE_TOKEN: { type: "json", value },
    })),
  ];
  for (const env of cases) {
    const instance = sessionWorker(t, provider, env);
    await assertSessionError(await instance.dispatchFetch("http://localhost/device/session", {
      method: "POST", headers: authHeaders,
    }), 503, "service_unavailable");
  }
  assert.equal(calls, 0);
});

test("bridge registration rejects redirects, failure bodies and malformed tickets without leakage", async t => {
  let bridgeResponse;
  const destinations = [];
  const instance = sessionWorker(t, request => {
    destinations.push(request.url);
    if (new URL(request.url).hostname === "generativelanguage.googleapis.com") {
      return MockResponse.json({ name: fixtureTemporaryToken });
    }
    return bridgeResponse;
  }, bridgeEnv);
  const cases = [
    new MockResponse(fixtureBridgeToken, { status: 503 }),
    new MockResponse(null, { status: 302, headers: { Location: "https://untrusted.example/leak" } }),
    MockResponse.json({ ticket: fixtureBridgeToken }),
    MockResponse.json({ ticket: fixtureTemporaryToken }),
    MockResponse.json({ ticket: fixtureTicket.toUpperCase() }),
    MockResponse.json({ ticket: fixtureTicket, extra: fixtureKey }),
    new MockResponse("not-json", { headers: { "Content-Type": "application/json" } }),
    MockResponse.json({ ticket: "e".repeat(16385) }),
  ];
  for (bridgeResponse of cases) {
    await assertSessionError(await instance.dispatchFetch("http://localhost/device/session", {
      method: "POST", headers: authHeaders,
    }), 503, "voice_bridge_unavailable");
  }
  assert.equal(destinations.length, cases.length * 2);
  assert.ok(destinations.every(url => url === `${fixtureBridgeOrigin}/sessions` ||
    url === "https://generativelanguage.googleapis.com/v1beta/auth_tokens"));
});

test("voice route checks the method, upgrade and single ticket before contacting the bridge", async t => {
  let calls = 0;
  const instance = sessionWorker(t, () => { calls++; throw new Error("No outbound request expected"); }, bridgeEnv);
  const wrongMethod = await instance.dispatchFetch("http://localhost/device/voice", { method: "POST" });
  assert.equal(wrongMethod.headers.get("allow"), "GET");
  await assertSessionError(wrongMethod, 405, "method_not_allowed");
  await assertSessionError(await instance.dispatchFetch(`http://localhost/device/voice?access_token=${fixtureTicket}`),
    426, "websocket_required");
  for (const query of ["", "?access_token=invalid", `?access_token=${fixtureTicket.toUpperCase()}`,
    `?access_token=${fixtureTicket}&access_token=${fixtureTicket}`, `?access_token=${fixtureTicket}&url=https://untrusted.example`]) {
    await assertSessionError(await rejectedUpgrade(instance, `/device/voice${query}`, authHeaders), 401, "unauthorized");
  }
  const unconfigured = sessionWorker(t, () => { calls++; throw new Error("No outbound request expected"); });
  await assertSessionError(await rejectedUpgrade(unconfigured, `/device/voice?access_token=${fixtureTicket}`),
    503, "service_unavailable");
  assert.equal(calls, 0);
});

test("voice proxy passes frames and strips client credentials and backend headers", async t => {
  let calls = 0;
  const instance = sessionWorker(t, request => {
    calls++;
    assert.equal(request.url, `${fixtureBridgeOrigin}/voice?access_token=${fixtureTicket}`);
    assert.equal(request.method, "GET");
    assert.equal(request.headers.get("upgrade"), "websocket");
    assert.equal(request.headers.get("authorization"), `Bearer ${fixtureBridgeToken}`);
    for (const header of ["cookie", "origin", "x-untrusted", "x-goog-api-key", "sec-websocket-protocol"]) {
      assert.equal(request.headers.get(header), null, header);
    }
    const [client, server] = Object.values(new WebSocketPair());
    server.accept();
    server.addEventListener("message", event => server.send(event.data));
    return new MockResponse(null, {
      status: 101, webSocket: client,
      headers: { "Set-Cookie": `secret=${fixtureBridgeToken}`, "X-Origin-Secret": fixtureKey },
    });
  }, bridgeEnv);
  const response = await instance.dispatchFetch(`http://localhost/device/voice?access_token=${fixtureTicket}`, {
    headers: { Upgrade: "websocket", ...authHeaders, Cookie: "private=client", Origin: "https://untrusted.example",
      "X-Untrusted": "must not forward" },
  });
  assert.equal(response.status, 101);
  assert.equal(response.headers.get("set-cookie"), null);
  assert.equal(response.headers.get("x-origin-secret"), null);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(calls, 1);
  const socket = response.webSocket;
  socket.accept();
  const echoed = new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("Voice proxy did not forward frame")), 2000);
    socket.addEventListener("message", event => { clearTimeout(timer); resolve(event.data); }, { once: true });
  });
  socket.send('{"setupComplete":{}}');
  assert.equal(await echoed, '{"setupComplete":{}}');
  socket.close(1000);
});

test("voice proxy scrubs origin failures and never follows redirects", async t => {
  let originStatus;
  let calls = 0;
  const instance = sessionWorker(t, request => {
    calls++;
    assert.equal(new URL(request.url).origin, fixtureBridgeOrigin);
    return new MockResponse(fixtureBridgeToken, {
      status: originStatus, headers: { Location: "https://untrusted.example/leak",
        "Content-Length": String(fixtureBridgeToken.length), Connection: "close" },
    });
  }, bridgeEnv);
  for (originStatus of [302, 401, 403, 429, 500]) {
    const unauthorized = originStatus === 401 || originStatus === 403;
    await assertSessionError(await rejectedUpgrade(instance, `/device/voice?access_token=${fixtureTicket}`),
      unauthorized ? 401 : 503, unauthorized ? "unauthorized" : "voice_bridge_unavailable");
  }
  assert.equal(calls, 5);
});

const fixtureVpcOrigin = "http://127.0.0.1:8789";
const vpcTransport = { type: "json", value: "vpc" };
const bridgeAuthHeaders = { Authorization: `Bearer ${fixtureBridgeToken}` };
const readyVoice = { ready: true, pipeline: "streaming_xtts_demon_tone", active_sessions: 0 };

function vpcEnv(handler, active = true) {
  return {
    VOICE_BRIDGE_TOKEN: bridgeEnv.VOICE_BRIDGE_TOKEN,
    VOICE_BRIDGE_VPC: { type: "fetcher", handler },
    ...(active ? { VOICE_BRIDGE_TRANSPORT: vpcTransport } : {}),
  };
}

test("a candidate VPC binding does not switch the public transport before activation", async t => {
  let privateCalls = 0;
  let publicCalls = 0;
  const instance = sessionWorker(t, request => {
    if (new URL(request.url).hostname === "generativelanguage.googleapis.com") {
      return MockResponse.json({ name: fixtureTemporaryToken });
    }
    assert.equal(request.url, `${fixtureBridgeOrigin}/sessions`);
    publicCalls++;
    return MockResponse.json({ ticket: fixtureTicket });
  }, {
    ...bridgeEnv,
    ...vpcEnv(() => { privateCalls++; throw new Error("Candidate must remain inactive"); }, false),
  });
  const response = await instance.dispatchFetch("http://localhost/device/session", { method: "POST", headers: authHeaders });
  assert.equal(response.status, 200);
  assert.equal((await response.json()).token, fixtureTicket);
  assert.equal(publicCalls, 1);
  assert.equal(privateCalls, 0);
});

test("active VPC session uses the fixed private service and keeps the original ticket contract", async t => {
  let geminiCalls = 0;
  let privateCalls = 0;
  const instance = sessionWorker(t, request => {
    assert.equal(request.url, "https://generativelanguage.googleapis.com/v1beta/auth_tokens");
    geminiCalls++;
    return MockResponse.json({ name: fixtureTemporaryToken });
  }, vpcEnv(async request => {
    privateCalls++;
    assert.equal(request.url, `${fixtureVpcOrigin}/sessions`);
    assert.equal(request.method, "POST");
    assert.equal(request.headers.get("authorization"), `Bearer ${fixtureBridgeToken}`);
    assert.equal(request.headers.get("x-goog-api-key"), null);
    const registered = await request.json();
    assert.equal(registered.token, fixtureTemporaryToken);
    assert.equal(registered.model, "models/gemini-3.8-live");
    assert.equal(registered.websocket_url, "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContentConstrained");
    return MockResponse.json({ ticket: fixtureTicket });
  }));
  const response = await instance.dispatchFetch("http://localhost/device/session?host=untrusted.example", {
    method: "POST", headers: authHeaders, body: JSON.stringify({ port: 80, voice_bridge_url: "http://untrusted.example" }),
  });
  assert.equal(response.status, 200);
  const result = await response.json();
  assert.equal(result.token, fixtureTicket);
  assert.equal(result.websocket_url, "wss://esp32-companion-control.stiener.workers.dev/device/voice");
  assert.deepEqual(Object.keys(result).sort(), ["token", "model", "expires_at", "new_session_expires_at", "websocket_url"].sort());
  for (const secret of [fixtureTemporaryToken, fixtureBridgeToken, fixtureKey, testToken]) {
    assert.ok(!JSON.stringify(result).includes(secret));
  }
  assert.equal(geminiCalls, 1);
  assert.equal(privateCalls, 1);
});

test("unknown transports and incomplete VPC configuration fail closed without any upstream request", async t => {
  let calls = 0;
  const unexpected = () => { calls++; throw new Error("No outbound request expected"); };
  const cases = [
    ...[null, "", "VPC", "auto", 3].map(value => ({ ...bridgeEnv, VOICE_BRIDGE_TRANSPORT: { type: "json", value } })),
    { ...bridgeEnv, VOICE_BRIDGE_TRANSPORT: vpcTransport },
    ...[null, {}, "invalid"].map(value => ({ ...bridgeEnv, VOICE_BRIDGE_TRANSPORT: vpcTransport, VOICE_BRIDGE_VPC: { type: "json", value } })),
    ...[null, "", "short", testToken].map(value => ({ ...vpcEnv(unexpected), VOICE_BRIDGE_TOKEN: { type: "json", value } })),
  ];
  for (const env of cases) {
    const instance = sessionWorker(t, unexpected, env);
    await assertSessionError(await instance.dispatchFetch("http://localhost/device/session", {
      method: "POST", headers: authHeaders,
    }), 503, "service_unavailable");
    await assertSessionError(await rejectedUpgrade(instance, `/device/voice?access_token=${fixtureTicket}`), 503, "service_unavailable");
  }
  assert.equal(calls, 0);
});

test("VPC voice upgrades pass binary frames without leaking client or origin headers", async t => {
  let calls = 0;
  const instance = sessionWorker(t, () => { throw new Error("VPC must not fall back to the public network"); }, {
    ...bridgeEnv,
    ...vpcEnv(request => {
      calls++;
      assert.equal(request.url, `${fixtureVpcOrigin}/voice?access_token=${fixtureTicket}`);
      assert.equal(request.headers.get("upgrade"), "websocket");
      assert.equal(request.headers.get("authorization"), `Bearer ${fixtureBridgeToken}`);
      for (const header of ["cookie", "origin", "x-untrusted", "x-goog-api-key", "sec-websocket-protocol"]) {
        assert.equal(request.headers.get(header), null, header);
      }
      const [client, server] = Object.values(new WebSocketPair());
      server.accept();
      server.addEventListener("message", event => server.send(event.data));
      return new MockResponse(null, { status: 101, webSocket: client, headers: { "Set-Cookie": fixtureBridgeToken, "X-Secret": fixtureKey } });
    }),
  });
  const response = await instance.dispatchFetch(`http://localhost/device/voice?access_token=${fixtureTicket}`, {
    headers: { Upgrade: "websocket", ...authHeaders, Cookie: "private=client", Origin: "https://untrusted.example", "X-Untrusted": "strip" },
  });
  assert.equal(response.status, 101);
  assert.equal(response.headers.get("set-cookie"), null);
  assert.equal(response.headers.get("x-secret"), null);
  const socket = response.webSocket;
  socket.accept();
  const echoed = new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("VPC proxy did not forward frame")), 2000);
    socket.addEventListener("message", event => { clearTimeout(timer); resolve(event.data); }, { once: true });
  });
  socket.send(new Uint8Array([0, 1, 127, 128, 255]));
  assert.deepEqual(new Uint8Array(await echoed), new Uint8Array([0, 1, 127, 128, 255]));
  socket.close(1000);
  assert.equal(calls, 1);
});

test("VPC failures never retry over the public bridge or follow redirects", async t => {
  let status = 302;
  let globalCalls = 0;
  const instance = sessionWorker(t, request => {
    globalCalls++;
    assert.equal(request.url, "https://generativelanguage.googleapis.com/v1beta/auth_tokens");
    return MockResponse.json({ name: fixtureTemporaryToken });
  }, { ...bridgeEnv, ...vpcEnv(() => new MockResponse(fixtureBridgeToken, {
    status, headers: { Location: "https://untrusted.example/leak", Connection: "close" },
  })) });
  await assertSessionError(await instance.dispatchFetch("http://localhost/device/session", {
    method: "POST", headers: authHeaders,
  }), 503, "voice_bridge_unavailable");
  for (status of [302, 401, 403, 429, 500]) {
    const unauthorized = status === 401 || status === 403;
    await assertSessionError(await rejectedUpgrade(instance, `/device/voice?access_token=${fixtureTicket}`),
      unauthorized ? 401 : 503, unauthorized ? "unauthorized" : "voice_bridge_unavailable");
  }
  assert.equal(globalCalls, 1);
});

test("candidate readiness requires the bridge bearer and POST before contacting any service", async t => {
  let calls = 0;
  const unexpected = () => { calls++; throw new Error("No outbound request expected"); };
  const instance = sessionWorker(t, unexpected, vpcEnv(unexpected, false), false);
  for (const method of ["GET", "HEAD", "PUT", "OPTIONS"]) {
    const response = await instance.dispatchFetch("http://localhost/admin/voice/ready", { method, headers: bridgeAuthHeaders });
    assert.equal(response.status, 405);
    assert.equal(response.headers.get("allow"), "POST");
    await response.arrayBuffer();
  }
  for (const headers of [{}, authHeaders, { Authorization: `Bearer ${fixtureBridgeToken.toUpperCase()}` }, { Authorization: "Bearer invalid" }]) {
    await assertSessionError(await instance.dispatchFetch("http://localhost/admin/voice/ready", { method: "POST", headers }), 401, "unauthorized");
  }
  await assertSessionError(await instance.dispatchFetch(`http://localhost/admin/voice/ready?token=${fixtureBridgeToken}`, {
    method: "POST", body: JSON.stringify({ token: fixtureBridgeToken }),
  }), 401, "unauthorized");
  await assertSessionError(await instance.dispatchFetch("http://localhost/admin/voice/ready?url=http://untrusted.example", {
    method: "POST", headers: bridgeAuthHeaders,
  }), 400, "invalid_request");
  for (const env of [{}, bridgeEnv, { ...vpcEnv(unexpected), VOICE_BRIDGE_TOKEN: { type: "json", value: testToken } }]) {
    const missing = sessionWorker(t, unexpected, env, false);
    await assertSessionError(await missing.dispatchFetch("http://localhost/admin/voice/ready", {
      method: "POST", headers: bridgeAuthHeaders,
    }), 503, "service_unavailable");
  }
  assert.equal(calls, 0);
});

test("candidate readiness reports only approved status and does not consume device admission", async t => {
  let privateCalls = 0;
  const instance = sessionWorker(t, () => { throw new Error("Readiness must not call Gemini or the public bridge"); }, {
    ...bridgeEnv,
    ...vpcEnv(async request => {
      privateCalls++;
      assert.equal(request.url, `${fixtureVpcOrigin}/health`);
      assert.equal(request.method, "GET");
      assert.equal(await request.text(), "");
      assert.equal(request.headers.get("authorization"), `Bearer ${fixtureBridgeToken}`);
      assert.equal(request.headers.get("cookie"), null);
      return MockResponse.json({ ...readyVoice, token: fixtureBridgeToken, internal_url: fixtureVpcOrigin }, {
        headers: { "Set-Cookie": fixtureBridgeToken },
      });
    }, false),
  });
  const response = await instance.dispatchFetch("http://localhost/admin/voice/ready", {
    method: "POST", headers: { ...bridgeAuthHeaders, Cookie: "secret=client" }, body: JSON.stringify({ url: "http://untrusted.example" }),
  });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("set-cookie"), null);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.deepEqual(await response.json(), { ready: true, transport: "vpc", pipeline: readyVoice.pipeline });
  for (let i = 0; i < 10; i++) {
    const admitted = await instance.dispatchFetch("http://localhost/device/check", { method: "POST", headers: authHeaders });
    assert.equal(admitted.status, 200);
    await admitted.arrayBuffer();
  }
  await assertSessionError(await instance.dispatchFetch("http://localhost/device/check", {
    method: "POST", headers: authHeaders,
  }), 429, "rate_limited");
  assert.equal(privateCalls, 1);
});

test("candidate readiness scrubs failures, unapproved status and redirect bodies", async t => {
  let candidateResponse;
  let calls = 0;
  const instance = sessionWorker(t, () => { throw new Error("Unexpected public request"); }, vpcEnv(() => {
    calls++;
    return candidateResponse;
  }, false));
  const cases = [
    new MockResponse(fixtureBridgeToken, { status: 503 }),
    new MockResponse(null, { status: 302, headers: { Location: "https://untrusted.example/leak" } }),
    MockResponse.json({ ...readyVoice, ready: false }),
    MockResponse.json({ ...readyVoice, ready: "true" }),
    MockResponse.json({ ...readyVoice, pipeline: fixtureBridgeToken }),
    MockResponse.json({ ...readyVoice, active_sessions: 11 }),
    MockResponse.json({ ...readyVoice, active_sessions: "0" }),
    MockResponse.json({ ...readyVoice, extra: "x".repeat(16385) }),
    new MockResponse("not-json", { headers: { "Content-Type": "application/json" } }),
  ];
  for (candidateResponse of cases) {
    await assertSessionError(await instance.dispatchFetch("http://localhost/admin/voice/ready", {
      method: "POST", headers: bridgeAuthHeaders,
    }), 503, "voice_bridge_unavailable");
  }
  assert.equal(calls, cases.length);
});

test("candidate readiness has a short bounded timeout", { timeout: 7000 }, async t => {
  const instance = sessionWorker(t, () => { throw new Error("Unexpected public request"); }, vpcEnv(async () => {
    await new Promise(resolve => setTimeout(resolve, 4000));
    return MockResponse.json(readyVoice);
  }, false));
  const started = Date.now();
  await assertSessionError(await instance.dispatchFetch("http://localhost/admin/voice/ready", {
    method: "POST", headers: bridgeAuthHeaders,
  }), 504, "voice_bridge_timeout");
  assert.ok(Date.now() - started < 5000);
});

// Public fixtures only: these are deliberately not valid Modal credentials.
const fixtureModalOrigin = "https://companion-fixture--voice-bridge.us-east.modal.run";
const fixtureModalKey = "wk-fixture_key_12345678";
const fixtureModalSecret = "ws-fixture_secret_12345678";
const modalEnv = {
  ...bridgeEnv,
  VOICE_BRIDGE_URL: { type: "json", value: fixtureModalOrigin },
  VOICE_BRIDGE_MODAL_KEY: { type: "json", value: fixtureModalKey },
  VOICE_BRIDGE_MODAL_SECRET: { type: "json", value: fixtureModalSecret },
};

function assertModalHeaders(request) {
  assert.equal(request.headers.get("modal-key"), fixtureModalKey);
  assert.equal(request.headers.get("modal-secret"), fixtureModalSecret);
  assert.equal(request.headers.get("authorization"), `Bearer ${fixtureBridgeToken}`);
  for (const name of ["cookie", "origin", "x-untrusted", "x-goog-api-key"]) {
    assert.equal(request.headers.get(name), null, name);
  }
}

test("Modal public sessions require proxy credentials without changing the device contract", async t => {
  const calls = [];
  const instance = sessionWorker(t, async request => {
    calls.push(request.url);
    if (request.url === "https://generativelanguage.googleapis.com/v1beta/auth_tokens") {
      assert.equal(request.headers.get("modal-key"), null);
      assert.equal(request.headers.get("modal-secret"), null);
      return MockResponse.json({ name: fixtureTemporaryToken });
    }
    assert.equal(request.url, `${fixtureModalOrigin}/sessions`);
    assertModalHeaders(request);
    assert.equal((await request.json()).token, fixtureTemporaryToken);
    return MockResponse.json({ ticket: fixtureTicket });
  }, { ...modalEnv, VOICE_BRIDGE_TRANSPORT: { type: "json", value: "public" } });
  const response = await instance.dispatchFetch("http://localhost/device/session", {
    method: "POST", headers: { ...authHeaders, "Modal-Key": "client-override", "Modal-Secret": "client-secret" },
  });
  assert.equal(response.status, 200);
  const result = await response.json();
  assert.equal(result.token, fixtureTicket);
  assert.equal(result.websocket_url, "wss://esp32-companion-control.stiener.workers.dev/device/voice");
  for (const value of [fixtureModalKey, fixtureModalSecret, fixtureTemporaryToken, fixtureBridgeToken]) {
    assert.ok(!JSON.stringify(result).includes(value));
  }
  assert.equal(calls.length, 2);
});

test("staged Modal readiness and sessions leave active VPC device sessions unchanged", async t => {
  const publicCalls = [];
  let privateCalls = 0;
  const instance = sessionWorker(t, async request => {
    publicCalls.push(request.url);
    if (request.url === "https://generativelanguage.googleapis.com/v1beta/auth_tokens") {
      assert.equal(request.headers.get("modal-key"), null);
      return MockResponse.json({ name: fixtureTemporaryToken });
    }
    assertModalHeaders(request);
    if (request.url === `${fixtureModalOrigin}/health`) {
      assert.equal(request.method, "GET");
      assert.equal(await request.text(), "");
      return MockResponse.json({ ...readyVoice, secret: fixtureModalSecret });
    }
    assert.equal(request.url, `${fixtureModalOrigin}/sessions`);
    return MockResponse.json({ ticket: fixtureTicket });
  }, { ...modalEnv, ...vpcEnv(request => {
    privateCalls++;
    assert.equal(request.url, `${fixtureVpcOrigin}/sessions`);
    assert.equal(request.headers.get("modal-key"), null);
    assert.equal(request.headers.get("modal-secret"), null);
    return MockResponse.json({ ticket: fixtureTicket });
  }) });
  const ready = await instance.dispatchFetch("http://localhost/admin/voice/public/ready", {
    method: "POST", headers: { ...bridgeAuthHeaders, Cookie: "private=client" },
    body: JSON.stringify({ url: "https://untrusted.example" }),
  });
  assert.equal(ready.status, 200);
  assert.deepEqual(await ready.json(), { ready: true, transport: "public", pipeline: readyVoice.pipeline });
  const candidate = await instance.dispatchFetch("http://localhost/admin/voice/public/session", {
    method: "POST", headers: bridgeAuthHeaders,
    body: JSON.stringify({ voice_bridge_url: "https://untrusted.example", model: "untrusted-model" }),
  });
  assert.equal(candidate.status, 200);
  const candidateSession = await candidate.json();
  assert.equal(candidateSession.token, fixtureTicket);
  assert.equal(candidateSession.model, "models/gemini-3.8-live");
  assert.equal(candidateSession.websocket_url, "wss://esp32-companion-control.stiener.workers.dev/admin/voice/public/voice");
  const production = await instance.dispatchFetch("http://localhost/device/session", { method: "POST", headers: authHeaders });
  assert.equal(production.status, 200);
  assert.equal((await production.json()).websocket_url, "wss://esp32-companion-control.stiener.workers.dev/device/voice");
  assert.equal(privateCalls, 1);
  assert.deepEqual(publicCalls, [
    `${fixtureModalOrigin}/health`, "https://generativelanguage.googleapis.com/v1beta/auth_tokens",
    `${fixtureModalOrigin}/sessions`, "https://generativelanguage.googleapis.com/v1beta/auth_tokens",
  ]);
});

test("Modal production and candidate WebSockets inject only server proxy credentials and pass binary audio", async t => {
  for (const candidate of [false, true]) {
    let calls = 0;
    const instance = sessionWorker(t, request => {
      if (request.url === "https://generativelanguage.googleapis.com/v1beta/auth_tokens") {
        return MockResponse.json({ name: fixtureTemporaryToken });
      }
      if (request.url === `${fixtureModalOrigin}/sessions`) return MockResponse.json({ ticket: fixtureTicket });
      calls++;
      assert.equal(request.url, `${fixtureModalOrigin}/voice?access_token=${fixtureTicket}`);
      assertModalHeaders(request);
      const [client, server] = Object.values(new WebSocketPair());
      server.accept();
      server.addEventListener("message", event => server.send(event.data));
      return new MockResponse(null, { status: 101, webSocket: client,
        headers: { "Modal-Key": fixtureModalKey, "Modal-Secret": fixtureModalSecret, "Set-Cookie": fixtureBridgeToken } });
    }, { ...modalEnv, ...(candidate ? vpcEnv(() => { throw new Error("Candidate must not use VPC"); }) : {}) });
    const admission = await instance.dispatchFetch(candidate ? "http://localhost/admin/voice/public/session" : "http://localhost/device/session", {
      method: "POST", headers: candidate ? bridgeAuthHeaders : authHeaders,
    });
    assert.equal(admission.status, 200);
    await admission.arrayBuffer();
    const path = candidate ? "/admin/voice/public/voice" : "/device/voice";
    const response = await instance.dispatchFetch(`http://localhost${path}?access_token=${fixtureTicket}`, {
      headers: { Upgrade: "websocket", ...(candidate ? bridgeAuthHeaders : authHeaders),
        "Modal-Key": "client-override", "Modal-Secret": "client-secret", Cookie: "private=client" },
    });
    assert.equal(response.status, 101);
    for (const name of ["modal-key", "modal-secret", "set-cookie"]) assert.equal(response.headers.get(name), null);
    const socket = response.webSocket;
    socket.accept();
    const echoed = new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("Modal proxy did not forward audio")), 2000);
      socket.addEventListener("message", event => { clearTimeout(timer); resolve(event.data); }, { once: true });
    });
    socket.send(new Uint8Array([0, 1, 127, 128, 255]));
    assert.deepEqual(new Uint8Array(await echoed), new Uint8Array([0, 1, 127, 128, 255]));
    socket.close(1000);
    assert.equal(calls, 1);
    await assertSessionError(await rejectedUpgrade(instance, `${path}?access_token=${fixtureTicket}`, candidate ? bridgeAuthHeaders : {}), 401, "unauthorized");
    assert.equal(calls, 1, "A replay must be rejected before contacting Modal");
  }
});

test("public candidate routes reject wrong methods, device credentials and URL overrides before any upstream call", async t => {
  let calls = 0;
  const unexpected = () => { calls++; throw new Error("No upstream request expected"); };
  const instance = sessionWorker(t, unexpected, { ...modalEnv, ...vpcEnv(unexpected) }, false);
  for (const path of ["/admin/voice/public/ready", "/admin/voice/public/session"]) {
    await assertSessionError(await instance.dispatchFetch(`http://localhost${path}`, { headers: bridgeAuthHeaders }), 405, "method_not_allowed");
    for (const headers of [{}, authHeaders, { Authorization: "Bearer invalid" }]) {
      await assertSessionError(await instance.dispatchFetch(`http://localhost${path}`, { method: "POST", headers }), 401, "unauthorized");
    }
    await assertSessionError(await instance.dispatchFetch(`http://localhost${path}?url=https://untrusted.example`, {
      method: "POST", headers: bridgeAuthHeaders,
    }), 400, "invalid_request");
  }
  await assertSessionError(await instance.dispatchFetch("http://localhost/admin/voice/public/voice", {
    method: "POST", headers: bridgeAuthHeaders,
  }), 405, "method_not_allowed");
  for (const headers of [{}, authHeaders]) {
    await assertSessionError(await rejectedUpgrade(instance, `/admin/voice/public/voice?access_token=${fixtureTicket}`, headers), 401, "unauthorized");
  }
  await assertSessionError(await rejectedUpgrade(instance, `/admin/voice/public/voice?access_token=${fixtureTicket}&url=https://untrusted.example`,
    bridgeAuthHeaders), 401, "unauthorized");
  assert.equal(calls, 0);
});

test("Modal configuration fails closed for missing proxy credentials or unexpected Modal host shapes", async t => {
  let calls = 0;
  const unexpected = () => { calls++; throw new Error("No upstream request expected"); };
  const cases = [
    { VOICE_BRIDGE_MODAL_KEY: { type: "json", value: null } },
    { VOICE_BRIDGE_MODAL_SECRET: { type: "json", value: "" } },
    { VOICE_BRIDGE_MODAL_KEY: { type: "json", value: "ak-wrong-token-kind" } },
    { VOICE_BRIDGE_MODAL_SECRET: { type: "json", value: "ws-contains\nnewline" } },
    ...["https://modal.run", "https://nested.host.modal.run", "https://voice.modal.run/path",
      "https://voice.unapproved-region.modal.run", "https://nested.voice.us-east.modal.run"].map(value => ({
      VOICE_BRIDGE_URL: { type: "json", value },
    })),
  ];
  for (const override of cases) {
    const instance = sessionWorker(t, unexpected, { ...modalEnv, ...override });
    for (const [path, headers] of [["/device/session", authHeaders], ["/admin/voice/public/session", bridgeAuthHeaders],
      ["/admin/voice/public/ready", bridgeAuthHeaders]]) {
      await assertSessionError(await instance.dispatchFetch(`http://localhost${path}`, { method: "POST", headers }), 503, "service_unavailable");
    }
  }
  assert.equal(calls, 0);
});

test("candidate sessions share the device admission budget while readiness remains read only", async t => {
  let sessions = 0;
  const instance = sessionWorker(t, request => {
    if (request.url === "https://generativelanguage.googleapis.com/v1beta/auth_tokens") return MockResponse.json({ name: fixtureTemporaryToken });
    assertModalHeaders(request);
    if (request.url === `${fixtureModalOrigin}/health`) return MockResponse.json(readyVoice);
    assert.equal(request.url, `${fixtureModalOrigin}/sessions`);
    sessions++;
    return MockResponse.json({ ticket: fixtureTicket });
  }, modalEnv);
  for (let i = 0; i < 9; i++) {
    const response = await instance.dispatchFetch("http://localhost/device/check", { method: "POST", headers: authHeaders });
    assert.equal(response.status, 200);
    await response.arrayBuffer();
  }
  const admitted = await instance.dispatchFetch("http://localhost/admin/voice/public/session", { method: "POST", headers: bridgeAuthHeaders });
  assert.equal(admitted.status, 200);
  await admitted.arrayBuffer();
  for (const [path, headers] of [["/device/check", authHeaders], ["/admin/voice/public/session", bridgeAuthHeaders]]) {
    await assertSessionError(await instance.dispatchFetch(`http://localhost${path}`, { method: "POST", headers }), 429, "rate_limited");
  }
  const ready = await instance.dispatchFetch("http://localhost/admin/voice/public/ready", { method: "POST", headers: bridgeAuthHeaders });
  assert.equal(ready.status, 200);
  await ready.arrayBuffer();
  assert.equal(sessions, 1);
});

test("retained Modal credentials never attach to another public origin", async t => {
  const instance = sessionWorker(t, request => {
    assert.equal(request.url, `${fixtureBridgeOrigin}/health`);
    assert.equal(request.headers.get("modal-key"), null);
    assert.equal(request.headers.get("modal-secret"), null);
    return MockResponse.json(readyVoice);
  }, { ...modalEnv, VOICE_BRIDGE_URL: bridgeEnv.VOICE_BRIDGE_URL });
  const response = await instance.dispatchFetch("http://localhost/admin/voice/public/ready", { method: "POST", headers: bridgeAuthHeaders });
  assert.equal(response.status, 200);
  await response.arrayBuffer();
});

test("legacy and deployed US East Modal host forms both use the exact configured origin", async t => {
  for (const origin of ["https://companion-fixture--voice-bridge.modal.run", fixtureModalOrigin]) {
    let calls = 0;
    const instance = sessionWorker(t, request => {
      calls++;
      assert.equal(request.url, `${origin}/health`);
      assertModalHeaders(request);
      return MockResponse.json(readyVoice);
    }, { ...modalEnv, VOICE_BRIDGE_URL: { type: "json", value: origin } });
    const response = await instance.dispatchFetch("http://localhost/admin/voice/public/ready", { method: "POST", headers: bridgeAuthHeaders });
    assert.equal(response.status, 200);
    await response.arrayBuffer();
    assert.equal(calls, 1);
  }
});

test("arbitrary or expired production and candidate tickets cannot wake Modal and an unavailable permit store fails closed", async t => {
  let calls = 0;
  const unexpected = () => { calls++; throw new Error("Invalid tickets must not contact Modal"); };
  const instance = sessionWorker(t, unexpected, modalEnv);
  await assertSessionError(await rejectedUpgrade(instance, `/device/voice?access_token=${fixtureTicket}`), 401, "unauthorized");
  await assertSessionError(await rejectedUpgrade(instance, `/admin/voice/public/voice?access_token=${fixtureTicket}`, bridgeAuthHeaders), 401, "unauthorized");
  const namespace = await instance.getDurableObjectNamespace("DEVICE_RATE_LIMITER");
  const permits = namespace.getByName("esp32-companion-control:development-device:v1");
  const hash = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(fixtureTicket))),
    value => value.toString(16).padStart(2, "0")).join("");
  assert.equal(await permits.allowVoiceTicket(hash, Date.now() + 250), true);
  await new Promise(resolve => setTimeout(resolve, 300));
  await assertSessionError(await rejectedUpgrade(instance, `/device/voice?access_token=${fixtureTicket}`), 401, "unauthorized");
  await assertSessionError(await rejectedUpgrade(instance, `/admin/voice/public/voice?access_token=${fixtureTicket}`, bridgeAuthHeaders), 401, "unauthorized");
  for (const env of [modalEnv, { ...modalEnv, DEVICE_RATE_LIMITER: { type: "json", value: "invalid" } }]) {
    const unavailable = sessionWorker(t, unexpected, env, false);
    await assertSessionError(await rejectedUpgrade(unavailable, `/device/voice?access_token=${fixtureTicket}`), 503, "service_unavailable");
  }
  assert.equal(calls, 0);
});

test("ticket permits expire, have bounded capacity and allow only one concurrent consumer", async t => {
  const instance = sessionWorker(t, () => { throw new Error("Permit checks do not contact an origin"); }, modalEnv);
  const namespace = await instance.getDurableObjectNamespace("DEVICE_RATE_LIMITER");
  const permits = namespace.getByName("esp32-companion-control:development-device:v1");
  const hashes = Array.from({ length: 21 }, (_, index) => index.toString(16).padStart(64, "0"));
  const expiry = Date.now() + 60000;
  assert.equal(await permits.allowVoiceTicket(hashes[0], Date.now() - 1), false);
  assert.equal(await permits.allowVoiceTicket("invalid", expiry), false);
  for (const hash of hashes.slice(0, 20)) assert.equal(await permits.allowVoiceTicket(hash, expiry), true);
  assert.equal(await permits.allowVoiceTicket(hashes[20], expiry), false);
  assert.equal(await permits.allowVoiceTicket(hashes[0], expiry), false);
  const concurrent = await Promise.all([permits.consumeVoiceTicket(hashes[0]), permits.consumeVoiceTicket(hashes[0])]);
  assert.deepEqual(concurrent.sort(), [false, true]);
  assert.equal(await permits.allowVoiceTicket(hashes[20], expiry), true);
});
