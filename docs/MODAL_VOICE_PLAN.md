# Modal options for the cloned voice

Reviewed December 10, 2026. This is a comparison and proposed experiment, not a
Modal deployment. The active robots still use XTTS on the local RTX 5070 Ti.

## Hosting choices

| Choice | Local PC needed? | Consequence |
|---|---|---|
| Benchmark XTTS on Modal | Yes, for the unchanged production route | Safest first comparison of speed, sound and startup time |
| Move only XTTS to Modal | Yes, for the existing Gemini bridge | Frees local VRAM but adds a synthesis network request |
| Move the bridge and XTTS together | No | Existing Worker proxies to a Modal endpoint; replaces the PC and its VPC tunnel in the active voice route |

Modal can host the current aiohttp server and WebSockets with `modal.web_server`.
We would package the Linux runtime, model and private reference clips, configure
secrets, and listen on `0.0.0.0` inside the container. ESP32 audio and interruption
messages can remain the same. Begin with one container: current session tickets
live in process memory, so multiple replicas require shared ticket storage or
affinity. The GPU owner also remains serial; ten connected robots are not ten
simultaneous syntheses.
[HTTP servers and WebSockets](https://modal.com/docs/guide/webhooks),
[session affinity](https://modal.com/docs/guide/sticky-sessions).

## Credit-funded testing

Starter has a $0 subscription and $30 of monthly compute credits. GPU use needs
a valid payment method. At the published base rates:

| GPU | GPU-only price/hour | $30 divided by GPU rate |
|---|---:|---:|
| L4 | $0.7416 | 40.5 hours |
| A10 | $0.99 | 30.3 hours |
| L40S | $1.9908 | 15.1 hours |
| H100 | $4.2912 | 7.0 hours |

CPU, RAM, startup, retained idle time and region premiums reduce these maximum
GPU-only hours. A continuously warm L4 for a 720-hour month is about $534 in GPU
time before credits. Use a warm testing window, then scale to zero, rather than
assuming the credit supports an always-ready service.
[Pricing](https://modal.com/pricing),
[GPU requirements](https://modal.com/docs/guide/gpu),
[cold starts and warm containers](https://modal.com/docs/guide/cold-start).

For a credits-only compute trial, review both the gross usage budget and net
spend limit before launch. They are different: a usage limit above $30 can permit
charges after the monthly credit. A $30 usage budget and $0 net spend limit are
the intended trial settings, subject to account eligibility and the dashboard's
terms. The dashboard notes that volume storage can continue accruing charges
after workloads stop, so also inspect retained storage rather than relying on
compute limits alone. No account limit was changed during this review.
[Budget definitions](https://modal.com/docs/guide/budgets).

## Recommended comparison

Test A10 and L40S for about 15 minutes each: approximately $0.75 of GPU time at
base rates, plus other resources and any initialization. Use the same checkpoint,
reference conditioning, text, stream size, tone effects and seeds as the local
benchmark. Measure model first PCM, network first PCM, full generation, cold
startup, cancellation and the next turn. Local model first PCM is already about
0.212 seconds, so no Modal speed advantage is established. L4/A10 may be slower.
PC independence is a separate benefit from lower conversation latency.

Default Modal routing goes through US East. Explicit US-wide placement has a
1.15x price multiplier and US West 1.75x, and container placement alone is not a
complete routing benchmark. Record both endpoint routing and GPU location when
comparing to the local path. Cold model loading must happen before normal robot
traffic; it can exceed the robot's short first-answer deadline.
[Region routing and pricing](https://modal.com/docs/guide/region-selection).
