#pragma once
#include "sdkconfig.h"
#include <cstdint>

namespace CompanionSessionProbe {
enum class ConnectionPhase { Idle, TimeSync, Session, Transport, Setup, Ready, CloudWarmup };
void SetConnectionPhase(ConnectionPhase phase);
ConnectionPhase GetConnectionPhase();
struct LastDiagnosticResult {
    std::uint32_t sequence = 0;
    bool ok = false;
    int http = 0;
    char reason[48]{};
    char cleanup_reason[48] = "none";
};
LastDiagnosticResult GetLastDiagnosticResult();
std::uint32_t RetryRemainingMs(std::int64_t now_us);
void Initialize();
bool HandleSerialByte(char byte, std::int64_t now_us);
void Poll(std::int64_t now_us);
void PrintStatus();
#if CONFIG_COMPANION_STANDALONE
enum class CloudPrepareState { Idle, Warming, Ready, Failed };
struct CloudPrepareResult {
    CloudPrepareState state = CloudPrepareState::Idle;
    std::uint32_t sequence = 0;
    int http = 0;
    std::uint32_t elapsed_ms = 0, retry_ms = 0;
    char reason[48] = "idle";
};
// These requests never capture audio or mint a conversation credential. The
// existing TLS/session owner is held until a preparation task has cleaned up.
bool RequestCloudPrepare();
void CancelCloudPrepare();
CloudPrepareResult GetCloudPrepareResult();
bool CloudReady(std::int64_t now_us);
#endif
#if CONFIG_COMPANION_MICROPHONE_PREP
bool IsBusy();
bool IsConfigured();
bool AdmissionOpen(std::int64_t now_us);
void SetCalibrationGuard(bool active);
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
enum class VoiceStage { Idle, Connecting, Thinking, Queued, Synthesizing, Speaking, FollowupRequested, FollowupListening, LiveListening, WarmIdle, Finished };
bool RequestVoice();
VoiceStage GetVoiceStage();
void SetVoiceStage(VoiceStage stage);
void AcknowledgeVoice();
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
void SetQuestionCaptureGuard(bool active);
bool RequestQuestion(std::uint32_t capture_id);
void CancelQuestion();
bool QuestionCancelled();
#if CONFIG_COMPANION_FOLLOWUP
enum class ConversationOwner { Desktop, Standalone };
bool RequestConversation(std::uint32_t capture_id, ConversationOwner owner = ConversationOwner::Desktop);
// A live capture already owns its ID when this starts. The admitted session
// task obtains credentials/connects while that capture continues locally.
bool RequestLiveConversation(std::uint32_t capture_id, ConversationOwner owner = ConversationOwner::Standalone);
bool LiveConversationActive();
// Follow-ups and warm wakes reuse the current transport owner; they never
// start a second session request or retry an earlier question.
bool SubmitLiveCapture(std::uint32_t capture_id);
std::uint32_t TakeLiveCaptureId();
bool LastConversationSucceeded();
bool ConversationActive();
unsigned ConversationTurn();
void SetConversationStage(VoiceStage stage, unsigned turn);
void RequestFollowupCapture();
bool BeginFollowupCapture();
bool SubmitFollowupCapture(std::uint32_t capture_id);
std::uint32_t TakeFollowupCaptureId();
void HeartbeatConversation(std::int64_t now_us);
#if COMPANION_QUESTION_FIXTURE
bool RequestConversationFixture(ConversationOwner owner = ConversationOwner::Desktop);
bool RequestLiveConversationFixture(std::uint32_t capture_id, ConversationOwner owner = ConversationOwner::Standalone);
#endif
#endif
#if COMPANION_QUESTION_FIXTURE
bool RequestQuestionFixture();
#endif
#endif
}
