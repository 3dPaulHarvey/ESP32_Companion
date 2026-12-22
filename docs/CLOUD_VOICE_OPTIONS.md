# Cloud hosting options for the cloned voice

Verified against provider documentation on **December 10, 2026**. Prices below
are USD; availability and account eligibility can change. This is a comparison,
not a deployed cloud voice service.

The current architecture uses Gemini Live for conversation and XTTS v2 on the
Windows GPU for cloned speech. See [VOICE_ARCHITECTURE.md](VOICE_ARCHITECTURE.md)
and [VOICE_BRIDGE.md](VOICE_BRIDGE.md). The current connection uses Workers VPC
and a persistent named tunnel to the same PC GPU; the Quick Tunnel has been
retired. This added no domain purchase or GPU rental. VPC is free during open
beta, with normal Workers limits applying; future pricing may change.
[Active VPC deployment](WORKERS_VPC_VOICE.md),
[VPC pricing](https://developers.cloudflare.com/workers-vpc/platform/pricing/).
Moving the existing XTTS runtime, model
weights and private reference recordings to a GPU host preserves the voice
pipeline. A different cloning model needs a fresh listening comparison; a
preset TTS voice does not reproduce the current clone automatically.

## Speed opportunities in the current clone

The December 10 pre-optimization audit found XTTS resident on the RTX 5070 Ti (16 GB),
with reference conditioning, speaker embedding and KV cache already retained.
That baseline used CUDA and no-grad, called whole-chunk `inference`, then applied
the pitch guard before transmitting the chunk's PCM. It waited for a sentence
boundary (at least 20 characters), more than 90 characters, or the final transcript.
Incremental audio transport was present, but incremental model synthesis was not.
These are baseline observations, not a statement that later optimization builds
still use those settings; see [VOICE_BRIDGE.md](VOICE_BRIDGE.md) for the active
configuration and validation results.

The later completed local benchmark used a 50-character opening and native
stream size 10: median model first PCM was about **0.208 seconds**. Two completed
public-path fixture turns delivered first PCM 0.610/0.671 seconds after the test
finished sending input. These are the streaming baseline for the estimates
below, before the subsequent effects-restoration experiment. They are not
physical microphone-to-speaker measurements. See
[the benchmark and its limits](VOICE_LATENCY.md).

After restoring the streaming Demon tone effects and activating VPC, a
three-turn public-path fixture check measured **0.812 / 1.484 / 0.672 seconds**
to first PCM, including the middle interruption case. The GPU process stayed
loaded during the transport changeover. These few samples confirm functionality;
they do not establish VPC's speed gain or loss versus the earlier Quick Tunnel
samples. [VPC verification](WORKERS_VPC_VOICE.md).

An earlier local two-chunk preview measured 2.079 s and 1.625 s synthesis for 4.224 s
and 3.712 s audio respectively: about 0.47 seconds compute per second of speech.
This is one sample, not a sustained throughput guarantee. Earlier whole-chunk public-path
first-PCM results were 3.812/5.156/3.828 s, including Gemini, text accumulation,
GPU work and network transit. They do not isolate XTTS time. The separate
effects comparison measured 111 ms pitch-guard processing for 8.056 s audio; full
Demon DSP plus guard took 588 ms and remains disabled.

Completed local changes and remaining comparisons before choosing hardware:

1. Add content-free timestamps for first reply text, chunk readiness, queue
   wait, model first PCM/end and effects. Compare warm and fresh sessions.
2. The 50-character opening is now active, followed by larger chunks. Continue
   comparing natural delivery and throughput before shrinking it further.
3. XTTS `inference_stream` is active with bounded queues, interruption handling
   and streaming Demon tone effects. Whole-passage pitch guard is outside that
   fast path. Coqui documents earlier first audio with potentially slower total
   generation. [Streaming inference](https://coqui-tts.readthedocs.io/en/latest/models/xtts.html#streaming-manually).
4. Benchmark DeepSpeed or precision changes in an isolated runtime. DeepSpeed
   is currently off; no speedup has been established for this Windows/Blackwell
   environment. [Inference options](https://coqui-tts.readthedocs.io/en/latest/models/xtts.html#manual-inference).
5. A cached opening cue now lives in private ESP32 flash assets and needs no
   live synthesis. Repeated whole-line replies can also use the PC cache.
   Increasing the voice's `speed` primarily changes speaking pace, not the wait
   for output. See [cache behavior](VOICE_LATENCY.md).

One GPU worker handles all sessions. Ten connected robots do not imply ten
concurrent syntheses. Extra replicas require routing and ticket-state changes;
blind concurrent calls into the current model/global RNG are not a safe shortcut.
Local cold startup last took 167 s, including checkpoint verification/import/load
and voice conditioning. It does not recur per reply. Cloud cold starts must be
measured separately; a sleeping endpoint cannot be assumed to meet the robot's
12-second first-audio deadline. This document's cloud/platform review did not
launch rental inference or deploy a cloud endpoint.

## What we know about cloud speed

**A cloud host may be faster, but no rental has a measured speed advantage for
this robot yet.** A warm GPU, optimized kernels, less competing GPU work, or a
better route to Gemini can help. Moving the entire bridge can remove the home
PC and its named tunnel from the path. Moving only synthesis while leaving the
bridge on the PC adds a network request instead. Compare the intended deployment
shape, not GPU specifications alone.

No reproducible published comparison was found matching our XTTS checkpoint,
six reference recordings, runtime versions, chunking, effects, and network path
across T4, L4, A5000, RTX 3090 and RTX 4090 rentals. Coqui's advertised under-200-ms
streaming latency is a model capability claim, not an end-to-end robot target.
One vendor reports 280 ms first audio on a 3090 using a different 15-word test
and reference clip, without enough software/settings detail to reproduce our
configuration. Neither establishes that a rental beats our 5070 Ti.
[XTTS streaming](https://coqui-tts.readthedocs.io/en/latest/models/xtts.html),
[vendor benchmark and methodology](https://gigagpu.com/xtts-v2-latency-by-gpu/).

Use this matched acceptance test before redirecting normal robot traffic:

| Measurement | Keep identical or record explicitly |
|---|---|
| Model-only speed | Same model checkpoint, private references/conditioning, text corpus, seed set, language, sampling parameters, effects and streaming chunk size. Pin Python, Torch, coqui and acceleration versions. |
| First audible response | Record capture end, first Gemini text, text-chunk readiness, queue entry/start, first model PCM, first forwarded PCM and actual speaker start. A cached acknowledgement is a separate metric, not the first answer. |
| Cold versus warm | Report process/model startup separately from warm requests. Include serverless allocation, model loading, idle eviction and reconnection where applicable. |
| Repeated latency | Run the same short and longer utterances after warm-up, at least 20 measured turns per configuration; report p50/p95 and failures, not only the best run. |
| Conversation under load | Exercise 1, 3 and 10 simultaneous requests; measure queue wait, deadlines, cancellation latency, stale audio after barge-in and next-turn recovery. Ten open sessions are not ten concurrent syntheses. |
| Audio and cost | Listen for gaps, clipped starts, choppy joins, pitch/character drift and interruptibility. Record billed GPU/CPU time, warm idle time and storage/network cost. |

Local model-only timings and a cloud end-to-end timing are not comparable. Keep
the local GPU unless a matched trial shows an improvement worth its cost. No
paid resource or reference-recording upload was created by this review.

## Local VRAM and realistic planning estimates

A read-only measurement of the verified, warm voice-service Python process on
December 10 found **2.73 GiB dedicated GPU memory**, plus 68 MiB shared memory.
That is about 17% of the card's available 15.92 GiB; budget roughly **3 GB for the
resident clone process**. The entire GPU showed 9.64 GiB used, which includes
other applications and must not be attributed entirely to XTTS.

Windows GPU Process Memory counters reported 2,928,037,888 dedicated bytes and
71,303,168 shared bytes. The process was identified through the managed
launcher's child relationship and executable paths. `nvidia-smi` reports per-
process usage as unavailable under this WDDM setup, so the Windows counters
were used instead. These are a live snapshot, not a future workload maximum.

The isolated 48-run benchmark separately measured 1.87-1.95 GiB peak PyTorch
allocations for the selected stream size 10 / first 50-character method and 2.14 GiB reserved.
CUDA/driver overhead and retained allocations contribute to the larger Windows
process reading. Evidence is in
`%LOCALAPPDATA%/ESP32_Companion/voice-preview/benchmarks/20261210-02/report.json`.
All robots share one loaded model; this is not another 3 GB per open session.
Additional model replicas would change that calculation.

The following are **engineering planning estimates**, not measurements of our
voice on a rental or DeepSpeed. Percentages mean **reduction in waiting time**:

| Change | Plausible model first-audio wait reduction | Illustrative whole warm-reply wait reduction |
|---|---:|---:|
| Compatible DeepSpeed setup | 10-35%; no improvement or regression remains possible | About 3-12% |
| Stronger warm rented GPU | 0-50%; slower remains possible | About 0-16%, before network-route changes |
| Low-cost T4/L4 rental | No positive gain should be assumed over the 5070 Ti | Could be slower |

For scale only, consider a representative 0.64-second post-input wait containing
0.208 seconds of model synthesis. This combines our separate local and deployed
observations as an **illustration**; it is not a measured stage decomposition.
Holding every other stage constant:

- Halving synthesis time yields 0.536 seconds total: about 16% less waiting.
- Making synthesis 6 times faster yields 0.467 seconds total: about 27% less waiting.
- Even instantaneous synthesis would yield 0.432 seconds total: about 33% less waiting.

Thus a large model-throughput increase does not imply the same improvement in
the robot's response. A 50% latency reduction means 2 times the speed for that
stage; it should not be confused with a 50% increase in speed, which reduces its
time by one third. Faster sustained generation may still help queueing when
several robots speak at once, even if one robot's first packet changes little.

The initial CONNECTING wait also includes session-ticket acquisition, TLS,
WebSocket connection and Gemini setup. A faster GPU alone does not remove those
stages. Relocating the whole bridge may improve or worsen network routing;
moving only TTS adds a hop. Warm cloud hosting may be more valuable for uptime,
independence from this PC and concurrent capacity than for guaranteed single-
robot latency gains. Cold starts must still be measured separately.

## DeepSpeed on this Windows PC

DeepSpeed is an optimization library, not a replacement model or subscription.
XTTS supports `load_checkpoint(..., use_deepspeed=True)` to use its compatible
inference optimizations. The same voice model and reference conditioning remain.
Speed and compatibility still need testing: enabling the flag is not evidence
of a gain. [XTTS configuration](https://coqui-tts.readthedocs.io/en/latest/models/xtts.html#manual-inference),
[DeepSpeed inference](https://www.deepspeed.ai/tutorials/inference-tutorial/).

A useful published XTTS streaming A/B appears in the VoXtream paper: on an
**A100 using FP16**, first-packet latency changed from 295 ms without DeepSpeed
to 196 ms with it, about 34% less waiting (1.51 times the speed). Reported RTF
changed 0.37 to 0.26, about 30% less generation time. This supports testing a
moderate gain, but the GPU, precision, runtime, texts and chunk settings differ
from ours; it is **not a benchmark or guarantee for our 5070 Ti**.
[VoXtream paper, Table 3](https://arxiv.org/html/2509.15969v1#S3.T3).

Much larger published figures can describe different goals. One XTTS study
reports 32.5 times the throughput from DeepSpeed plus batch 16 generation on a
V100 for bulk synthetic-dataset creation. That result does not predict a single
robot's first audible reply. [EMNLP paper, Figure 2](https://aclanthology.org/2025.emnlp-main.629.pdf).

The production stack reviewed here was Windows, Torch 2.7.1+cu128 and coqui-tts
0.24.2 on the RTX 5070 Ti. Read-only WSL inspection on December 10 found:

| WSL2 distribution | Available | Missing from the inspected environment |
|---|---|---|
| Ubuntu-26.04 | Python 3.14.4, pip, `g++`, WSL `nvidia-smi`; GPU visible with Windows driver 610.88 | Importable Torch, TTS and DeepSpeed; `nvcc` and `/usr/local/cuda*` |
| Ubuntu | Python 3.14.4, WSL `nvidia-smi` | Importable Torch, TTS, DeepSpeed and pip; `g++` and `nvcc` on PATH |

Neither distribution had a `pyvenv.cfg` under `/home` or `/opt` through search
depth four. No ready WSL voice environment was found. Inspection started the
distributions to run read-only commands; it installed nothing and launched no
GPU inference or persistent helper.

A WSL benchmark therefore needs an isolated Linux environment with a supported
Python version, Linux Torch/coqui packages and DeepSpeed. A Windows virtual
environment cannot be reused as a Linux environment. DeepSpeed's C++/CUDA
extensions may compile at installation or first use; match the toolkit to
Torch's CUDA version and validate the required operations with `ds_report`.
Do this separately from the working voice service, with that service stopped
for a controlled GPU comparison. [DeepSpeed installation](https://www.deepspeed.ai/tutorials/advanced-install/).

WSL is an option, not a requirement: DeepSpeed documents native Windows
single-GPU support since 0.14.5. That example does not validate this exact
XTTS/Torch/Blackwell combination. WSL lets Linux use the same physical GPU via
the Windows driver; do not install a Linux NVIDIA display driver inside WSL.
[DeepSpeed Windows support](https://github.com/deepspeedai/DeepSpeed/blob/master/blogs/windows/08-2024/README.md),
[NVIDIA WSL setup](https://docs.nvidia.com/cuda/wsl-user-guide/).

## Cached phrases and keeping the model warm

The active initial-connection cue is a private pre-rendered 24 kHz mono PCM16
asset in ESP32 flash. It plays locally without a network round trip or live model
inference. The PC also supports cached repeated whole-line replies, keyed by
the voice and synthesis configuration so voice changes invalidate old audio.
See [the implemented cache and cue rules](VOICE_LATENCY.md).

The cue is eligible once after successful capture in a fresh session, while
waiting for the first answer; warm follow-ups do not repeat it. Real reply audio,
cancellation and failure preempt it. It does not overlap ASK NOW capture or reset
the first-answer/progress deadlines. Cache playback hides some silence; it does
not shorten actual generation or repair an unreachable backend. The physical
manual playback check passed, while normal capture-trigger behavior and acoustic
interruption still need their separate real-microphone checks.

Keeping XTTS loaded avoids model reload and repeated speaker conditioning.
The tradeoffs are occupied VRAM, electricity and possible contention with games
or other GPU work. It does not by itself keep a Gemini conversation open: model
residency and conversation/session lifetime are separate. On rented compute,
keeping the model warm also incurs idle resource charges.
[Modal warm-container tradeoff](https://modal.com/docs/guide/cold-start).

## Options

| Option | Free allowance or published cost | Fit for this project |
|---|---|---|
| Existing PC GPU + named Tunnel + Workers VPC | **Active.** Reuses owned compute; electricity and internet still apply. VPC is free during open beta and needs no domain for this private Worker-to-PC path; normal Workers quotas apply. | Persistent tunnel identity removes anonymous Quick Tunnel creation and hostname changes. The PC must remain awake and connected. A standard public-hostname tunnel is a separate option that requires a domain. [VPC setup](https://developers.cloudflare.com/workers-vpc/get-started/), [VPC pricing](https://developers.cloudflare.com/workers-vpc/platform/pricing/), [public tunnel setup](https://developers.cloudflare.com/tunnel/get-started/). |
| Modal | Starter includes **$30/month compute credits**. L4 GPU: **$0.000206/second**, approximately **$0.742/hour**, plus CPU and memory. T4 GPU: $0.54/hour. GPU use requires a payment method. | Recommended cloud experiment with the same XTTS clone; speed is unmeasured. Set a credit-sized usage budget and net spend cap. Credits cover limited usage, not free 24/7 hosting. [Pricing](https://modal.com/pricing), [GPU requirements](https://modal.com/docs/guide/gpu), [budgets](https://modal.com/docs/guide/budgets). |
| Hugging Face ZeroGPU | Eligible free accounts with verified email and account age over 30 days can host **two Spaces**. Free users receive **5 GPU minutes/day**. Shared queue; Gradio SDK only. | Useful for a small voice demo, not a dependable always-available backend for ten robots. The default allocation is half an RTX Pro 6000 Blackwell; currently supported Torch versions start at 2.8, so our 2.7.1 stack needs a separate compatibility test. [ZeroGPU documentation](https://huggingface.co/docs/hub/en/spaces-zerogpu). |
| Runpod GPU Pod: A5000 | RTX A5000 24 GB: **$0.16/hour Community**, **$0.27/hour Secure**; approximately **$117/$197 per 730-hour month**, before storage. Actual inventory determines availability. | Paid option for a continuously loaded clone with a conventional service process. Simpler than adapting the full stateful bridge to serverless; speed is unmeasured. A two-hour GPU experiment is about $0.32/$0.54 before extras. [A5000 rates](https://www.runpod.io/gpu-models/rtx-a5000). |
| Runpod GPU Pod: RTX 4090 | RTX 4090 24 GB: **$0.34/hour Community**, **$0.89/hour Secure**; approximately **$248/$650 per 730-hour month**, before storage. | A useful stronger-hardware comparison candidate, not a proven latency improvement. A two-hour GPU experiment is about $0.68/$1.78 before extras. [4090 rates](https://www.runpod.io/gpu-models/rtx-4090). |
| Vast.ai GPU marketplace | Current RTX 3090 24 GB snapshot: minimum $0.1274/hour, median **$0.2136/hour**, about **$156/month** at the median for 730 hours. | Low-cost experimentation with host-dependent price/network/reliability. These are transient marketplace statistics, not a reserved offer or availability guarantee. Storage and bandwidth extra; speed is unmeasured. [Live pricing](https://vast.ai/pricing), [pricing explanation](https://vast.ai/article/how-much-does-it-cost-to-rent-a-gpu-in-the-cloud-live-pricing-guide). |
| Runpod Serverless | Published 16 GB GPU class **$0.58/hour**; L4/A5000/3090 class **$0.75/hour**; RTX 4090 **$1.34/hour**, metered per second. | Suitable for intermittent synthesis after separating it from the session relay. Loading and configured idle time are billable; keeping workers warm costs money. Cold and warm response times are unmeasured. [Pricing](https://www.runpod.io/pricing), [billing details](https://docs.runpod.io/serverless/pricing). |
| Hugging Face paid GPU Space | T4-small 16 GB **$0.40/hour**; L4 24 GB **$0.80/hour**. New Docker/Gradio compute Spaces require a paid plan: personal PRO is $9/month. T4 continuously running is roughly **$301/month including PRO**, before extras. | Convenient container/demo hosting, usually more expensive than a small Pod. Explicit sleeping saves compute but brings cold starts. A discretionary community GPU grant can also be requested for a demo. Speed is unmeasured. [GPU rates/grants](https://huggingface.co/docs/hub/en/spaces-gpus), [PRO](https://huggingface.co/pro), [plan requirement](https://huggingface.co/docs/hub/en/spaces-overview). |
| Cloudflare Workers AI | **10,000 neurons/day free**, shared across model usage. | No XTTS v2 deployment option was found in the current catalog. Aura-2 exposes preset speakers; using it would change the voice implementation. [Pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/), [model catalog](https://developers.cloudflare.com/workers-ai/models/), [Aura-2 parameters](https://developers.cloudflare.com/workers-ai/models/aura-2-en/). |
| Google Colab | Free interactive notebook compute with variable availability; the FAQ restricts unrelated web-service hosting. | Suitable for manual model experiments, not an ongoing robot voice service. [Colab FAQ](https://research.google.com/colaboratory/faq.html). |

All monthly examples use 730 billable hours and exclude taxes and other charges
unless stated. They are compute estimates, not a ten-robot capacity quote. Vast
snapshot source is its pricing page's public JSON feed, updated December 10 at
19:30 PST; new offers may differ.

### Managed cloning alternative

ElevenLabs can create a new clone from recordings without renting a whole GPU.
Starter currently lists $6/month, with a $1 first-month promotion ending December 15;
Instant Voice Cloning is included on Starter. This would replace XTTS with their
model and require a listening comparison; it will not preserve our exact XTTS
output. API and Creative usage allowances differ, so select the TTS API plan
and output format explicitly during a trial. [Cloning inclusion](https://elevenlabs.io/pricing),
[API pricing](https://elevenlabs.io/pricing/api).

## Cost and connection implications

At the listed Modal L4 rate, $30 covers at most **40.5 GPU-hours** before CPU,
memory and other charges. This is compute time, not generated speech duration.
Modal bills model loading, processing and the configured warm idle interval;
its default idle interval is 60 seconds. See [Modal billing](https://modal.com/pricing).

Modal supports an `aiohttp` server through `web_server`, including WebSockets.
An open WebSocket remains an active function input. Putting our entire bridge
on a GPU container therefore holds that GPU while a robot listens or waits,
as well as while speech is synthesized. See [Web Functions and WebSockets](https://modal.com/docs/guide/webhooks).

The first migration can retain the ESP32's stable Worker address and change
the bridge origin. Our ticket store is currently in process memory: ticket
creation and its following WebSocket must reach the same process, or the
store/routing must be redesigned. Simply allowing multiple independent
containers would not preserve that contract.

A later cost optimization is a CPU conversation relay plus GPU synthesis
requests. It must preserve interruption cancellation and reject stale audio.
Cold starts and a busy synthesis queue must fit the firmware's existing
12-second first-audio and 8-second progress deadlines. Ten admitted sessions do not establish that ten
simultaneously speaking robots will meet latency targets.

## Recommended sequence

1. Keep the active local streaming clone, restored Demon tone and cached opening
   cue as the baseline. Continue measuring first-answer latency and concurrency;
   keep ASK NOW timing unchanged.
2. Trial the same XTTS voice on Modal within its credits, measuring first-audio
   latency, cold starts, interruption and queue behavior before redirecting
   normal robot traffic.
3. Choose a paid, continuously running GPU Pod if predictable availability and
   independence from the Windows PC outweigh the idle rental cost.
4. The local reliability change is already active: Workers VPC uses a named
   Cloudflare Tunnel without a purchased domain. Continue testing recovery; this
   does not remove local power or network dependencies.

## Two migration shapes

The smallest cloud move puts the whole existing Python bridge and XTTS on one
GPU host. The Worker points at that host; the ESP32 retains its PCM protocol.
Pin the model/runtime, transfer the six references privately, keep one process
for the in-memory ticket store, and add health supervision. A rental with its
own HTTPS/WSS endpoint can eliminate the PC and its named tunnel.

```mermaid
flowchart LR
    ESP[ESP32] <--> W[Cloudflare Worker]
    W <--> R[Rented host: current Python relay]
    R <--> G[Gemini Live]
    R <--> X[Resident XTTS clone on GPU]
```

The cheaper-at-low-usage design separates the persistent session relay from
the GPU. It takes more backend work: stream synthesis results, route jobs by
turn, reject stale audio after barge-in, and enforce queue/cold-start deadlines.

```mermaid
flowchart LR
    ESP[ESP32] <--> W[Worker and cloud CPU relay]
    W <--> G[Gemini Live]
    W -->|Text and turn ID| GPU[On-demand GPU clone]
    GPU -->|24 kHz PCM stream| W
```

The published XTTS v2 model license permits noncommercial use, including the
listed personal experiments and evaluation uses. A cloud rental does not
change the model's license; review it before any commercial rollout.
[XTTS v2 model license](https://huggingface.co/coqui/XTTS-v2/blob/55546f3653a8a72a0ac2ef192ee605d683a5ea2e/LICENSE.txt).
