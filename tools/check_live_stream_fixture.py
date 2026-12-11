"""Exercise live streaming with public PCM on an explicitly flashed fixture image."""
import argparse
import json
from pathlib import Path
import time
import re

from check_esp32_microphone import MicrophoneDevice
from check_esp32_session import CheckFailure
from check_standalone_device import LAST, wait_network
from robot_live_observer import LiveLines, LiveReport


class FixtureDevice(MicrophoneDevice):
    def __init__(self, report):
        super().__init__()
        self.report = report
        self.trusted = False

    def send(self, data):
        if data not in {b"s", b"F"} or (data == b"F" and not self.trusted):
            raise CheckFailure("The live fixture checker permits only verified fixture/status commands.")
        if data == b"s":
            self.report.data["status_commands"] += 1
        return super().send(data)


class WarmReusePlan:
    """Issue one fixture command per completed two-turn warm interval."""
    def __init__(self, requested):
        self.requested = requested
        self.issued = 0
        self.last_warm_turn = 0

    @property
    def expected_turns(self):
        return 2 * (self.requested + 1)

    def on_warm(self, fields):
        turns = fields.get("turns")
        if turns == self.last_warm_turn:
            return False  # A repeated event must never trigger a second command.
        if turns != 2 * (self.issued + 1):
            raise CheckFailure("Unexpected fixture warm interval; no new command sent.")
        self.last_warm_turn = turns
        if self.issued >= self.requested:
            return False
        self.issued += 1
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    reuse = parser.add_mutually_exclusive_group()
    reuse.add_argument("--warm-reuse", action="store_true", help="Reuse once, for four turns total")
    reuse.add_argument("--warm-reuses", type=int, default=0, help="Number of warm reuses, from 0 to 31 (two turns each)")
    parser.add_argument("--timeout", type=int, default=155, help="Maximum observation seconds, from 1 to 600")
    args = parser.parse_args()
    if not 0 <= args.warm_reuses <= 31:
        parser.error("--warm-reuses must be between 0 and 31.")
    if not 1 <= args.timeout <= 600:
        parser.error("--timeout must be between 1 and 600.")
    if args.report.exists():
        parser.error("Choose a new evidence file.")
    reuse_plan = WarmReusePlan(1 if args.warm_reuse else args.warm_reuses)
    report = LiveReport(args.report)
    report.data.update(observer_only=False, synthetic_public_pcm=True, microphone=False,
                       fixture_commands=0, warm_reuse=reuse_plan.requested > 0,
                       warm_reuses_requested=reuse_plan.requested, warm_reuses_issued=0,
                       expected_turns=reuse_plan.expected_turns, timeout_seconds=args.timeout)
    report.save()
    device = FixtureDevice(report)
    started_at = time.monotonic()
    failure = None
    try:
        device.connection.open()
        configured, busy = device.protocol(require_capture=True)
        if not configured or busy:
            raise CheckFailure("An idle configured development robot is required.")
        device.trusted = True
        start = device.send(b"s")
        device.wait(r"Standalone: FEATURE version=1 boot_wifi=1 auto_wake=0", start)
        device.wait(r"CompanionQuestion: FIXTURE_FEATURE enabled=1 microphone=0", start)
        wait_network(device)
        start = device.send(b"F")
        report.data["fixture_commands"] = 1
        framing = LiveLines()
        previous = start
        terminal = None
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            device.read()
            events = framing.feed(device.text[previous:])
            previous = len(device.text)
            report.add(events)
            # A batched read can contain both WARM and the closing RESULT.
            # Never turn that stale warm event into a fresh fixture session.
            terminal = next((e["fields"] for e in events if e["event"] == "RESULT"), terminal)
            for event in events:
                if event["event"] in {"INPUT", "TURN", "WARM", "RESULT", "CAPTURE"}:
                    print(json.dumps(event), flush=True)
                if event["event"] == "WARM" and terminal is None and reuse_plan.on_warm(event["fields"]):
                    device.send(b"F")
                    report.data["warm_reuses_issued"] = reuse_plan.issued
                    report.data["fixture_commands"] += 1
                if event["event"] == "RESULT":
                    terminal = event["fields"]
            report.save()
            if terminal:
                break
        if not terminal:
            raise CheckFailure("Live fixture did not reach a terminal result.")
        expected = reuse_plan.expected_turns
        assert reuse_plan.issued == reuse_plan.requested
        assert report.data["fixture_commands"] == reuse_plan.requested + 1
        assert terminal["ok"] == 1 and terminal["fixture"] == 1, terminal
        assert terminal["http"] == 200 and terminal["upgrade_http"] == 101 and terminal["setup_ack"] == 1
        assert terminal["turns"] == expected and terminal["close_ack"] == 1 and terminal["close_code"] == 1000
        assert terminal["reason"] == "idle_timeout" and terminal["quiet_discards"] == reuse_plan.requested + 1
        inputs = [e["fields"] for e in report.data["events"] if e["event"] == "INPUT"]
        outputs = [e["fields"] for e in report.data["events"] if e["event"] == "TURN"]
        captures = [e["fields"] for e in report.data["events"] if e["event"] == "CAPTURE"]
        assert len(inputs) == len(outputs) == expected
        assert [i["turn"] for i in inputs] == list(range(1, expected + 1))
        assert [o["turn"] for o in outputs] == list(range(1, expected + 1))
        assert all(i["bytes"] == 128000 and i["chunks"] == 100 and i["ended"] == 1 for i in inputs)
        assert all(o["audio_bytes"] == o["played_samples"] * 2 and 0 < o["played_samples"] <= 240000 and o["clipped"] == 0 for o in outputs)
        assert all(c["published_samples"] == 0 for c in captures if not c["accepted"])
        faults = [e["fields"]["injected"] for e in report.data["events"] if e["event"] == "WRITE_FAULT"]
        assert faults == ["header_wait", "header_short", "payload_short", "payload_want_write"]
        writes = [e["fields"] for e in report.data["events"] if e["event"] == "WRITE_STATS"]
        assert len(writes) == 1 and writes[0]["waits"] >= 2 and writes[0]["partials"] >= 2 and writes[0]["question_retries"] == 0
        text = device.text[start:]
        assert text.count("CompanionSession: REQUEST_BEGIN kind=live_conversation_fixture") == 1
        assert text.count("CompanionGemini: CONNECT_BEGIN") == 1
        assert "QuestionStream: RECORDING" not in text and "MicrophonePrep: RECORDING" not in text
        ready = device.send(b"s")
        device.wait(r"CompanionVoice: STATUS active=0 speaking=0 wake_armed=1 playback_busy=0", ready)
        last = device.wait(LAST, ready)
        totals = {"turns": int(last[6]), "input_bytes": int(last[8]), "played_samples": int(last[9])}
        report.data["last_conversation_totals"] = totals
        assert last[1] == "1" and last[3] == "1" and last[12] == "1"
        assert totals["turns"] == expected
        assert totals["input_bytes"] == sum(i["bytes"] for i in inputs)
        assert totals["played_samples"] == sum(o["played_samples"] for o in outputs)
        report.data["passed"] = True
    except Exception as error:
        failure = type(error).__name__
        if isinstance(error, OSError):
            report.data["os_failure"] = {"errno": error.errno, "winerror": getattr(error, "winerror", None),
                                         "file": Path(error.filename).name if error.filename else None}
        if isinstance(error, CheckFailure):
            report.data["controlled_failure"] = str(error)
            print("Controlled check:", str(error), flush=True)
        report.data["passed"] = False
        print("Live fixture stopped:", failure, flush=True)
    finally:
        device.connection.close()
        heaps = re.findall(r"HEAP internal_free=(\d+) internal_min=(\d+) internal_largest=(\d+) psram_total=(\d+) psram_free=(\d+)", device.text)
        report.data["heap_samples"] = [dict(zip(["internal_free", "internal_min", "internal_largest", "psram_total", "psram_free"], map(int, row))) for row in heaps]
        report.data.update(finished=True, failure=failure, elapsed_ms=int((time.monotonic() - started_at) * 1000))
        report.save()
    return 1 if failure else 0


if __name__ == "__main__":
    raise SystemExit(main())
