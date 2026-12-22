# Isolated Azmo voice effects

Source: [timothybarry/Azmo-Testbench](https://github.com/timothybarry/Azmo-Testbench),
revision `7f2881686b8c5d5baafe045ab174a32f215f4fb6`.
The upstream MIT license and copyright are retained in `LICENSE`.

Imported only the whole-clip kernels from:

- `src/azmo_mind/adapters/stage/demon_dsp.py`
- `src/azmo_mind/adapters/stage/pitch_guard.py`

Adaptations: replaced application imports with the small interfaces in
`compat.py`; passed the private profile's tone weight directly instead of
reading the upstream global vocabulary; removed the unused streamed-piece
Stage wrappers and their Clip dependency. The actual effect algorithms are
unchanged. `GainAnchor` and the default `PitchGuardConfig` values come from
upstream `core/audio.py` and `config.py`. No character pack, reference audio,
body control, memory, planner, model weights or upstream launcher is included.

The experimental `REGISTER_AWARE` and `GROWL_FOLLOWS_PITCH` switches remain off,
matching this upstream revision. The original comments describe known
tradeoffs; importing these files does not establish perceptual improvement.

`voice_effects.py` validates configuration and audio, requires installed effect
dependencies when enabled, and creates a separate gain anchor for each reply.
It processes complete XTTS text chunks before PCM packetization. It does not
use the upstream streaming seam/crossfade path. An additional safety gain can
only decrease over a reply to keep output within 0.95 peak without repeatedly
boosting quieter chunks.

Dependencies are pinned separately in `voice-effects-requirements.txt`.
Pedalboard is GPLv3; pyworld is MIT. They are installed dependencies, not copied
into this directory. See the upstream `docs/THIRD_PARTY_LICENSES.md` for its
dependency inventory; preserve applicable notices when distributing packages.
