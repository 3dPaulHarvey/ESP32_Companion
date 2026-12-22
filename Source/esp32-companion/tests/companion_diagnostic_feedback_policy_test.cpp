#include "../main/companion/diagnostic_feedback_policy.h"
#include <array>

namespace {
using namespace companion_feedback;

constexpr bool FailureCategories() {
    for (const auto reason : {"wifi_required", "wifi_lost", "time_sync_failed", "credential_required",
        "invalid_temporary_credential", "client_init_failed", "writer_init_failed", "tls_init_failed",
        "https_open_failed", "header_failed", "headers_failed", "unexpected_http_status", "unexpected_headers",
        "response_read_failed", "invalid_session_response", "session_window_too_short", "websocket_init_failed",
        "websocket_config_failed", "websocket_upgrade_failed", "websocket_read_failed", "setup_send_failed",
        "setup_timeout", "bridge_status_send_failed", "audio_upload_timeout", "audio_send_failed", "audio_end_failed",
        "voice_interrupt_send_failed", "pong_send_failed", "prompt_send_failed", "close_send_failed", "close_timeout",
        "partial_frame_timeout", "unexpected_server_close", "unexpected_close_code", "write_stream_aborted", "session_timeout"}) {
        if (ClassifyFailure(reason) != ErrorTone::Network || std::string_view(FailureLabel(reason)).size() > 15) return false;
    }
    for (const auto reason : {"synthesis_queue_timeout", "synthesis_timeout", "synthesis_busy", "synthesis_failed",
        "rate_limited", "busy", "allocation_failed", "playback_failed", "playback_task_failed", "read_error",
        "vad_allocation_failed", "capture_timeout", "capture_unavailable", "followup_capture_unavailable",
        "reference_discontinuity", "invalid_bridge_message", "a_future_unknown_failure"}) {
        if (ClassifyFailure(reason) != ErrorTone::VoiceService || std::string_view(FailureLabel(reason)).size() > 15) return false;
    }
    for (const auto reason : {"first_audio_timeout", "response_stalled", "generation_timeout", "completion_timeout",
        "empty_audio_turn", "empty_output_transcription", "response_timeout", "turn_timeout", "incomplete_live_turn"}) {
        if (ClassifyFailure(reason) != ErrorTone::NoReply || std::string_view(FailureLabel(reason)).size() > 15) return false;
    }
    return true;
}

constexpr bool NormalLifecycleIsQuiet() {
    for (const auto reason : {"", "ok", "success", "verified", "complete", "completed", "ready", "quiet_timeout",
        "idle_timeout", "no_speech", "silence", "silent", "speech_timeout", "session_limit", "turn_limit",
        "provider_going_away", "interrupted", "cancelled", "capture_cancelled", "user_canceled", "speech_end",
        "utterance_limit", "monitor_timeout"}) {
        if (ClassifyFailure(reason) != ErrorTone::None || std::string_view(FailureLabel(reason)) != "") return false;
    }
    return ToneSamples(ErrorTone::None) == 0 && ToneSample(ErrorTone::None, 0) == 0;
}

constexpr bool ToneBounds(ErrorTone tone) {
    const auto samples = ToneSamples(tone);
    if (!samples || samples > kMaxToneSamples || samples > kToneSampleRate / 3) return false;
    const auto pattern = Pattern(tone);
    const unsigned beep = pattern.beep_ms * kToneSampleRate / 1000;
    const unsigned gap = pattern.gap_ms * kToneSampleRate / 1000;
    std::int16_t previous = 0;
    for (std::size_t i = 0; i < samples; ++i) {
        const auto value = ToneSample(tone, i);
        if (value < -kTonePeak || value > kTonePeak || value - previous > 220 || previous - value > 220) return false;
        previous = value;
    }
    for (unsigned pulse = 0; pulse < pattern.count; ++pulse) {
        const auto start = pulse * (beep + gap);
        if (ToneSample(tone, start) || ToneSample(tone, start + beep - 1)) return false;
        bool audible = false;
        for (unsigned i = 0; i < beep; ++i) audible |= ToneSample(tone, start + i) != 0;
        if (!audible) return false;
        if (pulse + 1 < pattern.count) {
            for (unsigned i = 0; i < gap; ++i) if (ToneSample(tone, start + beep + i)) return false;
        }
    }
    const auto tail = samples - kToneTailMs * kToneSampleRate / 1000;
    for (auto i = tail; i <= samples + 3; ++i) if (ToneSample(tone, i)) return false;
    return true;
}

constexpr bool FillCannotOverrun() {
    std::array<std::int16_t, kMaxToneSamples + 2> buffer{};
    buffer.front() = 123; buffer.back() = 456;
    if (FillTone(ErrorTone::VoiceService, buffer.data() + 1, kMaxToneSamples - 1)) return false;
    for (std::size_t i = 1; i < buffer.size() - 1; ++i) if (buffer[i]) return false;
    if (!FillTone(ErrorTone::VoiceService, buffer.data() + 1, kMaxToneSamples)) return false;
    if (buffer.front() != 123 || buffer.back() != 456) return false;
    return !FillTone(ErrorTone::None, buffer.data(), buffer.size()) &&
        !FillTone(ErrorTone::Network, nullptr, kMaxToneSamples);
}

static_assert(FailureCategories());
static_assert(NormalLifecycleIsQuiet());
static_assert(ToneBounds(ErrorTone::Network));
static_assert(ToneBounds(ErrorTone::NoReply));
static_assert(ToneBounds(ErrorTone::VoiceService));
static_assert(FillCannotOverrun());
static_assert(kTonePeak < 2000);
static_assert(Pattern(ErrorTone::Network).count == 2 && Pattern(ErrorTone::VoiceService).count == 3);
static_assert(Pattern(ErrorTone::NoReply).hz[0] > Pattern(ErrorTone::NoReply).hz[1]);
static_assert(std::string_view(FailureLabel("synthesis_queue_timeout")) == "Voice busy");
static_assert(std::string_view(FailureLabel("first_audio_timeout")) == "Reply timeout");
static_assert(std::string_view(FailureLabel("empty_output_transcription")) == "No usable reply");
}  // namespace
