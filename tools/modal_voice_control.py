"""Start a bounded deployed Modal warm window, or inspect status without waking it.

Uses the isolated Modal SDK's existing login. Never imports deployment modules,
changes routes, stops the local bridge, or sends secrets in process arguments.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import time
import uuid

from modal_voice_warm_policy import make_expiry

ROOT = Path(__file__).resolve().parents[1]
WARM_APP = "esp32-voice-warm-trial"
WARM_FUNCTION = "keep_warm"
GPU_ORIGINS = {
    "A10": "https://stiener--esp32-voice-bridge-a10-bridge.us-east.modal.run",
    "L40S": "https://stiener--esp32-voice-bridge-l40s-bridge.us-east.modal.run",
}
CALL_ID = re.compile(r"fc-[A-Za-z0-9]{12,80}\Z")
RESULT_STATES = {"expired", "expired_before_start", "stopped_after_failures"}


class ControlError(Exception):
    pass


def runtime_directory():
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise ControlError("LOCALAPPDATA is unavailable; run this control on the configured Windows PC.")
    return Path(local) / "ESP32_Companion/modal-voice-control"


@contextmanager
def control_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "control.lock").open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ControlError("Another Modal control is running. Try again in a few seconds.") from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def read_state(directory):
    path = directory / "state.json"
    if not path.exists():
        return None
    state = json.loads(path.read_text(encoding="utf-8-sig"))
    if (not isinstance(state, dict) or state.get("schema_version") != 1
            or state.get("workspace") != str(ROOT)
            or state.get("app") != WARM_APP or state.get("function") != WARM_FUNCTION
            or state.get("gpu") not in GPU_ORIGINS
            or state.get("origin") != GPU_ORIGINS[state["gpu"]]
            or type(state.get("created_at_unix")) is not int
            or type(state.get("expires_at_unix")) is not int
            or state["expires_at_unix"] - state["created_at_unix"] not in (900, 1800)
            or state.get("status") not in {"dispatching", "submitted", "submission_uncertain"}
            or state.get("function_call_id") is not None and not CALL_ID.fullmatch(str(state["function_call_id"]))):
        raise ControlError("The local Modal warm-window record is invalid; no new window was started.")
    if state["status"] == "submitted" and not state.get("function_call_id"):
        raise ControlError("The local Modal warm-window record has no call ID.")
    return state


def write_state(directory, state):
    temporary = directory / ("state-" + uuid.uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    deadline = time.monotonic() + 2
    while True:
        try:
            temporary.replace(directory / "state.json")
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.1)


def inspect_call(modal, state):
    if not state.get("function_call_id"):
        return {"state": "submission_uncertain"}
    try:
        result = modal.FunctionCall.from_id(state["function_call_id"]).get(timeout=0)
    except Exception as exc:
        # SDK 1.7's nonblocking get() raises builtins.TimeoutError while older
        # SDK paths use Modal TimeoutError. FunctionTimeoutError is a subclass
        # denoting a failed execution, so match the poll types exactly.
        if type(exc) in (TimeoutError, modal.exception.TimeoutError):
            return {"state": "pending_or_running"}
        return {"state": "unavailable", "error_type": type(exc).__name__}
    if (not isinstance(result, dict) or result.get("gpu") != state["gpu"]
            or result.get("expires_at_unix") != state["expires_at_unix"]
            or result.get("status") not in RESULT_STATES):
        return {"state": "unavailable", "error_type": "UnexpectedWarmResult"}
    return {"state": "finished", "result": {key: result.get(key) for key in
        ("status", "successful_probes", "failed_probes", "ready_after_seconds")}}


def warm(modal, directory, gpu, minutes, *, now=time.time):
    if gpu not in GPU_ORIGINS:
        raise ControlError("Choose A10 or L40S.")
    expiry = make_expiry(minutes, now())
    previous = read_state(directory)
    if previous and previous["expires_at_unix"] > now():
        existing = inspect_call(modal, previous)
        if existing["state"] != "finished":
            if existing["state"] in {"submission_uncertain", "unavailable"}:
                raise ControlError("An earlier warm request has an uncertain status. Wait for its recorded expiry before retrying.")
            if previous["gpu"] != gpu:
                raise ControlError("A warm window for the other GPU is still active. Wait for it to expire before switching GPUs.")
            return {"action": "warm", "reused": True, "pc_required": False,
                    **previous, "remaining_seconds": max(0, previous["expires_at_unix"] - int(now()))}
    state = {"schema_version": 1, "workspace": str(ROOT), "app": WARM_APP,
        "function": WARM_FUNCTION, "gpu": gpu, "origin": GPU_ORIGINS[gpu],
        "created_at_unix": expiry - minutes * 60, "expires_at_unix": expiry,
        "status": "dispatching", "function_call_id": None}
    # Persist intent before dispatch. A network/CLI crash cannot cause a later
    # click to blindly start a duplicate charged window.
    write_state(directory, state)
    try:
        deployed = modal.Function.from_name(WARM_APP, WARM_FUNCTION)
        call = deployed.spawn(gpu, expiry)
        if not CALL_ID.fullmatch(call.object_id):
            raise ControlError("Modal returned an unexpected warm-window call ID.")
        state.update(status="submitted", function_call_id=call.object_id)
        write_state(directory, state)
    except Exception:
        state["status"] = "submission_uncertain"
        try:
            write_state(directory, state)
        except Exception:
            pass
        raise ControlError("The warm request could not be confirmed. It may be active; check Status and avoid retrying until its expiry.") from None
    return {"action": "warm", "reused": False, "pc_required": False, **state,
            "remaining_seconds": max(0, expiry - int(now()))}


def status(modal, directory, gpu, *, now=time.time):
    if gpu not in GPU_ORIGINS:
        raise ControlError("Choose A10 or L40S.")
    bridge = modal.Function.from_name("esp32-voice-bridge-" + gpu.lower(), "bridge")
    stats = bridge.get_current_stats()
    result = {"action": "status", "gpu": gpu, "origin": GPU_ORIGINS[gpu],
        "containers": int(stats.num_total_runners), "active_requests": int(stats.num_running_inputs),
        "queued_requests": int(stats.backlog), "gpu_wake_requested": False, "warm_window": None}
    state = read_state(directory)
    if state:
        result["warm_window"] = {"gpu": state["gpu"], "function_call_id": state.get("function_call_id"),
            "expires_at_unix": state["expires_at_unix"],
            "remaining_seconds": max(0, state["expires_at_unix"] - int(now())), **inspect_call(modal, state)}
    return result


def display(result):
    if result["action"] == "warm":
        action = "Reusing the existing" if result["reused"] else "Started a"
        print(f"{action} Modal {result['gpu']} warm window.")
        print(f"About {result['remaining_seconds'] // 60} minutes remain; the cloud controller stops warming at expiry.")
        print("Initial model loading may take a minute. Test a robot reply before turning off the PC.")
        print("This window can close; the warm job continues in the cloud.")
        print("The robot route and local voice service were not changed.")
        print("Warm job: " + result["function_call_id"])
    else:
        print(f"Modal {result['gpu']}: {result['containers']} allocated container(s), "
              f"{result['active_requests']} active request(s), {result['queued_requests']} queued.")
        window = result["warm_window"]
        if window:
            print(f"Recorded warm window: {window['gpu']}, {window['state']}, "
                  f"about {window['remaining_seconds'] // 60} minutes until expiry.")
            if window.get("result"):
                print("Window result: " + window["result"]["status"])
        else:
            print("No warm window has been started by this control.")
        print("Status does not wake a GPU or confirm that the voice model is ready.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("warm", "status"))
    parser.add_argument("--gpu", choices=tuple(GPU_ORIGINS), default="A10")
    parser.add_argument("--minutes", type=int, choices=(15, 30), default=15)
    parser.add_argument("--json", action="store_true", help="Emit content-free structured status")
    args = parser.parse_args()
    try:
        import modal
        directory = runtime_directory()
        with control_lock(directory):
            result = warm(modal, directory, args.gpu, args.minutes) if args.action == "warm" else status(modal, directory, args.gpu)
        if args.json:
            print(json.dumps(result))
        else:
            display(result)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ControlError) else type(exc).__name__
        parser.exit(1, "Modal voice control: " + reason + "\n")


if __name__ == "__main__":
    main()
