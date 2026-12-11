#include "../main/companion/speech_endpoint_policy.h"
#include "../main/audio/stream_buffer_policy.h"

#include <array>

namespace {
using namespace companion_endpoint;

constexpr Policy Frames(unsigned count, bool speech) {
    Policy policy;
    for (unsigned i = 0; i < count; ++i) policy.Feed(speech);
    return policy;
}
constexpr bool QuietEndsExactly() {
    auto policy = Frames(kQuietMs / kFrameMs - 1, false);
    if (policy.finished() || policy.speech_started()) return false;
    if (policy.Feed(false) != Decision::Quiet || policy.duration_ms() != kQuietMs) return false;
    return policy.Feed(true) == Decision::Quiet && policy.frames() == kQuietMs / kFrameMs && !policy.speech_started();
}
constexpr bool NoiseDoesNotStartSpeech() {
    Policy policy;
    for (unsigned i = 0; i < kQuietMs / kFrameMs; ++i) policy.Feed(i % 2 == 0);
    return policy.decision() == Decision::Quiet && !policy.speech_started() && policy.longest() == 1;
}
constexpr bool SpeechStartsOnce() {
    auto policy = Frames(kMinimumSpeechFrames - 1, true);
    if (policy.speech_started() || policy.finished()) return false;
    if (policy.Feed(true) != Decision::SpeechStarted || !policy.speech_started() || policy.finished()) return false;
    return policy.Feed(true) == Decision::Listening && policy.speech_started();
}
constexpr bool PausesDoNotEndEarly() {
    auto policy = Frames(kMinimumSpeechFrames, true);
    for (unsigned i = 0; i < kSilenceMs / kFrameMs - 1; ++i) {
        if (policy.Feed(false) != Decision::Listening) return false;
    }
    if (policy.Feed(true) != Decision::Listening || policy.silence_frames() != 0) return false;
    for (unsigned i = 0; i < kSilenceMs / kFrameMs - 1; ++i) policy.Feed(false);
    if (policy.Feed(false) != Decision::SpeechEnded || !policy.speech_started()) return false;
    const auto frames = policy.frames();
    return policy.Feed(true) == Decision::SpeechEnded && policy.frames() == frames;
}
constexpr bool LateSpeechIsAccepted() {
    auto policy = Frames(kQuietMs / kFrameMs - kMinimumSpeechFrames, false);
    for (unsigned i = 0; i < kMinimumSpeechFrames - 1; ++i) policy.Feed(true);
    return policy.Feed(true) == Decision::SpeechStarted && policy.duration_ms() == kQuietMs && !policy.finished();
}
constexpr bool AcceptedSpeechHasAbsoluteBound() {
    auto policy = Frames(kMaximumDurationMs / kFrameMs - 1, true);
    if (policy.finished()) return false;
    if (policy.Feed(true) != Decision::Limit || policy.duration_ms() != kMaximumDurationMs || !policy.speech_started()) return false;
    return policy.Feed(false) == Decision::Limit && policy.frames() * kFrameSamples == kMaximumSamples;
}
constexpr bool LateSpeechKeepsItsUtteranceBudget() {
    // One stored value represents one PCM frame, preserving the actual
    // publisher's pre-roll/capacity behavior without a large constexpr buffer.
    std::array<std::int16_t, kMaximumDurationMs / kFrameMs> pcm{};
    std::array<std::int16_t, kPreRollFrames> pre_roll{};
    companion_audio::QuestionPublisher publisher(pcm.data(), pcm.size(), pre_roll.data(), pre_roll.size());
    Policy policy;
    while (!policy.finished()) {
        const bool speech = policy.frames() >= kQuietMs / kFrameMs - kMinimumSpeechFrames;
        const std::int16_t frame = speech ? 1 : 0;
        policy.Feed(speech);
        if (!publisher.Feed(&frame, 1, policy.speech_started())) return false;
        if (policy.utterance_duration_ms() != publisher.published() * kFrameMs) return false;
        if (policy.duration_ms() < kQuietMs && publisher.published() != 0) return false;
    }
    if (policy.decision() != Decision::Limit || publisher.published() != pcm.size()) return false;
    if (policy.duration_ms() != kQuietMs + kMaximumDurationMs - kPreRollMs) return false;
    // The retained prefix includes 120 ms of pre-speech audio, then the voice.
    for (unsigned i = 0; i < pcm.size(); ++i) {
        if (pcm[i] != (i < kPreRollFrames - kMinimumSpeechFrames ? 0 : 1)) return false;
    }
    return policy.duration_ms() < kCaptureDeadlineMs && policy.Feed(false) == Decision::Limit;
}
constexpr bool LateSpeechEndsAfterSilence() {
    auto policy = Frames(kQuietMs / kFrameMs - kMinimumSpeechFrames, false);
    for (unsigned i = 0; i < kMinimumSpeechFrames; ++i) policy.Feed(true);
    for (unsigned i = 0; i < kSilenceMs / kFrameMs - 1; ++i) {
        if (policy.Feed(false) != Decision::Listening) return false;
    }
    return policy.Feed(false) == Decision::SpeechEnded && policy.duration_ms() == kQuietMs + kSilenceMs &&
        policy.utterance_duration_ms() == kPreRollMs + kSilenceMs;
}
constexpr bool MinimumRunStillRequired() {
    Policy policy;
    for (unsigned i = 0; i < kMinimumSpeechFrames * 2; ++i) policy.Feed(i % 2 == 0);
    if (policy.speech_started()) return false;
    for (unsigned i = 0; i < kMinimumRunFrames - 1; ++i) policy.Feed(true);
    return !policy.speech_started() && policy.Feed(true) == Decision::SpeechStarted;
}
static_assert(kFrameSamples == 320 && kPreRollFrames == 16 && kMaximumSamples == 160000);
static_assert(kQuietMs == 10000 && kCaptureDeadlineMs == 22500);
static_assert(!Policy{}.finished() && !Policy{}.speech_started() && Policy{}.duration_ms() == 0);
static_assert(QuietEndsExactly());
static_assert(NoiseDoesNotStartSpeech());
static_assert(SpeechStartsOnce());
static_assert(PausesDoNotEndEarly());
static_assert(LateSpeechIsAccepted());
static_assert(AcceptedSpeechHasAbsoluteBound());
static_assert(LateSpeechKeepsItsUtteranceBudget());
static_assert(LateSpeechEndsAfterSilence());
static_assert(MinimumRunStillRequired());
}  // namespace
