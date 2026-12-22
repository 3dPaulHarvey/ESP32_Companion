#pragma once
#include "diagnostic_feedback_policy.h"
#include <cstdint>

namespace companion_feedback {
constexpr std::string_view DiagnosticReason(std::string_view primary, std::string_view cleanup, int http = 0) {
    // A normal quiet/session end can still fail while closing the transport.
    // Explicit cancellation stays silent even if its best-effort close fails.
    if (Contains(primary, "cancelled") || Contains(primary, "canceled")) return primary;
    if (primary == "unexpected_http_status") {
        if (http == 401 || http == 403) return "credential_required";
        if (http == 429) return "rate_limited";
        if (http >= 500) return "service_unavailable";
    }
    if (ClassifyFailure(primary) == ErrorTone::None && !cleanup.empty() && cleanup != "none") return cleanup;
    return primary;
}

// One recent failure is enough. Never play a stale error after a new exchange,
// and avoid repeating a network beep when the same outage ends a conversation.
class Notice {
public:
    constexpr void Queue(ErrorTone tone, std::int64_t now) {
        pending_ = tone;
        expires_ = now + 2000000;
    }
    constexpr ErrorTone Pending(std::int64_t now) const {
        if (now >= expires_ || (played_ && pending_ == last_ && now - played_at_ < 10000000))
            return ErrorTone::None;
        return pending_;
    }
    constexpr void Clear() { pending_ = ErrorTone::None; }
    constexpr void Played(std::int64_t now) {
        last_ = pending_; played_at_ = now; played_ = true; Clear();
    }
private:
    ErrorTone pending_ = ErrorTone::None, last_ = ErrorTone::None;
    std::int64_t expires_ = 0, played_at_ = 0;
    bool played_ = false;
};
}  // namespace companion_feedback
