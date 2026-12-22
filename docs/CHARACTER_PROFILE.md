# Private character instructions

The Worker accepts an optional `CHARACTER_SYSTEM_INSTRUCTION` Secret. Its text becomes the system instruction locked into each new Gemini Live session. An absent Secret retains the existing friendly-companion instruction. A present but invalid value returns `503 service_unavailable` without contacting Gemini.

Keep the value to **5,000 UTF-8 bytes**, including surrounding whitespace. This fits Cloudflare's [5 KB environment-variable limit](https://developers.cloudflare.com/workers/platform/limits/#environment-variables), which includes Secrets. The Worker trims surrounding whitespace before sending the instruction. Empty text, non-string values, oversized values, and control characters other than tab/newline/carriage return are rejected. Count bytes rather than characters when preparing a multilingual profile.

Store private character material outside tracked source. Put only the compact runtime instruction in the Secret; larger reference documents and examples remain in the private character bundle. The instruction is sent to Gemini for the session, but it is not returned to the robot or included in application logs. Treat it as server configuration: the robot cannot select or replace it through request bodies or query parameters.

For local development, the optional value can be supplied through the existing ignored `.dev.vars` configuration. Production uses the Worker Secret with the same name. Do not add it to the required-secret list, since the generic configuration remains valid without it. Setting or changing it affects newly issued sessions; already-running sessions retain their locked setup.

This hook changes character instructions only. It keeps the current model, output limit, token policy, and authentication. The optional voice bridge below selects cloned speech separately.

## Cloned voice bridge

The robot normally uses [Modal A10 on demand](MODAL_RUNBOOK.md). The Worker uses the `public` transport, the deployed Modal HTTPS origin in `VOICE_BRIDGE_URL`, and the private proxy credentials `VOICE_BRIDGE_MODAL_KEY` and `VOICE_BRIDGE_MODAL_SECRET`. The URL permits only a root path, with no query, credentials or custom port.

The Worker and the selected bridge share `VOICE_BRIDGE_TOKEN`, a separate random 32-byte secret encoded as 64 lowercase hexadecimal characters. It must differ from `DEVICE_AUTH_TOKEN`. The robot cannot set these values. The [manual Windows rollback](VOICE_BRIDGE.md) uses the `vpc` transport and a [private service binding](WORKERS_VPC_VOICE.md). Windows no longer starts the local bridge at sign-in.

With the public transport and both URL and bridge token absent, `/device/session` uses direct Gemini. A partial or malformed bridge configuration fails closed with `503 service_unavailable` before requesting a Gemini token. A configured bridge outage also fails closed without automatically switching voices.

For an authenticated session request, the Worker obtains the existing one-use constrained Gemini token and sends the five-field session object to `POST /sessions` on the selected bridge with `Authorization: Bearer <VOICE_BRIDGE_TOKEN>`. The bridge returns only `{"ticket":"<64 lowercase hex>"}`. The Worker replaces the response's `token` with that ticket and `websocket_url` with `wss://esp32-companion-control.stiener.workers.dev/device/voice`. It keeps the existing model and expiration fields, so the device can validate the same session policy. The Google API key remains in Cloudflare.

The device connects to `/device/voice?access_token=<ticket>` using a WebSocket upgrade. The Worker forwards the upgrade to the configured bridge's `/voice` route with the shared bridge token. It forwards no client cookies or device credentials. The bridge must authenticate the shared secret, consume the ticket atomically, reject expired or reused tickets, and enforce its concurrency limit before opening Gemini. Ticket expiration cannot exceed `new_session_expires_at`. The Worker passes audio frames through without decoding them; its ten-second timeout covers only the handshake. The existing ten-admissions-per-minute quota applies when creating sessions, without a second charge for the WebSocket connection.

Origin errors, redirects, and unexpected response fields are not returned to the device. Worker invocation logs are disabled because a WebSocket request URL contains a short-lived ticket. Do not add URL, token, audio, or transcript logging to either service.

Validate the Worker locally with:

```powershell
.\tools\worker.ps1 -Action test
.\tools\worker.ps1 -Action check
```

These checks use fixture credentials and do not publish a Worker or change production Secrets.
