"""Exercise Windows voice controls with a temporary desktop and a fake controller."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
ACTIONS = ("OnDemand", "Open", "Status", "Close", "Login")
STUB = """param([string]$Action, [int]$Minutes, [switch]$NoPause)
Write-Output "STUB $Action $Minutes $NoPause"
if ($Action -eq 'Status') { exit 17 }
exit 0
"""


@unittest.skipUnless(os.name == "nt", "Windows launchers")
class VoiceServerLauncherTests(unittest.TestCase):
    def test_project_and_installed_controls(self):
        with tempfile.TemporaryDirectory(prefix="Voice Server test ") as temp:
            project = Path(temp) / "Test Project"
            tools = project / "tools"
            tools.mkdir(parents=True)
            desktop = Path(temp) / "Test Desktop"
            desktop.mkdir()
            source = shutil.copytree(ROOT / "Voice Server", project / "Voice Server")
            installer = tools / "install_voice_server_controls.ps1"
            shutil.copyfile(ROOT / "tools" / installer.name, installer)
            self.assertIn("$DesktopDirectory", installer.read_text(encoding="utf-8-sig"))
            (tools / "modal_voice_control.ps1").write_text(STUB, encoding="ascii")
            install = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(installer), "-DesktopDirectory", str(desktop)], cwd=temp,
                capture_output=True, text=True, errors="replace", timeout=30)
            self.assertEqual(install.returncode, 0, install.stdout + install.stderr)
            for folder in (source, desktop / "ESP32 Voice Server"):
                self.assertTrue((folder / "Read Me.txt").is_file())
                scripts = sorted(folder.glob("*.cmd"))
                self.assertEqual(len(scripts), len(ACTIONS))
                for script, action in zip(scripts, ACTIONS):
                    with self.subTest(folder=folder.name, action=action):
                        result = self.launch(script, "Y\n\n")
                        self.assertEqual(result.returncode, 17 if action == "Status" else 0, result.stdout)
                        minutes = 15 if action == "Open" else 0
                        self.assertIn(f"STUB {action} {minutes} True", result.stdout)
                        if action in ("Close", "Login"):
                            cancelled = self.launch(script, "N\n")
                            self.assertEqual(cancelled.returncode, 0, cancelled.stdout)
                            self.assertNotIn("STUB", cancelled.stdout)

    @staticmethod
    def launch(script, keys):
        return subprocess.run(["cmd.exe", "/d", "/c", str(script)], cwd=script.parent.parent,
                              input=keys, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace", timeout=15)


if __name__ == "__main__":
    unittest.main()
