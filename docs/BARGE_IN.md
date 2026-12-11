# Speech barge-in

During a normal live conversation, the microphone monitors speech while the robot plays its answer. Accepted speech stops local playback and becomes the next input on the same Gemini connection. No wake phrase is needed to interrupt an answer. Idle wake behavior remains unchanged.

## Audio path

The fixed board uses I2S0 for 24 kHz speaker output and I2S1 for 16 kHz microphone input. Timestamped DMA callbacks copy microphone samples and actual volume-scaled speaker samples into bounded internal-memory rings. The microphone task aligns and filters the speaker reference to 16 kHz, then applies the pinned ESP-SR acoustic echo canceller before voice activity detection. Ring overrun, callback timing discontinuity, or missing reference data disables that monitoring attempt; raw speaker echo is never substituted for cleaned audio.

The monitor has an initial 200 ms settling interval and requires ten consecutive 20 ms speech frames. It retains 320 ms of pre-roll and ends the accepted utterance after 600 ms of silence. The ten-second capture capacity includes pre-roll. These are initial physical tuning values, not a guarantee of detecting every voice or rejecting television speech.

Acceptance sets a local playback-interruption flag independently of network I/O. The playback owner clears queued PCM, waits for the bounded in-flight write, disables the TX channel, fills all DMA descriptors with zero, then restarts TX. Cancellation and audio failures remain distinct from successful user interruption. The single microphone task owns capture; disarming synchronizes access to the playback object, and callers retain capture storage until the producer finishes.

## Conversation handling

The existing server-side activity detector remains enabled. The interruption's cleaned PCM is streamed into the current session while the preceding response is drained. An upload cursor survives the transition so the pre-uploaded prefix is not sent twice. The old logical `turnComplete` boundary and playback cleanup must both finish before the reply buffer is reused. The server's `interrupted` event is normal only in the live path; legacy diagnostic validators retain their stricter behavior.

Interrupted responses count in diagnostic totals but no longer impose a turn-count limit. The user-selected local session budget is four minutes, with the existing 30-second idle and response timeouts. Initial and follow-up ASK NOW windows allow ten seconds to start speech; text size is unchanged. Short, unheard responses interrupted by server activity while the same local utterance is still uploading are discarded without recording or uploading that utterance again; these resets retain a separate per-input bound.

If monitor allocation fails, the reply remains playable with an explicit `BARGE_IN ... armed=0` diagnostic. Runtime monitor failures are logged with their reason. The OLED returns to listening during an interruption, then connecting and speaking as the next answer arrives. No Worker deployment or credential change is required.

`played_samples` remains a count of samples submitted to the speaker driver, not an exact measure of words heard. Gemini may retain content already sent to the device but discarded locally at interruption. No unsupported playback-history correction is fabricated.

## Verification

Host checks:

```powershell
python -m unittest discover -s tools -p 'test_*.py'
python tools/check_cpp_policies.py
```

The C++ checks cover sustained speech, transient rejection, endpoint pauses, bounded pre-roll, filtered reference resampling, interrupted parser messages, and exactly-once input handoff. Build/preflash checks verify the actual target image, fixture exclusion, TLS configuration, preserved NVS layout, recovery images, and compiled policy suites.

The fixture build provides the explicit local-only `B` probe. It plays eight seconds of public speech and listens locally; it sends no microphone audio to Gemini or the host. `x` cancels it. It is excluded from normal firmware.

```powershell
.\tools\idf.ps1 -Action build -FixtureCheck
python tools/check_standalone_build.py --fixture --report NEW_PREFLASH_JSON
.\tools\idf.ps1 -Action flash -Port COM26 -FixtureCheck
python tools/check_barge_in_fixture.py --expect quiet --report NEW_QUIET_JSON
python tools/check_barge_in_fixture.py --expect cancel --report NEW_CANCEL_JSON
python tools/check_barge_in_fixture.py --expect speech --report NEW_SPEECH_JSON
```

Keep quiet for the first probe. For the speech probe, begin speaking about two seconds after playback starts, then pause. The probe requires successful playback shutdown, completed speech capture, and cleanup. Quiet success requires full playback and almost the entire interval of valid echo monitoring. Use new evidence filenames for each run.

