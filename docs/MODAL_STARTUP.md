# Faster Modal voice startup

Measured December 11, 2026. The deployed A10 bridge restored to HTTP readiness in
**10.386 and 17.904 seconds**, compared with **40.880–52.999 seconds** for the
original startup. The small-sample medians are 14.145 versus 47.389 seconds:
about **70% less HTTP readiness waiting** in these checks. This does not describe
the whole desktop-button operation or how quickly a warm model answers.

A real desktop Close/Open cycle subsequently confirmed snapshot restoration:
**10.187 seconds waiting for readiness and 32.914 seconds for the complete Open
helper**, including cloud management. Other Opens took longer because Modal
captured snapshots for additional workers. Preserving the app does not guarantee
a cache hit.

The production Modal URL, ESP32 protocol, cloned voice, personality, streaming
settings and inexpensive Demon tone effects remain the same. Cloudflare still
connects the robot to the full bridge on Modal; the PC is optional once the cloud
service is ready.

## What was timed

Each HTTP sample begins after the selected app has no running GPU containers.
The timer covers an authenticated `/health` request until the voice reports
ready, including container scheduling, initialization or snapshot restoration,
reference conditioning and the HTTP round trip. It excludes deployment time and
does not measure a wake word or a Gemini conversation.

| Startup path | Snapshot creation / uncached samples | Confirmed restored samples | Restored median |
|---|---|---|---:|
| Original A10 startup | 52.999, 40.880, 47.389 s; no snapshot | — | — |
| Snapshot of Python imports | 50.936 s | 21.696, 18.358 s | 20.027 s |
| Snapshot of imports plus public model on CPU, candidate | 52.168, 73.916 s | 11.185, 6.925 s | 9.055 s |
| Same CPU-model approach, production URL | 53.439 s | 10.386, 17.904 s | 14.145 s |
| Hard Stop followed by identical deployment under a new App ID | 52.512 s; new snapshot capture | Not measured | — |

The first baseline report has a failed overall status because a subsequent
safety check encountered lagging active-request counters. Its first 52.999-second
readiness sample succeeded and is retained above; this was not an inference
failure. The other two baseline samples completed normally.

