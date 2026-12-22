"""Single-owner XTTS synthesis with bounded, cancellable PCM streaming.

The relay owns turn semantics. This module owns exactly one GPU worker and never
starts another model call while a timed-out native call still holds that owner.
All diagnostics are timings/counts; text and reference recordings stay private.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import random
import threading
import time

from preview_character_voice import MODEL_REVISION, MODEL_SHA256, load_profile, validate_model
from voice_effects import VoiceEffects

LOG = logging.getLogger("voice_bridge")
SYNTHESIS_QUEUE_SECONDS = 2.0
SYNTHESIS_RENDER_SECONDS = 8.0
PCM_FRAME_BYTES = 4096
PCM_QUEUE_FRAMES = 4
MAX_AUDIO_BYTES = 24000 * 2 * 20


@dataclass(frozen=True)
class CpuModelBundle:
    """Trusted CPU-only checkpoint state for an optional memory snapshot.

    This holds no voice worker, event loop, session, reference conditioning or
    runtime credential. It is not a file format and is never unpickled here.
    The mutable model can be transferred to one GPU owner after validation.
    """
    model: object
    model_dir: str
    model_revision: str
    file_hashes: tuple[tuple[str, str], ...]
    config_file_sha256: str
    loaded_config_sha256: str


def _config_identity(config):
    # load_checkpoint may fill tokenizer-derived config fields. Fingerprint
    # that completed configuration, then reject later accidental mutations.
    # Coqui includes Infinity in unused training defaults. This is an internal
    # identity string, not a JSON API document; preserve those values exactly.
    encoded = json.dumps(config.to_dict(), sort_keys=True, separators=(',', ':'),
                         allow_nan=True).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _load_xtts_checkpoint(model, config, model_dir, torch, safe_types):
    with torch.serialization.safe_globals(safe_types):
        model.load_checkpoint(config, checkpoint_dir=str(model_dir), eval=True,
                              use_deepspeed=False)


def _validate_cpu_model_bundle(bundle, model_dir, config, model_type):
    if (type(bundle) is not CpuModelBundle or
            bundle.model_dir != str(Path(model_dir).resolve()) or
            bundle.model_revision != MODEL_REVISION or
            bundle.file_hashes != tuple(sorted(MODEL_SHA256.items())) or
            bundle.config_file_sha256 != MODEL_SHA256['config.json'] or
            type(bundle.model) is not model_type):
        raise ValueError('invalid_preloaded_cpu_model_identity')
    loaded_config = getattr(bundle.model, 'config', None)
    if (type(loaded_config) is not type(config) or
            loaded_config.audio.output_sample_rate != 24000 or
            bundle.loaded_config_sha256 != _config_identity(loaded_config)):
        raise ValueError('invalid_preloaded_cpu_model_config')
    count = 0
    for tensors in (bundle.model.parameters(), bundle.model.buffers()):
        for tensor in tensors:
            count += 1
            if tensor.device.type != 'cpu':
                raise ValueError('preloaded_model_must_be_cpu')
    if not count:
        raise ValueError('preloaded_cpu_model_has_no_tensors')
    return bundle.model


def prepare_cpu_model(model_dir: Path) -> CpuModelBundle:
    """Load pinned weights on CPU only; callers choose whether to snapshot it.

    No CUDA availability check, initialization or device transfer is performed.
    Runtime startup still re-verifies every checkpoint hash before using this.
    """
    model_dir = Path(model_dir).resolve()
    hashes = validate_model(model_dir)
    import torch
    from TTS.config.shared_configs import BaseDatasetConfig
    from TTS.tts.configs.xtts_config import XttsConfig
    from TTS.tts.models.xtts import Xtts, XttsArgs, XttsAudioConfig

    config = XttsConfig()
    config.load_json(str(model_dir / 'config.json'))
    if config.audio.output_sample_rate != 24000:
        raise ValueError('invalid_sample_rate')
    model = Xtts.init_from_config(config)
    _load_xtts_checkpoint(model, config, model_dir, torch,
                          [XttsConfig, XttsAudioConfig, XttsArgs, BaseDatasetConfig])
    bundle = CpuModelBundle(model, str(model_dir), MODEL_REVISION,
                            tuple(sorted(hashes.items())), MODEL_SHA256['config.json'],
                            _config_identity(model.config))
    _validate_cpu_model_bundle(bundle, model_dir, config, Xtts)
    return bundle


@dataclass
class SynthesisJob:
    text: str
    effects: object
    result: asyncio.Future
    started: asyncio.Event
    queued_at: float
    stage: object = None
    frames: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=PCM_QUEUE_FRAMES))
    stop: threading.Event = field(default_factory=threading.Event)
    render_started: float | None = None
    first_pcm: float | None = None
    render_finished: float | None = None
    audio_bytes: int = 0
    max_queued_frames: int = 0
    timing_lock: threading.Lock = field(default_factory=threading.Lock)
    output_wait_started: float | None = None
    output_wait_seconds: float = 0.0

    def output_wait(self, now: float) -> float:
        with self.timing_lock:
            return self.output_wait_seconds + (now - self.output_wait_started if self.output_wait_started is not None else 0.0)

    def compute_elapsed(self, now: float) -> float:
        return max(0.0, now - self.render_started - self.output_wait(now)) if self.render_started is not None else 0.0


def streaming_pcm(samples) -> bytes:
    """Fixed sample-wise limiter: ordinary samples unchanged, peak below .95.

    Unlike a new normalization gain for each generated block, this transfer
    function is independent of block boundaries and cannot pump their volume.
    """
    import numpy as np

    audio = np.asarray(samples, dtype=np.float32)
    if audio.ndim != 1 or not 0 < audio.size <= MAX_AUDIO_BYTES // 2 or not np.isfinite(audio).all():
        raise RuntimeError("invalid_synthesized_audio")
    absolute = np.abs(audio)
    high = absolute > .9
    if np.any(high):
        audio = audio.copy()
        audio[high] = np.sign(audio[high]) * (.9 + .05 * np.tanh((absolute[high] - .9) / .05))
    return np.rint(np.clip(audio, -.95, .95) * 32767).astype("<i2").tobytes()


class ResidentVoice:
    """One GPU worker shared fairly by queued text chunks, never by raw threads."""

    def __init__(self, profile: Path, model_dir: Path, effects_mode: str | None = None,
                 *, streaming: bool = False, stream_chunk_size: int = 20,
                 preloaded_cpu_model: CpuModelBundle | None = None):
        if not isinstance(streaming, bool) or isinstance(stream_chunk_size, bool) or not isinstance(stream_chunk_size, int) or not 4 <= stream_chunk_size <= 80:
            raise ValueError("invalid_stream_settings")
        if streaming and effects_mode not in {None, "raw", "demon_tone"}:
            raise ValueError("streaming_requires_causal_effects")
        if preloaded_cpu_model is not None and type(preloaded_cpu_model) is not CpuModelBundle:
            raise ValueError('invalid_preloaded_cpu_model_identity')
        self.profile_path, self.model_dir = profile, model_dir
        self.preloaded_cpu_model = preloaded_cpu_model
        self.effects_mode = effects_mode
        self.streaming, self.stream_chunk_size = streaming, stream_chunk_size
        self.pipeline = "loading"
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="xtts")
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=10)
        self.worker = None
        self.active_job: SynthesisJob | None = None
        self.ready = False
        self.stalled = False
        self.queue_seconds = SYNTHESIS_QUEUE_SECONDS
        self.render_seconds = SYNTHESIS_RENDER_SECONDS
        self.gap_bytes = 24000 * 2 * 120 // 1000
        self.last_metrics: dict = {}
        # Wall-clock seconds only: no text, reference names or filesystem paths.
        # Lazy CUDA initialization is included in the operation that triggers
        # it; instrumentation does not add synchronization or initialize CUDA.
        self.startup_timings: dict[str, float] = {}

    @contextmanager
    def _startup_stage(self, name: str):
        began = time.monotonic()
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            elapsed = round(time.monotonic() - began, 6)
            self.startup_timings[name] = elapsed
            LOG.info('STARTUP_TIMING stage=%s seconds=%.6f ok=%d', name, elapsed, succeeded)

    def _load(self):
        started = time.monotonic()
        try:
            LOG.info("model_loading stage=profile")
            with self._startup_stage('profile_reference_validation'):
                profile, references = load_profile(self.profile_path)
            LOG.info("model_loading stage=verify_checkpoint")
            with self._startup_stage('checkpoint_sha256'):
                validate_model(self.model_dir)
            LOG.info("model_loading stage=import_runtime")
            with self._startup_stage('numpy_import'):
                import numpy as np
            with self._startup_stage('torch_import'):
                import torch
            with self._startup_stage('tts_imports'):
                from TTS.config.shared_configs import BaseDatasetConfig
                from TTS.tts.configs.xtts_config import XttsConfig
                from TTS.tts.models.xtts import Xtts, XttsArgs, XttsAudioConfig

            with self._startup_stage('cuda_availability'):
                if not torch.cuda.is_available():
                    raise RuntimeError("CUDA_required")
                self.np, self.torch = np, torch
            with self._startup_stage('effects_construction'):
                self.settings = profile["synthesis"]
                self.effects_mode = self.effects_mode or profile.get("runtime_effects", "raw")
                if self.streaming and self.effects_mode not in {"raw", "demon_tone"}:
                    raise ValueError("streaming_requires_causal_effects")
                self.effects = VoiceEffects(profile, mode=self.effects_mode)
            with self._startup_stage('synthesis_settings'):
                if self.streaming:
                    self.pipeline = "streaming_xtts_demon_tone" if self.effects_mode == 'demon_tone' else "streaming_xtts_clone"
                else:
                    self.pipeline = {"raw": "raw_xtts_clone", "guard": "xtts_pitch_guard",
                                     "guard_dsp": "xtts_pitch_guard_demon_dsp", "demon_tone": "xtts_demon_tone"}[self.effects_mode]
                self.limit = min(90, int(self.settings.get("whole_line_story_followup_max_chars", 90)))
                self.temperature = float(self.settings["temperature"])
                self.speed = float(self.settings["effective_default_speed"])
                self.seed = int(self.settings["seed"])
                if not 40 <= self.limit <= 90 or not 0 < self.temperature <= 1 or not .5 <= self.speed <= 1.5 or not 0 < self.seed < 2**32:
                    raise ValueError("invalid_voice_settings")
            with self._startup_stage('config_load'):
                config = XttsConfig()
                config.load_json(str(self.model_dir / "config.json"))
                if config.audio.output_sample_rate != 24000:
                    raise ValueError("invalid_sample_rate")
            LOG.info("model_loading stage=load_checkpoint")
            if self.preloaded_cpu_model is None:
                with self._startup_stage('model_construction'):
                    self.model = Xtts.init_from_config(config)
                with self._startup_stage('checkpoint_load'):
                    _load_xtts_checkpoint(self.model, config, self.model_dir, torch,
                                          [XttsConfig, XttsAudioConfig, XttsArgs, BaseDatasetConfig])
            else:
                with self._startup_stage('preloaded_cpu_model_validation'):
                    self.model = _validate_cpu_model_bundle(self.preloaded_cpu_model,
                                                            self.model_dir, config, Xtts)
                self.startup_timings['model_construction'] = 0.0
                self.startup_timings['checkpoint_load'] = 0.0
                LOG.info('model_cpu_preload reused=1 model_construction_seconds=0 checkpoint_load_seconds=0')
            with self._startup_stage('model_cuda_transfer'):
                self.model.cuda()
            LOG.info("model_loading stage=condition_references")
            with self._startup_stage('reference_conditioning'):
                with torch.no_grad():
                    self.conditioning, self.speaker = self.model.get_conditioning_latents(audio_path=[str(ref) for ref in references])
            LOG.info("model_loaded elapsed_seconds=%.1f", time.monotonic() - started)
        finally:
            self.startup_timings['load_total'] = round(time.monotonic() - started, 6)

    def new_reply_effects(self):
        return self.effects.new_reply()

    def _seed(self):
        random.seed(self.seed)
        self.np.random.seed(self.seed)
        self.torch.manual_seed(self.seed)

    def _render(self, text: str, reply_effects) -> bytes:
        """Whole-chunk baseline, intentionally identical to the prior pipeline."""
        np, torch = self.np, self.torch
        self._seed()
        with torch.no_grad():
            result = self.model.inference(text, self.settings.get("language", "en"), self.conditioning,
                                          self.speaker, temperature=self.temperature, speed=self.speed,
                                          enable_text_splitting=False)
        samples = np.asarray(result["wav"], dtype=np.float32).reshape(-1)
        if not len(samples) or not np.isfinite(samples).all():
            raise RuntimeError("invalid_synthesized_audio")
        if self.effects_mode == 'demon_tone':
            reply_effects.begin_stream_passage()
        samples, _ = reply_effects.process(samples, sample_rate=24000)
        peak = float(np.max(np.abs(samples)))
        gain = min(1.0, .95 / peak) if peak else 1.0
        return np.rint(np.clip(samples * gain, -1, 1) * 32767).astype("<i2").tobytes()

    def _render_stream(self, text: str, reply_effects, stop: threading.Event):
        if self.effects_mode not in {"raw", "demon_tone"}:
            raise RuntimeError("streaming_requires_causal_effects")
        # Only causal processing belongs here. Whole-passage pitch analysis is
        # never silently bypassed: that combination is rejected at startup.
        self._seed()
        if self.effects_mode == 'demon_tone':
            reply_effects.begin_stream_passage()
        generated = None
        try:
            with self.torch.no_grad():
                generated = self.model.inference_stream(text, self.settings.get("language", "en"),
                    self.conditioning, self.speaker, temperature=self.temperature, speed=self.speed,
                    stream_chunk_size=self.stream_chunk_size, enable_text_splitting=False)
                while not stop.is_set():
                    try:
                        waveform = next(generated)
                    except StopIteration:
                        break
                    samples = waveform.detach().cpu().numpy()
                    # XTTS can finish with an empty overlap drain. A completely
                    # empty generation is still rejected by the producer.
                    if samples.size:
                        if self.effects_mode == 'demon_tone':
                            samples, _ = reply_effects.process(samples, sample_rate=24000)
                        yield streaming_pcm(samples)
        finally:
            if generated is not None and hasattr(generated, "close"):
                generated.close()

    async def start(self):
        started = time.monotonic()
        self.startup_timings.clear()
        try:
            await asyncio.get_running_loop().run_in_executor(self.executor, self._load)
            with self._startup_stage('worker_ready'):
                self.worker = asyncio.create_task(self._work())
                self.ready = True
            LOG.info("model_ready pipeline=%s sample_rate=24000 streaming=%d stream_chunk_size=%d",
                     self.pipeline, self.streaming, self.stream_chunk_size)
        finally:
            self.startup_timings['total'] = round(time.monotonic() - started, 6)
            LOG.info('STARTUP_TIMING stage=total seconds=%.6f ready=%d',
                     self.startup_timings['total'], self.ready)

    async def _put_frame(self, job: SynthesisJob, frame: bytes):
        if job.stop.is_set():
            return
        await job.frames.put(frame)
        job.max_queued_frames = max(job.max_queued_frames, job.frames.qsize())

    def _produce(self, job: SynthesisJob, loop):
        """Runs entirely in the sole executor; cancellation is cooperative."""
        job.render_started = time.monotonic()
        blocks = None
        try:
            if job.stop.is_set():
                return
            blocks = self._render_stream(job.text, job.effects, job.stop) if self.streaming else iter((self._render(job.text, job.effects),))
            while not job.stop.is_set():
                try:
                    pcm = next(blocks)
                except StopIteration:
                    break
                if job.stop.is_set():
                    return
                if not isinstance(pcm, bytes) or not pcm or len(pcm) % 2:
                    raise RuntimeError("invalid_synthesized_audio")
                job.audio_bytes += len(pcm)
                if job.audio_bytes > MAX_AUDIO_BYTES:
                    raise RuntimeError("audio_limit")
                if job.first_pcm is None:
                    job.first_pcm = time.monotonic()
                for offset in range(0, len(pcm), PCM_FRAME_BYTES):
                    if job.stop.is_set():
                        return
                    # Sending into the bounded output buffer can wait for a
                    # slow socket consumer. That is not GPU compute time.
                    with job.timing_lock:
                        job.output_wait_started = time.monotonic()
                    pending = None
                    try:
                        pending = asyncio.run_coroutine_threadsafe(self._put_frame(job, pcm[offset:offset + PCM_FRAME_BYTES]), loop)
                        while True:
                            try:
                                pending.result(timeout=.05)
                                break
                            except FutureTimeout:
                                if job.stop.is_set():
                                    pending.cancel()
                                    return
                    finally:
                        with job.timing_lock:
                            job.output_wait_seconds += time.monotonic() - job.output_wait_started
                            job.output_wait_started = None
                        if job.stop.is_set() and pending is not None and not pending.done():
                            pending.cancel()
            if not job.audio_bytes and not job.stop.is_set():
                raise RuntimeError("invalid_synthesized_audio")
        finally:
            if hasattr(blocks, "close"):
                blocks.close()
            job.render_finished = time.monotonic()

    def _record_metrics(self, job: SynthesisJob):
        began = job.render_started
        if began is None:
            return
        finished = job.render_finished or time.monotonic()
        self.last_metrics = {
            "streaming": self.streaming, "characters": len(job.text),
            "queue_ms": round((began - job.queued_at) * 1000, 3),
            "first_pcm_ms": round((job.first_pcm - began) * 1000, 3) if job.first_pcm is not None else None,
            "render_ms": round((finished - began) * 1000, 3),
            "compute_ms": round(job.compute_elapsed(finished) * 1000, 3),
            "output_wait_ms": round(job.output_wait(finished) * 1000, 3),
            "audio_bytes": job.audio_bytes, "cancelled": job.stop.is_set(),
            "max_queued_frames": job.max_queued_frames,
        }
        LOG.info("SYNTHESIS_TIMING streaming=%d chars=%d queue_ms=%.1f first_pcm_ms=%.1f render_ms=%.1f compute_ms=%.1f output_wait_ms=%.1f audio_bytes=%d cancelled=%d queue_peak=%d",
            self.streaming, len(job.text), self.last_metrics["queue_ms"],
            self.last_metrics["first_pcm_ms"] if self.last_metrics["first_pcm_ms"] is not None else -1,
            self.last_metrics["render_ms"], self.last_metrics["compute_ms"], self.last_metrics["output_wait_ms"],
            job.audio_bytes, job.stop.is_set(), job.max_queued_frames)

    async def _wait_render(self, job, rendering):
        """Keep GPU ownership while excluding bounded output-buffer waits.

        asyncio.wait never cancels the executor future. A genuine native stall
        still exhausts its budget even after earlier downstream backpressure.
        The relay separately bounds socket sends and the whole response.
        """
        while not rendering.done():
            remaining = self.render_seconds - job.compute_elapsed(time.monotonic())
            if remaining <= 0:
                raise TimeoutError
            await asyncio.wait({rendering}, timeout=min(.05, remaining))
        return rendering.result()

    async def _work(self):
        while True:
            job = await self.queue.get()
            if job is None:
                return
            if job.result.cancelled() or job.stop.is_set():
                continue
            if time.monotonic() - job.queued_at >= self.queue_seconds:
                self._reject(job, "synthesis_queue_timeout")
                continue
            job.started.set()
            self.active_job = job
            rendering = None
            try:
                if job.stage:
                    await asyncio.wait_for(job.stage("synthesizing"), timeout=2)
                if job.result.cancelled() or job.stop.is_set():
                    continue
                loop = asyncio.get_running_loop()
                rendering = loop.run_in_executor(self.executor, self._produce, job, loop)
                # Shield keeps ownership of the actual CUDA work after an await
                # is cancelled; its eventual exception is always consumed.
                rendering.add_done_callback(lambda finished: None if finished.cancelled() else finished.exception())
                await self._wait_render(job, rendering)
                if not job.result.done():
                    job.result.set_result(None)
            except TimeoutError:
                job.stop.set()
                if rendering is None:
                    self._reject(job, "synthesis_failed")
                    continue
                self.stalled = True
                self.ready = False
                self._reject(job, "synthesis_timeout")
                self._drain("synthesis_busy")
                LOG.warning("synthesis_stalled ready=0 recovery=supervisor")
                try:
                    await asyncio.shield(rendering)
                except Exception:
                    pass
                return
            except asyncio.CancelledError:
                job.stop.set()
                self._reject(job, "synthesis_busy")
                raise
            except Exception:
                job.stop.set()
                self._reject(job, "synthesis_failed")
            finally:
                self._record_metrics(job)
                self.active_job = None

    @staticmethod
    def _reject(job, reason):
        job.stop.set()
        job.started.set()
        if not job.result.done():
            job.result.set_exception(RuntimeError(reason))

    def _drain(self, reason):
        while not self.queue.empty():
            pending = self.queue.get_nowait()
            if pending is not None:
                self._reject(pending, reason)

    async def stream(self, text: str, reply_effects, stage=None):
        """Yield mono PCM16/24k blocks. Closing the iterator abandons the job."""
        if not self.ready or self.stalled:
            raise RuntimeError("synthesis_busy")
        if not isinstance(text, str) or not text.strip() or len(text) > 220:
            raise ValueError("invalid_synthesis_text")
        result = asyncio.get_running_loop().create_future()
        # Always consume an eventual exception, including if the consumer
        # disappears between an admission timeout and a worker rejection.
        result.add_done_callback(lambda finished: None if finished.cancelled() else finished.exception())
        job = SynthesisJob(text, reply_effects, result, asyncio.Event(), time.monotonic(), stage)
        get_frame = None
        completed = False
        try:
            if stage:
                await asyncio.wait_for(stage("queued"), timeout=2)
            if not self.ready or self.stalled:
                raise RuntimeError("synthesis_busy")
            job.queued_at = time.monotonic()
            try:
                self.queue.put_nowait(job)
            except asyncio.QueueFull as exc:
                raise RuntimeError("synthesis_busy") from exc
            try:
                await asyncio.wait_for(job.started.wait(), timeout=max(.001, self.queue_seconds - (time.monotonic() - job.queued_at)))
            except TimeoutError as exc:
                raise RuntimeError("synthesis_queue_timeout") from exc
            while True:
                if result.done():
                    result.result()  # timeout/error beats any buffered old PCM
                    if job.frames.empty():
                        completed = True
                        return
                if not job.frames.empty():
                    yield job.frames.get_nowait()
                    continue
                get_frame = asyncio.create_task(job.frames.get())
                await asyncio.wait({get_frame, result}, return_when=asyncio.FIRST_COMPLETED)
                if result.done():
                    result.result()
                if get_frame.done():
                    frame = get_frame.result()
                    get_frame = None
                    yield frame
                else:
                    get_frame.cancel()
                    await asyncio.gather(get_frame, return_exceptions=True)
                    get_frame = None
        finally:
            if not completed:
                job.stop.set()
                result.cancel()
            if get_frame is not None:
                get_frame.cancel()
                await asyncio.gather(get_frame, return_exceptions=True)
            while not job.frames.empty():
                job.frames.get_nowait()

    async def synthesize(self, text: str, reply_effects, stage=None) -> bytes:
        # Compatibility for previews and old consumers; live relay uses stream.
        parts = []
        async for frame in self.stream(text, reply_effects, stage=stage):
            parts.append(frame)
        return b"".join(parts)

    async def close(self):
        self.ready = False
        if self.active_job:
            self.active_job.stop.set()
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        self._drain("synthesis_busy")
        self.executor.shutdown(wait=False, cancel_futures=True)
