# Wi-Fi-only field operation

December 11, 2026. The robot needs power and an internet-connected **2.4 GHz
Wi-Fi network**. Cloudflare holds the deployed personality and authenticates the
robot; Modal hosts the conversation bridge, cloned voice and effects; Gemini
Live handles the conversation. The PC and its tunnel are not runtime hosts in
this mode. Local personality and voice files remain development/backup copies.

```mermaid
flowchart LR
    P[Phone browser] -. Local Wi-Fi setup .-> R[ESP32 robot]
    R <-->|Internet Wi-Fi| W[Cloudflare Worker]
    W --> D[Shared readiness coordinator]
    D -->|One bounded health request| M[Modal A10 bridge and cloned voice]
    W <-->|Conversation WebSocket| M
    W -->|Session credentials and personality| G[Gemini Live]
    M <--> G
```

## Starting and talking

1. Power the robot. It connects to saved Wi-Fi and makes one cloud-preparation
   attempt. **VOICE WARMING** means the voice service is loading; question
   capture is off during this step.
2. At **READY**, say **Hi, E-S-P**. If the service has gone idle, the robot prepares
   it again and can play one cached character phrase while waiting. Wait for
   **ASK NOW** before asking your question.
3. Conversation, follow-ups, the cloned voice, personality, effects and local
   interruption use the existing path. The ASK NOW duration is unchanged:
   ten seconds to start speaking, followed by the existing utterance limit.

The robot requests readiness through authenticated `POST /device/prepare`.
Cloudflare coalesces concurrent callers into one health request. Only after a
ready response does the new autonomous firmware request conversation credentials
and begin capture. Preparation itself creates no Gemini session or voice ticket.
Existing diagnostic clients can still use the original session endpoint.

The readiness coordinator gives each health attempt a 90-second deadline. The
device has a 120-second preparation budget including clock synchronization,
five-second HTTP attempts and two-second warming polls. Unavailable service
normally produces a 30-second cooldown; rate-limit responses can specify
1–60 seconds. Transient transport retries are bounded. No captured question is
automatically replayed after a failure. **VOICE OFFLINE** shows the retry wait;
use a fresh wake after it ends.

## Sleeping without losing remote access

Normal on-demand operation needs **no desktop Open command**. The deployed
endpoint remains authorized while Modal has **minimum 0, maximum 1 GPU
containers**, with a **60-second idle scale-down window**. Active conversation
WebSockets keep the service busy; its idle window follows their closure.

After the one boot attempt, elapsed idle time, readiness-cache expiry and Wi-Fi
reconnection alone do not send more preparation requests. A new voice demand
can wake the service again. There is no permanent warm controller, recurring
health check or minimum-GPU override in this mode. Idle reservation and active
compute still consume credits until the container is released; the existing
credits-only account limits remain in force.

**Close Server** in the **ESP32 Voice Server** Desktop folder revokes the robot's
proxy access as well as shutting down compute. A robot cannot undo that
administrative block. Choose **Enable On Demand** to restore access without
waking a GPU. The equivalent command is

```powershell
.\tools\modal_voice_control.ps1 -Action OnDemand -NoPause
```

**Open Now (15 min)** also restores access and starts a timed testing window.
Ordinary idle scale-down leaves access enabled.
[Desktop controls](MODAL_RUNBOOK.md) · [Snapshot startup measurements](MODAL_STARTUP.md).

## Configuring Wi-Fi from a phone

1. With the robot already running, hold **BOOT for three seconds**. Do not hold
   BOOT through power-on. Wait for **WIFI SETUP**.
2. On your phone, join the **Robot-XXXX** network shown on the LCD, using the
   eight-digit password displayed beside it. This temporary hotspot uses WPA2.
   Keep the phone connected even if it reports that the hotspot has no internet.
3. Open **http://192.168.4.1** in the phone's browser. Enter your destination
   **2.4 GHz Wi-Fi name and password manually**, then tap **Connect robot**.
4. The hotspot closes and the robot retries its saved networks. Return the phone
   to its normal Wi-Fi and watch the robot's connection/status display.

Setup is also offered automatically after about five seconds without any saved
network, or after about a minute offline with saved networks, once local audio
and network owners are idle. An unanswered setup window closes after **five
minutes** and returns to station retries. **Cancel setup**, or another three-
second BOOT hold while setup is open, closes it sooner.

Saving adds a network or updates the password for the same Wi-Fi name. Other
saved networks are retained up to the existing ten-entry limit; adding an
eleventh replaces the last entry. Cancelling or timing out does not erase saved
credentials. The setup password is shown on the physical LCD and is not included
in diagnostic logs. No microphone capture or upload occurs in setup mode.

This is a local setup page, not a hotel/public-network sign-in client. Networks
requiring a captive login page or enterprise authentication are not supported by
this flow.

## Validation and remaining limits

The Worker preparation tests cover authentication, cold-request coalescing,
readiness expiry, independent quotas, timeout/cooldown, persisted-attempt
recovery and backend changes. Firmware installation and physical phone/voice
results are recorded separately in [TEST_LOG.md](TEST_LOG.md); this page does not
claim a completed physical field trial.

Ten simultaneous robots have not been load-tested. The bridge still has one
serial XTTS synthesis owner and the current shared development-device admission
configuration. Firmware OTA updates are not implemented, so firmware installation
still uses USB. These limits do not make the PC a conversation host.

