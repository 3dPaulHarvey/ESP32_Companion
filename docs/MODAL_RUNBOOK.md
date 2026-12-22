# ESP32 voice server controls

For [everyday use](ESP32_FIELD_MODE.md), leave access enabled on demand.
The robot can start the voice server over Wi-Fi even with the PC off.
The GPU can sleep after 60 idle seconds. The Windows sign-in task was
removed on December 14, 2026.

## Windows scripts

Double-click a script in **Desktop → ESP32 Voice Server** or in the project's
[Voice Server folder](../Voice%20Server/). Wait for the result before starting
another operation.

| Script | When to use it |
|---|---|
| **1 - Enable On Demand** | Restore everyday access after Close or end a warm window early. Existing conversations can finish. This sends no GPU start request. |
| **2 - Open Now (15 min)** | Warm the voice before a demo. Wait for READY. This uses Modal credits and reuses any active window without extending it. Robot access stays enabled after expiry. |
| **3 - Check Status** | Check access, allocated containers and the current warm window recorded on this PC. This leaves a sleeping GPU asleep. |
| **4 - Close Server** | Press Y to interrupt conversations, block robot access and shut down compute. Use 1 or 2 to restore access. |
| **5 - Renew Modal Login** | When the PC's management login expires, press Y, sign in to the robot's workspace in the browser and run Check Status again. |

If the project moves, run the installer from the new project root to refresh
the Desktop paths. It creates no Windows startup entries.

```powershell
.\tools\install_voice_server_controls.ps1
```

The PowerShell command for everyday access is

```powershell
.\tools\modal_voice_control.ps1 -Action OnDemand -NoPause
```

OnDemand verifies the scoped voice access and zero-minimum autoscaler, stops
only an existing bounded warm controller, and preserves active conversations.
It makes no readiness or synthesis request. Open remains a separate testing
control that starts a bounded warm window.

## Deployment overview

The Modal adapter reuses the existing Gemini bridge, XTTS model, references,
character voice settings and Demon tone processing. The ESP32 conversation
protocol is unchanged; field mode adds a separate preparation endpoint.
Runtime files are explicitly allowlisted; credentials, transcripts,
other private files and the rest of the repository are not mounted.

The December 11 trial uses **A10** after both candidate routes completed
three-session reply/interruption/recovery checks. A10 is about half the GPU
price of L40S, which did not improve observed end-to-end latency. The A10
production route passed with the Windows voice service and tunnel stopped.
The user confirmed clear physical robot
voice, conversation and interruption. Measurements are recorded in
[trial results](MODAL_TRIAL_RESULTS.md).

`tools/modal_voice_app.py` defines two separate modes selected before import:

| Setting | Values |
|---|---|
| `ESP32_MODAL_MODE` | `benchmark` or `bridge` |
| `ESP32_MODAL_GPU` | `A10` or `L40S` |
| App names | `esp32-voice-benchmark-a10`, `esp32-voice-benchmark-l40s`, `esp32-voice-bridge-a10`, `esp32-voice-bridge-l40s` |

Names identify deployments, not active GPU allocations. Both modes have a
single-container maximum, zero minimum containers, four requested CPU cores
and 8 GiB requested RAM. Public model weights are downloaded at the existing
pinned revision and hash-checked during a CPU image build. Both GPU types share
that image build. No persistent Modal Volume is required.

## Before any paid run

Verify the account's gross usage cap and net spend cap permit credits-only
testing. GPU compute needs a valid payment method, even for free credit. The
dashboard is authoritative for remaining credit and actual charges. Do not
assume the application timeout replaces account billing limits.

The isolated client is at
`%LOCALAPPDATA%\ESP32_Companion\modal-client\Scripts\python.exe`.
Authenticate through Modal's supported manual browser flow. Never print or
commit Modal credentials, the bridge token, or proxy credentials.
**Renew Modal Login** requests a seven-day login for the `esp32-companion`
profile. It uses browser authentication and leaves other active profiles alone.
The robot uses its own access and can keep working when this PC login expires.

## Bounded model benchmarks

Run sequentially, using a new private output directory for each result:

```powershell
$modalPython = Join-Path $env:LOCALAPPDATA 'ESP32_Companion\modal-client\Scripts\python.exe'
$env:ESP32_MODAL_MODE = 'benchmark'
$env:ESP32_MODAL_GPU = 'A10'
& $modalPython -m modal run tools/modal_voice_app.py --output private/modal/a10-trial-01 --seconds 880
$env:ESP32_MODAL_GPU = 'L40S'
& $modalPython -m modal run tools/modal_voice_app.py --output private/modal/l40s-trial-01 --seconds 880
```

