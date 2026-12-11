"""Check the fixture-only local speaker/microphone probe; no cloud audio upload."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time

from check_esp32_microphone import MicrophoneDevice
from check_esp32_session import CheckFailure, EXPECTED_MAC


RESULT = re.compile(
    r"BargeInFixture: RESULT request=(\d+) ok=([01]) accepted=([01]) interrupted=([01]) "
    r"cancelled=([01]) playback_ok=([01]) played_samples=(\d+) expected_samples=(\d+) "
    r"capture_ok=([01]) capture_reason=([a-z_]+) published_samples=(\d+) frames=(\d+) "
    r"speech_frames=(\d+) endpoint=(\d+) rms=(\d+) peak=(\d+) clipped=(\d+) elapsed_ms=(\d+) "
    r"playback_done_us=(\d+) internal_free=(\d+) cleanup=1 no_cloud=1")
FIELDS = "request ok accepted interrupted cancelled playback_ok played_samples expected_samples capture_ok capture_reason published_samples frames speech_frames endpoint rms peak clipped elapsed_ms playback_done_us internal_free".split()
REASONS = {"cancelled", "speech_end", "utterance_limit", "reference_discontinuity", "capture_timeout", "capture_limit", "monitor_timeout"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect", choices=("quiet", "speech", "cancel"), default="quiet")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if args.report.exists():
        parser.error("Choose a new evidence file; existing results are preserved.")
    report = {"recorded_at": datetime.now(timezone.utc).isoformat(), "device_mac": EXPECTED_MAC,
              "expected": args.expect, "no_cloud_audio": True, "raw_audio_saved": False, "passed": False}
    device = MicrophoneDevice()
    active = False
    try:
        device.connection.open()
        configured, busy = device.protocol(require_capture=True)
        if busy:
            raise CheckFailure("The robot must be idle for the local acoustic probe.")
        start = device.send(b"s")
        device.wait(r"Standalone: FEATURE version=1 boot_wifi=1 auto_wake=0", start)
        device.wait(r"CompanionQuestion: FIXTURE_FEATURE enabled=1 microphone=0", start)
        start = device.send(b"B")
        active = True
        device.wait(r"BargeInFixture: BEGIN request=\d+ samples=192000 duration_ms=8000 microphone=1 no_cloud=1", start)
        print("Local acoustic probe started (8 seconds); expected: " + args.expect, flush=True)
        deadline = time.monotonic() + 24
        cancel_at = time.monotonic() + 1 if args.expect == "cancel" else None
        match = None
        while time.monotonic() < deadline:
            if cancel_at and time.monotonic() >= cancel_at:
                device.send(b"x")
                cancel_at = None
            device.read()
            if "CompanionSession: REQUEST_BEGIN" in device.text[start:]:
                raise CheckFailure("Unexpected cloud request during a local-only probe.")
            match = RESULT.search(device.text, start)
            if match:
                break
            if re.search(r"BargeInFixture: (?:RESULT|REJECTED) .*cleanup=0", device.text[start:]):
                raise CheckFailure("The local probe could not release its microphone ownership.")
        if not match:
            raise CheckFailure("The local acoustic probe did not produce its bounded result.")
        values = {key: value if key == "capture_reason" else int(value) for key, value in zip(FIELDS, match.groups())}
        if values["capture_reason"] not in REASONS:
            raise CheckFailure("Unrecognized capture reason; contents suppressed.")
        report["result"] = values
        speech = re.search(r"BargeIn: SPEECH request=" + str(values["request"]) + r" pre_roll_samples=(\d+) mono_us=(\d+)", device.text[start:])
        if speech:
            report["pre_roll_samples"] = int(speech[1])
            report["accepted_to_playback_done_ms"] = (values["playback_done_us"] - int(speech[2])) / 1000
        acoustic = re.search(r"BargeIn: CAPTURE request=" + str(values["request"]) +
            r" success=[01] reason=[a-z_]+ accepted=[01] samples=\d+ elapsed_ms=\d+ raw_rms=(\d+) ref_rms=(\d+) clean_rms=(\d+)", device.text[start:])
        if acoustic:
            report["acoustic_levels"] = dict(zip(("raw_rms", "reference_rms", "clean_rms"), map(int, acoustic.groups())))
        device.wait(r"BargeInFixture: READY wake_armed=1", start, timeout=3)
        active = False
        status = device.send(b"s")
        device.wait(r"CompanionVoice: STATUS active=0 speaking=0 wake_armed=1 playback_busy=0", status)
        if args.expect == "cancel":
            if not values["cancelled"] or values["played_samples"] >= values["expected_samples"]:
                raise CheckFailure("Explicit cancellation failed to stop the local playback.")
        else:
            if not values["ok"] or not values["playback_ok"]:
                raise CheckFailure("The local acoustic probe reported an audio or capture failure.")
            if args.expect == "quiet" and (values["accepted"] or values["interrupted"] or values["played_samples"] != values["expected_samples"]):
                raise CheckFailure("Speech was detected during the expected quiet-room trial.")
            if args.expect == "speech" and (not values["accepted"] or not values["interrupted"] or not values["capture_ok"] or not values["published_samples"]):
                raise CheckFailure("The spoken interruption was not captured and stopped successfully.")
        report["passed"] = True
    except Exception as error:
        report["failure"] = str(error) if isinstance(error, CheckFailure) else type(error).__name__
    finally:
        if active and device.connection.is_open:
            try:
                device.send(b"x")
            except Exception:
                pass
        device.connection.close()
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
