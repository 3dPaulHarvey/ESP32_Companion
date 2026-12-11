#pragma once

#include <cstddef>

namespace companion_barge {
inline constexpr unsigned kFrameMs = 20, kFrameSamples = 320;
inline constexpr unsigned kWarmupMs = 200, kStartFrames = 10;
inline constexpr unsigned kMonitorMs = 30000, kUtteranceMs = 10000, kSilenceMs = 600;
enum class Decision { Monitoring, SpeechStarted, Listening, SpeechEnded, Limit, Timeout };

// The monitor budget is independent of the new utterance budget. Requiring a
// fresh consecutive run prevents unrelated residual-echo bursts accumulating
// into a speech start over a long response.
class Gate {
public:
    constexpr Decision Feed(bool speech) {
        if (finished()) return decision_;
        ++frames_;
        if (!accepted_) {
            run_ = frames_ * kFrameMs <= kWarmupMs || !speech ? 0 : run_ + 1;
            if (run_ >= kStartFrames) {
                accepted_ = true;
                speech_frames_ = run_;
                // Publication starts with the full 320ms pre-roll, including
                // the accepted run. Count it against the 10s PCM capacity.
                utterance_frames_ = 16;
                decision_ = Decision::SpeechStarted;
            } else if (frames_ * kFrameMs >= kMonitorMs) decision_ = Decision::Timeout;
            return decision_;
        }
        ++utterance_frames_;
        if (speech) { ++speech_frames_; silence_ = 0; }
        else ++silence_;
        decision_ = silence_ * kFrameMs >= kSilenceMs ? Decision::SpeechEnded :
            utterance_frames_ * kFrameMs >= kUtteranceMs ? Decision::Limit : Decision::Listening;
        return decision_;
    }
    constexpr bool accepted() const { return accepted_; }
    constexpr bool finished() const { return decision_ == Decision::SpeechEnded || decision_ == Decision::Limit || decision_ == Decision::Timeout; }
    constexpr unsigned frames() const { return frames_; }
    constexpr unsigned speech_frames() const { return speech_frames_; }
    constexpr unsigned run() const { return run_; }
    constexpr Decision decision() const { return decision_; }
private:
    unsigned frames_ = 0, run_ = 0, silence_ = 0, utterance_frames_ = 0, speech_frames_ = 0;
    bool accepted_ = false;
    Decision decision_ = Decision::Monitoring;
};
}  // namespace companion_barge
