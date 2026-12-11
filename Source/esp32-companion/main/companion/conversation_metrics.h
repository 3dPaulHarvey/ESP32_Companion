#pragma once

#include <array>
#include <cstdint>

namespace CompanionConversation {
struct Turn {
    unsigned number = 0;
    unsigned input_bytes = 0, input_chunks = 0;
    unsigned upload_ms = 0, max_send_ms = 0, slow_sends = 0;
    bool input_ended = false, turn_complete = false, interrupted = false;
    unsigned audio_bytes = 0, audio_chunks = 0, played_samples = 0, duration_ms = 0;
    unsigned rms = 0, peak = 0, clipped = 0, playback_ms = 0;
    // Offsets from this turn's upload start; zero means not observed.
    unsigned first_audio_ms = 0, generation_complete_ms = 0, turn_complete_ms = 0, playback_start_ms = 0;
    unsigned end_to_playback_ms = 0, underruns = 0;
};

// Retain recent diagnostics in constant memory. This capacity is not a turn
// limit. Current and next (barge-in) input always occupy different records.
struct Metrics {
    static constexpr unsigned kRecentTurns = 8;
    std::array<Turn, kRecentTurns> turns{};
    std::uint64_t input_bytes = 0, played_samples = 0;

    // Callers validate that the logical turn number is nonzero.
    constexpr Turn& ForTurn(unsigned number) {
        auto& turn = turns[(number - 1) % turns.size()];
        if (turn.number != number) { turn = {}; turn.number = number; }
        return turn;
    }
    constexpr void RecordInput(unsigned number, unsigned bytes) {
        auto& turn = ForTurn(number);
        turn.input_bytes += bytes;
        ++turn.input_chunks;
        input_bytes += bytes;
    }
    constexpr void RecordPlayback(unsigned number, unsigned samples) {
        auto& turn = ForTurn(number);
        played_samples = played_samples - turn.played_samples + samples;
        turn.played_samples = samples;
    }
};
}  // namespace CompanionConversation
