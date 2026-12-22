import { DurableObject } from "cloudflare:workers";

const health = {
  status: "ok",
  service: "esp32-companion",
  api_version: 1,
};

const encoder = new TextEncoder();
const deviceRequestLimit = 10;
const deviceWindowMs = 60000;
const voicePermitCapacity = 20;
// One authenticated development device. Never use its secret as a counter key.
const deviceRateKey = "esp32-companion-control:development-device:v1";
const geminiTokenUrl = "https://generativelanguage.googleapis.com/v1beta/auth_tokens";
const geminiWebSocketUrl = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContentConstrained";
const geminiModel = "models/gemini-3.8-live";
const providerTimeoutMs = 10000;
const defaultSystemInstruction = "You are a friendly robot companion. Speak English and keep replies to one or two short sentences.";
// Keep private character text in a Worker Secret, within its 5 KB value limit.
const characterInstructionByteLimit = 5000;
const voiceWebSocketUrl = "wss://esp32-companion-control.stiener.workers.dev/device/voice";
const candidateVoiceWebSocketUrl = "wss://esp32-companion-control.stiener.workers.dev/admin/voice/public/voice";
const voiceVpcOrigin = "http://127.0.0.1:8789";
const voiceReadinessTimeoutMs = 3000;
// Device preparation is independent of conversation admission. It wakes the
// selected service once, then lets Modal's existing idle scaler release it.
const preparationTimeoutMs = 90000;
const preparationReadyMs = 10000;
const preparationCooldownMs = 30000;
const preparationFastPathMs = 400;
const preparationPollLimit = 360;
const preparationStartLimit = 12;
const voicePipelines = new Set([
  "raw_xtts_clone", "xtts_pitch_guard", "xtts_pitch_guard_demon_dsp", "xtts_demon_tone",
  "streaming_xtts_clone", "streaming_xtts_demon_tone",
]);

function validBridgeToken(env) {
  const token = env?.VOICE_BRIDGE_TOKEN;
  return typeof token === "string" && /^[0-9a-f]{64}$/.test(token) && token !== env?.DEVICE_AUTH_TOKEN;
}

function voiceVpcConfig(env) {
  const binding = env?.VOICE_BRIDGE_VPC;
  if (!validBridgeToken(env) || !binding || typeof binding.fetch !== "function") return null;
  // The VPC Service is scoped to the desktop's fixed host and HTTP port. Never
  // accept a private destination from a device, query, or public-origin secret.
  return { token: env.VOICE_BRIDGE_TOKEN, fetch: (path, options) => binding.fetch(`${voiceVpcOrigin}${path}`, options) };
}

function voicePublicConfig(env) {
  const value = env?.VOICE_BRIDGE_URL;
  const token = env?.VOICE_BRIDGE_TOKEN;
  if (value === undefined && token === undefined) return undefined;
  if (typeof value !== "string" || !validBridgeToken(env)) return null;
  try {
    const url = new URL(value);
    // The configured origin owns both fixed routes. Never accept a client URL,
    // credentials, a redirect target, or a path that can change their meaning.
    if (url.protocol !== "https:" || url.username || url.password || url.port ||
        url.pathname !== "/" || url.search || url.hash ||
        (value !== url.origin && value !== `${url.origin}/`) ||
        !/^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$/.test(url.hostname) ||
        url.hostname.endsWith(".localhost")) return null;
    const isModal = url.hostname === "modal.run" || url.hostname.endsWith(".modal.run");
    if (isModal) {
      // Modal's proxy rejects unauthenticated requests before waking a GPU.
      // These credentials belong only to a configured Modal Web Function,
      // never to an arbitrary origin or a redirect supplied by that origin.
      // Retain the legacy host form and the US East regional Web Function
      // form returned by our deployed Modal app; reject other nested hosts.
      if (!/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.us-east)?\.modal\.run$/.test(url.hostname)) return null;
      const key = env?.VOICE_BRIDGE_MODAL_KEY;
      const secret = env?.VOICE_BRIDGE_MODAL_SECRET;
      if (typeof key !== "string" || !key.startsWith("wk-") || !/^[\x21-\x7e]{8,512}$/.test(key) ||
          typeof secret !== "string" || !secret.startsWith("ws-") || !/^[\x21-\x7e]{8,512}$/.test(secret)) return null;
      return { token, modal: true, fetch: (path, options) => {
        const headers = new Headers(options.headers);
        headers.set("Modal-Key", key);
        headers.set("Modal-Secret", secret);
        return fetch(`${url.origin}${path}`, { ...options, headers });
      } };
    }
    return { token, fetch: (path, options) => fetch(`${url.origin}${path}`, options) };
  } catch {
    return null;
  }
}

