#include "../main/companion/conversation_metrics.h"

namespace {
using CompanionConversation::Metrics;

constexpr bool RingWrapPreservesTotalsAndRealTurnNumbers() {
    Metrics result;
    for (unsigned number = 1; number <= 100; ++number) {
        result.RecordInput(number, 1280);
        result.RecordPlayback(number, 2400);
        auto& current = result.ForTurn(number);
        if (current.number != number || current.input_bytes != 1280 || current.input_chunks != 1 || current.played_samples != 2400) return false;
    }
    if (result.input_bytes != 128000 || result.played_samples != 240000) return false;
    for (const auto& turn : result.turns)
        if (turn.number < 93 || turn.number > 100 || turn.input_chunks != 1) return false;
    return true;
}

constexpr bool NextBargePrefixSurvivesHistoryWrap() {
    Metrics result;
    for (unsigned number = 1; number <= 32; ++number) {
        auto& current = result.ForTurn(number);
        const auto already_sent = current.input_bytes;
        result.RecordInput(number, 640);
        current.input_ended = true;
        // The next input starts while the old response is still draining.
        result.RecordInput(number + 1, 1280);
        if (current.number != number || current.input_bytes != already_sent + 640 || !current.input_ended) return false;
        const auto& next = result.ForTurn(number + 1);
        if (next.input_bytes != 1280 || next.input_chunks != 1 || next.input_ended || next.played_samples) return false;
        result.RecordPlayback(number, 2400);
    }
    return result.input_bytes == 32 * 1920 && result.played_samples == 32 * 2400;
}

constexpr bool TotalsIncludePartialFailedTurns() {
    Metrics result;
    result.RecordInput(1, 1280);
    result.RecordPlayback(1, 2400);
    result.RecordPlayback(1, 2400); // Republishing does not double-count.
    result.RecordInput(2, 640);
    result.RecordPlayback(2, 480);
    return result.input_bytes == 1920 && result.played_samples == 2880;
}

constexpr bool CumulativeTotalsExceed32Bits() {
    Metrics result;
    result.input_bytes = result.played_samples = 0xffffffffULL;
    result.RecordInput(1, 1280);
    result.RecordPlayback(1, 2400);
    return result.input_bytes == 0xffffffffULL + 1280 && result.played_samples == 0xffffffffULL + 2400;
}

static_assert(RingWrapPreservesTotalsAndRealTurnNumbers());
static_assert(NextBargePrefixSurvivesHistoryWrap());
static_assert(TotalsIncludePartialFailedTurns());
static_assert(CumulativeTotalsExceed32Bits());
}  // namespace