Snapshot creation and restoration are distinguished using Modal system logs,
not inferred from a fast timing alone. The candidate CPU-model run needed two
captures on different workers before restoration was observed. Modal documents
worker-specific snapshots and occasional recapture after platform updates, so a
new or changed deployment can still take the longer initial path.
[Memory snapshot behavior](https://modal.com/docs/guide/memory-snapshots).

## Why it helps

A separately instrumented original startup took 51.495 seconds inside model
loading. PyTorch/TTS imports accounted for about 31.7 seconds, CPU model
construction and checkpoint loading for 13.9 seconds, and private voice reference
conditioning for 2.18 seconds. Moving the first two stages into a reusable CPU
memory snapshot removes much of the repeated work.

```mermaid
flowchart LR
    P[Library imports and pinned public XTTS model] --> S[CPU memory snapshot]
    S --> R[Restore CPU model]
    R --> V[Validate checkpoint and configuration]
    V --> G[Initialize CUDA and transfer model]
    G --> C[Condition private voice references]
    C --> B[Create fresh queues, sessions and bridge]
```

Only the public model and library state are deliberately preloaded. CUDA state,
voice conditioning tensors, event loops, queues and conversation sessions are
created after restoration. The private reference files remain in the explicit
private image packaging as before. Full checkpoint hash checks still run at
startup. This uses **CPU memory snapshots**, not the experimental GPU snapshot
feature.

The image factory lives in
[`modal_voice_image.py`](../tools/modal_voice_image.py); importing it does not
create an app or preload a model. The production bridge enables CPU preload and
snapshots by default. Setting `ESP32_MODAL_FAST_START=0` for an operator-managed
deployment restores the original subprocess startup path.

An initial candidate failed while fingerprinting the upstream model
configuration, which legitimately contains an infinite value. The internal
fingerprint now handles that value, with regression coverage; the corrected
candidate results are the ones in the table. No model parameter was changed to
work around it.

## Conversation checks after the change

The full Cloudflare → Modal A10 → Gemini route completed three scripted sessions,
nine turns total, including interruption and a subsequent answer. Consumed
session-ticket replays returned HTTP 401.

| Metric | Three measurements | Median |
|---|---|---:|
| First reply PCM | 1.453, 0.360, 0.422 s | 0.422 s |
| Reply PCM after interruption | 0.610, 0.312, 0.375 s | 0.375 s |
| Interruption acknowledgment | 0.109, 0.094, 0.125 s | 0.109 s |

These are protocol tests using fixture input, without recording the room
microphone. Gemini text and response timing vary, so these numbers do not
establish faster warm inference than the previous bridge or the local RTX
5070 Ti. They also do not establish ten-robot simultaneous capacity or substitute
for a physical microphone/speaker interruption test.

## Open, Close and snapshot lifetime

The hard-Stop experiment created a new App ID on redeployment and captured a new
snapshot, taking 52.512 seconds. Modal documents App Stop as permanent and says
associated objects can be garbage-collected. Preserving the deployment is
therefore the intended way to retain the startup benefit between uses.
[Deployment lifecycle](https://modal.com/docs/guide/managing-deployments#stopping-deployments).

The desktop checks retained both successful and fallback results:

| Close attempt | Whole helper | A10 deployment retained? | Result |
|---|---:|---|---|
| 01 | 37.313 s | Yes | Proxy blocked, zero target containers, no fallback |
| 02 | 70.850 s | No | Access check unconfirmed; hard-Stop fallback verified zero containers |
| 03 | 53.545 s | Yes | Proxy blocked, zero target containers, no fallback |
| 04 | 57.780 s | Yes | Proxy blocked, zero target containers, no fallback |
| 05, final | 41.886 s | Yes | Proxy blocked, zero target containers, no fallback |

A device session request after Close 01 returned HTTP 503 in 0.823 seconds.
Close 02's CLI commands succeeded and later metadata showed permission revoked,
but its edge check did not confirm rejection. The exact cause is unknown; it is
not established as permission-propagation delay. Bounded edge-check retries and
specific failure labels were added while retaining hard Stop as the fallback.
Closes 03, 04 and 05 then passed; their initial and post-drain edge checks all
confirmed rejection on the first attempt.

| Open attempt | Readiness wait | Whole helper | System-log outcome |
|---|---:|---:|---|
| 01 | 46.922 s | 71.799 s | Preserved app; new worker snapshot capture |
| 02 | 50.984 s | 79.837 s | New A10 App ID after fallback; fresh capture |
| 03 | 44.547 s | 66.421 s | Same A10 app; second worker capture |
| 04 | 10.187 s | 32.914 s | Same A10 app; snapshot restoration confirmed |

Open 04 restored only the CPU warm-controller deployment. Its instrumented
stages were 1.484 seconds for app inventory, 3.156 for access identity, 5.203 for
controller deployment, 8.063 for enabling access, 3.828 for autoscaler setup,
0.438 for warm dispatch and 10.187 for readiness. Stage timing totaled 32.359
seconds; the surrounding client brought the observed whole helper to 32.914.
This is the measured desktop experience. The roughly 70% improvement above
applies only to direct HTTP readiness samples on snapshot hits.

The controls now behave as follows:

- Open restores the scoped voice token's `main` access, starts a bounded cloud
  warm window, and waits for model readiness. It redeploys only when the app is
  missing.
- Close stops warming, revokes that token's `main` access, verifies HTTP 401/403
  at the Modal proxy, and verifies the A10 containers have stopped. If those
  checks cannot establish closure, the fallback is the existing hard App Stop.
- Status reads control-plane metadata without waking the GPU.

The token permission is environment-wide: revoking it also blocks L40S requests
that use the same token. It is not a per-app permission. Authenticated requests
already in progress require separate draining or cancellation; revocation alone
does not prove zero compute.

The command entry point is
[`modal_voice_control.ps1`](../tools/modal_voice_control.ps1), with lifecycle logic
in [`modal_voice_desktop.py`](../tools/modal_voice_desktop.py) and access checks in
[`modal_voice_proxy_access.py`](../tools/modal_voice_proxy_access.py).

```powershell
.\tools\modal_voice_control.ps1 -Action Open -Minutes 15
.\tools\modal_voice_control.ps1 -Action Status
.\tools\modal_voice_control.ps1 -Action Close
```

The cloud warm window continues if the PC turns off. Its expiry stops keepalive
requests; it is not a permanent access block. Later authorized robot requests can
wake a deployed, accessible service again. Close is the explicit off control.
Warm GPU, CPU and RAM time remain billable; snapshots do not make an always-warm
service free.

## Final state and observed cost

The trial was left **CLOSED**, with the A10 deployment retained for possible
snapshot reuse. Final Close 05 completed in 41.886 seconds with access blocked,
zero target containers and no hard-Stop fallback. The actual PowerShell Status
wrapper reported CLOSED, proxy blocked and controller stopped without waking a
GPU. A subsequent Worker device-session request returned HTTP 503 in 0.697
seconds; the workspace container inventory was still empty afterward. Use
**Modal Voice Open** to resume. The local Windows voice service and tunnel
remain stopped, with their supervisor manually paused.

At **01:43 Pacific on December 11**, Modal reported approximately **$2.07 in
month-to-date metered workspace usage, $0 billed and $0 Volume charges**. This is
the provisional total across all trials in the workspace, not the incremental
cost of this startup optimization. It can reconcile later and is not a final
invoice. The existing credits-only limits remain the spending control.

## Evidence

Reports and system logs stay in the ignored private directory. No credentials,
reference recordings or conversation audio are included in this document.

- `private/modal/startup-baseline-20261211-01/report.json`
- `private/modal/startup-baseline-http-20261211-01/` and `-02/`
- `private/modal/startup-snapshot-imports-20261211-01/`
- `private/modal/startup-snapshot-cpu-model-20261211-02/`
- `private/modal/startup-snapshot-reopen-20261211-01/`
- `private/modal/startup-production-snapshot-20261211-01/`
- `private/characters/azmo/modal-a10-cpu-snapshot-route-20261211-01/`
- `private/modal/snapshot-preserving-close-20261211-01.json` through `-05.json`
- `private/modal/snapshot-closed-device-admission-20261211-01.json`
- `private/modal/snapshot-closed-device-admission-20261211-02.json`
- `private/modal/snapshot-preserving-open-20261211-01.json` through `-04.json`,
  with selected `-01-system.log`, `-03-system.log` and `-04-system.log` files
  (`-03-system.log` also contains the Open 02 capture)
- `private/modal/billing-startup-optimization-20261211-final.json`

For the broader hosting options and pricing assumptions, see the earlier
[Modal evaluation plan](MODAL_VOICE_PLAN.md). The measurements here supersede its
unmeasured startup assumptions.
