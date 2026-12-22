"""Control A10 voice warming or on-demand access; status never wakes a GPU."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

from modal_voice_control import (ControlError, GPU_ORIGINS, ROOT, WARM_APP,
    control_lock, inspect_call, read_state, runtime_directory, warm)
from modal_voice_warm_policy import fetch_health, make_expiry

BRIDGE_APP = "esp32-voice-bridge-a10"
TARGETS = (WARM_APP, BRIDGE_APP)
APP_ID = re.compile(r"ap-[A-Za-z0-9]{12,80}\Z")
CONTAINER_ID = re.compile(r"ta-[A-Za-z0-9]{12,80}\Z")
PROFILE = "esp32-companion"
ENVIRONMENT = "main"
ORIGIN = GPU_ORIGINS["A10"]


def pinned_environment():
    environment = dict(os.environ)
    for key in ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"):
        environment.pop(key, None)
    environment.update(MODAL_PROFILE=PROFILE, MODAL_ENVIRONMENT=ENVIRONMENT,
        PYTHONUTF8="1", PYTHONIOENCODING="utf-8", ESP32_MODAL_MODE="bridge",
        ESP32_MODAL_GPU="A10", ESP32_MODAL_FAST_START="1", ESP32_MODAL_WARM_A10_ORIGIN=ORIGIN,
        ESP32_MODAL_WARM_L40S_ORIGIN=GPU_ORIGINS["L40S"])
    return environment


def select_app(apps, name):
    if name not in TARGETS or not isinstance(apps, list):
        raise ControlError("Unexpected Modal app inventory; no action was taken.")
    matches = []
    for row in apps:
        if not isinstance(row, dict):
            raise ControlError("Invalid Modal app inventory; no action was taken.")
        if row.get("description") != name:
            continue
        if not isinstance(row.get("app_id"), str) or not APP_ID.fullmatch(row["app_id"]):
            raise ControlError("Invalid target app identity; no action was taken.")
        if row.get("state") == "stopped":
            continue
        if row.get("state") != "deployed":
            raise ControlError("A target app is changing state. Try again after it finishes.")
        matches.append(row)
    if len(matches) > 1:
        raise ControlError("Multiple active target apps were found; refusing an ambiguous action.")
    return matches[0] if matches else None


class Cloud:
    def __init__(self, directory):
        self.directory = directory
        self.environment = pinned_environment()
        # Set before Modal imports/profile initialization; these apply only to
        # this short-lived helper process, not the user's shell or saved login.
        for key in ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"):
            os.environ.pop(key, None)
        os.environ.update({key: self.environment[key] for key in
                           ("MODAL_PROFILE", "MODAL_ENVIRONMENT")})
        import modal
        self.modal = modal
        self._voice_function = None
        self._voice_app_id = None

    def cli(self, arguments, *, timeout=40, structured=False):
        result = subprocess.run([sys.executable, "-X", "utf8", "-m", "modal", *arguments],
            env=self.environment, cwd=ROOT, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout)
        if result.returncode:
            # Account/provider errors may contain sensitive context. Keep the
            # original output in a local, untracked operator log only.
            logs = self.directory / "command-logs"
            logs.mkdir(exist_ok=True)
            (logs / (uuid.uuid4().hex + ".log")).write_text(result.stdout + result.stderr, encoding="utf-8")
            raise ControlError("A Modal command failed. Details are in the local control command-logs folder.")
        if structured:
            try:
                return json.loads(result.stdout)
            except ValueError:
                raise ControlError("Modal returned an invalid status response.") from None
        return None

    def apps(self):
        return self.cli(["app", "list", "--env", ENVIRONMENT, "--json"], structured=True)

    def containers(self, app_id, *, timeout=40):
        if not APP_ID.fullmatch(app_id):
            raise ControlError("Invalid target app ID.")
        result = self.cli(["container", "list", "--app-id", app_id, "--env", ENVIRONMENT, "--json"],
                          structured=True, timeout=timeout)
        if not isinstance(result, list):
            raise ControlError("Modal returned an invalid container inventory.")
        return result

    def stop(self, app):
        # Identity came from the exact-name, pinned-profile app inventory. Stop
        # this immutable ID, never a broad name match.
        if app.get("description") not in TARGETS or not APP_ID.fullmatch(app.get("app_id", "")):
            raise ControlError("Invalid target app identity.")
        self.cli(["app", "stop", app["app_id"], "--env", ENVIRONMENT, "--yes"])

    def bridge_function(self, app):
        if app.get("description") != BRIDGE_APP or not APP_ID.fullmatch(app.get("app_id", "")):
            raise ControlError("Invalid voice app identity.")
        if self._voice_app_id != app["app_id"]:
            current = select_app(self.apps(), BRIDGE_APP)
            if current is None or current["app_id"] != app["app_id"]:
                raise ControlError("The voice deployment changed during this operation.")
            function = self.modal.Function.from_name(BRIDGE_APP, "bridge", environment_name=ENVIRONMENT)
            if function.get_web_url() != ORIGIN:
                raise ControlError("Unexpected voice endpoint; no autoscaler action was taken.")
            current = select_app(self.apps(), BRIDGE_APP)
            if current is None or current["app_id"] != app["app_id"]:
                raise ControlError("The voice deployment changed during this operation.")
            self._voice_function, self._voice_app_id = function, app["app_id"]
        return self._voice_function

    def autoscale(self, app, *, scaledown_window):
        expected = dict(min_containers=0, buffer_containers=0, max_containers=1,
                        scaledown_window=scaledown_window)
        settings = self.bridge_function(app).autoscaler.update(**expected)
        if any(getattr(settings, key, None) != value for key, value in expected.items()):
            raise ControlError("Modal did not confirm the requested voice autoscaler settings.")

    def bridge_stats(self, app):
        stats = self.bridge_function(app).get_current_stats()
        result = {key: getattr(stats, key, None) for key in
                  ("num_running_inputs", "backlog", "num_total_runners")}
        if any(type(value) is not int or value < 0 for value in result.values()):
            raise ControlError("Modal returned invalid voice workload counters.")
        return result

    def stop_container(self, app, container, *, timeout=40):
        verified_voice_containers(app, [container])
        self.cli(["container", "stop", container["container_id"], "--yes"], timeout=timeout)

    def deploy(self, name):
        scripts = {WARM_APP: "modal_voice_warm.py", BRIDGE_APP: "modal_voice_app.py"}
        if name not in scripts:
            raise ControlError("Deployment target is not allowed.")
        self.cli(["deploy", str(ROOT / "tools" / scripts[name]), "--env", ENVIRONMENT], timeout=600)

    def start_warm(self, minutes):
        return warm(self.modal, self.directory, "A10", minutes)


def retire_receipt(directory):
    source = directory / "state.json"
    if source.exists():
        # Archive even a malformed old record, but only after the entire warm
        # controller app is known stopped. Never reuse its cancelled call ID.
        source.replace(directory / ("retired-warm-" + uuid.uuid4().hex + ".json"))


def wait_stopped(cloud, stopped, *, names=TARGETS, clock=time.monotonic, sleep=time.sleep, timeout=60):
    if not names or any(name not in TARGETS for name in names):
        raise ControlError("Invalid shutdown verification target.")
    deadline = clock() + timeout
    while True:
        apps = cloud.apps()
        # The SDK names this state "stopping"; CLI JSON renders "stopping...".
        # Wait for it rather than misreporting a failed Close.
        stopping = [row for row in apps if isinstance(row, dict)
                    and row.get("description") in names and row.get("state") in {"stopping", "stopping..."}]
        if any(not isinstance(row.get("app_id"), str) or not APP_ID.fullmatch(row["app_id"]) for row in stopping):
            raise ControlError("Invalid stopping-app identity in Modal status.")
        settled = [row for row in apps if row not in stopping]
        active = [select_app(settled, name) for name in names]
        counts = {app_id: len(cloud.containers(app_id)) for app_id in stopped}
        if not stopping and not any(active) and not any(counts.values()):
            return
        if clock() >= deadline:
            raise ControlError("Modal has not yet confirmed all target containers stopped. Check Status.")
        sleep(min(2, deadline - clock()))


def verified_voice_containers(app, rows):
    """Only container IDs from the selected immutable A10 app may be stopped."""
    if (not isinstance(app, dict) or app.get("description") != BRIDGE_APP
            or not APP_ID.fullmatch(app.get("app_id", "")) or not isinstance(rows, list)):
        raise ControlError("Invalid voice container inventory.")
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or row.get("app_id") != app["app_id"]
                or row.get("app_name") != BRIDGE_APP
                or not isinstance(row.get("container_id"), str)
                or not CONTAINER_ID.fullmatch(row["container_id"])
                or row["container_id"] in seen):
            raise ControlError("Unexpected voice container identity; refusing to stop it.")
        seen.add(row["container_id"])
    return rows


def proxy_access(cloud, supplied=None):
    # Deliberately lazy: a missing/corrupt proxy credential must never prevent
    # Close from stopping the GPU app through the independent management login.
    if supplied is not None:
        return supplied
    from modal_voice_proxy_access import VoiceProxyAccess
    return VoiceProxyAccess(cloud.cli, origin=ORIGIN)


def verified_access_state(state):
    if (not isinstance(state, dict) or state.get("scoped") is not True
            or type(state.get("allowed")) is not bool):
        raise ControlError("The dedicated voice access credential could not be verified.")
    return state


def scoped_access_state(access):
    return verified_access_state(access.state())


class OperationTimings:
    """Content-free wall-clock phases for desktop management overhead."""
    def __init__(self, clock):
        self.clock = clock
        self.began = self.last = clock()
        self.values = {}

    def mark(self, name):
        current = self.clock()
        self.values[name] = round(current - self.last, 3)
        self.last = current

    def result(self):
        return {**self.values, "total": round(self.clock() - self.began, 3)}


def confirm_access_blocked(access, *, clock=time.monotonic, sleep=time.sleep,
                           timeout=20, max_attempts=3):
    """Allow short permission propagation; only a verified rejection is proof.

    Each probe independently checks scoped metadata and then the fixed edge
    endpoint. A probe already in progress retains its own bounded CLI/HTTP
    timeouts; no new probe starts after this deadline or the attempt limit.
    """
    began = clock()
    deadline = began + timeout
    attempts = 0
    blocked = False
    while attempts < max_attempts and clock() < deadline:
        attempts += 1
        try:
            blocked = access.verify_blocked() is True
        except Exception:
            blocked = False
        if blocked:
            break
        remaining = deadline - clock()
        if attempts == max_attempts or remaining <= 0:
            break
        sleep(min(2, remaining))
    return {"blocked": blocked, "attempts": attempts,
            "elapsed_seconds": round(clock() - began, 3)}


def drain_voice(cloud, app, *, clock=time.monotonic, sleep=time.sleep, timeout=30):
    """Preserve a deployment only after both management views agree twice."""
    deadline = clock() + timeout
    zero_checks = 0
    stopped_containers = set()
    while clock() < deadline:
        stats = cloud.bridge_stats(app)
        if (not isinstance(stats, dict) or set(stats) !=
                {"num_running_inputs", "backlog", "num_total_runners"}
                or any(type(value) is not int or value < 0 for value in stats.values())):
            raise ControlError("Modal returned invalid voice workload counters.")
        if clock() >= deadline:
            break
        rows = verified_voice_containers(app, cloud.containers(
            app["app_id"], timeout=max(.1, min(10, deadline - clock()))))
        if clock() >= deadline:
            break
        if not any(stats.values()) and not rows:
            zero_checks += 1
            if zero_checks == 2:
                return
        else:
            zero_checks = 0
            if stats["num_running_inputs"] or stats["backlog"]:
                # Container stop can reschedule an in-flight input. Continue
                # checking the queue and runners; never infer closure from a
                # successful stop command or an empty container list alone.
                for row in rows:
                    identity = row["container_id"]
                    if identity not in stopped_containers:
                        remaining = deadline - clock()
                        if remaining <= 0:
                            break
                        cloud.stop_container(app, row, timeout=max(.1, min(10, remaining)))
                        stopped_containers.add(identity)
        remaining = deadline - clock()
        if remaining >= 2:
            sleep(2)
        else:
            break
    raise ControlError("The voice workload did not drain within the shutdown window.")


def close_voice(cloud, directory, *, emit=print, clock=time.monotonic, sleep=time.sleep,
                access=None):
    timings = OperationTimings(clock)
    apps = cloud.apps()
    # Validate both selections before any mutation. Unrelated apps and L40S
    # are never selected. Historical stopped apps do not create ambiguity.
    selected = {name: select_app(apps, name) for name in TARGETS}
    timings.mark("app_inventory")
    controller_confirmed = False
    fallback_reason = None
    controller = selected[WARM_APP]
    stopped = [controller["app_id"]] if controller else []
    try:
        if controller:
            emit("Stopping cloud warming...")
            cloud.stop(controller)
        wait_stopped(cloud, stopped, names=(WARM_APP,), clock=clock, sleep=sleep)
        controller_confirmed = True
        retire_receipt(directory)
    except Exception:
        fallback_reason = "warm_controller_not_confirmed"
    timings.mark("controller_shutdown")

    blocked = False
    access_gate_failure = None
    access_checks = {}
    access_stage = "credential_load"
    try:
        gate = proxy_access(cloud, access)
        access_stage = "revoke_identity_or_permission"
        # revoke verifies scoped identity before mutation and returns a freshly
        # confirmed state. verify_blocked independently checks state again.
        revoked = gate.revoke()
        access_stage = "revoked_state_confirmation"
        if verified_access_state(revoked)["allowed"]:
            raise ControlError("The voice access gate did not confirm revoked permission.")
        access_stage = "edge_block_confirmation"
        access_checks["initial"] = confirm_access_blocked(gate, clock=clock, sleep=sleep)
        if not access_checks["initial"]["blocked"]:
            raise ControlError("The voice access gate did not confirm blocked requests.")
        blocked = True
    except Exception:
        access_gate_failure = access_stage
        fallback_reason = fallback_reason or "access_gate_not_confirmed"
    timings.mark("access_block")

    bridge = selected[BRIDGE_APP]
    preserved = False
    if controller_confirmed and blocked and bridge:
        try:
            cloud.autoscale(bridge, scaledown_window=2)
            emit("Releasing the GPU while preserving the voice startup snapshot...")
            drain_voice(cloud, bridge, clock=clock, sleep=sleep)
            # Confirm the gate stayed revoked after draining. This is another
            # rejected edge request, never an authenticated readiness probe.
            blocked = False
            access_checks["after_drain"] = confirm_access_blocked(gate, clock=clock, sleep=sleep)
            if not access_checks["after_drain"]["blocked"]:
                access_gate_failure = "edge_block_reconfirmation"
                raise ControlError("The voice access gate changed during shutdown.")
            blocked = True
            preserved = True
        except Exception:
            fallback_reason = fallback_reason or "voice_shutdown_not_confirmed"
    timings.mark("voice_drain")

    if not preserved:
        if fallback_reason:
            emit("Snapshot preservation could not be verified; using a full shutdown.")
        emit("Stopping the Modal A10 deployment to confirm the GPU is released...")
        if not controller_confirmed and controller:
            try:
                cloud.stop(controller)
                if controller["app_id"] not in stopped:
                    stopped.append(controller["app_id"])
            except Exception:
                pass  # Still stop A10 even if controller management fails.
        if bridge:
            cloud.stop(bridge)
            stopped.append(bridge["app_id"])
        wait_stopped(cloud, stopped, clock=clock, sleep=sleep)
        if not controller_confirmed:
            retire_receipt(directory)
        fallback_reason = fallback_reason or "voice_deployment_missing"
        timings.mark("fallback_shutdown")

    emit("CLOSED. GPU released; voice startup snapshot preserved." if preserved else
         "CLOSED. Modal A10 deployment and its warm controller are stopped.")
    return {"action": "close", "status": "closed", "stopped_app_ids": stopped,
            "target_containers": 0, "deployment_cache_preserved": preserved,
            "proxy_blocked": blocked, "fallback_reason": fallback_reason,
            "access_gate_failure": access_gate_failure, "access_checks": access_checks,
            "timings_seconds": timings.result(),
            "route_changed": False, "local_service_changed": False}


def proxy_credentials(path=ROOT / "private/modal/proxy-token.json"):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    result = []
    for name in ("Modal-Key", "Modal-Secret"):
        value = data.get(name) if isinstance(data, dict) else None
        if not isinstance(value, str) or not 1 <= len(value) <= 4096 or any(ord(c) <= 32 or ord(c) > 126 for c in value):
            raise ControlError("The private Modal proxy credential is missing or invalid.")
        result.append(value)
    return tuple(result)


def wait_ready(key, secret, *, fetch=fetch_health, clock=time.monotonic, sleep=time.sleep,
               timeout=300):
    began = clock()
    deadline = began + timeout
    first_request = True
    while clock() < deadline:
        # Modal can legitimately queue this first request throughout a cold
        # snapshot capture. Do not abandon it every 20 seconds and requeue.
        request_timeout = min(timeout if first_request else 20, deadline - clock())
        first_request = False
        try:
            if fetch(ORIGIN, key, secret, request_timeout) is True:
                return round(clock() - began, 3)
        except Exception:
            pass  # no raw HTTP errors or URLs with credentials in console output
        remaining = deadline - clock()
        if remaining > 0:
            sleep(min(3, remaining))
    raise ControlError("The voice did not become ready within five minutes. The bounded warm window still expires automatically; check Status or use Close.")


def open_voice(cloud, directory, minutes=15, *, emit=print, ready=wait_ready,
               credentials=proxy_credentials, access=None, clock=time.monotonic):
    timings = OperationTimings(clock)
    make_expiry(minutes)  # validate before deployment or any GPU request
    key, secret = credentials()  # fail before starting paid work if unavailable
    timings.mark("local_validation")
    apps = cloud.apps()
    selected = {name: select_app(apps, name) for name in TARGETS}
    timings.mark("app_inventory")
    gate = proxy_access(cloud, access)
    scoped_access_state(gate)  # Never enable an unverified/broad credential.
    timings.mark("access_identity")
    if selected[WARM_APP] is None:
        retire_receipt(directory)
    # Restore a stopped deployment from its existing source/image cache. Do not
    # redeploy healthy apps or reset their live conversations on repeated Open.
    restored_apps = []
    for name in (BRIDGE_APP, WARM_APP):
        if selected[name] is None:
            emit("Restoring the Modal A10 voice deployment..." if name == BRIDGE_APP else "Restoring the bounded cloud warm controller...")
            cloud.deploy(name)
            restored = select_app(cloud.apps(), name)
            if restored is None:
                raise ControlError("Modal did not confirm the restored deployment.")
            selected[name] = restored
            restored_apps.append(name)
    timings.mark("deployment_restore")
    # allow already verifies identity and confirms the resulting access state.
    if verified_access_state(gate.allow())["allowed"] is not True:
        raise ControlError("Modal did not confirm that voice access is enabled.")
    timings.mark("access_enable")
    cloud.autoscale(selected[BRIDGE_APP], scaledown_window=60)
    timings.mark("autoscaler")
    emit("Starting the bounded cloud warm window...")
    window = cloud.start_warm(minutes)
    timings.mark("warm_dispatch")
    emit("Loading the voice; waiting for readiness...")
    seconds = ready(key, secret)
    timings.mark("health_ready")
    emit("READY. Modal A10 voice is available; the warm window continues if this PC turns off.")
    expiry = datetime.fromtimestamp(window["expires_at_unix"]).astimezone().strftime("%I:%M %p %Z")
    remaining = max(0, (window["expires_at_unix"] - int(time.time())) // 60)
    emit(f"Warm window ends at {expiry} (about {remaining} minutes left). Opening again reuses this window.")
    return {"action": "open", "status": "ready", "gpu": "A10", "ready_wait_seconds": seconds,
            "function_call_id": window["function_call_id"], "expires_at_unix": window["expires_at_unix"],
            "warm_window_reused": window.get("reused", False),
            "restored_apps": restored_apps,
            "timings_seconds": timings.result(),
            "route_changed": False, "local_service_changed": False}


def on_demand_voice(cloud, directory, *, emit=print, access=None,
                    clock=time.monotonic, sleep=time.sleep):
    """Enable robot-triggered startup without issuing a GPU request.

    Only the exact CPU warm-controller app is stopped. Existing voice sessions
    keep running; the A10 container can scale down once they finish and idle.
    An enabled deployment is not a claim that the model is currently ready.
    """
    timings = OperationTimings(clock)
    apps = cloud.apps()
    selected = {name: select_app(apps, name) for name in TARGETS}
    timings.mark("app_inventory")
    gate = proxy_access(cloud, access)
    scoped_access_state(gate)  # Validate identity before any mutation/deploy.
    timings.mark("access_identity")

    controller = selected[WARM_APP]
    stopped = [controller["app_id"]] if controller else []
    if controller:
        emit("Stopping the bounded cloud warm controller...")
        cloud.stop(controller)
    wait_stopped(cloud, stopped, names=(WARM_APP,), clock=clock, sleep=sleep)
    retire_receipt(directory)
    timings.mark("controller_shutdown")

    bridge = selected[BRIDGE_APP]
    restored_apps = []
    if bridge is None:
        emit("Restoring the Modal A10 voice deployment...")
        cloud.deploy(BRIDGE_APP)
        bridge = select_app(cloud.apps(), BRIDGE_APP)
        if bridge is None:
            raise ControlError("Modal did not confirm the restored voice deployment.")
        restored_apps.append(BRIDGE_APP)
    timings.mark("deployment_restore")

    # Confirm zero minimum/buffer containers before restoring blocked access.
    # This changes scheduling only: no health, synthesis or warm job is sent.
    cloud.autoscale(bridge, scaledown_window=60)
    timings.mark("autoscaler")
    if verified_access_state(gate.allow())["allowed"] is not True:
        raise ControlError("Modal did not confirm that voice access is enabled.")
    timings.mark("access_enable")
    emit("ON DEMAND. The robot can start the cloud voice through its Wi-Fi connection.")
    emit("No warm window or GPU request was started. Idle GPU containers can shut down automatically.")
    emit("This mode continues with the PC off. Use Close to block robot access.")
    return {"action": "ondemand", "status": "on_demand", "gpu": "A10",
            "gpu_wake_requested": False, "warm_window_started": False,
            "proxy_allowed": True, "stopped_app_ids": stopped,
            "restored_apps": restored_apps, "timings_seconds": timings.result(),
            "route_changed": False, "local_service_changed": False}


def warm_window_status(cloud, emit):
    """Inspect this PC's current A10 receipt without starting a warm job."""
    try:
        record = read_state(cloud.directory)
    except (ControlError, OSError, ValueError, TypeError, RecursionError):
        emit("This PC's warm window record could not be verified.")
        return None
    if not record or record["gpu"] != "A10":
        return None
    now = time.time()
    end = record["expires_at_unix"]
    if not record["created_at_unix"] <= now < end:
        return None
    state = inspect_call(cloud.modal, record)["state"]
    expiry = datetime.fromtimestamp(end).astimezone().strftime("%I:%M %p %Z")
    if state == "pending_or_running":
        emit(f"This PC's warm window is pending or running. It ends at {expiry}.")
    elif state == "finished":
        emit("This PC's warm window has finished.")
    else:
        emit(f"This PC's warm window is uncertain. Its scheduled end is {expiry}.")
    return {"state": state, "expires_at_unix": end}