Restore normal firmware after diagnostics:

```powershell
.\tools\idf.ps1 -Action build
python tools/check_standalone_build.py --report NEW_NORMAL_PREFLASH_JSON
.\tools\idf.ps1 -Action flash -Port COM26
```

The following initial barge-in evidence predates the listening-window and session-settings update below.

On December 9, 2026, the original COM26 board passed an eight-second quiet playback with no self-interruption or reference discontinuity, explicit cancellation, and a user-spoken overlap. The overlap retained 5,120 pre-roll samples, completed at the speech endpoint with no clipping, and stopped playback 7.236 ms after local speech acceptance. This excludes the speech detection interval and is one measured trial, not a latency guarantee. Cleanup left approximately 144 KB of free internal memory in the local probe.

The final normal firmware is 1,965,280 bytes, SHA256 `ca7b6cb2413ad3eca702f869a1876a1bc73f6527a2fc5a51a03b6dbade793082`. All flash hashes verified. Validation includes 98 host tests, 231 compiled policy assertions across 14 suites, three native runtime suites, four synthetic Gemini turns including warm connection reuse, and eight normal-device checks. The normal-device checks preceded the final buffer-release cleanup; the end-to-end trial below used the final image.

The final-image real conversation completed eight turns with seven local interruptions on one connection, reached its turn limit without uploading a ninth input, received close acknowledgement 1000, and returned to READY. The user confirmed the cat-to-dog correction worked naturally and that all seven interruptions were intentional. The session reported three individual playback underruns across its eight turns; broader streaming stability remains a separate concern. After recording the successful result and READY, the observer encountered an unclassified serial/report access error. Reconnection confirmed configured, idle, not playing, and wake armed; a separate ten-second observation then completed without error. This observer incident does not invalidate the recorded session result, but is retained rather than described as an uninterrupted observer run.

Evidence, `verification-summary.json`, and the pre-change full-flash backup are under `%LOCALAPPDATA%/ESP32_Companion/qa/barge-in-2026-12-09/`. The backup contains private device state and must remain local. Noise rejection, volume/distance changes, and long-term operation require further physical observations.

## Longer listening and conversations, 2026-12-09

The user selected ten seconds to start initial and follow-up speech, unchanged text size, no turn-count cap, and a four-minute local session lifetime. The 30-second idle and response timeouts remain. A speech-start wait no longer consumes the ten-second retained-utterance budget. A warm wake admitted before idle expiry receives its full listening window; a quiet wake preserves the original idle deadline. The absolute session limit still applies during capture and playback. A clean session-limit closure returns normally; transport or cleanup failures retain the existing failure behavior.

Turn diagnostics use eight reusable records with actual turn numbers and 64-bit cumulative totals. This is a storage bound, not a conversation limit. Pending interruption audio keeps its upload cursor through record reuse. Legacy fixed-capture diagnostic limits remain separate.

The normal image is 1,965,744 bytes, SHA256 `6a2b22d84ed55c7e59b7d9115a32d51595a715d60e66946ef9184dce74050a4a`, flashed to the identity-verified COM26 board with all five flash hashes verified. Validation passed 100 host tests, 244 compiled policy assertions in 15 suites, and three native runtime suites. Policy tests cover late speech, exact PCM capacity, warm-wake expiry boundaries, 200 admitted turns, and diagnostic record reuse.

A public-PCM hardware trial completed ten turns on one connection, with four warm reuses, 1,280,000 input bytes, 933,847 played samples, zero clipping and zero playback underruns. It ran approximately 150 seconds, beyond the previous two-minute limit, then closed after idle with acknowledgement 1000 and returned to READY. Saved cumulative totals matched every observed turn. This synthetic trial did not upload microphone audio; fresh human speech at the longer timing boundaries was not tested.

All eight normal-image hardware checks also passed, including saved Wi-Fi startup, diagnostic lease recovery, local calibration without cloud audio, and final idle/wake readiness. The normal firmware was left installed and READY.

Evidence and the previous application image are under `%LOCALAPPDATA%/ESP32_Companion/qa/conversation-settings-2026-12-09/`.
