#pragma once

#include <cstddef>
#include <cstdint>

namespace companion_response {
inline constexpr std::int64_t kSetupTimeoutUs = 10000000;
inline constexpr std::int64_t kFirstAudioTimeoutUs = 12000000;
inline constexpr std::int64_t kAudioStallTimeoutUs = 8000000;
inline constexpr std::int64_t kGenerationTimeoutUs = 25000000;
inline constexpr std::int64_t kCompletionGraceUs = 3000000;

enum class Failure { None, FirstAudio, AudioStall, Generation, Completion, Empty };
constexpr const char* Reason(Failure failure) {
    switch (failure) {
        case Failure::None: return "verified";
        case Failure::FirstAudio: return "first_audio_timeout";
        case Failure::AudioStall: return "response_stalled";
        case Failure::Generation: return "generation_timeout";
        case Failure::Completion: return "completion_timeout";
        case Failure::Empty: return "empty_audio_turn";
    }
    return "invalid_response_state";
}

// Starts only after input EOF, never during the unchanged listening window.
// Status/usage/transcript traffic cannot refresh this watchdog. Only additional
// decoded PCM advances audio progress; hard generation time never extends.
class Watchdog {
public:
    explicit constexpr Watchdog(bool native_playback_boundary = false)
        : native_playback_boundary_(native_playback_boundary) {}
    constexpr void Start(std::int64_t now) {
        started_ = progress_ = now; active_ = true;
        DiscardUnheard();
    }
    constexpr void Observe(std::int64_t now, std::size_t bytes, bool generated, bool complete, bool interrupted = false) {
        if (!active_) return;
        if (bytes > bytes_) progress_ = now;
        bytes_ = bytes;
        if ((generated || interrupted) && !boundary_started_) {
            boundary_started_ = true;
            boundary_deadline_ = now + kCompletionGraceUs;
            // Gemini may delay turnComplete until its estimated playback end.
            // Our bridge instead emits generationComplete and turnComplete together.
            if (native_playback_boundary_ && !interrupted)
                boundary_deadline_ += static_cast<std::int64_t>(bytes) * 1000000 / 48000;
        }
        generated_ = generated_ || generated;
        interrupted_ = interrupted_ || interrupted;
        complete_ = complete_ || complete;
    }
    constexpr void DiscardUnheard() {
        bytes_ = 0; generated_ = complete_ = interrupted_ = boundary_started_ = false;
        boundary_deadline_ = 0;
        // Preserve the original EOF deadline across automatic VAD replacement.
    }
    constexpr Failure Check(std::int64_t now) const {
        if (!active_ || complete_) return Failure::None;
        if (generated_ && !bytes_ && !interrupted_) return Failure::Empty;
        if (boundary_started_) return now >= boundary_deadline_ ? Failure::Completion : Failure::None;
        if (now - started_ >= kGenerationTimeoutUs) return Failure::Generation;
        if (!bytes_) return now - started_ >= kFirstAudioTimeoutUs ? Failure::FirstAudio : Failure::None;
        return now - progress_ >= kAudioStallTimeoutUs ? Failure::AudioStall : Failure::None;
    }
private:
    bool native_playback_boundary_ = false, active_ = false, generated_ = false;
    bool complete_ = false, interrupted_ = false, boundary_started_ = false;
    std::int64_t started_ = 0, progress_ = 0, boundary_deadline_ = 0;
    std::size_t bytes_ = 0;
};
}  // namespace companion_response
