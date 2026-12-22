#pragma once

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include "question_audio_policy.h"
#include "response_recovery_policy.h"

namespace companion_live_barge {
// This cursor follows an input across the old response's interruption boundary.
// It is advanced only after a successful complete WebSocket write. Returning
// it with the captured audio prevents replaying its prefix on the next turn.
struct UploadCursor {
    std::size_t samples = 0;
    std::int64_t started_us = 0, next_send_us = 0;
    companion_response::Watchdog response;

    constexpr bool Valid(std::size_t available, std::size_t capacity) const {
        return samples <= available && available <= capacity;
    }
    constexpr std::size_t Next(std::size_t available, bool captured, std::int64_t now_us) const {
        if (available <= samples || now_us < next_send_us ||
            (!captured && available - samples < companion_question::kChunkSamples)) return 0;
        return std::min(companion_question::kChunkSamples, available - samples);
    }
    constexpr void Sent(std::size_t count, std::int64_t when_us) {
        samples += count;
        if (!started_us) started_us = when_us;
        next_send_us = when_us + static_cast<std::int64_t>(count) * 1000000 / 16000;
    }
    constexpr bool EndReady(std::size_t available, bool captured) const {
        return captured && samples != 0 && samples == available;
    }
};

enum class NextAction { None, UploadPrefix, StartNextTurn };

class Handoff {
public:
    constexpr void AcceptLocal() { local_ = true; }
    constexpr void ObserveServer(bool interrupted, bool turn_complete) {
        server_ = server_ || interrupted;
        complete_ = complete_ || turn_complete;
    }
    constexpr bool local() const { return local_; }
    constexpr bool interrupted() const { return local_ || server_; }
    constexpr NextAction next_action() const {
        if (!local_) return NextAction::None;
        return complete_ ? NextAction::StartNextTurn : NextAction::UploadPrefix;
    }
    // A new input can interrupt generation immediately, but its EOF must wait
    // until the prior logical response boundary has been consumed. Otherwise
    // a fast new reply could be appended to the old PCM buffer.
    constexpr bool may_end_next_input() const { return next_action() == NextAction::StartNextTurn; }
    constexpr bool may_receive_current_response() const { return !complete_ || !interrupted(); }
    constexpr bool current_done(bool input_ended, bool playback_done) const {
        return complete_ && input_ended && playback_done;
    }
private:
    bool local_ = false, server_ = false, complete_ = false;
};

// Automatic server VAD can generate and then interrupt an unheard candidate
// while one local capture is still being uploaded. Its completion is a reply
// boundary, not a request to record the user's same utterance again.
class EarlyResponse {
public:
    // Bound repeated unheard replacements within one input. This is separate
    // from the number of conversational turns, which is unrestricted.
    static constexpr unsigned kMaximumDiscards = 8;
    constexpr void Observe(bool interrupted, bool playback_started, bool local_interruption) {
        superseded_ = superseded_ || (interrupted && !playback_started && !local_interruption);
    }
    constexpr bool reset_ready(bool turn_complete) const { return superseded_ && turn_complete; }
    constexpr bool Reset() {
        if (!superseded_ || discarded_ >= kMaximumDiscards) return false;
        superseded_ = false;
        ++discarded_;
        return true;
    }
    constexpr unsigned discarded() const { return discarded_; }
private:
    bool superseded_ = false;
    unsigned discarded_ = 0;
};
}  // namespace companion_live_barge
