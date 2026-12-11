#include "../main/companion/barge_in_policy.h"
#include "../main/audio/stream_buffer_policy.h"

namespace {
using namespace companion_barge;
constexpr Gate Warm() {
    Gate gate;
    for (unsigned i = 0; i < kWarmupMs / kFrameMs; ++i) gate.Feed(true);
    return gate;
}
constexpr bool FreshSustainedSpeech() {
    auto gate = Warm();
    if (gate.accepted()) return false;
    for (unsigned i = 0; i < kStartFrames - 1; ++i) gate.Feed(true);
    if (gate.accepted()) return false;
    return gate.Feed(true) == Decision::SpeechStarted && gate.accepted();
}
constexpr bool EchoBurstsDoNotAccumulate() {
    auto gate = Warm();
    for (unsigned i = 0; i < 1000; ++i) gate.Feed(i % 10 != 0);
    return !gate.accepted() && !gate.finished();
}
constexpr bool LateSpeechGetsFullUtterance() {
    auto gate = Warm();
    for (unsigned i = 0; i < 1000; ++i) gate.Feed(false);
    for (unsigned i = 0; i < kStartFrames; ++i) gate.Feed(true);
    if (!gate.accepted() || gate.finished()) return false;
    for (unsigned i = 16; i < kUtteranceMs / kFrameMs - 1; ++i) gate.Feed(true);
    return !gate.finished() && gate.Feed(true) == Decision::Limit;
}
constexpr bool PausesArePreserved() {
    auto gate = Warm();
    for (unsigned i = 0; i < kStartFrames; ++i) gate.Feed(true);
    for (unsigned i = 0; i < kSilenceMs / kFrameMs - 1; ++i) gate.Feed(false);
    if (gate.finished()) return false;
    gate.Feed(true);
    for (unsigned i = 0; i < kSilenceMs / kFrameMs - 1; ++i) gate.Feed(false);
    if (gate.finished()) return false;
    return gate.Feed(false) == Decision::SpeechEnded && gate.Feed(true) == Decision::SpeechEnded;
}
constexpr bool MonitorIsBounded() {
    Gate gate;
    for (unsigned i = 0; i < kMonitorMs / kFrameMs - 1; ++i) gate.Feed(false);
    return !gate.finished() && gate.Feed(false) == Decision::Timeout && !gate.accepted();
}
constexpr bool PrerollAndEndpointFitCapacity() {
    Gate gate;
    // Scale each frame to one sample for this compile-time capacity proof.
    int16_t pcm[500]{}, pre_roll[16]{}, frame[1]{7};
    companion_audio::QuestionPublisher publisher(pcm, 500, pre_roll, 16);
    while (!gate.finished()) {
        gate.Feed(true);
        if (!publisher.Feed(frame, 1, gate.accepted())) return false;
    }
    return gate.decision() == Decision::Limit && publisher.published() == 500;
}
static_assert(FreshSustainedSpeech());
static_assert(EchoBurstsDoNotAccumulate());
static_assert(LateSpeechGetsFullUtterance());
static_assert(PausesArePreserved());
static_assert(MonitorIsBounded());
static_assert(PrerollAndEndpointFitCapacity());
}  // namespace
