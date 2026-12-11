#include "../main/companion/live_barge_policy.h"

namespace {
using namespace companion_live_barge;
constexpr bool UploadInterruptsBeforeBoundary() {
    Handoff state;
    state.AcceptLocal();
    if (state.next_action() != NextAction::UploadPrefix || state.may_end_next_input()) return false;
    state.ObserveServer(true, false);
    if (!state.interrupted() || state.current_done(true, true) || state.may_end_next_input()) return false;
    state.ObserveServer(false, true);
    return state.next_action() == NextAction::StartNextTurn && state.may_end_next_input() &&
        state.current_done(true, true) && !state.current_done(true, false) && !state.current_done(false, true);
}
constexpr bool AlreadyCompleteDoesNotWaitForInterruptAck() {
    Handoff state;
    state.ObserveServer(false, true);
    state.AcceptLocal();
    return state.interrupted() && state.next_action() == NextAction::StartNextTurn;
}
constexpr bool GenerationCompletionDoesNotReleaseBoundary() {
    Handoff state;
    // generationComplete is deliberately not a Handoff event: the server's
    // logical turn can remain open while buffered speech is still playing.
    state.AcceptLocal();
    state.ObserveServer(false, false);
    return state.next_action() == NextAction::UploadPrefix && !state.current_done(true, true);
}
constexpr bool ServerOnlyInterruptHasNoInventedInput() {
    Handoff state;
    state.ObserveServer(true, false);
    if (!state.interrupted() || state.local() || state.next_action() != NextAction::None) return false;
    state.ObserveServer(false, true);
    return state.current_done(true, true) && state.next_action() == NextAction::None;
}
constexpr bool EveryBargeInCanStartTheNextTurn() {
    for (unsigned turn = 1; turn <= 200; ++turn) {
        Handoff state;
        state.AcceptLocal();
        if (!state.interrupted() || state.next_action() != NextAction::UploadPrefix || state.may_end_next_input()) return false;
        state.ObserveServer(false, true);
        if (state.next_action() != NextAction::StartNextTurn || !state.may_end_next_input() || !state.current_done(true, true)) return false;
    }
    return true;
}
constexpr bool PrefixTransferredExactlyOnce() {
    UploadCursor old_owner;
    constexpr std::size_t capacity = 160000;
    if (!old_owner.Valid(5120, capacity) || old_owner.Next(5120, false, 1000) != 640) return false;
    old_owner.Sent(640, 1000);
    if (old_owner.Next(5120, false, 40999) != 0) return false;
    old_owner.Sent(old_owner.Next(5120, false, 41000), 41000);
    auto next_owner = old_owner;
    if (next_owner.samples != 1280 || next_owner.started_us != 1000 || next_owner.next_send_us != 81000) return false;
    // Only the untransmitted suffix is now available, even though the producer
    // is finished and the previous server turn has completed.
    if (next_owner.Next(1440, true, 81000) != 160 || next_owner.EndReady(1440, true)) return false;
    next_owner.Sent(160, 81000);
    return next_owner.samples == 1440 && next_owner.EndReady(1440, true) &&
        next_owner.Next(1440, true, 100000) == 0;
}
constexpr bool CaptureEndingDuringOldDrainDoesNotSendEof() {
    Handoff state; state.AcceptLocal();
    UploadCursor input;
    input.Sent(640, 1);
    if (!input.EndReady(640, true) || state.may_end_next_input()) return false;
    state.ObserveServer(true, false);
    if (state.may_end_next_input()) return false;
    state.ObserveServer(false, true);
    return state.may_end_next_input() && input.EndReady(640, true);
}
constexpr bool FailedSendDoesNotAdvanceCursor() {
    UploadCursor input;
    const auto offered = input.Next(640, false, 500);
    // A failed transport send never calls Sent(). A session aborts; any
    // diagnostic inspection still reports zero accepted samples.
    return offered == 640 && input.samples == 0 && input.started_us == 0 && !input.EndReady(640, true);
}
constexpr bool BoundsAndShortCapture() {
    UploadCursor input;
    if (input.Valid(160001, 160000) || input.Next(320, false, 1) || input.EndReady(0, true)) return false;
    input.Sent(320, 1);
    return input.Valid(320, 160000) && !input.Valid(319, 160000) && input.EndReady(320, true);
}
constexpr bool OldBoundaryWaitsForSpeakerWithoutReadingNewReply() {
    Handoff state; state.AcceptLocal();
    if (!state.may_receive_current_response()) return false;
    state.ObserveServer(true, true);
    // A pending driver flush must be joined before the next receive. The new
    // reply may already be waiting even though the next EOF was withheld.
    return !state.may_receive_current_response() && !state.current_done(true, false) &&
        state.current_done(true, true) && state.next_action() == NextAction::StartNextTurn;
}
constexpr bool EarlyResponseKeepsTheSameInputCursor() {
    EarlyResponse response;
    UploadCursor input;
    input.Sent(640, 1);
    response.Observe(true, false, false);
    if (response.reset_ready(false)) return false;
    // Local EOF can become ready before the old interrupted response boundary.
    input.Sent(320, 40001);
    if (!input.EndReady(960, true) || !response.reset_ready(true) || !response.Reset()) return false;
    return !response.reset_ready(true) && response.discarded() == 1 && input.samples == 960 &&
        input.Next(960, true, 100000) == 0 && input.EndReady(960, true);
}
constexpr bool EarlyResponsesAreBoundedAndExcludeRealPlayback() {
    EarlyResponse response;
    response.Observe(true, true, false);
    if (response.reset_ready(true)) return false;
    response.Observe(true, false, true);
    if (response.reset_ready(true)) return false;
    for (unsigned i = 0; i < EarlyResponse::kMaximumDiscards; ++i) {
        response.Observe(true, false, false);
        if (!response.reset_ready(true) || !response.Reset()) return false;
    }
    response.Observe(true, false, false);
    return !response.Reset();
}
static_assert(UploadInterruptsBeforeBoundary());
static_assert(AlreadyCompleteDoesNotWaitForInterruptAck());
static_assert(GenerationCompletionDoesNotReleaseBoundary());
static_assert(ServerOnlyInterruptHasNoInventedInput());
static_assert(EveryBargeInCanStartTheNextTurn());
static_assert(PrefixTransferredExactlyOnce());
static_assert(CaptureEndingDuringOldDrainDoesNotSendEof());
static_assert(FailedSendDoesNotAdvanceCursor());
static_assert(BoundsAndShortCapture());
static_assert(OldBoundaryWaitsForSpeakerWithoutReadingNewReply());
static_assert(EarlyResponseKeepsTheSameInputCursor());
static_assert(EarlyResponsesAreBoundedAndExcludeRealPlayback());
}  // namespace
