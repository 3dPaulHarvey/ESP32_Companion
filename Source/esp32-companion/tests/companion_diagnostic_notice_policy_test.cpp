#include "../main/companion/diagnostic_notice_policy.h"

namespace {
using companion_feedback::ErrorTone;
using companion_feedback::Notice;
constexpr bool RecentOnly() {
    Notice n;
    n.Queue(ErrorTone::NoReply, 1000000);
    return n.Pending(2999999) == ErrorTone::NoReply && n.Pending(3000000) == ErrorTone::None;
}
constexpr bool OnePending() {
    Notice n;
    n.Queue(ErrorTone::Network, 0);
    n.Queue(ErrorTone::VoiceService, 500000);
    if (n.Pending(500000) != ErrorTone::VoiceService) return false;
    n.Played(500000);
    return n.Pending(500001) == ErrorTone::None;
}
constexpr bool DuplicateOutageQuiet() {
    Notice n;
    n.Queue(ErrorTone::Network, 0); n.Played(0);
    n.Queue(ErrorTone::Network, 5000000);
    if (n.Pending(5000000) != ErrorTone::None) return false;
    n.Queue(ErrorTone::Network, 10000000);
    return n.Pending(10000000) == ErrorTone::Network;
}
constexpr bool NewActivityCancels() {
    Notice n;
    n.Queue(ErrorTone::NoReply, 0); n.Clear();
    return n.Pending(1) == ErrorTone::None;
}
static_assert(RecentOnly());
static_assert(OnePending());
static_assert(DuplicateOutageQuiet());
static_assert(NewActivityCancels());
static_assert(companion_feedback::DiagnosticReason("quiet_timeout", "close_timeout") == "close_timeout");
static_assert(companion_feedback::DiagnosticReason("session_limit", "websocket_read_failed") == "websocket_read_failed");
static_assert(companion_feedback::DiagnosticReason("first_audio_timeout", "close_timeout") == "first_audio_timeout");
static_assert(companion_feedback::DiagnosticReason("cancelled", "close_timeout") == "cancelled");
static_assert(companion_feedback::DiagnosticReason("quiet_timeout", "none") == "quiet_timeout");
static_assert(companion_feedback::DiagnosticReason("unexpected_http_status", "none", 503) == "service_unavailable");
static_assert(companion_feedback::DiagnosticReason("unexpected_http_status", "none", 401) == "credential_required");
}  // namespace