Each remote call has a 900-second hard execution timeout and a 880-second
internal window that includes model loading. Samples run approximately every
30 seconds, with cancellation/recovery checks and a two-request queue check.
The final sample/cancellation checks may finish before 880 seconds. A model
failure ends the trial early. Scheduling/image startup before function entry
and short container shutdown time are additional to these measured windows.

Reports contain model loading, model first PCM, generation duration, audio
duration, real-time factor, inter-frame gaps, GPU memory counters, dependency
versions, queue stages and cancellation/next-turn recovery. They contain no
microphone input or conversation transcripts. This test does not contact Gemini
or exercise a robot. Compare full Cloudflare/Gemini/ESP32 latency separately.

An equivalent local benchmark can use `tools/modal_voice_runtime.py benchmark`
with explicit `--model-dir`, `--output` and `--seconds` in the existing voice
Python environment. Do not overlap it with an active robot conversation when
comparing GPUs; GPU contention invalidates the comparison.

## Full bridge deployment

Create the named Modal Secret `esp32-companion-voice-bridge` with one key,
`VOICE_BRIDGE_TOKEN`, holding the existing bridge credential. Pass it through
the SDK from the ignored local credential file, not a shell command argument.
Google credentials and the character instruction remain in Cloudflare; the
bridge receives the existing short-lived Google session authorization.

```powershell
$env:ESP32_MODAL_MODE = 'bridge'
$env:ESP32_MODAL_GPU = 'A10' # selected for this trial
& $modalPython -m modal deploy tools/modal_voice_app.py
```

Record the actual URL returned by deployment. Do not infer a URL from an app
name. Every request needs Modal proxy authentication (`Modal-Key`,
`Modal-Secret`) before it can wake the GPU container. Cloudflare supplies these
headers privately. Existing bridge authorization is still required for
`POST /sessions` and `GET /voice`; `GET /runtime` additionally uses the same
bridge bearer token and returns content-free GPU/version/load metadata.

The server permits 24 concurrent HTTP/WebSocket requests but owns one serial
XTTS worker. This supports ticket registration while voice sessions are open;
it is not 24 simultaneous syntheses. Keep one container because session tickets
are in memory. Restarts invalidate tickets and require fresh admission.

Idle containers are eligible to scale to zero under the configured 60-second
idle window. Field firmware handles cold loading through the separate readiness
step before conversation admission. Older clients without that step need a
prewarmed service for a short test; cold readiness remains a separate measurement.
An open robot WebSocket keeps a GPU request active. Request timeout is 600
seconds; normal robot sessions are bounded below that. Native synthesis stalls
terminate the container owner so a later request can start a fresh model.

For a future migration, verify voice, cancellation and recovery on the candidate
route before switching the Worker. The local model, private references and
named-tunnel configuration are retained for [manual rollback](VOICE_BRIDGE.md).

For a hard shutdown or decommissioning, use `modal app stop` with its observed
app ID and confirm stopped status with no running containers. This permanently
stops that App; redeployment can require a new snapshot capture. The normal
Close Server script preserves the deployment when verified access blocking and
container shutdown succeed. Closing a CLI shell alone does not stop a deployed
bridge.

## A warm testing window with the PC off

The cloud continues warming if the PC turns off. After the window ends, the
GPU can scale down and the robot can still start new conversations on demand.

- **Open Now (15 min)** restores access for the dedicated scoped voice proxy
  token, starts a bounded 15-minute warm window or reuses the active one, and
  waits for authenticated voice readiness. It preserves an existing A10
  deployment, restoring it only if missing. Wait for **READY** before talking.
- **Close Server** stops warming, blocks new requests through that scoped
  proxy token, verifies HTTP 401/403 at Modal and confirms zero A10 target
  containers. It retains the A10 deployment so later startup can reuse its CPU
  snapshots. If closure cannot be verified, it falls back to a hard App Stop.
  Closing interrupts active conversation.
- **Check Status** reads access and container status without waking a GPU.
  If this PC has a current A10 warm window and the controller is deployed,
  it also checks the job and displays its scheduled end time. To confirm
  actual voice readiness, wait for READY on the robot or use Open Now.

