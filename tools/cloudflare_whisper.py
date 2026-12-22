"""Transcribe ESP32 input or generated XTTS PCM on Workers AI via Wrangler.

prepare() starts an isolated remote binding without running inference. Reuse it
for multiple turns and close() when done. No deployment, Python dependencies,
API token export, microphone access, or application Worker configuration.
"""
import atexit
import base64
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import wave


ROOT = Path(__file__).resolve().parents[1]
NODE = ROOT / ".tools/node-v24.22.3-win-x64/node.exe"
WRANGLER = ROOT / "cloudflare-worker/node_modules/wrangler"
MODEL = "@cf/openai/whisper-large-v3-turbo"

# Only the AI binding is configured. Pipes keep audio out of process arguments
# and avoid a listening HTTP endpoint. Do not echo native provider errors.
_PROXY = r"""
const {getPlatformProxy} = require(process.argv[1]);
const {createInterface} = require("node:readline");
const reply = data => process.stdout.write("WHISPER " + JSON.stringify(data) + "\n");
(async () => {
    const platform = await getPlatformProxy({
        configPath: "wrangler.json", persist: false, remoteBindings: true
    });
    try {
        const input = createInterface({input: process.stdin, crlfDelay: Infinity});
        reply({ready: true});
        for await (const audio of input) {
            try {
                const {text} = await platform.env.AI.run(process.argv[2], {
                    audio, language: "en", task: "transcribe"
                });
                reply({text});
            } catch {
                reply({failed: true});
            }
        }
    } finally {
        await platform.dispose();
    }
})().catch(() => { process.exitCode = 1; });
"""


class WhisperError(RuntimeError):
    """Content-free error safe for an operator or timing report."""


def _wav(pcm, rate):
    # Allow both the device's 10 s question and its 20 s answer for read-back.
    limit = {16000: 320000, 24000: 960000}.get(rate, 0)
    if not isinstance(pcm, bytes) or not 0 < len(pcm) <= limit or len(pcm) % 2:
        raise WhisperError("Expected bounded mono PCM16 at 16 or 24 kHz.")
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return data.getvalue()


def _read_replies(output, replies):
    with output:
        for line in output:
            if line.startswith(b"WHISPER "):
                replies.put(line[len(b"WHISPER "):])
    replies.put(None)


class _Session:
    def __init__(self):
        self.directory = tempfile.TemporaryDirectory(prefix="esp32-whisper-")
        self.process = None
        self.replies = queue.SimpleQueue()
        try:
            config = {"name": "esp32-whisper-trial", "compatibility_date": "2026-11-17",
                      "send_metrics": False, "ai": {"binding": "AI", "remote": True}}
            folder = Path(self.directory.name)
            (folder / "wrangler.json").write_text(json.dumps(config), encoding="utf-8")
            env = dict(os.environ, CI="true", WRANGLER_SEND_METRICS="false",
                       CLOUDFLARE_CF_FETCH_ENABLED="false", WRANGLER_LOG="error")
            self.process = subprocess.Popen(
                [NODE, "-e", _PROXY, WRANGLER, MODEL], cwd=folder, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            threading.Thread(target=_read_replies, args=(self.process.stdout, self.replies),
                             daemon=True).start()
            if self.receive(35).get("ready") is not True:
                raise WhisperError("Workers AI binding did not start.")
        except BaseException:
            self.close()
            raise

    def receive(self, timeout):
        try:
            line = self.replies.get(timeout=timeout)
            if line is None:
                raise WhisperError("Workers AI binding closed. Check the project's Wrangler login.")
            result = json.loads(line)
        except queue.Empty:
            raise WhisperError("Workers AI binding timed out.") from None
        except ValueError:
            raise WhisperError("Invalid Workers AI binding response.") from None
        if not isinstance(result, dict):
            raise WhisperError("Invalid Workers AI binding response.")
        return result

    def close(self):
        if self.process is not None:
            try:
                self.process.stdin.close()
            except OSError:
                pass
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.directory.cleanup()


_lock = threading.RLock()
_session = None


def prepare():
    """Connect once before timing a trial. Does not submit any audio."""
    global _session
    with _lock:
        if _session is None:
            try:
                _session = _Session()
            except OSError:
                raise WhisperError("Cannot start the project's Node/Wrangler runtime.") from None


@atexit.register
def close():
    global _session
    with _lock:
        if _session is not None:
            session, _session = _session, None
            session.close()


def transcribe(pcm: bytes, *, rate=16000) -> str:
    """One remote Whisper request. Never replay audio on timeout or failure."""
    audio = base64.b64encode(_wav(pcm, rate))
    with _lock:
        prepare()
        try:
            _session.process.stdin.write(audio + b"\n")
            _session.process.stdin.flush()
            result = _session.receive(15)
        except (OSError, WhisperError) as exc:
            # A late answer must never be mistaken for the next turn.
            close()
            if isinstance(exc, WhisperError):
                raise
            raise WhisperError("Workers AI binding disconnected.") from None
        if result.get("failed"):
            raise WhisperError("Cloudflare Whisper request failed.")
        text = result.get("text")
        if not isinstance(text, str) or not 0 < len(text.strip()) <= 2000:
            raise WhisperError("Cloudflare Whisper returned no valid speech.")
        return text.strip()
