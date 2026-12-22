"""CPU snapshot provenance and reuse regressions; no GPU or model imports."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import voice_synthesis as synthesis


def fake_runtime():
    calls, checkpoints, safe_types = [], [], []

    class Config:
        def __init__(self):
            self.audio = SimpleNamespace(output_sample_rate=24000)
            self.tokenizer = 'unloaded'
            self.training_limit = float('inf')  # Legitimate Coqui training default.

        def load_json(self, path):
            calls.append('config')

        def to_dict(self):
            return {'audio': {'output_sample_rate': self.audio.output_sample_rate},
                    'tokenizer': self.tokenizer, 'training_limit': self.training_limit}

    class Model:
        def __init__(self, config):
            self.config = config
            self.parameter_tensors = [SimpleNamespace(device=SimpleNamespace(type='cpu'))]
            self.buffer_tensors = [SimpleNamespace(device=SimpleNamespace(type='cpu'))]

        @classmethod
        def init_from_config(cls, config):
            calls.append('construct')
            return cls(config)

        def load_checkpoint(self, config, **kwargs):
            calls.append('checkpoint')
            checkpoints.append({'config': config, **kwargs})
            # Real XTTS fills tokenizer-derived fields during checkpoint loading.
            self.config.tokenizer = 'loaded'

        def parameters(self):
            return iter(self.parameter_tensors)

        def buffers(self):
            return iter(self.buffer_tensors)

        def cuda(self):
            calls.append('cuda')
            for tensor in self.parameter_tensors + self.buffer_tensors:
                tensor.device.type = 'cuda'
            return self

        def get_conditioning_latents(self, **kwargs):
            calls.append('conditioning')
            return object(), object()

    modules = {name: ModuleType(name) for name in (
        'numpy', 'torch', 'TTS', 'TTS.config', 'TTS.config.shared_configs',
        'TTS.tts', 'TTS.tts.configs', 'TTS.tts.configs.xtts_config',
        'TTS.tts.models', 'TTS.tts.models.xtts')}
    torch = modules['torch']
    # CPU preparation must not even ask whether a GPU is available.
    torch.cuda = SimpleNamespace(is_available=Mock(side_effect=AssertionError('unexpected CUDA query')))

    def allow_globals(types):
        safe_types.append(types)
        return nullcontext()

    torch.serialization = SimpleNamespace(safe_globals=allow_globals)
    torch.no_grad = nullcontext
    dataset_type = type('BaseDatasetConfig', (), {})
    args_type = type('XttsArgs', (), {})
    audio_type = type('XttsAudioConfig', (), {})
    modules['TTS.config.shared_configs'].BaseDatasetConfig = dataset_type
    modules['TTS.tts.configs.xtts_config'].XttsConfig = Config
    xtts = modules['TTS.tts.models.xtts']
    xtts.Xtts, xtts.XttsArgs, xtts.XttsAudioConfig = Model, args_type, audio_type
    return SimpleNamespace(modules=modules, torch=torch, Config=Config, Model=Model,
                           calls=calls, checkpoints=checkpoints, safe_types=safe_types,
                           expected_safe_types=[Config, audio_type, args_type, dataset_type])


class RuntimeFixture:
    def setUp(self):
        self.runtime = fake_runtime()
        self.model_dir = Path('unused-test-checkpoint').resolve()
        self.profile = {'synthesis': {
            'temperature': .26, 'effective_default_speed': 1.0248, 'seed': 123,
            'whole_line_story_followup_max_chars': 90}, 'runtime_effects': 'raw'}
        modules_patch = patch.dict(sys.modules, self.runtime.modules)
        modules_patch.start()
        self.addCleanup(modules_patch.stop)

        def verify(_):
            self.runtime.calls.append('verify_hashes')
            return synthesis.MODEL_SHA256.copy()

        verify_patch = patch.object(synthesis, 'validate_model', side_effect=verify)
        self.verify = verify_patch.start()
        self.addCleanup(verify_patch.stop)
        profile_patch = patch.object(synthesis, 'load_profile', return_value=(
            self.profile, [Path('unused-private-reference.wav')]))
        profile_patch.start()
        self.addCleanup(profile_patch.stop)
        effects_patch = patch.object(synthesis, 'VoiceEffects', return_value=object())
        effects_patch.start()
        self.addCleanup(effects_patch.stop)

    def prepare(self):
        return synthesis.prepare_cpu_model(self.model_dir)

    def validate(self, bundle):
        return synthesis._validate_cpu_model_bundle(
            bundle, self.model_dir, self.runtime.Config(), self.runtime.Model)

    def allow_runtime_cuda(self):
        self.runtime.torch.cuda.is_available.side_effect = None
        self.runtime.torch.cuda.is_available.return_value = True


class CpuModelPreparationTests(RuntimeFixture, unittest.TestCase):
    def test_preparation_verifies_bytes_then_loads_cpu_with_explicit_safe_types(self):
        bundle = self.prepare()
        self.assertIsInstance(bundle, synthesis.CpuModelBundle)
        self.assertEqual(self.runtime.calls, ['verify_hashes', 'config', 'construct', 'checkpoint'])
        self.runtime.torch.cuda.is_available.assert_not_called()
        self.assertEqual(self.runtime.safe_types, [self.runtime.expected_safe_types])
        checkpoint = self.runtime.checkpoints[0]
        self.assertEqual(set(checkpoint), {'config', 'checkpoint_dir', 'eval', 'use_deepspeed'})
        self.assertEqual(checkpoint['checkpoint_dir'], str(self.model_dir))
        self.assertIs(checkpoint['eval'], True)
        self.assertIs(checkpoint['use_deepspeed'], False)
        self.assertIs(self.validate(bundle), bundle.model)
        self.assertEqual(bundle.file_hashes, tuple(sorted(synthesis.MODEL_SHA256.items())))
        self.assertEqual(bundle.model_revision, synthesis.MODEL_REVISION)

    def test_bad_checkpoint_hash_stops_before_imported_model_construction(self):
        self.verify.side_effect = ValueError('checkpoint_hash_mismatch')
        with self.assertRaisesRegex(ValueError, 'checkpoint_hash_mismatch'):
            self.prepare()
        self.assertEqual(self.runtime.calls, [])
        self.runtime.torch.cuda.is_available.assert_not_called()

    def test_infinite_config_defaults_have_stable_identity_and_detect_changes(self):
        bundle = self.prepare()
        self.assertEqual(bundle.model.config.training_limit, float('inf'))
        first = synthesis._config_identity(bundle.model.config)
        self.assertEqual(first, synthesis._config_identity(bundle.model.config))
        self.assertEqual(first, bundle.loaded_config_sha256)
        self.assertIs(self.validate(bundle), bundle.model)
        bundle.model.config.training_limit = 100
        self.assertNotEqual(first, synthesis._config_identity(bundle.model.config))
        with self.assertRaisesRegex(ValueError, 'invalid_preloaded_cpu_model_config'):
            self.validate(bundle)

    def test_provenance_rejects_wrong_bundle_path_revision_hashes_and_model_type(self):
        bundle = self.prepare()
        wrong_hashes = dict(bundle.file_hashes)
        wrong_hashes['model.pth'] = '0' * 64
        class DifferentModel(self.runtime.Model):
            pass
        candidates = (
            object(),
            replace(bundle, model_dir=str(self.model_dir.parent / 'different-model')),
            replace(bundle, model_revision='wrong-revision'),
            replace(bundle, file_hashes=tuple(sorted(wrong_hashes.items()))),
            replace(bundle, config_file_sha256='0' * 64),
            replace(bundle, model=DifferentModel(bundle.model.config)),
        )
        for candidate in candidates:
            with self.subTest(candidate_type=type(candidate).__name__), self.assertRaisesRegex(
                    ValueError, 'invalid_preloaded_cpu_model_identity'):
                self.validate(candidate)

    def test_constructor_rejects_untyped_preload_before_allocating_a_worker(self):
        with patch.object(synthesis, 'ThreadPoolExecutor') as executor:
            with self.assertRaisesRegex(ValueError, 'invalid_preloaded_cpu_model_identity'):
                synthesis.ResidentVoice(Path('unused'), self.model_dir, preloaded_cpu_model=object())
        executor.assert_not_called()

    def test_configuration_mutations_and_fingerprint_mismatch_are_rejected(self):
        bundle = self.prepare()
        with self.assertRaisesRegex(ValueError, 'invalid_preloaded_cpu_model_config'):
            self.validate(replace(bundle, loaded_config_sha256='0' * 64))
        bundle.model.config.tokenizer = 'mutated-after-preparation'
        with self.assertRaisesRegex(ValueError, 'invalid_preloaded_cpu_model_config'):
            self.validate(bundle)
        bundle.model.config.tokenizer = 'loaded'
        bundle.model.config.audio.output_sample_rate = 16000
        with self.assertRaisesRegex(ValueError, 'invalid_preloaded_cpu_model_config'):
            self.validate(bundle)
        bundle.model.config = object()
        with self.assertRaisesRegex(ValueError, 'invalid_preloaded_cpu_model_config'):
            self.validate(bundle)

    def test_non_cpu_parameters_buffers_and_empty_model_are_rejected(self):
        bundle = self.prepare()
        for tensor in bundle.model.parameter_tensors + bundle.model.buffer_tensors:
            tensor.device.type = 'cuda'
            with self.assertRaisesRegex(ValueError, 'preloaded_model_must_be_cpu'):
                self.validate(bundle)
            tensor.device.type = 'cpu'
        bundle.model.parameter_tensors.clear()
        bundle.model.buffer_tensors.clear()
        with self.assertRaisesRegex(ValueError, 'preloaded_cpu_model_has_no_tensors'):
            self.validate(bundle)


class CpuModelReuseTests(RuntimeFixture, unittest.IsolatedAsyncioTestCase):
    async def test_reuse_rechecks_full_hashes_but_never_rebuilds_or_reloads(self):
        bundle = self.prepare()
        self.allow_runtime_cuda()
        voice = synthesis.ResidentVoice(Path('unused-profile'), self.model_dir,
                                         'raw', streaming=True, preloaded_cpu_model=bundle)
        try:
            await voice.start()
            self.assertTrue(voice.ready)
            self.assertIs(voice.model, bundle.model)
            self.assertEqual(self.verify.call_count, 2)
            self.assertEqual(self.runtime.calls.count('construct'), 1)
            self.assertEqual(self.runtime.calls.count('checkpoint'), 1)
            self.assertEqual(self.runtime.calls[-3:], ['config', 'cuda', 'conditioning'])
            self.assertIn('checkpoint_sha256', voice.startup_timings)
            self.assertIn('preloaded_cpu_model_validation', voice.startup_timings)
            self.assertEqual(voice.startup_timings['model_construction'], 0)
            self.assertEqual(voice.startup_timings['checkpoint_load'], 0)
            with self.assertRaisesRegex(ValueError, 'preloaded_model_must_be_cpu'):
                self.validate(bundle)  # This model now belongs to the first GPU owner.
        finally:
            await voice.close()

    async def test_restore_hash_failure_does_not_transfer_or_condition_prepared_model(self):
        bundle = self.prepare()
        self.allow_runtime_cuda()
        self.verify.side_effect = ValueError('changed_checkpoint_hash')
        voice = synthesis.ResidentVoice(Path('unused-profile'), self.model_dir,
                                         preloaded_cpu_model=bundle)
        try:
            with self.assertRaisesRegex(ValueError, 'changed_checkpoint_hash'):
                await voice.start()
            self.assertFalse(voice.ready)
            self.assertIsNone(voice.worker)
            self.assertNotIn('cuda', self.runtime.calls)
            self.assertNotIn('conditioning', self.runtime.calls)
        finally:
            await voice.close()

    async def test_default_loader_still_constructs_loads_transfers_and_conditions(self):
        self.allow_runtime_cuda()
        voice = synthesis.ResidentVoice(Path('unused-profile'), self.model_dir)
        try:
            await voice.start()
            self.assertTrue(voice.ready)
            self.assertEqual(self.verify.call_count, 1)
            self.assertEqual(self.runtime.calls,
                             ['verify_hashes', 'config', 'construct', 'checkpoint', 'cuda', 'conditioning'])
            self.assertNotIn('preloaded_cpu_model_validation', voice.startup_timings)
        finally:
            await voice.close()


if __name__ == '__main__':
    unittest.main()
