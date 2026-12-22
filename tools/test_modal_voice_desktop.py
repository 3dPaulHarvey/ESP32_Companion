"""Desktop lifecycle safety checks with fake cloud operations, no GPU/API calls."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from modal_voice_control import GPU_ORIGINS, ROOT, WARM_FUNCTION
from modal_voice_desktop import (BRIDGE_APP, Cloud, ControlError, ORIGIN, WARM_APP,
    close_voice, confirm_access_blocked, on_demand_voice, open_voice, pinned_environment, select_app, status_voice,
    verified_voice_containers, wait_ready, wait_stopped)


def app(name, suffix, state="deployed"):
    return {"description": name, "app_id": "ap-" + suffix * 20, "state": state}


class FakeCloud:
    def __init__(self, apps):
        self.inventory = apps
        self.events = []
        self.rows = []
        self.stats = [dict(num_running_inputs=0, backlog=0, num_total_runners=0)]
        self.warm_count = 0
    def apps(self):
        return self.inventory
    def containers(self, app_id, *, timeout=40):
        self.events.append(("containers", app_id))
        active = next((row for row in self.inventory if row["app_id"] == app_id
                       and row["description"] == BRIDGE_APP and row["state"] == "deployed"), None)
        return list(self.rows) if active else []
    def stop(self, record):
        self.events.append(("stop", record["description"]))
        record["state"] = "stopped"
    def deploy(self, name):
        self.events.append(("deploy", name))
        self.inventory.append(app(name, "W" if name == WARM_APP else "A"))
    def start_warm(self, minutes):
        self.events.append(("warm", minutes))
        self.warm_count += 1
        return {"function_call_id": "fc-0123456789ABCDEFGHIJKLMNOP", "expires_at_unix": 9999999999,
                "reused": self.warm_count > 1}
    def autoscale(self, app, *, scaledown_window):
        self.events.append(("autoscale", app["description"], scaledown_window))
    def bridge_stats(self, app):
        self.events.append(("stats", app["description"]))
        return self.stats.pop(0) if len(self.stats) > 1 else self.stats[0]
    def stop_container(self, app, row, *, timeout=40):
        verified_voice_containers(app, [row])
        self.events.append(("stop_container", row["container_id"]))
        self.rows.remove(row)
        self.stats = [dict(num_running_inputs=0, backlog=0, num_total_runners=0)]


class FakeAccess:
    def __init__(self, cloud, *, allowed=True, scoped=True, blocked=True):
        self.events = cloud.events
        self.allowed, self.scoped = allowed, scoped
        self.blocked = [blocked]
    def state(self):
        self.events.append(("proxy_state",))
        return {"scoped": self.scoped, "allowed": self.allowed}
    def allow(self):
        self.events.append(("proxy_allow",))
        if self.state()["scoped"] is not True:
            raise ControlError("unverified credential")
        self.allowed = True
        return self.state()
    def revoke(self):
        self.events.append(("proxy_revoke",))
        if self.state()["scoped"] is not True:
            raise ControlError("unverified credential")
        self.allowed = False
        return self.state()
    def verify_blocked(self):
        self.events.append(("proxy_verify_blocked",))
        return self.blocked.pop(0) if len(self.blocked) > 1 else self.blocked[0]


class Timer:
    def __init__(self):
        self.now = 0.0
    def clock(self):
        return self.now
    def sleep(self, seconds):
        self.now += seconds


class StatusTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        self.cloud.directory = Path(directory.name)
        self.cloud.modal = Mock()
        self.path = self.cloud.directory / "state.json"
        self.record = dict(schema_version=1, workspace=str(ROOT), app=WARM_APP,
            function=WARM_FUNCTION, gpu="A10", origin=ORIGIN, created_at_unix=1800000000,
            expires_at_unix=1800000900, status="submitted", function_call_id="fc-" + "A" * 20)

    def status(self, record=None, **access):
        if record is not None:
            self.path.write_text(json.dumps(record))
        messages = []
        with patch("modal_voice_desktop.time.time", return_value=1800000100):
            result = status_voice(self.cloud, emit=messages.append, access=FakeAccess(self.cloud, **access))
        self.assertFalse(result["gpu_wake_requested"])
        self.assertTrue(all(e[0] in ("containers", "proxy_state") for e in self.cloud.events))
        if record is not None:
            self.assertEqual(self.path.read_text(), json.dumps(record))
        return result["warm_window"], " ".join(messages)

    def test_idle_access_and_blocked_or_unverified_guidance(self):
        window, text = self.status()
        self.assertIsNone(window)
        self.assertIn("robot can wake it on demand", text)
        self.cloud.rows = [{}]
        self.assertIn("Enable On Demand or Open Now", self.status(allowed=False)[1])
        self.assertIn("unverified", self.status(scoped=False)[1])
        self.cloud.inventory.clear()
        self.assertIn("Enable On Demand or Open Now", self.status()[1])
        self.assertEqual(self.cloud.modal.mock_calls, [])

    def test_status_inspects_a10_window_without_waking_it(self):
        poll = self.cloud.modal.FunctionCall.from_id.return_value.get
        poll.side_effect = TimeoutError()
        window, text = self.status(self.record)
        self.assertEqual(window, dict(state="pending_or_running", expires_at_unix=1800000900))
        self.assertIn("pending or running. It ends at", text)
        poll.assert_called_once_with(timeout=0)
        poll.side_effect = RuntimeError("private failure")
        window, text = self.status(self.record)
        self.assertEqual(window["state"], "unavailable")
        self.assertIn("uncertain", text)
        self.assertNotIn("private failure", text)
        poll.side_effect = None
        poll.return_value = dict(gpu="A10", status="stopped_after_failures", expires_at_unix=1800000900)
        self.assertIn("has finished", self.status(self.record)[1])

    def test_unconfirmed_submission_shows_scheduled_end_without_polling(self):
        window, text = self.status(dict(self.record, status="submission_uncertain", function_call_id=None))
        self.assertEqual(window["state"], "submission_uncertain")
        self.assertIn("uncertain. Its scheduled end", text)
        self.assertEqual(self.cloud.modal.mock_calls, [])

    def test_no_poll_or_expiry_for_stale_foreign_or_invalid_receipts(self):
        for record in (dict(self.record, created_at_unix=100, expires_at_unix=1000),
                       dict(self.record, gpu="L40S", origin=GPU_ORIGINS["L40S"]),
                       dict(self.record, workspace="other"), dict(self.record, gpu=[])):
            window, text = self.status(record)
            self.assertIsNone(window)
            self.assertNotIn("ends at", text)
            self.assertNotIn("scheduled end", text)
        self.cloud.inventory.pop()
        self.assertIsNone(self.status(self.record)[0])
        self.assertEqual(self.cloud.modal.mock_calls, [])


class OnDemandTests(unittest.TestCase):
    def test_stops_only_warm_controller_and_preserves_live_voice_without_gpu_probe(self):
        bridge, controller, l40s = app(BRIDGE_APP, "A"), app(WARM_APP, "W"), app("esp32-voice-bridge-l40s", "L")
        cloud = FakeCloud([bridge, controller, l40s])
        voice_container = {"container_id": "ta-" + "C" * 20, "app_id": bridge["app_id"], "app_name": BRIDGE_APP}
        cloud.rows = [voice_container]
        cloud.stats = [dict(num_running_inputs=3, backlog=0, num_total_runners=1)]
        cloud.start_warm = Mock(side_effect=AssertionError("must not start warm work"))
        messages = []
        with tempfile.TemporaryDirectory() as path, patch("modal_voice_desktop.fetch_health") as health:
            directory = Path(path)
            (directory / "state.json").write_text("old warm receipt")
            result = on_demand_voice(cloud, directory, emit=messages.append, access=FakeAccess(cloud, allowed=False))
            self.assertFalse((directory / "state.json").exists())
            self.assertEqual(len(list(directory.glob("retired-warm-*.json"))), 1)
        health.assert_not_called()
        cloud.start_warm.assert_not_called()
        self.assertEqual([e for e in cloud.events if e[0] == "stop"], [("stop", WARM_APP)])
        self.assertEqual(bridge["state"], "deployed")
        self.assertEqual(l40s["state"], "deployed")
        self.assertEqual(cloud.rows, [voice_container])
        self.assertFalse(any(e[0] in {"stats", "stop_container", "deploy"} for e in cloud.events))
        self.assertLess(cloud.events.index(("autoscale", BRIDGE_APP, 60)), cloud.events.index(("proxy_allow",)))
        self.assertEqual(result["status"], "on_demand")
        self.assertFalse(result["gpu_wake_requested"])
        self.assertFalse(result["warm_window_started"])
        self.assertFalse(result["route_changed"])
        self.assertFalse(result["local_service_changed"])
        self.assertTrue(result["proxy_allowed"])
        self.assertTrue(messages[0].startswith("Stopping"))
        self.assertTrue(any(message.startswith("ON DEMAND.") for message in messages))

    def test_missing_bridge_restores_only_voice_and_never_deploys_controller(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A", "stopped"), app(WARM_APP, "W", "stopped")])
        with tempfile.TemporaryDirectory() as path:
            result = on_demand_voice(cloud, Path(path), emit=lambda _: None, access=FakeAccess(cloud, allowed=False))
        self.assertEqual([e for e in cloud.events if e[0] == "deploy"], [("deploy", BRIDGE_APP)])
        self.assertFalse(any(e[0] in {"stop", "warm", "stop_container"} for e in cloud.events))
        self.assertEqual(result["restored_apps"], [BRIDGE_APP])
        self.assertEqual(result["stopped_app_ids"], [])

    def test_invalid_access_identity_prevents_any_mutation(self):
        cloud = FakeCloud([app(WARM_APP, "W")])
        with tempfile.TemporaryDirectory() as path, self.assertRaises(ControlError):
            on_demand_voice(cloud, Path(path), emit=lambda _: None, access=FakeAccess(cloud, scoped=False))
        self.assertEqual(cloud.events, [("proxy_state",)])

    def test_ambiguous_voice_inventory_cannot_stop_controller(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(BRIDGE_APP, "B"), app(WARM_APP, "W")])
        with tempfile.TemporaryDirectory() as path, self.assertRaises(ControlError):
            on_demand_voice(cloud, Path(path), emit=lambda _: None, access=FakeAccess(cloud))
        self.assertEqual(cloud.events, [])

    def test_failed_controller_stop_preserves_receipt_and_never_enables_new_access(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        gate = FakeAccess(cloud, allowed=False)
        cloud.stop = Mock(side_effect=ControlError("stop failed"))
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            (directory / "state.json").write_text("retain for inspection")
            with self.assertRaises(ControlError):
                on_demand_voice(cloud, directory, emit=lambda _: None, access=gate)
            self.assertTrue((directory / "state.json").exists())
        cloud.stop.assert_called_once()
        self.assertEqual(cloud.stop.call_args.args[0]["description"], WARM_APP)
        self.assertFalse(gate.allowed)
        self.assertFalse(any(e[0] in {"autoscale", "deploy", "proxy_allow", "stop_container"} for e in cloud.events))

    def test_unconfirmed_controller_shutdown_stops_before_autoscaler_or_access(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        cloud.stop = Mock()  # Management accepted the call, but app stays live.
        timer = Timer()
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            (directory / "state.json").write_text("retain until shutdown proven")
            with self.assertRaises(ControlError):
                on_demand_voice(cloud, directory, emit=lambda _: None, access=FakeAccess(cloud, allowed=False),
                                clock=timer.clock, sleep=timer.sleep)
            self.assertTrue((directory / "state.json").exists())
        self.assertEqual(timer.now, 60)
        self.assertFalse(any(e[0] in {"autoscale", "proxy_allow", "deploy", "stop_container"} for e in cloud.events))

    def test_unconfirmed_zero_minimum_prevents_enabling_access(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A")])
        cloud.autoscale = Mock(side_effect=ControlError("settings not confirmed"))
        gate = FakeAccess(cloud, allowed=False)
        with tempfile.TemporaryDirectory() as path, self.assertRaises(ControlError):
            on_demand_voice(cloud, Path(path), emit=lambda _: None, access=gate)
        cloud.autoscale.assert_called_once_with(cloud.inventory[0], scaledown_window=60)
        self.assertFalse(gate.allowed)
        self.assertNotIn(("proxy_allow",), cloud.events)
        self.assertFalse(any(e[0] in {"stop", "warm", "stop_container"} for e in cloud.events))

    def test_unverified_access_result_never_reports_enabled_mode(self):
        for result in (None, {"scoped": False, "allowed": True}, {"scoped": True, "allowed": False}):
            cloud = FakeCloud([app(BRIDGE_APP, "A")])
            gate = FakeAccess(cloud, allowed=False)
            gate.allow = Mock(return_value=result)
            messages = []
            with self.subTest(result=result), tempfile.TemporaryDirectory() as path, self.assertRaises(ControlError):
                on_demand_voice(cloud, Path(path), emit=messages.append, access=gate)
            self.assertFalse(any(message.startswith("ON DEMAND") for message in messages))
            self.assertFalse(any(e[0] in {"stop", "warm", "stop_container"} for e in cloud.events))

    def test_repeated_on_demand_reuses_deployment_without_warm_or_voice_stop(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        gate = FakeAccess(cloud)
        with tempfile.TemporaryDirectory() as path:
            first = on_demand_voice(cloud, Path(path), emit=lambda _: None, access=gate)
            second = on_demand_voice(cloud, Path(path), emit=lambda _: None, access=gate)
        self.assertEqual(first["restored_apps"], [])
        self.assertEqual(second["restored_apps"], [])
        self.assertEqual(second["stopped_app_ids"], [])
        self.assertEqual([e for e in cloud.events if e[0] == "stop"], [("stop", WARM_APP)])
        self.assertFalse(any(e[0] in {"deploy", "warm", "stop_container"} for e in cloud.events))


class DesktopTests(unittest.TestCase):
    def test_select_exact_unique_deployment_ignores_stopped_history_and_other_apps(self):
        active = app(BRIDGE_APP, "A")
        rows = [app(BRIDGE_APP, "B", "stopped"), app(BRIDGE_APP + "-other", "C"), active]
        self.assertIs(select_app(rows, BRIDGE_APP), active)
        with self.assertRaises(ControlError):
            select_app(rows + [app(BRIDGE_APP, "D")], BRIDGE_APP)
        with self.assertRaises(ControlError):
            select_app([app(BRIDGE_APP, "A", "ephemeral")], BRIDGE_APP)

    def test_close_preserves_deployment_after_blocking_and_two_zero_checks(self):
        l40s = app("esp32-voice-bridge-l40s", "L")
        cloud = FakeCloud([app(BRIDGE_APP, "A"), l40s, app(WARM_APP, "W")])
        timer = Timer()
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            (directory / "state.json").write_text("malformed receipt")
            result = close_voice(cloud, directory, emit=lambda _: None, access=FakeAccess(cloud),
                                 clock=timer.clock, sleep=timer.sleep)
            self.assertFalse((directory / "state.json").exists())
            self.assertEqual(len(list(directory.glob("retired-warm-*.json"))), 1)
        self.assertEqual([e for e in cloud.events if e[0] == "stop"], [("stop", WARM_APP)])
        self.assertLess(cloud.events.index(("stop", WARM_APP)), cloud.events.index(("proxy_revoke",)))
        self.assertEqual(cloud.events.count(("stats", BRIDGE_APP)), 2)
        self.assertEqual(cloud.events.count(("proxy_verify_blocked",)), 2)
        self.assertEqual(timer.now, 2)
        self.assertTrue(result["deployment_cache_preserved"])
        self.assertTrue(result["proxy_blocked"])
        self.assertEqual(result["timings_seconds"]["voice_drain"], 2)
        self.assertEqual(result["timings_seconds"]["total"], 2)
        self.assertEqual(l40s["state"], "deployed")
        self.assertEqual(result["target_containers"], 0)

    def test_ambiguous_bridge_fails_before_stopping_controller(self):
        cloud = FakeCloud([app(WARM_APP, "W"), app(BRIDGE_APP, "A"), app(BRIDGE_APP, "B")])
        with tempfile.TemporaryDirectory() as path, self.assertRaises(ControlError):
            close_voice(cloud, Path(path), emit=lambda _: None)
        self.assertEqual(cloud.events, [])

    def test_close_verification_waits_for_stopping_state_and_zero_containers(self):
        target = app(BRIDGE_APP, "A", "stopping...")
        cloud = FakeCloud([target])
        timer = [0.0]
        def sleep(seconds):
            timer[0] += seconds
            target["state"] = "stopped"
        wait_stopped(cloud, [target["app_id"]], clock=lambda: timer[0], sleep=sleep, timeout=6)
        self.assertEqual(timer[0], 2)

    def test_open_reuses_deployments_and_requires_confirmed_health(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        messages = []
        gate = FakeAccess(cloud, allowed=False)
        with tempfile.TemporaryDirectory() as path:
            result = open_voice(cloud, Path(path), emit=messages.append,
                credentials=lambda: ("key", "secret"), ready=lambda *_: 1.2, access=gate)
            second = open_voice(cloud, Path(path), emit=messages.append,
                credentials=lambda: ("key", "secret"), ready=lambda *_: 0, access=gate)
        self.assertFalse(any(e[0] == "deploy" for e in cloud.events))
        self.assertTrue(second["warm_window_reused"])
        self.assertTrue(gate.allowed)
        self.assertLess(cloud.events.index(("proxy_allow",)), cloud.events.index(("warm", 15)))
        self.assertEqual(cloud.events.count(("autoscale", BRIDGE_APP, 60)), 2)
        self.assertEqual(result["status"], "ready")
        self.assertFalse(result["route_changed"])
        self.assertIn("Warm window ends at", messages[-1])
        self.assertIn("Opening again reuses this window", messages[-1])

    def test_open_redeploys_only_stopped_apps_and_retires_cancelled_receipt(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W", "stopped")])
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            (directory / "state.json").write_text("stale")
            open_voice(cloud, directory, emit=lambda _: None, credentials=lambda: ("key", "secret"),
                       ready=lambda *_: 0, access=FakeAccess(cloud))
            self.assertFalse((directory / "state.json").exists())
        self.assertEqual([e for e in cloud.events if e[0] == "deploy"], [("deploy", WARM_APP)])
        self.assertIn(("warm", 15), cloud.events)

    def test_status_of_stopped_apps_does_not_deploy_or_warm(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A", "stopped"), app(WARM_APP, "W", "stopped")])
        with patch("modal_voice_desktop.proxy_access", side_effect=FileNotFoundError):
            result = status_voice(cloud, emit=lambda _: None)
        self.assertFalse(result["gpu_wake_requested"])
        self.assertEqual(cloud.events, [])

    def test_gate_failure_or_wrong_scope_hard_stops_a10(self):
        for scoped, blocked in ((False, True), (True, False)):
            with self.subTest(scoped=scoped, blocked=blocked), tempfile.TemporaryDirectory() as path:
                cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
                gate = FakeAccess(cloud, scoped=scoped, blocked=blocked)
                timer = Timer()
                result = close_voice(cloud, Path(path), emit=lambda _: None, access=gate,
                                     clock=timer.clock, sleep=timer.sleep)
                self.assertFalse(result["deployment_cache_preserved"])
                self.assertEqual(result["fallback_reason"], "access_gate_not_confirmed")
                self.assertEqual(result["access_gate_failure"],
                    "edge_block_confirmation" if scoped else "revoke_identity_or_permission")
                self.assertEqual([e for e in cloud.events if e[0] == "stop"],
                                 [("stop", WARM_APP), ("stop", BRIDGE_APP)])
                self.assertFalse(any(e[0] == "autoscale" for e in cloud.events))

    def test_missing_proxy_file_cannot_prevent_hard_close(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        with tempfile.TemporaryDirectory() as path, patch("modal_voice_desktop.proxy_access", side_effect=FileNotFoundError):
            result = close_voice(cloud, Path(path), emit=lambda _: None)
        self.assertEqual(result["status"], "closed")
        self.assertFalse(result["deployment_cache_preserved"])
        self.assertEqual(result["access_gate_failure"], "credential_load")
        self.assertIn(("stop", BRIDGE_APP), cloud.events)

    def test_revoke_error_cannot_prevent_hard_close(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        gate = FakeAccess(cloud)
        gate.revoke = Mock(side_effect=ControlError("simulated failure"))
        with tempfile.TemporaryDirectory() as path:
            result = close_voice(cloud, Path(path), emit=lambda _: None, access=gate)
        self.assertEqual(result["status"], "closed")
        self.assertEqual(result["access_gate_failure"], "revoke_identity_or_permission")
        self.assertIn(("stop", BRIDGE_APP), cloud.events)

    def test_nonempty_queue_with_zero_containers_times_out_to_hard_stop(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        cloud.stats[0]["backlog"] = 1
        timer = Timer()
        with tempfile.TemporaryDirectory() as path:
            result = close_voice(cloud, Path(path), emit=lambda _: None, access=FakeAccess(cloud),
                                 clock=timer.clock, sleep=timer.sleep)
        self.assertEqual(timer.now, 30)
        self.assertFalse(result["deployment_cache_preserved"])
        self.assertIn(("stop", BRIDGE_APP), cloud.events)
        self.assertTrue(result["proxy_blocked"])

    def test_active_voice_stops_verified_container_then_rechecks_queue(self):
        bridge = app(BRIDGE_APP, "A")
        cloud = FakeCloud([bridge, app(WARM_APP, "W")])
        row = {"container_id": "ta-" + "C" * 20, "app_id": bridge["app_id"], "app_name": BRIDGE_APP}
        cloud.rows = [row]
        cloud.stats = [dict(num_running_inputs=1, backlog=0, num_total_runners=1)]
        timer = Timer()
        with tempfile.TemporaryDirectory() as path:
            result = close_voice(cloud, Path(path), emit=lambda _: None, access=FakeAccess(cloud),
                                 clock=timer.clock, sleep=timer.sleep)
        self.assertIn(("stop_container", row["container_id"]), cloud.events)
        self.assertNotIn(("stop", BRIDGE_APP), cloud.events)
        self.assertEqual(cloud.events.count(("stats", BRIDGE_APP)), 3)
        self.assertEqual(timer.now, 4)
        self.assertTrue(result["deployment_cache_preserved"])

    def test_invalid_container_batch_never_stops_an_unverified_container(self):
        bridge = app(BRIDGE_APP, "A")
        cloud = FakeCloud([bridge, app(WARM_APP, "W")])
        valid = {"container_id": "ta-" + "C" * 20, "app_id": bridge["app_id"], "app_name": BRIDGE_APP}
        cloud.rows = [valid, {**valid, "container_id": "ta-" + "L" * 20, "app_name": "esp32-voice-bridge-l40s"}]
        cloud.stats = [dict(num_running_inputs=1, backlog=0, num_total_runners=2)]
        with tempfile.TemporaryDirectory() as path:
            result = close_voice(cloud, Path(path), emit=lambda _: None, access=FakeAccess(cloud))
        self.assertFalse(any(e[0] == "stop_container" for e in cloud.events))
        self.assertIn(("stop", BRIDGE_APP), cloud.events)
        self.assertFalse(result["deployment_cache_preserved"])

    def test_zero_checks_must_be_consecutive(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        zero = dict(num_running_inputs=0, backlog=0, num_total_runners=0)
        cloud.stats = [zero, {**zero, "backlog": 1}, zero, zero]
        timer = Timer()
        with tempfile.TemporaryDirectory() as path:
            result = close_voice(cloud, Path(path), emit=lambda _: None, access=FakeAccess(cloud),
                                 clock=timer.clock, sleep=timer.sleep)
        self.assertTrue(result["deployment_cache_preserved"])
        self.assertEqual(timer.now, 6)
        self.assertEqual(cloud.events.count(("stats", BRIDGE_APP)), 4)

    def test_invalid_stats_cannot_be_mistaken_for_zero(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        cloud.stats[0]["num_running_inputs"] = None
        with tempfile.TemporaryDirectory() as path:
            result = close_voice(cloud, Path(path), emit=lambda _: None, access=FakeAccess(cloud))
        self.assertFalse(result["deployment_cache_preserved"])
        self.assertIn(("stop", BRIDGE_APP), cloud.events)

    def test_gate_change_after_drain_still_hard_stops(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        gate = FakeAccess(cloud)
        gate.blocked = [True, False]
        timer = Timer()
        with tempfile.TemporaryDirectory() as path:
            result = close_voice(cloud, Path(path), emit=lambda _: None, access=gate,
                                 clock=timer.clock, sleep=timer.sleep)
        self.assertFalse(result["deployment_cache_preserved"])
        self.assertFalse(result["proxy_blocked"])
        self.assertEqual(result["access_gate_failure"], "edge_block_reconfirmation")
        self.assertIn(("stop", BRIDGE_APP), cloud.events)

    def test_open_rejects_wrong_scope_before_deployment_or_warming(self):
        cloud = FakeCloud([])
        with tempfile.TemporaryDirectory() as path, self.assertRaises(ControlError):
            open_voice(cloud, Path(path), emit=lambda _: None, access=FakeAccess(cloud, scoped=False),
                       credentials=lambda: ("key", "secret"), ready=lambda *_: 0)
        self.assertEqual(cloud.events, [("proxy_state",)])

    def test_status_preserved_closed_reads_no_health_or_warming(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W", "stopped")])
        result = status_voice(cloud, emit=lambda _: None, access=FakeAccess(cloud, allowed=False))
        self.assertEqual(result["status"], "closed")
        self.assertTrue(result["deployment_cache_preserved"])
        self.assertFalse(result["gpu_wake_requested"])
        self.assertTrue(all(e[0] in ("containers", "proxy_state") for e in cloud.events))

    def test_status_unknown_gate_never_calls_deployed_app_closed(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A")])
        with patch("modal_voice_desktop.proxy_access", side_effect=FileNotFoundError):
            result = status_voice(cloud, emit=lambda _: None)
        self.assertEqual(result["status"], "deployed")
        self.assertIsNone(result["proxy_access"]["allowed"])
        self.assertFalse(result["deployment_cache_preserved"])

    def test_pinned_environment_preserves_fast_start_and_ignores_process_tokens(self):
        with patch.dict("os.environ", MODAL_TOKEN_ID="other", MODAL_TOKEN_SECRET="other", ESP32_MODAL_FAST_START="0"):
            environment = pinned_environment()
        self.assertEqual(environment["ESP32_MODAL_FAST_START"], "1")
        self.assertNotIn("MODAL_TOKEN_ID", environment)
        self.assertNotIn("MODAL_TOKEN_SECRET", environment)

    def test_cloud_container_stop_checks_exact_app_and_container(self):
        cloud = object.__new__(Cloud)
        cloud.cli = Mock()
        bridge = app(BRIDGE_APP, "A")
        row = {"container_id": "ta-" + "C" * 20, "app_id": bridge["app_id"], "app_name": BRIDGE_APP}
        cloud.stop_container(bridge, row, timeout=3)
        cloud.cli.assert_called_once_with(["container", "stop", row["container_id"], "--yes"], timeout=3)
        row["app_id"] = app(BRIDGE_APP, "B")["app_id"]
        with self.assertRaises(ControlError):
            cloud.stop_container(bridge, row)
        self.assertEqual(cloud.cli.call_count, 1)

    def test_autoscaler_requires_confirmation_of_every_bounded_setting(self):
        cloud = object.__new__(Cloud)
        function = SimpleNamespace(autoscaler=Mock())
        cloud.bridge_function = Mock(return_value=function)
        function.autoscaler.update.return_value = SimpleNamespace(
            min_containers=0, buffer_containers=0, max_containers=1, scaledown_window=2)
        cloud.autoscale(app(BRIDGE_APP, "A"), scaledown_window=2)
        function.autoscaler.update.assert_called_once_with(
            min_containers=0, buffer_containers=0, max_containers=1, scaledown_window=2)
        function.autoscaler.update.return_value.min_containers = 1
        with self.assertRaises(ControlError):
            cloud.autoscale(app(BRIDGE_APP, "A"), scaledown_window=2)

    def test_close_uses_verified_mutation_result_without_duplicate_metadata_reads(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        gate = Mock()
        gate.revoke.return_value = {"scoped": True, "allowed": False}
        gate.verify_blocked.return_value = True
        timer = Timer()
        with tempfile.TemporaryDirectory() as path:
            result = close_voice(cloud, Path(path), emit=lambda _: None, access=gate,
                                 clock=timer.clock, sleep=timer.sleep)
        self.assertTrue(result["deployment_cache_preserved"])
        gate.state.assert_not_called()
        gate.revoke.assert_called_once_with()
        self.assertEqual(gate.verify_blocked.call_count, 2)
        self.assertEqual(cloud.events.count(("stats", BRIDGE_APP)), 2)

    def test_close_rejects_unverified_revoke_result_and_hard_stops(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        gate = Mock()
        gate.revoke.return_value = {"scoped": False, "allowed": False}
        with tempfile.TemporaryDirectory() as path:
            result = close_voice(cloud, Path(path), emit=lambda _: None, access=gate)
        self.assertFalse(result["deployment_cache_preserved"])
        self.assertIn(("stop", BRIDGE_APP), cloud.events)
        gate.verify_blocked.assert_not_called()

    def test_open_keeps_identity_check_before_deployment_and_uses_allow_result(self):
        cloud = FakeCloud([])
        timer = Timer()
        gate = Mock()
        def state():
            self.assertFalse(any(event[0] == "deploy" for event in cloud.events))
            timer.sleep(2)
            return {"scoped": True, "allowed": False}
        gate.state.side_effect = state
        def allow():
            timer.sleep(3)
            return {"scoped": True, "allowed": True}
        gate.allow.side_effect = allow
        def ready(*_):
            timer.sleep(5)
            return 5
        with tempfile.TemporaryDirectory() as path:
            result = open_voice(cloud, Path(path), emit=lambda _: None, access=gate,
                                credentials=lambda: ("key", "secret"), ready=ready, clock=timer.clock)
        gate.state.assert_called_once_with()
        gate.allow.assert_called_once_with()
        self.assertEqual(result["timings_seconds"]["access_identity"], 2)
        self.assertEqual(result["timings_seconds"]["access_enable"], 3)
        self.assertEqual(result["timings_seconds"]["health_ready"], 5)
        self.assertEqual(result["timings_seconds"]["total"], 10)

    def test_failed_warm_stop_still_hard_stops_gpu_and_rechecks_controller(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        original = cloud.stop
        first = [True]
        def stop(record):
            if first[0]:
                first[0] = False
                raise ControlError("unconfirmed controller stop")
            original(record)
        cloud.stop = stop
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            (directory / "state.json").write_text("old")
            result = close_voice(cloud, directory, emit=lambda _: None, access=FakeAccess(cloud))
            self.assertFalse((directory / "state.json").exists())
        self.assertEqual(result["fallback_reason"], "warm_controller_not_confirmed")
        self.assertFalse(result["deployment_cache_preserved"])
        self.assertIn(("stop", BRIDGE_APP), cloud.events)
        self.assertIn(("containers", app(WARM_APP, "W")["app_id"]), cloud.events)

    def test_readiness_uses_only_fixed_origin_and_never_accepts_false(self):
        timer = [0.0]
        calls = []
        def fetch(origin, key, secret, timeout):
            calls.append((origin, timeout))
            return False
        with self.assertRaises(ControlError):
            wait_ready("key", "secret", fetch=fetch, clock=lambda: timer[0],
                sleep=lambda seconds: timer.__setitem__(0, timer[0] + seconds), timeout=6)
        self.assertTrue(calls)
        self.assertTrue(all(origin == ORIGIN and timeout <= 6 for origin, timeout in calls))
        self.assertEqual(timer[0], 6)

    def test_first_readiness_request_waits_through_valid_cold_capture(self):
        timer = Timer()
        calls = []
        def fetch(origin, key, secret, timeout):
            calls.append((origin, timeout))
            timer.sleep(75)
            return True
        result = wait_ready("key", "secret", fetch=fetch, clock=timer.clock,
                            sleep=timer.sleep, timeout=300)
        self.assertEqual(calls, [(ORIGIN, 300)])
        self.assertEqual(result, 75)

    def test_readiness_retry_uses_only_remaining_overall_budget(self):
        timer = Timer()
        calls = []
        def fetch(origin, key, secret, timeout):
            calls.append(timeout)
            if len(calls) == 1:
                timer.sleep(290)
                raise TimeoutError("simulated cold request disconnect")
            timer.sleep(timeout)
            return False
        with self.assertRaises(ControlError):
            wait_ready("key", "secret", fetch=fetch, clock=timer.clock,
                       sleep=timer.sleep, timeout=300)
        self.assertEqual(calls, [300, 7])
        self.assertEqual(timer.now, 300)

    def test_access_confirmation_waits_for_explicit_rejection_after_propagation(self):
        gate = Mock()
        gate.verify_blocked.side_effect = [False, False, True]
        timer = Timer()
        result = confirm_access_blocked(gate, clock=timer.clock, sleep=timer.sleep)
        self.assertEqual(result, {"blocked": True, "attempts": 3, "elapsed_seconds": 4})
        self.assertEqual(gate.verify_blocked.call_count, 3)

    def test_access_confirmation_never_treats_errors_or_truthy_results_as_rejection(self):
        gate = Mock()
        gate.verify_blocked.side_effect = [TimeoutError("private detail"), 401, "blocked"]
        timer = Timer()
        result = confirm_access_blocked(gate, clock=timer.clock, sleep=timer.sleep)
        self.assertFalse(result["blocked"])
        self.assertEqual(result["attempts"], 3)
        self.assertEqual(timer.now, 4)

    def test_access_confirmation_starts_no_probe_after_deadline(self):
        timer = Timer()
        gate = Mock()
        def probe():
            timer.sleep(8)
            return False
        gate.verify_blocked.side_effect = probe
        result = confirm_access_blocked(gate, clock=timer.clock, sleep=timer.sleep)
        self.assertFalse(result["blocked"])
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(timer.now, 20)

    def test_close_preserves_after_transient_edge_failure_without_skipping_drain(self):
        cloud = FakeCloud([app(BRIDGE_APP, "A"), app(WARM_APP, "W")])
        gate = FakeAccess(cloud)
        gate.blocked = [False, True, True]
        timer = Timer()
        with tempfile.TemporaryDirectory() as path:
            result = close_voice(cloud, Path(path), emit=lambda _: None, access=gate,
                                 clock=timer.clock, sleep=timer.sleep)
        self.assertTrue(result["deployment_cache_preserved"])
        self.assertIsNone(result["access_gate_failure"])
        self.assertEqual(result["access_checks"]["initial"]["attempts"], 2)
        self.assertEqual(result["access_checks"]["after_drain"]["attempts"], 1)
        self.assertEqual(cloud.events.count(("stats", BRIDGE_APP)), 2)
        self.assertNotIn(("stop", BRIDGE_APP), cloud.events)


if __name__ == "__main__":
    unittest.main()
