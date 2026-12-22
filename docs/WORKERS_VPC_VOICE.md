# Private voice bridge through Workers VPC

**Manual Windows rollback, updated December 14, 2026.** Normal operation uses
[Modal on demand](MODAL_RUNBOOK.md). The Windows sign-in task has been removed.
For [manual local hosting](VOICE_BRIDGE.md), Workers VPC connects our public
Worker to the desktop's voice service through a persistent named tunnel.
The December 10 changeover retired the old Quick Tunnel. The VPC route needs
no separate public hostname or purchased domain. At the time of verification,
VPC was free during its open beta and normal Workers limits still applied.

```mermaid
flowchart LR
    E[ESP32] --> W[Existing workers.dev Worker]
    W --> V[VOICE_BRIDGE_VPC service binding]
    V --> T[Named Cloudflare Tunnel]
    T --> P[PC voice bridge on localhost:8789]
    P --> G[Gemini Live]
    P --> X[XTTS on local GPU]
```

The device authentication, one-use session tickets, Gemini setup, audio format,
voice effects, cancellation, and barge-in protocol stay the same. The Worker
changes only the transport used for `/sessions` and the `/voice` WebSocket
upgrade. The voice service remains bound to loopback on the PC.

| Local rollback setting | Value |
|---|---|
| Named tunnel and VPC Service names | `esp32-companion-voice` |
| VPC Service ID | `01a263b8-e47e-72e3-b816-bb4416d48816` |
| Worker binding | `VOICE_BRIDGE_VPC` |
| Selected transport | `VOICE_BRIDGE_TRANSPORT=vpc` |
| Private HTTP destination | `127.0.0.1:8789` |
| Connector transport | QUIC, outbound UDP 7844 |

The candidate binding was deployed and probed before the active transport was
changed. The same warm Python/GPU process remained running throughout the
changeover; the model did not reload.

## December 10 live verification

The public Worker path completed three fixture turns over VPC, including an
interruption, with first PCM **0.812 / 1.484 / 0.672 seconds** after input EOF.
The middle turn is the interruption case. Ticket replay was rejected with 401.
These are individual end-to-end network samples, not an isolated VPC speed
comparison or physical microphone-to-speaker timings.

The ESP32 manual `v` check played the cached cue (27,922 samples) and received
332,928 reply bytes: 166,464 samples, or 6.936 seconds at 24 kHz. It recorded no
clipped samples, closed with code 1000, and returned wake detection to Ready.
That manual check verifies playback and cleanup; it does not by itself verify
the normal first-capture cue trigger or acoustic barge-in. See
[TEST_LOG.md](TEST_LOG.md) for detailed evidence and subsequent recovery checks.

A managed connector restart also passed: the replacement process reused the
same named tunnel and endpoint, while the Python/GPU process and its start time
remained unchanged. With the old connector retired, the next public-path turn
delivered first PCM in **0.641 seconds**, and ticket replay again returned 401.
The supervisor finished running, healthy and unpaused in VPC mode, with zero
active sessions. This verifies connector replacement without a model reload;
it is not a guarantee against every future network outage.

## Provisioning requirements

- Create a remotely managed named tunnel and run the existing pinned
  `cloudflared` with its private token file. Workers VPC requires **QUIC** and
  outbound **UDP 7844**; HTTP/2 tunnel transport is insufficient.
- Create an HTTP VPC Service targeting **127.0.0.1, port 8789**, through that
  tunnel. No public hostname, DNS record, or domain is needed for this route.
- Add the service binding named `VOICE_BRIDGE_VPC` to the existing Worker.
  VPC Services scope access to one host and port; this implementation does not
  need the broader VPC Network binding.
- Creating services requires the account's Connectivity Directory Admin role.
  Binding an existing service requires Connectivity Directory Bind or Admin,
  with matching permissions on deployment credentials. Existing narrow Wrangler
  OAuth permissions must not be assumed sufficient.

The deployed Wrangler binding is:

```json
{
  "vpc_services": [
    { "binding": "VOICE_BRIDGE_VPC", "service_id": "01a263b8-e47e-72e3-b816-bb4416d48816" }
  ]
}
```

## Probe before switching traffic

The optional binding alone does **not** activate VPC. Absent
`VOICE_BRIDGE_TRANSPORT`, or the value `public`, preserves the existing strict
HTTPS `VOICE_BRIDGE_URL` transport. Set `VOICE_BRIDGE_TRANSPORT` to exactly `vpc`
only after checking the candidate. Unknown values and incomplete active VPC
configuration fail closed; a VPC failure never silently falls back to a public
origin. The existing `VOICE_BRIDGE_TOKEN` authenticates both backend transports.

The local tools probe the candidate with the following authenticated request.

```text
POST https://esp32-companion-control.stiener.workers.dev/admin/voice/ready
Authorization: Bearer <existing voice bridge token>
```

Do not put credentials in a URL, command history, logs, or this document. The
route accepts no query options and ignores the request body. It always probes
the candidate VPC binding, even while public transport is active, using a fixed
`GET http://127.0.0.1:8789/health` request with a three-second deadline.

A healthy response is noncached JSON containing only:

```json
{"ready":true,"transport":"vpc","pipeline":"streaming_xtts_demon_tone"}
```

The pipeline is restricted to the known voice-pipeline names. Other upstream
fields, headers, addresses, error messages, and credentials are never returned.
The probe reads status without creating a session, issuing a Gemini token,
running synthesis, or consuming the device's session-admission quota. It uses
the existing bridge bearer token, not the ESP32 device token. Failures return
generic 401, 503, or 504 responses; malformed query options return 400.

This HTTP probe proves the private health path, not the full voice conversation.
For future changeovers, also verify the WebSocket 101 upgrade, received audio,
interruption, cancellation, reconnect, and a managed connector restart. Local
tests exercise fetch-binding routing and WebSocket passthrough with mock services;
the live checks above separately establish the deployed path. During staging,
an existing public connector can support an explicit rollback until it is retired.
The old Quick Tunnel is gone. To return to Modal from VPC, verify that the
Worker has the correct Modal origin and proxy credentials before selecting
the `public` transport. See the [Modal runbook](MODAL_RUNBOOK.md).

## Official references

- [VPC setup and localhost services](https://developers.cloudflare.com/workers-vpc/get-started/)
- [VPC tunnel requirements](https://developers.cloudflare.com/workers-vpc/configuration/tunnel/)
- [Binding fetch API](https://developers.cloudflare.com/workers-vpc/api/)
- [Upgrade errors and required roles](https://developers.cloudflare.com/workers-vpc/reference/troubleshooting/)
- [Beta pricing](https://developers.cloudflare.com/workers-vpc/platform/pricing/)
- [Standard public-hostname tunnel domain requirement](https://developers.cloudflare.com/tunnel/get-started/)
