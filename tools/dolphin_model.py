"""Modal-only Dolphin 3.0 8B adapter for the isolated voice trial.

Importing this module requires no ML libraries, credentials or GPU. The CPU
image builder verifies the public GGUF; only the trial worker loads it.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
from pathlib import Path
from threading import Lock


# Official dphn release, not an independently converted checkpoint.
MODEL_ID = 'dphn/Dolphin3.0-Llama3.1-8B-GGUF'
MODEL_REVISION = 'c1300a3fc6a553826e193d3046099668ab4cbac9'
MODEL_FILENAME = 'Dolphin3.0-Llama3.1-8B-Q4_K_M.gguf'
MODEL_SHA256 = '4c001f29d4edbd9327a6df8e16e2b7907a64e0e31b0a7abe9c779a96773f304e'
MODEL_BYTES = 4_920_745_856
MODEL_PATH = Path('/opt/dolphin') / MODEL_FILENAME
CONTEXT_TOKENS = 8192

# CPython 3.12, Linux x86-64. The CUDA 12 wheel uses the CUDA 12 runtime
# already loaded by torch in the voice image, independently of Transformers.
CUDA_WHEEL = (
    'https://github.com/abetlen/llama-cpp-python/releases/download/v0.3.19-cu124/'
    'llama_cpp_python-0.3.19-cp312-cp312-linux_x86_64.whl'
    '#sha256=69d3bd423fd4e770032d817a35196a2fd520c70dbf8c0b4f778c72e1a97d1702'
)


def _build_checkpoint():
    from huggingface_hub import hf_hub_download

    hf_hub_download(repo_id=MODEL_ID, revision=MODEL_REVISION, filename=MODEL_FILENAME,
                    token=False, local_dir=str(MODEL_PATH.parent))
    with MODEL_PATH.open('rb') as source:
        if (MODEL_PATH.stat().st_size != MODEL_BYTES or
                hashlib.file_digest(source, 'sha256').hexdigest() != MODEL_SHA256):
            raise RuntimeError('dolphin_checkpoint_verification_failed')


def extend_image(image):
    """Append CPU-only build steps before any of the voice profile mounts."""
    return (image.pip_install('diskcache==5.6.3', CUDA_WHEEL,
                              extra_options='--timeout 120 --retries 3')
            .add_local_file(Path(__file__).resolve(), '/root/tools/dolphin_model.py', copy=True)
            .run_commands('python -c "from dolphin_model import _build_checkpoint; _build_checkpoint()"'))


def _chatml(messages):
    """Use dphn's ChatML template, not the Llama 3 instruct header format."""
    parts = []
    expected = 'user'
    for index, message in enumerate(messages):
        role, content = message.get('role'), message.get('content')
        if not (role == expected or (index == 0 and role == 'system')):
            raise ValueError('invalid_dolphin_role_sequence')
        if not isinstance(content, str) or not content.strip():
            raise ValueError('invalid_dolphin_message')
        # No message body can insert a tokenizer control token / new role.
        content = content.replace('<|', '<\u200b|')
        parts.append(f'<|im_start|>{role}\n{content}<|im_end|>\n')
        expected = 'assistant' if role == 'user' else 'user'
    if expected != 'assistant':
        raise ValueError('dolphin_requires_user_turn')
    return ''.join(parts) + '<|im_start|>assistant\n'


class DolphinModel:
    """One CUDA llama.cpp context. The consuming thread owns each decode."""

    def __init__(self):
        import modal
        if modal.is_local():
            raise RuntimeError('dolphin_requires_modal_worker')
        import torch
        if not torch.cuda.is_available():
            raise RuntimeError('dolphin_requires_cuda')
        import llama_cpp

        # The hash was checked in the immutable image layer, before mounts.
        if MODEL_PATH.stat().st_size != MODEL_BYTES:
            raise RuntimeError('dolphin_checkpoint_size_mismatch')
        self._owner = Lock()
        free_before = torch.cuda.mem_get_info(0)[0]
        engine = llama_cpp.Llama(model_path=str(MODEL_PATH), n_gpu_layers=-1,
                                 n_ctx=CONTEXT_TOKENS, n_threads=2, verbose=False)
        try:
            # GGUF allocations are not included in torch.cuda.memory_allocated.
            # Fail closed if the backend silently fell back to host inference.
            self.gpu_bytes = free_before - torch.cuda.mem_get_info(0)[0]
            if not llama_cpp.llama_supports_gpu_offload() or self.gpu_bytes < 3 * 1024**3:
                raise RuntimeError('dolphin_gpu_offload_failed')
        except BaseException:
            engine.close()
            raise
        self._engine = engine

    def stream(self, messages: list[dict], *, max_tokens: int = 80):
        """Yield text deltas; closing the iterator stops generation immediately."""
        if type(max_tokens) is not int or not 0 < max_tokens < CONTEXT_TOKENS:
            raise ValueError('invalid_dolphin_token_budget')
        prompt = _chatml(messages)
        if not self._owner.acquire(blocking=False):
            raise RuntimeError('dolphin_busy')
        try:
            engine = self._engine
            if engine is None:
                raise RuntimeError('dolphin_closed')
            tokens = engine.tokenize(prompt.encode('utf-8'), add_bos=True, special=True)
            if len(tokens) + max_tokens > CONTEXT_TOKENS:
                raise ValueError('dolphin_context_limit')
            # Native synchronous iterator: no background producer, queue or
            # orphan inference surviving a cancelled / interrupted response.
            try:
                with closing(engine.create_completion(
                        prompt=tokens, stream=True, echo=False, temperature=0.0,
                        max_tokens=max_tokens, stop=['<|im_end|>', '<|im_start|>', '<|eot_id|>'])) as chunks:
                    for chunk in chunks:
                        text = chunk['choices'][0]['text']
                        if text:
                            yield text
            finally:
                engine.reset()
        finally:
            self._owner.release()

    def close(self):
        if not self._owner.acquire(blocking=False):
            raise RuntimeError('dolphin_busy')
        try:
            if self._engine is not None:
                self._engine.close()
                self._engine = None
        finally:
            self._owner.release()