def status_voice(cloud, *, emit=print, access=None):
    apps = cloud.apps()
    result = {"action": "status", "gpu_wake_requested": False, "apps": {}}
    for name in TARGETS:
        app = select_app(apps, name)
        count = len(cloud.containers(app["app_id"])) if app else 0
        result["apps"][name] = {"deployed": app is not None, "containers": count}
    try:
        state = scoped_access_state(proxy_access(cloud, access))
    except Exception:
        state = {"scoped": False, "allowed": None}
    result["proxy_access"] = state
    voice = result["apps"][BRIDGE_APP]
    preserved = voice["deployed"] and voice["containers"] == 0 and state["allowed"] is False
    result["deployment_cache_preserved"] = preserved
    result["status"] = "closed" if preserved or not voice["deployed"] else "deployed"
    if preserved:
        emit("Modal A10 is CLOSED. No GPU is allocated. The deployment is preserved.")
    elif not voice["deployed"]:
        emit("Modal A10 is CLOSED. The deployment is stopped.")
    else:
        emit(f"Modal A10 is deployed with {voice['containers']} allocated container(s).")
    if state["allowed"] is None:
        emit("Voice access is unverified. Check the dedicated proxy credential.")
    elif state["allowed"] is False:
        emit("Voice access is blocked.")
    elif voice["deployed"] and not voice["containers"]:
        emit("Voice access is enabled. An idle GPU can shut down normally. The robot can wake it on demand.")
    else:
        emit("Voice access is enabled.")
    if not voice["deployed"] or state["allowed"] is False:
        emit("Choose Enable On Demand or Open Now to restore voice service.")
    warm_state = result["apps"][WARM_APP]
    emit("The warm controller is " + (f"deployed with {warm_state['containers']} allocated container(s)." if warm_state["deployed"] else "stopped."))
    result["warm_window"] = warm_window_status(cloud, emit) if warm_state["deployed"] else None
    emit("Status did not wake a GPU. A deployed app alone does not mean its voice model is ready.")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("open", "ondemand", "close", "status"))
    parser.add_argument("--minutes", type=int, choices=(15, 30), default=15)
    parser.add_argument("--gpu", choices=("A10",), default="A10")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        directory = runtime_directory()
        with control_lock(directory):
            cloud = Cloud(directory)
            emit = (lambda _: None) if args.json else lambda text: print(text, flush=True)
            if args.action == "open":
                result = open_voice(cloud, directory, args.minutes, emit=emit)
            elif args.action == "ondemand":
                result = on_demand_voice(cloud, directory, emit=emit)
            elif args.action == "close":
                result = close_voice(cloud, directory, emit=emit)
            else:
                result = status_voice(cloud, emit=emit)
        if args.json:
            print(json.dumps(result), flush=True)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ControlError) else type(exc).__name__
        parser.exit(1, "Modal voice control: " + reason + "\n")


if __name__ == "__main__":
    main()