A real preserving Close/Open cycle confirmed a snapshot restore: Open waited
10.187 seconds for readiness and took 32.914 seconds overall, including cloud
management and restoring the CPU warm controller. New snapshot captures took
44.547-50.984 seconds for readiness in other desktop cycles, with 66.421-79.837
seconds overall. Preserving a deployment does not guarantee the next worker has
a matching snapshot; wait for READY instead of assuming a fixed delay.

Successful preserving Closes took 37.313, 53.545, 57.780 and 41.886 seconds. One earlier
attempt could not confirm its access gate and correctly used a hard Stop,
finishing with zero containers in 70.850 seconds. Its cause remains unknown;
bounded edge-check retries were added, and three subsequent Closes passed without
fallback. Final closed robot admission returned HTTP 503 in 0.697 seconds, with
the workspace still reporting no containers afterward. Close may
therefore take about a minute while shutting down and verifying the cloud state.
See [all startup and lifecycle measurements](MODAL_STARTUP.md).

The startup optimization trial ended **CLOSED** with the A10 deployment retained
and its proxy access blocked. Field mode subsequently requires that access to be
enabled; use the field deployment/test record for current operational status.
The 01:43 Pacific December 11 account
snapshot showed about $2.07 metered across all workspace trials and $0 billed;
these figures are provisional. [Final state and cost](MODAL_STARTUP.md#final-state-and-observed-cost).

The scripts call `tools/modal_voice_control.ps1` and the isolated Modal client.
They do not change the Cloudflare route, start or stop the PC voice processes,
or stop the L40S bridge. The proxy permission is scoped to the `main` environment,
so Close also blocks L40S requests made with the same voice token. Closing a
script window leaves the cloud service running. Use **Close Server** to shut
it down. The command-line equivalents below run without the Desktop prompts.

```powershell
.\tools\modal_voice_control.ps1 -Action Open -Gpu A10 -Minutes 15
.\tools\modal_voice_control.ps1 -Action Close -Gpu A10
.\tools\modal_voice_control.ps1 -Action Status -Gpu A10
```

Use `-Minutes 30` explicitly for a longer bounded Open window. Reusing an
already-active window does not silently extend its expiry.

`tools/modal_voice_warm.py` supplies a CPU-only controller that keeps a selected
bridge warm for 15 or 30 minutes. It runs in Modal and never changes the GPU's
zero minimum container count. It polls only the configured bridge's `/health`,
using proxy authentication, every 20 seconds. The first request permits up to
300 seconds of cold loading, included in the fixed window. Three consecutive
probe failures stop the controller early.

Create the named Modal Secret `esp32-companion-modal-proxy` with keys
`MODAL_PROXY_KEY` and `MODAL_PROXY_SECRET`, using the private proxy credential.
Before deployment, configure the exact observed origins for available GPUs:

```powershell
$env:ESP32_MODAL_WARM_A10_ORIGIN = 'https://stiener--esp32-voice-bridge-a10-bridge.us-east.modal.run'
$env:ESP32_MODAL_WARM_L40S_ORIGIN = 'https://stiener--esp32-voice-bridge-l40s-bridge.us-east.modal.run'
& $modalPython -m modal deploy tools/modal_voice_warm.py
& $modalPython -m modal run tools/modal_voice_warm.py --gpu A10 --minutes 15
```

These URLs were observed during this workspace's deployment. Verify them again
if deploying into a different workspace or changing endpoint labels. Requests
cannot supply a URL: the deployed controller accepts only its configured GPU
names and an absolute expiry no more than 30 minutes ahead. Redirects are
rejected so credentials are never forwarded to another origin.

The local entrypoint explicitly looks up and spawns the **deployed** controller.
It prints the function-call ID and expiry, then returns. Closing the CLI or
turning off the PC does not cancel that cloud job. Wait for the cloud log event
`warm_window_ready` and verify a robot reply before shutting down the local
bridge. The controller has no schedule, no GPU, no persistent storage, no
automatic retry and a 2,100-second outer timeout. Queuing time does not extend
the absolute expiry.

After expiry or controller failure, the probes stop; without other requests the
GPU becomes eligible to scale to zero within its configured idle window. Robot
WebSockets can legitimately keep it active for the remaining conversation.
This is a bounded testing session, not an always-ready free service. A later
request after scale-to-zero still faces cold loading. The account's credit cap
remains the overall spending limit.

Sources: [web servers and WebSockets](https://modal.com/docs/guide/webhooks),
[function limits](https://modal.com/docs/sdk/py/latest/App),
[proxy authentication](https://modal.com/docs/guide/webhook-proxy-auth),
[cold starts](https://modal.com/docs/guide/cold-start).
