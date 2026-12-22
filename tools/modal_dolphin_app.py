"""Ephemeral, private Modal RPC experiment. No HTTP deployment or API secrets."""
from __future__ import annotations

from contextlib import aclosing
import time
import uuid

import modal

from dolphin_model import MODEL_ID, MODEL_REVISION, MODEL_SHA256, extend_image
from modal_voice_image import TOOLS, build_image

image = build_image(extend=extend_image)
if modal.is_local():
    for name in ("modal_dolphin_app.py", "dolphin_session.py"):
        image = image.add_local_file(TOOLS / name, "/root/tools/" + name)
app = modal.App("esp32-dolphin-trial", image=image, include_source=False)


@app.cls(gpu="A10", cpu=4, memory=8192, min_containers=0, max_containers=1,
         scaledown_window=20, startup_timeout=240, timeout=35, retries=0,
         block_network=True)
class Trial:
    @modal.enter()
    async def load(self):
        if modal.is_local():
            raise RuntimeError("remote_worker_required")
        from dolphin_model import DolphinModel
        from dolphin_session import DolphinSession
        from modal_voice_runtime import DEFAULT_MODEL, DEFAULT_PROFILE, make_voice

        start = time.perf_counter()
        self.voice = make_voice(DEFAULT_PROFILE, DEFAULT_MODEL)
        await self.voice.start()
        voice_loaded = time.perf_counter()
        self.model = DolphinModel()
        self.session = DolphinSession(self.model, self.voice)
        self.instance = uuid.uuid4().hex
        self.metadata = {
            "model": MODEL_ID, "revision": MODEL_REVISION, "sha256": MODEL_SHA256,
            "gpu": self.voice.torch.cuda.get_device_name(0), "voice": self.voice.pipeline,
            "voice_load_s": round(voice_loaded - start, 3),
            "dolphin_load_s": round(time.perf_counter() - voice_loaded, 3),
            "dolphin_gpu_mib": round(self.model.gpu_bytes / 2**20),
            "free_after_load_mib": round(self.voice.torch.cuda.mem_get_info(0)[0] / 2**20),
        }

    @modal.method()
    async def ready(self):
        return self.instance, self.metadata

    @modal.method()
    async def reply(self, instance: str, question: str, interrupt: bool):
        if instance != self.instance:
            raise RuntimeError("trial_container_restarted")
        async with aclosing(self.session.turn(question, interrupt)) as events:
            async for event in events:
                yield event

    @modal.exit()
    async def shutdown(self):
        if hasattr(self, "session"):
            await self.session.close()
        if hasattr(self, "model"):
            self.model.close()
        if hasattr(self, "voice"):
            await self.voice.close()
