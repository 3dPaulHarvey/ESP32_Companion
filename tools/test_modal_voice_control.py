"""Cloud-control safety checks using fake SDK calls; no Modal/GPU requests."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from modal_voice_control import (CALL_ID, ControlError, GPU_ORIGINS, ROOT,
    WARM_APP, WARM_FUNCTION, inspect_call, read_state, status, warm, write_state)


class PollTimeout(Exception):
    pass


class FakeModal:
    def __init__(self):
        self.function = SimpleNamespace(
            spawn=Mock(return_value=SimpleNamespace(object_id="fc-0123456789ABCDEFGHIJKLMNOP")),
            get_current_stats=Mock(return_value=SimpleNamespace(num_total_runners=0, num_running_inputs=0, backlog=0)))
        self.call = SimpleNamespace(get=Mock(side_effect=PollTimeout()))
        self.Function = SimpleNamespace(from_name=Mock(return_value=self.function))
        self.FunctionCall = SimpleNamespace(from_id=Mock(return_value=self.call))
        self.exception = SimpleNamespace(TimeoutError=PollTimeout)


def record(gpu="A10", created=1000):
    return {"schema_version": 1, "workspace": str(ROOT), "app": WARM_APP,
        "function": WARM_FUNCTION, "gpu": gpu, "origin": GPU_ORIGINS[gpu],
        "created_at_unix": created, "expires_at_unix": created + 900,
        "status": "submitted", "function_call_id": "fc-0123456789ABCDEFGHIJKLMNOP"}


class ModalControlTests(unittest.TestCase):
    def test_sdk_builtin_poll_timeout_means_pending_but_execution_timeout_does_not(self):
        sdk = FakeModal()
        sdk.call.get.side_effect = TimeoutError()
        self.assertEqual(inspect_call(sdk, record()), {"state": "pending_or_running"})
        class FunctionTimeoutError(PollTimeout):
            pass
        sdk.call.get.side_effect = FunctionTimeoutError()
        self.assertEqual(inspect_call(sdk, record()), {"state": "unavailable", "error_type": "FunctionTimeoutError"})

    def test_existing_powershell_utf8_bom_receipt_is_adopted_without_spawn(self):
        sdk = FakeModal()
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            (directory / "state.json").write_text(json.dumps(record()), encoding="utf-8-sig")
            output = warm(sdk, directory, "A10", 15, now=lambda: 1100)
        self.assertTrue(output["reused"])
        self.assertEqual(output["function_call_id"], record()["function_call_id"])
        sdk.function.spawn.assert_not_called()

    def test_spawn_uses_deployed_function_and_records_absolute_expiry(self):
        sdk = FakeModal()
        with tempfile.TemporaryDirectory() as path:
            output = warm(sdk, Path(path), "A10", 15, now=lambda: 1000.9)
            saved = read_state(Path(path))
        sdk.Function.from_name.assert_called_once_with(WARM_APP, WARM_FUNCTION)
        sdk.function.spawn.assert_called_once_with("A10", 1900)
        self.assertEqual(saved["function_call_id"], output["function_call_id"])
        self.assertEqual(saved["expires_at_unix"] - saved["created_at_unix"], 900)
        self.assertFalse(output["reused"])
        self.assertFalse(output["pc_required"])

    def test_repeated_warm_reuses_pending_job_without_extending_expiry(self):
        sdk = FakeModal()
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            write_state(directory, record())
            output = warm(sdk, directory, "A10", 30, now=lambda: 1100)
        sdk.function.spawn.assert_not_called()
        sdk.call.get.assert_called_once_with(timeout=0)
        self.assertTrue(output["reused"])
        self.assertEqual(output["expires_at_unix"], 1900)

    def test_active_other_gpu_and_uncertain_dispatch_do_not_spawn_more_jobs(self):
        for selected, state in [("L40S", record()),
                ("A10", {**record(), "status": "submission_uncertain", "function_call_id": None})]:
            sdk = FakeModal()
            with tempfile.TemporaryDirectory() as path:
                directory = Path(path)
                write_state(directory, state)
                with self.assertRaises(ControlError):
                    warm(sdk, directory, selected, 15, now=lambda: 1100)
            sdk.function.spawn.assert_not_called()

    def test_uncertain_spawn_persists_intent_and_does_not_expose_exception(self):
        sdk = FakeModal()
        sdk.function.spawn.side_effect = RuntimeError("secret authentication material")
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            with self.assertRaises(ControlError) as error:
                warm(sdk, directory, "A10", 15, now=lambda: 1000)
            state = read_state(directory)
        self.assertEqual(state["status"], "submission_uncertain")
        self.assertIsNone(state["function_call_id"])
        self.assertNotIn("secret", str(error.exception))

    def test_status_reads_stats_without_invoking_a_function(self):
        sdk = FakeModal()
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            write_state(directory, record())
            result = status(sdk, directory, "A10", now=lambda: 1100)
        sdk.Function.from_name.assert_called_once_with("esp32-voice-bridge-a10", "bridge")
        sdk.function.get_current_stats.assert_called_once_with()
        sdk.function.spawn.assert_not_called()
        sdk.call.get.assert_called_once_with(timeout=0)
        self.assertFalse(result["gpu_wake_requested"])
        self.assertEqual(result["warm_window"]["remaining_seconds"], 800)

    def test_invalid_record_or_duration_is_rejected_before_dispatch(self):
        sdk = FakeModal()
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            with self.assertRaises(ValueError):
                warm(sdk, directory, "A10", 31, now=lambda: 1000)
            malformed = {**record(), "origin": "https://outside.invalid"}
            (directory / "state.json").write_text(json.dumps(malformed))
            with self.assertRaises(ControlError):
                warm(sdk, directory, "A10", 15, now=lambda: 1100)
        sdk.function.spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
