#include "../main/companion/response_recovery_policy.h"

namespace {
using companion_response::Failure;
using companion_response::Watchdog;
constexpr bool ListeningHasNoReplyDeadline() {
    Watchdog w;
    w.Observe(50000000, 0, false, false);
    return w.Check(90000000) == Failure::None;
}
constexpr bool MetadataDoesNotExtendFirstAudio() {
    Watchdog w; w.Start(1000000);
    for (std::int64_t now = 2000000; now < 13000000; now += 1000000)
        w.Observe(now, 0, false, false);
    return w.Check(12999999) == Failure::None && w.Check(13000000) == Failure::FirstAudio;
}
constexpr bool OnlyNewPcmRefreshesStall() {
    Watchdog w; w.Start(0); w.Observe(1000000, 100, false, false);
    w.Observe(8000000, 100, false, false);
    if (w.Check(9000000) != Failure::AudioStall) return false;
    w.Observe(8500000, 200, false, false);
    return w.Check(16499999) == Failure::None && w.Check(16500000) == Failure::AudioStall;
}
constexpr bool ProgressCannotExtendGenerationForever() {
    Watchdog w; w.Start(0);
    for (std::int64_t now = 1000000; now <= 25000000; now += 1000000)
        w.Observe(now, static_cast<unsigned>(now), false, false);
    return w.Check(24999999) == Failure::None && w.Check(25000000) == Failure::Generation;
}
constexpr bool BridgeCompletionIsBounded() {
    Watchdog w; w.Start(0); w.Observe(2000000, 960000, true, false);
    return w.Check(4999999) == Failure::None && w.Check(5000000) == Failure::Completion;
}
constexpr bool NativeCompletionAllowsBufferedAudio() {
    Watchdog w(true); w.Start(0); w.Observe(2000000, 480000, true, false);
    return w.Check(14999999) == Failure::None && w.Check(15000000) == Failure::Completion;
}
constexpr bool CompletedResponseDoesNotTimeoutPlayback() {
    Watchdog w; w.Start(0); w.Observe(3000000, 960000, true, true);
    return w.Check(90000000) == Failure::None;
}
constexpr bool EmptyGenerationFailsImmediately() {
    Watchdog w; w.Start(0); w.Observe(1000, 0, true, false);
    return w.Check(1000) == Failure::Empty;
}
constexpr bool InterruptionAllowsEmptyBoundary() {
    Watchdog w(true); w.Start(0); w.Observe(1000, 0, false, false, true);
    if (w.Check(1000) != Failure::None || w.Check(3001000) != Failure::Completion) return false;
    w.Observe(3001000, 0, false, true, true);
    return w.Check(90000000) == Failure::None;
}
constexpr bool UnheardReplacementDoesNotResetFirstDeadline() {
    Watchdog w; w.Start(0); w.Observe(4000000, 1000, false, false, true);
    w.DiscardUnheard(); w.Observe(11000000, 0, false, false);
    return w.Check(11999999) == Failure::None && w.Check(12000000) == Failure::FirstAudio;
}
static_assert(ListeningHasNoReplyDeadline());
static_assert(MetadataDoesNotExtendFirstAudio());
static_assert(OnlyNewPcmRefreshesStall());
static_assert(ProgressCannotExtendGenerationForever());
static_assert(BridgeCompletionIsBounded());
static_assert(NativeCompletionAllowsBufferedAudio());
static_assert(CompletedResponseDoesNotTimeoutPlayback());
static_assert(EmptyGenerationFailsImmediately());
static_assert(InterruptionAllowsEmptyBoundary());
static_assert(UnheardReplacementDoesNotResetFirstDeadline());
}  // namespace