function voiceBridgeConfig(env) {
  const transport = env?.VOICE_BRIDGE_TRANSPORT;
  if (transport === "vpc") return voiceVpcConfig(env);
  if (transport !== undefined && transport !== "public") return null;
  return voicePublicConfig(env);
}

async function preparationBackendKey(env) {
  // Keep only a digest in DO storage. Rotation or a transport switch must not
  // reuse an old readiness result; credentials themselves are never persisted.
  const value = JSON.stringify([
    env?.VOICE_BRIDGE_TRANSPORT ?? "public", env?.VOICE_BRIDGE_URL ?? "",
    env?.VOICE_BRIDGE_TOKEN ?? "", env?.VOICE_BRIDGE_MODAL_KEY ?? "",
    env?.VOICE_BRIDGE_MODAL_SECRET ?? "",
  ]);
  const bytes = await crypto.subtle.digest("SHA-256", encoder.encode(value));
  return [...new Uint8Array(bytes)].map(byte => byte.toString(16).padStart(2, "0")).join("");
}

function preparationResponse(result, headers) {
  if (result?.state === "ready") return Response.json({ state: "ready" }, { headers });
  if (result?.state === "warming") {
    return Response.json({ state: "warming", retry_after_ms: 2000 }, {
      status: 202, headers: { ...headers, "Retry-After": "2" },
    });
  }
  if (result?.state === "limited" && Number.isInteger(result.retryAfterSeconds) &&
      result.retryAfterSeconds >= 1 && result.retryAfterSeconds <= 60) {
    return Response.json({ state: "unavailable", retry_after_ms: result.retryAfterSeconds * 1000 }, {
      status: 429, headers: { ...headers, "Retry-After": String(result.retryAfterSeconds) },
    });
  }
  return Response.json({ state: "unavailable", retry_after_ms: 30000 }, {
    status: 503, headers: { ...headers, "Retry-After": "30" },
  });
}

async function prepareDeviceVoice(request, env, headers) {
  if (request.method !== "POST") return Response.json({ error: "method_not_allowed" }, {
    status: 405, headers: { ...headers, Allow: "POST" },
  });
  const rejection = authenticateDevice(request, env, headers);
  if (rejection) return rejection;
  // The endpoint cannot select a destination, duration, credentials or model.
  if (!await emptyPreparationRequest(request)) {
    return Response.json({ error: "invalid_request" }, { status: 400, headers });
  }
  try {
    const limiter = env?.DEVICE_RATE_LIMITER;
    if (!limiter || typeof limiter.getByName !== "function") throw new Error("No preparation coordinator");
    return preparationResponse(await limiter.getByName(deviceRateKey).prepareVoice(), headers);
  } catch {
    return preparationResponse(null, headers);
  }
}

