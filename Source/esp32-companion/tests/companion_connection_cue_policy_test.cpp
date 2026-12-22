#include "../main/companion/connection_cue_policy.h"
#include "../main/companion/barge_in_policy.h"

namespace {
using companion_connection_cue::Policy;
constexpr bool OnlyAfterAcceptedInput() {
    Policy p; p.Begin(12, true);
    return !p.Pending(12, false, false, true) && !p.Pending(12, false, true, true) &&
        p.Pending(12, true, true, true);
}
constexpr bool NoWarmFollowup() {
    Policy p; p.Begin(12, false); return !p.Pending(12, true, true, true);
}
constexpr bool OncePerFreshConversation() {
    Policy p; p.Begin(12, true);
    if (!p.Pending(12, true, true, true)) return false;
    p.Played();
    if (p.Pending(12, true, true, true)) return false;
    p.Begin(13, true); return p.Pending(13, true, true, true);
}
constexpr bool QuietNeverSpeaks() {
    Policy p; p.Begin(12, true);
    return !p.Pending(12, true, false, true) && !p.Pending(12, true, true, true);
}
constexpr bool ReadyAnswerOrFailureWins() {
    Policy p; p.Begin(12, true);
    return !p.Pending(12, true, true, false) && !p.Pending(12, true, true, true);
}
constexpr bool CancelDropsPending() {
    Policy p; p.Begin(12, true); p.Cancel(); return !p.Pending(12, true, true, true);
}
constexpr bool OldCaptureCannotAnnounceNewSession() {
    Policy p; p.Begin(13, true);
    return !p.Pending(12, true, true, true) && p.Pending(13, true, true, true);
}
static_assert(OnlyAfterAcceptedInput());
static_assert(NoWarmFollowup());
static_assert(OncePerFreshConversation());
static_assert(QuietNeverSpeaks());
static_assert(ReadyAnswerOrFailureWins());
static_assert(CancelDropsPending());
static_assert(OldCaptureCannotAnnounceNewSession());
static_assert(companion_connection_cue::kMaxSamples == 36000);
static_assert(companion_connection_cue::kWriteSamples * 1000 / companion_connection_cue::kSampleRate == 20);
static_assert(companion_connection_cue::kTailSamples * 1000 / companion_connection_cue::kSampleRate > 60);
static_assert(companion_connection_cue::kWakeQuietUs / 1000 <= companion_barge::kWarmupMs);
static_assert(companion_connection_cue::SuppressResidualEcho(149999, 150000, false));
static_assert(!companion_connection_cue::SuppressResidualEcho(150000, 150000, false));
static_assert(!companion_connection_cue::SuppressResidualEcho(10, 150000, true));
}
