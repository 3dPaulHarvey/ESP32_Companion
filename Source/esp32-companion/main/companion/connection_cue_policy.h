#pragma once

#include <cstdint>

namespace companion_connection_cue {

// A new physical conversation may announce its first connection wait once.
// Listening/capture and warm followups never acquire this announcement.
class Policy {
public:
    constexpr void Begin(std::uint32_t request, bool fresh_session) {
        request_ = fresh_session ? request : 0;
    }
    constexpr bool Pending(std::uint32_t request, bool capture_finished,
                           bool accepted, bool waiting) {
        if (!request_ || request != request_) return false;
        if (!waiting || (capture_finished && !accepted)) { request_ = 0; return false; }
        return capture_finished && accepted;
    }
    constexpr void Played() { request_ = 0; }
    constexpr void Cancel() { request_ = 0; }
private:
    std::uint32_t request_ = 0;
};

inline constexpr unsigned kSampleRate = 24000;
inline constexpr std::uint32_t kManualRequest = 0xffffffff;
inline constexpr unsigned kMaxSamples = kSampleRate * 3 / 2;
inline constexpr unsigned kWriteSamples = 480;  // 20 ms, preemptible between writes.
inline constexpr unsigned kTailSamples = 1920; // Drain the 60 ms DMA at natural EOF.
inline constexpr std::int64_t kWakeQuietUs = 150000;
constexpr bool SuppressResidualEcho(std::int64_t now_us, std::int64_t quiet_until_us, bool accepted) {
    return !accepted && now_us < quiet_until_us;
}

}  // namespace companion_connection_cue
