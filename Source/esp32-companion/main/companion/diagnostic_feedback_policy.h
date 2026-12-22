#ifndef COMPANION_DIAGNOSTIC_FEEDBACK_POLICY_H
#define COMPANION_DIAGNOSTIC_FEEDBACK_POLICY_H

#include <cstddef>
#include <cstdint>
#include <string_view>

namespace companion_feedback {

enum class ErrorTone { None, Network, NoReply, VoiceService };

constexpr bool Contains(std::string_view text, std::string_view part) {
    return text.find(part) != std::string_view::npos;
}

// Called for completed operations, never for a transient status such as QUEUED.
// Silence, user cancellation, and ordinary session limits are normal lifecycle.
constexpr ErrorTone ClassifyFailure(std::string_view reason) {
    if (reason.empty() || reason == "ok" || reason == "success" || reason == "verified" ||
        reason == "complete" || reason == "completed" || reason == "ready" ||
        reason == "quiet_timeout" || reason == "idle_timeout" || reason == "no_speech" ||
        reason == "silence" || reason == "silent" || reason == "speech_timeout" ||
        reason == "session_limit" || reason == "turn_limit" || reason == "provider_going_away" ||
        reason == "speech_end" || reason == "utterance_limit" || reason == "monitor_timeout" ||
        reason == "interrupted" || Contains(reason, "cancelled") || Contains(reason, "canceled")) return ErrorTone::None;
    if (Contains(reason, "synthesis") || reason == "rate_limited" || reason == "busy")
        return ErrorTone::VoiceService;
    if (reason == "first_audio_timeout" || reason == "audio_stall" || reason == "generation_timeout" ||
        reason == "completion_timeout" || reason == "empty_audio_turn" ||
        reason == "empty_output_transcription" || reason == "response_timeout" ||
        reason == "response_stalled" || reason == "turn_timeout" || reason == "incomplete_live_turn")
        return ErrorTone::NoReply;
    if (Contains(reason, "wifi") || Contains(reason, "https") || Contains(reason, "tls") ||
        Contains(reason, "websocket") || Contains(reason, "credential") ||
        Contains(reason, "header") || Contains(reason, "http") || Contains(reason, "_send_failed") ||
        reason == "time_sync_failed" || reason == "setup_timeout" || reason == "close_timeout" ||
        reason == "partial_frame_timeout" || reason == "audio_upload_timeout" ||
        reason == "audio_end_failed" || reason == "response_read_failed" ||
        reason == "write_stream_aborted" || reason == "unexpected_server_close" ||
        reason == "unexpected_close_code" || reason == "session_timeout" ||
        reason == "session_window_too_short" || reason == "client_init_failed" ||
        reason == "writer_init_failed" || reason == "invalid_session_response") return ErrorTone::Network;
    // A new failure still gets one quiet generic service pattern, never speech.
    return ErrorTone::VoiceService;
}

constexpr const char* FailureLabel(std::string_view reason) {
    if (ClassifyFailure(reason) == ErrorTone::None) return "";
    if (reason == "cloud_prepare_timeout") return "Cloud timeout";
    if (reason == "cloud_prepare_unavailable") return "Voice offline";
    if (reason == "cloud_prepare_unauthorized") return "Device key";
    if (reason == "cloud_prepare_network") return "Cloud network";
    if (reason == "cloud_prepare_rate_limited") return "Voice busy";
    if (Contains(reason, "wifi")) return "Wi-Fi lost";
    if (Contains(reason, "credential")) return "Device key";
    if (reason == "time_sync_failed") return "Clock sync";
    if (reason == "synthesis_queue_timeout" || reason == "synthesis_busy" || reason == "rate_limited")
        return "Voice busy";
    if (reason == "synthesis_timeout") return "Voice timeout";
    if (reason == "synthesis_failed") return "Voice failed";
    if (reason == "empty_output_transcription" || reason == "empty_audio_turn") return "No usable reply";
    if (reason == "response_stalled" || reason == "audio_stall") return "Reply stalled";
    if (reason == "first_audio_timeout" || reason == "response_timeout") return "Reply timeout";
    if (reason == "playback_failed" || reason == "playback_task_failed") return "Audio failed";
    if (Contains(reason, "capture") || Contains(reason, "microphone")) return "Mic failed";
    if (ClassifyFailure(reason) == ErrorTone::Network) return "Connect failed";
    if (ClassifyFailure(reason) == ErrorTone::NoReply) return "Reply timeout";
    return "Service error";
}

inline constexpr unsigned kToneSampleRate = 24000;
inline constexpr std::int16_t kTonePeak = 1400;
inline constexpr unsigned kToneFadeSamples = kToneSampleRate * 6 / 1000;
// Longer than this board's 60 ms I2S DMA, so the tone is physically finished
// before the output owner releases it. Wake additionally ignores room decay.
inline constexpr unsigned kToneTailMs = 80;
inline constexpr std::int64_t kWakeQuietUs = 150000;
inline constexpr std::int64_t kToneCooldownUs = 2000000;

struct TonePattern {
    unsigned count = 0;
    unsigned hz[3] = {};
    unsigned beep_ms = 0;
    unsigned gap_ms = 0;
};

constexpr TonePattern Pattern(ErrorTone tone) {
    switch (tone) {
        case ErrorTone::Network: return {2, {350, 350, 0}, 70, 60};
        case ErrorTone::NoReply: return {2, {900, 650, 0}, 65, 55};
        case ErrorTone::VoiceService: return {3, {650, 650, 650}, 45, 45};
        default: return {};
    }
}

constexpr std::size_t ToneSamples(ErrorTone tone) {
    const auto pattern = Pattern(tone);
    return pattern.count ? (pattern.count * pattern.beep_ms + (pattern.count - 1) * pattern.gap_ms +
        kToneTailMs) * kToneSampleRate / 1000 : 0;
}
inline constexpr std::size_t kMaxToneSamples = ToneSamples(ErrorTone::VoiceService);

// A quiet triangle wave avoids a floating-point lookup table. Both ends of
// every beep ramp through zero over 6 ms to avoid sharp clicks.
constexpr std::int16_t ToneSample(ErrorTone tone, std::size_t index) {
    const auto pattern = Pattern(tone);
    const unsigned beep = pattern.beep_ms * kToneSampleRate / 1000;
    const unsigned gap = pattern.gap_ms * kToneSampleRate / 1000;
    for (unsigned i = 0; i < pattern.count; ++i) {
        if (index < beep) {
            const auto phase = static_cast<std::int32_t>((index * pattern.hz[i]) % kToneSampleRate);
            const auto rate = static_cast<std::int32_t>(kToneSampleRate);
            const auto wave = phase < rate / 4 ? 4 * phase : phase < 3 * rate / 4 ?
                2 * rate - 4 * phase : 4 * phase - 4 * rate;
            auto envelope = index < kToneFadeSamples ? index : kToneFadeSamples;
            if (beep - 1 - index < envelope) envelope = beep - 1 - index;
            return static_cast<std::int16_t>((wave * kTonePeak / rate) *
                static_cast<std::int32_t>(envelope) / static_cast<std::int32_t>(kToneFadeSamples));
        }
        if (index < beep + gap) return 0;
        index -= beep + gap;
    }
    return 0;
}

constexpr bool FillTone(ErrorTone tone, std::int16_t* destination, std::size_t capacity) {
    const auto count = ToneSamples(tone);
    if (!destination || !count || count > capacity) return false;
    for (std::size_t i = 0; i < count; ++i) destination[i] = ToneSample(tone, i);
    return true;
}

}  // namespace companion_feedback
#endif