async function emptyPreparationRequest(request) {
  if (new URL(request.url).search || ![null, "0"].includes(request.headers.get("Content-Length"))) return false;
  if (request.body === null) return true;
  // HTTP runtimes can expose an empty POST as a readable stream. Inspect at
  // most its first chunk; never buffer a body or wait indefinitely for one.
  const reader = request.body.getReader();
  let timer;
  try {
    return await Promise.race([
      reader.read().then(part => part.done === true),
      new Promise(resolve => { timer = setTimeout(() => resolve(false), 500); }),
    ]);
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

async function voiceTicketHash(ticket) {
  const digest = await crypto.subtle.digest("SHA-256", encoder.encode(ticket));
  return [...new Uint8Array(digest)].map(value => value.toString(16).padStart(2, "0")).join("");
}

async function consumeModalVoicePermit(ticket, env, headers) {
  try {
    const limiter = env?.DEVICE_RATE_LIMITER;
    if (!limiter || typeof limiter.getByName !== "function") throw new Error("No ticket permit store");
    const allowed = await limiter.getByName(deviceRateKey).consumeVoiceTicket(await voiceTicketHash(ticket));
    if (typeof allowed !== "boolean") throw new Error("Invalid ticket permit response");
    if (!allowed) return Response.json({ error: "unauthorized" }, { status: 401, headers });
    return null;
  } catch {
    return Response.json({ error: "service_unavailable" }, { status: 503, headers });
  }
}

async function registerVoiceSession(bridge, session, headers, websocketUrl = voiceWebSocketUrl, env) {
  const signal = AbortSignal.timeout(providerTimeoutMs);
  try {
    const response = await bridge.fetch("/sessions", {
      method: "POST", redirect: "manual", signal,
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${bridge.token}` },
      body: JSON.stringify(session),
    });
    if (!response.ok) {
      await response.body?.cancel();
      return Response.json({ error: "voice_bridge_unavailable" }, { status: 503, headers });
    }
    const result = await readProviderJson(response);
    if (!result || Object.keys(result).length !== 1 || typeof result.ticket !== "string" ||
        !/^[0-9a-f]{64}$/.test(result.ticket) || result.ticket === bridge.token ||
        result.ticket === session.token) throw new Error("Invalid voice ticket");
    if (bridge.modal) {
      // The public socket route cannot wake a billed GPU for arbitrary hex
      // strings. Admit a hash of this server-issued ticket, once, until the
      // same new-session deadline. Candidate sockets use the same permit so
      // rejected/replayed tickets never depend on Modal's WebSocket error mapping.
      const limiter = env?.DEVICE_RATE_LIMITER;
      if (!limiter || typeof limiter.getByName !== "function" ||
          await limiter.getByName(deviceRateKey).allowVoiceTicket(await voiceTicketHash(result.ticket),
            Date.parse(session.new_session_expires_at)) !== true) throw new Error("Voice ticket permit rejected");
    }
    // The bridge receives only the constrained Gemini token; the device
    // receives only a one-use bridge ticket. Neither receives the API key.
    return Response.json({ ...session, token: result.ticket, websocket_url: websocketUrl }, { headers });
  } catch {
    return Response.json({ error: signal.aborted ? "voice_bridge_timeout" : "voice_bridge_unavailable" }, {
      status: signal.aborted ? 504 : 503, headers,
    });
  }
}

async function proxyVoice(request, env, headers, selectedBridge) {
  if (request.method !== "GET") {
    return Response.json({ error: "method_not_allowed" }, { status: 405, headers: { ...headers, Allow: "GET" } });
  }
  if (request.headers.get("Upgrade")?.toLowerCase() !== "websocket") {
    return Response.json({ error: "websocket_required" }, { status: 426, headers: { ...headers, Upgrade: "websocket" } });
  }
  const query = new URL(request.url).searchParams;
  const ticket = query.get("access_token");
  if ([...query].length !== 1 || !ticket || !/^[0-9a-f]{64}$/.test(ticket)) {
    return Response.json({ error: "unauthorized" }, { status: 401, headers });
  }
  const bridge = selectedBridge === undefined ? voiceBridgeConfig(env) : selectedBridge;
  if (!bridge) return Response.json({ error: "service_unavailable" }, { status: 503, headers });
  if (bridge.modal) {
    const rejection = await consumeModalVoicePermit(ticket, env, headers);
    if (rejection) return rejection;
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), providerTimeoutMs);
  try {
    const response = await bridge.fetch(`/voice?access_token=${ticket}`, {
      redirect: "manual", signal: controller.signal,
      // Workers creates the protocol handshake headers. Do not forward device
      // credentials, cookies, origin overrides, or arbitrary request headers.
      headers: { Upgrade: "websocket", Authorization: `Bearer ${bridge.token}` },
    });
    if (response.status !== 101 || !response.webSocket) {
      await response.body?.cancel();
      const status = response.status === 401 || response.status === 403 ? 401 : 503;
      return Response.json({ error: status === 401 ? "unauthorized" : "voice_bridge_unavailable" }, { status, headers });
    }
    // Pass the socket through without accepting it or processing audio in the
    // Worker. Strip all origin response headers, including cookies and errors.
    return new Response(null, { status: 101, webSocket: response.webSocket, headers });
  } catch {
    return Response.json({ error: controller.signal.aborted ? "voice_bridge_timeout" : "voice_bridge_unavailable" }, {
      status: controller.signal.aborted ? 504 : 503, headers,
    });
  } finally {
    // Timeout covers the handshake only, never a healthy ongoing conversation.
    clearTimeout(timer);
  }
}

function authenticateVoiceAdmin(request, env, headers) {
  if (!validBridgeToken(env)) return Response.json({ error: "service_unavailable" }, { status: 503, headers });
  return authenticateBearer(request, env.VOICE_BRIDGE_TOKEN, headers);
}

async function probeVoiceReadiness(request, env, headers, transport) {
  if (request.method !== "POST") {
    return Response.json({ error: "method_not_allowed" }, { status: 405, headers: { ...headers, Allow: "POST" } });
  }
  const rejection = authenticateVoiceAdmin(request, env, headers);
  if (rejection) return rejection;
  if (new URL(request.url).search) return Response.json({ error: "invalid_request" }, { status: 400, headers });
  const bridge = transport === "vpc" ? voiceVpcConfig(env) : voicePublicConfig(env);
  if (!bridge) return Response.json({ error: "service_unavailable" }, { status: 503, headers });
  const signal = AbortSignal.timeout(voiceReadinessTimeoutMs);
  try {
    // Probe the fixed candidate without changing the active device transport.
    // This reads status only: no Gemini token, session, synthesis, or device
    // admission is consumed. Never forward client body or headers upstream.
    const response = await bridge.fetch("/health", {
      method: "GET", redirect: "manual", signal,
      headers: { Authorization: `Bearer ${bridge.token}` },
    });
    if (response.status !== 200) {
      await response.body?.cancel();
      throw new Error("Voice bridge is not ready");
    }
    const result = await readProviderJson(response);
    if (result?.ready !== true || !voicePipelines.has(result.pipeline) ||
        !Number.isInteger(result.active_sessions) || result.active_sessions < 0 || result.active_sessions > 10) {
      throw new Error("Invalid voice readiness response");
    }
    return Response.json({ ready: true, transport, pipeline: result.pipeline }, { headers });
  } catch {
    return Response.json({ error: signal.aborted ? "voice_bridge_timeout" : "voice_bridge_unavailable" }, {
      status: signal.aborted ? 504 : 503, headers,
    });
  }
}

async function usePublicVoiceCandidate(request, env, headers, websocket) {
  const method = websocket ? "GET" : "POST";
  if (request.method !== method) {
    return Response.json({ error: "method_not_allowed" }, { status: 405, headers: { ...headers, Allow: method } });
  }
  const rejection = authenticateVoiceAdmin(request, env, headers);
  if (rejection) return rejection;
  if (!websocket && new URL(request.url).search) {
    return Response.json({ error: "invalid_request" }, { status: 400, headers });
  }
  const bridge = voicePublicConfig(env);
  if (!bridge) return Response.json({ error: "service_unavailable" }, { status: 503, headers });
  if (websocket) return proxyVoice(request, env, headers, bridge);
  // Candidate sessions use the existing global admission budget. The admin
  // credential never provides a way around provider limits or device policy.
  const throttled = await enforceDeviceRateLimit(env, headers);
  if (throttled) return throttled;
  return createGeminiSession(env, headers, bridge, candidateVoiceWebSocketUrl);
}

async function readProviderJson(response) {
  if (!response.headers.get("Content-Type")?.toLowerCase().startsWith("application/json") || !response.body) {
    throw new Error("Invalid provider response");
  }
  const reader = response.body.getReader();
  const chunks = [];
  let size = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > 16384) {
        await reader.cancel();
        throw new Error("Provider response too large");
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
}

async function createGeminiSession(env, headers, selectedBridge, websocketUrl = voiceWebSocketUrl) {
  const bridge = selectedBridge === undefined ? voiceBridgeConfig(env) : selectedBridge;
  if (bridge === null) return Response.json({ error: "service_unavailable" }, { status: 503, headers });
  const key = env?.GEMINI_API_KEY;
  if (typeof key !== "string" || key.length < 20 || key.length > 4096 || /\s/.test(key)) {
    return Response.json({ error: "service_unavailable" }, { status: 503, headers });
  }
  const configuredInstruction = env?.CHARACTER_SYSTEM_INSTRUCTION;
  const systemInstruction = configuredInstruction === undefined ? defaultSystemInstruction :
    typeof configuredInstruction === "string" ? configuredInstruction.trim() : "";
  if (!systemInstruction ||
      (configuredInstruction !== undefined && encoder.encode(configuredInstruction).byteLength > characterInstructionByteLimit) ||
      /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(systemInstruction)) {
    return Response.json({ error: "service_unavailable" }, { status: 503, headers });
  }
  const now = Date.now();
  const expiresAt = new Date(now + 5 * 60000).toISOString();
  const newSessionExpiresAt = new Date(now + 60000).toISOString();
  const signal = AbortSignal.timeout(providerTimeoutMs);
  try {
    const response = await fetch(geminiTokenUrl, {
      method: "POST",
      redirect: "manual",
      signal,
      headers: { "Content-Type": "application/json", "x-goog-api-key": key },
      body: JSON.stringify({
        uses: 1,
        expireTime: expiresAt,
        newSessionExpireTime: newSessionExpiresAt,
        // The REST schema calls this bidiGenerateContentSetup. Omitting a
        // fieldMask locks the entire setup, including the absence of tools.
        bidiGenerateContentSetup: {
          model: geminiModel,
          generationConfig: { responseModalities: ["AUDIO"], maxOutputTokens: 256 },
          systemInstruction: {
            parts: [{ text: systemInstruction }],
          },
          outputAudioTranscription: {},
        },
      }),
    });
    if (!response.ok) {
      await response.body?.cancel();
      const errorHeaders = { ...headers, "X-Companion-Provider-Status": String(response.status) };
      if (response.status === 429) {
        return Response.json({ error: "provider_rate_limited" }, {
          status: 429, headers: { ...errorHeaders, "Retry-After": "60" },
        });
      }
      return Response.json({ error: "provider_unavailable" }, { status: 502, headers: errorHeaders });
    }
    const result = await readProviderJson(response);
    const token = result?.name;
    if (typeof token !== "string" || token.length < 16 || token.length > 8192 ||
        !/^[\x21-\x7e]+$/.test(token) || token.includes(key)) {
      throw new Error("Invalid temporary token");
    }
    // Provider bodies/errors and long-lived credentials must never be logged
    // or passed through. Only the temporary credential belongs in this reply.
    const session = {
      token,
      model: geminiModel,
      expires_at: expiresAt,
      new_session_expires_at: newSessionExpiresAt,
      websocket_url: geminiWebSocketUrl,
    };
    if (bridge) return registerVoiceSession(bridge, session, headers, websocketUrl, env);
    return Response.json(session, { headers });
  } catch {
    return Response.json({ error: signal.aborted ? "provider_timeout" : "provider_unavailable" }, {
      status: signal.aborted ? 504 : 502, headers,
    });
  }
}

export class DeviceRateLimiter extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    ctx.storage.sql.exec("CREATE TABLE IF NOT EXISTS admissions (id INTEGER PRIMARY KEY, admitted_at INTEGER NOT NULL)");
    ctx.storage.sql.exec("CREATE TABLE IF NOT EXISTS voice_tickets (ticket_hash TEXT PRIMARY KEY, expires_at INTEGER NOT NULL)");
    ctx.storage.sql.exec("CREATE TABLE IF NOT EXISTS preparation_polls (id INTEGER PRIMARY KEY, admitted_at INTEGER NOT NULL)");
    ctx.storage.sql.exec("CREATE TABLE IF NOT EXISTS preparation_starts (id INTEGER PRIMARY KEY, admitted_at INTEGER NOT NULL)");
    ctx.storage.sql.exec("CREATE TABLE IF NOT EXISTS voice_preparation (id INTEGER PRIMARY KEY CHECK (id = 1), backend_key TEXT NOT NULL, generation TEXT NOT NULL, state TEXT NOT NULL, deadline INTEGER NOT NULL, ready_until INTEGER NOT NULL, cooldown_until INTEGER NOT NULL)");
    this.voiceProbe = null;
  }

  preparationAllowance(table, limit, now) {
    // These names are private server constants, never RPC/client arguments.
    if (!new Set(["preparation_polls", "preparation_starts"]).has(table)) throw new Error("Invalid preparation counter");
    return this.ctx.storage.transactionSync(() => {
      const sql = this.ctx.storage.sql;
      sql.exec(`DELETE FROM ${table} WHERE admitted_at <= ?`, now - deviceWindowMs);
      const { used, oldest } = sql.exec(`SELECT COUNT(*) AS used, MIN(admitted_at) AS oldest FROM ${table}`).one();
      if (used >= limit) return {
        state: "limited", retryAfterSeconds: Math.max(1, Math.min(60, Math.ceil((oldest + deviceWindowMs - now) / 1000))),
      };
      sql.exec(`INSERT INTO ${table} (admitted_at) VALUES (?)`, now);
      return null;
    });
  }

  preparationRow() {
    return [...this.ctx.storage.sql.exec("SELECT * FROM voice_preparation WHERE id = 1")][0];
  }

  async prepareVoice() {
    const limited = this.preparationAllowance("preparation_polls", preparationPollLimit, Date.now());
    if (limited) return limited;
    const bridge = voiceBridgeConfig(this.env);
    if (!bridge) return { state: "unavailable" };
    const backendKey = await preparationBackendKey(this.env);
    const now = Date.now();
    let row = this.preparationRow();
    if (row?.backend_key !== backendKey) {
      this.voiceProbe?.controller.abort();
      this.voiceProbe = null;
      row = undefined;
    }
    if (row?.state === "ready" && row.ready_until > now) return { state: "ready" };
    if (row?.state === "failed" && row.cooldown_until > now) return { state: "unavailable" };
    if (row?.state === "warming" && row.deadline <= now) {
      this.voiceProbe?.controller.abort();
      this.ctx.storage.sql.exec("UPDATE voice_preparation SET state = 'failed', cooldown_until = ? WHERE id = 1", now + preparationCooldownMs);
      return { state: "unavailable" };
    }
    let startCounted = false;
    if (row?.state !== "warming") {
      const startLimited = this.preparationAllowance("preparation_starts", preparationStartLimit, now);
      if (startLimited) return startLimited;
      startCounted = true;
      row = { backend_key: backendKey, generation: crypto.randomUUID(), state: "warming", deadline: now + preparationTimeoutMs };
      this.ctx.storage.sql.exec("INSERT OR REPLACE INTO voice_preparation (id, backend_key, generation, state, deadline, ready_until, cooldown_until) VALUES (1, ?, ?, 'warming', ?, 0, 0)", row.backend_key, row.generation, row.deadline);
    }
    if (this.voiceProbe?.generation === row.generation) return { state: "warming" };
    if (!startCounted) {
      const resumeLimited = this.preparationAllowance("preparation_starts", preparationStartLimit, now);
      if (resumeLimited) return resumeLimited;
    }
    // A restart resumes the existing absolute deadline. It cannot create a
    // fresh 90-second window indefinitely or rely on a vanished local promise.
    const probe = { generation: row.generation, controller: new AbortController(), promise: null };
    this.voiceProbe = probe;
    probe.promise = this.runPreparation(bridge, row, probe).finally(() => {
      if (this.voiceProbe === probe) this.voiceProbe = null;
    });
    // DO waitUntil lasts up to 15 minutes, unlike a Worker's 30-second grace.
    // No alarm, recurring keepalive, GPU minimum, session or Gemini call exists.
    this.ctx.waitUntil(probe.promise);
    let timer;
    try {
      return await Promise.race([
        probe.promise,
        new Promise(resolve => { timer = setTimeout(() => resolve({ state: "warming" }), preparationFastPathMs); }),
      ]);
    } finally {
      clearTimeout(timer);
    }
  }

  async runPreparation(bridge, row, probe) {
    let ready = false;
    const timer = setTimeout(() => probe.controller.abort(), Math.max(1, row.deadline - Date.now()));
    try {
      const response = await bridge.fetch("/health", {
        method: "GET", redirect: "manual", signal: probe.controller.signal,
        headers: { Authorization: `Bearer ${bridge.token}` },
      });
      if (response.status !== 200) {
        await response.body?.cancel();
        throw new Error("Voice not ready");
      }
      const health = await readProviderJson(response);
      ready = health?.ready === true && voicePipelines.has(health.pipeline) &&
        Number.isInteger(health.active_sessions) && health.active_sessions >= 0 && health.active_sessions <= 10 &&
        Date.now() < row.deadline && !probe.controller.signal.aborted;
    } catch {
      ready = false;
    } finally {
      clearTimeout(timer);
    }
    const now = Date.now();
    // A completed old request must not overwrite a new backend or expired job.
    const current = this.preparationRow();
    if (current?.generation !== row.generation || current.backend_key !== row.backend_key || current.state !== "warming") {
      return { state: "unavailable" };
    }
    this.ctx.storage.sql.exec("UPDATE voice_preparation SET state = ?, ready_until = ?, cooldown_until = ? WHERE id = 1", ready ? "ready" : "failed", ready ? now + preparationReadyMs : 0, ready ? 0 : now + preparationCooldownMs);
    return { state: ready ? "ready" : "unavailable" };
  }

  admit() {
    // One globally addressed object serializes admission decisions. Persist the
    // bounded timestamp set so an isolate restart cannot reset the allowance.
    const now = Date.now();
    return this.ctx.storage.transactionSync(() => {
      const sql = this.ctx.storage.sql;
      sql.exec("DELETE FROM admissions WHERE admitted_at <= ?", now - deviceWindowMs);
      const { used, oldest } = sql.exec("SELECT COUNT(*) AS used, MIN(admitted_at) AS oldest FROM admissions").one();
      if (used >= deviceRequestLimit) {
        const retryAfterSeconds = Math.max(1, Math.min(60, Math.ceil((oldest + deviceWindowMs - now) / 1000)));
        return { success: false, retryAfterSeconds };
      }
      sql.exec("INSERT INTO admissions (admitted_at) VALUES (?)", now);
      return { success: true };
    });
  }

  allowVoiceTicket(hash, expiresAt) {
    const now = Date.now();
    if (typeof hash !== "string" || !/^[0-9a-f]{64}$/.test(hash) ||
        !Number.isSafeInteger(expiresAt) || expiresAt <= now) return false;
    return this.ctx.storage.transactionSync(() => {
      const sql = this.ctx.storage.sql;
      sql.exec("DELETE FROM voice_tickets WHERE expires_at <= ?", now);
      const { used } = sql.exec("SELECT COUNT(*) AS used FROM voice_tickets").one();
      if (used >= voicePermitCapacity || [...sql.exec("SELECT ticket_hash FROM voice_tickets WHERE ticket_hash = ?", hash)].length) return false;
      sql.exec("INSERT INTO voice_tickets (ticket_hash, expires_at) VALUES (?, ?)", hash, Math.min(expiresAt, now + deviceWindowMs));
      return true;
    });
  }

  consumeVoiceTicket(hash) {
    const now = Date.now();
    if (typeof hash !== "string" || !/^[0-9a-f]{64}$/.test(hash)) return false;
    return this.ctx.storage.transactionSync(() => {
      const sql = this.ctx.storage.sql;
      sql.exec("DELETE FROM voice_tickets WHERE expires_at <= ?", now);
      const found = [...sql.exec("SELECT ticket_hash FROM voice_tickets WHERE ticket_hash = ?", hash)].length === 1;
      if (found) sql.exec("DELETE FROM voice_tickets WHERE ticket_hash = ?", hash);
      return found;
    });
  }
}

function authenticateBearer(request, expected, headers) {
  // Our generated device credential is exactly 32 random bytes encoded as hex.
  // A missing or malformed server secret must never authorize a request.
  if (typeof expected !== "string" || !/^[0-9a-f]{64}$/.test(expected)) {
    return Response.json({ error: "service_unavailable" }, { status: 503, headers });
  }

  const supplied = /^Bearer ([0-9a-f]{64})$/i.exec(request.headers.get("Authorization") || "");
  if (!supplied || !crypto.subtle.timingSafeEqual(
    encoder.encode(supplied[1]), encoder.encode(expected),
  )) {
    return Response.json({ error: "unauthorized" }, {
      status: 401,
      headers: { ...headers, "WWW-Authenticate": 'Bearer realm="esp32-companion"' },
    });
  }
  return null;
}

function authenticateDevice(request, env, headers) {
  return authenticateBearer(request, env?.DEVICE_AUTH_TOKEN, headers);
}

async function enforceDeviceRateLimit(env, headers) {
  const limiter = env?.DEVICE_RATE_LIMITER;
  if (!limiter || typeof limiter.getByName !== "function") {
    return Response.json({ error: "service_unavailable" }, { status: 503, headers });
  }
  try {
    const result = await limiter.getByName(deviceRateKey).admit();
    if (typeof result?.success !== "boolean") {
      return Response.json({ error: "service_unavailable" }, { status: 503, headers });
    }
    if (!result.success) {
      if (!Number.isInteger(result.retryAfterSeconds) || result.retryAfterSeconds < 1 || result.retryAfterSeconds > 60) {
        return Response.json({ error: "service_unavailable" }, { status: 503, headers });
      }
      return Response.json({ error: "rate_limited" }, {
        status: 429,
        headers: { ...headers, "Retry-After": String(result.retryAfterSeconds) },
      });
    }
  } catch {
    // A limiter outage must not allow unbounded provider calls later.
    return Response.json({ error: "service_unavailable" }, { status: 503, headers });
  }
  return null;
}

export default {
  async fetch(request, env) {
    const { pathname } = new URL(request.url);
    const headers = { "Cache-Control": "no-store", "X-Companion-Revision": "gemini-session-v1" };

    if (pathname === "/device/voice") return proxyVoice(request, env, headers);
    if (pathname === "/device/prepare") return prepareDeviceVoice(request, env, headers);
    if (pathname === "/admin/voice/ready") return probeVoiceReadiness(request, env, headers, "vpc");
    if (pathname === "/admin/voice/public/ready") return probeVoiceReadiness(request, env, headers, "public");
    if (pathname === "/admin/voice/public/session") return usePublicVoiceCandidate(request, env, headers, false);
    if (pathname === "/admin/voice/public/voice") return usePublicVoiceCandidate(request, env, headers, true);

    if (pathname === "/device/check" || pathname === "/device/session") {
      if (request.method !== "POST") {
        return Response.json({ error: "method_not_allowed" }, {
          status: 405,
          headers: { ...headers, Allow: "POST" },
        });
      }
      const rejection = authenticateDevice(request, env, headers);
      if (rejection) return rejection;
      // Session policy is server-owned; client bodies and query options are
      // never parsed or forwarded to Google.
      const throttled = await enforceDeviceRateLimit(env, headers);
      if (throttled) return throttled;
      if (pathname === "/device/session") return createGeminiSession(env, headers);
      return Response.json({ authenticated: true }, { headers });
    }

    if (pathname !== "/health") {
      return Response.json({ error: "not_found" }, { status: 404, headers });
    }

    if (request.method !== "GET" && request.method !== "HEAD") {
      return Response.json({ error: "method_not_allowed" }, {
        status: 405,
        headers: { ...headers, Allow: "GET, HEAD" },
      });
    }

    return new Response(request.method === "HEAD" ? null : JSON.stringify(health), {
      headers: { ...headers, "Content-Type": "application/json; charset=utf-8" },
    });
  },
};
