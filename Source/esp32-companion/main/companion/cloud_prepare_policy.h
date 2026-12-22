#pragma once

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <string_view>

namespace companion_prepare {
inline constexpr std::size_t kBodyLimit = 512;
inline constexpr std::int64_t kAttemptTimeoutUs = 120000000;
inline constexpr std::int64_t kReadyFreshUs = 10000000;
inline constexpr std::uint32_t kFailureCooldownMs = 30000;
inline constexpr std::uint32_t kPollMs = 2000;
inline constexpr std::uint32_t kHttpTimeoutMs = 5000;

enum class ReplyKind { Invalid, Ready, Warming, Unavailable, Throttled };
struct Reply {
    ReplyKind kind = ReplyKind::Invalid;
    std::uint32_t retry_ms = 0;
};

// Only the small, flat readiness protocol is accepted. Strings cannot contain
// escapes, controls or non-ASCII bytes; integers cannot have signs, leading
// zeros, fractions or exponents. Nothing from this response is a destination.
class Json {
public:
    constexpr explicit Json(std::string_view text) : text_(text) {}
    constexpr bool Take(char wanted) {
        Space();
        if (at_ == text_.size() || text_[at_] != wanted) return false;
        ++at_; return true;
    }
    constexpr bool String(std::string_view& value) {
        if (!Take('"')) return false;
        const auto start = at_;
        while (at_ < text_.size() && text_[at_] != '"') {
            const auto c = static_cast<unsigned char>(text_[at_++]);
            if (c < 0x20 || c > 0x7e || c == '\\') return false;
        }
        if (at_ == text_.size()) return false;
        value = text_.substr(start, at_++ - start); return true;
    }
    constexpr bool Number(std::uint32_t& value) {
        Space(); value = 0;
        const auto start = at_;
        while (at_ < text_.size() && text_[at_] >= '0' && text_[at_] <= '9') {
            if (at_ > start && text_[start] == '0') return false;
            if (value > 60000) return false;
            value = value * 10 + static_cast<unsigned>(text_[at_++] - '0');
        }
        return at_ > start && value <= 60000;
    }
    constexpr bool End() { Space(); return at_ == text_.size(); }
private:
    constexpr void Space() {
        while (at_ < text_.size() && (text_[at_] == ' ' || text_[at_] == '\n' ||
               text_[at_] == '\r' || text_[at_] == '\t')) ++at_;
    }
    std::string_view text_;
    std::size_t at_ = 0;
};

constexpr std::uint32_t RetrySeconds(std::string_view value) {
    if (value.empty() || value.size() > 2 || value.front() == '0') return 0;
    std::uint32_t seconds = 0;
    for (char c : value) {
        if (c < '0' || c > '9') return 0;
        seconds = seconds * 10 + static_cast<unsigned>(c - '0');
    }
    return seconds >= 1 && seconds <= 60 ? seconds : 0;
}

constexpr Reply Parse(int http, std::string_view body, std::string_view retry_after = {}) {
    if (body.empty() || body.size() > kBodyLimit) return {};
    Json json(body);
    if (!json.Take('{')) return {};
    unsigned seen = 0;
    std::string_view state;
    std::uint32_t retry_ms = 0;
    bool ended = false;
    for (unsigned i = 0; i < 2; ++i) {
        std::string_view key;
        if ((i && !json.Take(',')) || !json.String(key) || !json.Take(':')) return {};
        unsigned bit = 0;
        if (key == "state") {
            bit = 1;
            if (!json.String(state)) return {};
        } else if (key == "retry_after_ms") {
            bit = 2;
            if (!json.Number(retry_ms)) return {};
        } else return {};
        if (seen & bit) return {};
        seen |= bit;
        if (json.Take('}')) { ended = true; break; }
    }
    if (!ended || !json.End()) return {};
    if (http == 200) {
        return state == "ready" && seen == 1 && retry_after.empty()
            ? Reply{ReplyKind::Ready, 0} : Reply{};
    }
    if (seen != 3 || !retry_ms || retry_ms % 1000 ||
        RetrySeconds(retry_after) * 1000 != retry_ms) return {};
    if (http == 202 && state == "warming" && retry_ms == kPollMs)
        return {ReplyKind::Warming, retry_ms};
    if (http == 503 && state == "unavailable" && retry_ms == kFailureCooldownMs)
        return {ReplyKind::Unavailable, retry_ms};
    if (http == 429 && state == "unavailable") return {ReplyKind::Throttled, retry_ms};
    return {};
}

constexpr std::uint32_t RemainingMs(std::int64_t deadline_us, std::int64_t now_us) {
    return now_us >= 0 && deadline_us > now_us
        ? static_cast<std::uint32_t>(std::min<std::int64_t>((deadline_us - now_us + 999) / 1000, 120000)) : 0;
}
constexpr bool Fresh(std::int64_t ready_until_us, std::int64_t now_us) {
    return now_us >= 0 && ready_until_us > now_us && ready_until_us - now_us <= kReadyFreshUs;
}

class Budget {
public:
    constexpr explicit Budget(std::int64_t started_us) : deadline_(started_us + kAttemptTimeoutUs) {}
    constexpr std::int64_t deadline() const { return deadline_; }
    constexpr std::uint32_t Remaining(std::int64_t now_us) const { return RemainingMs(deadline_, now_us); }
    constexpr bool Expired(std::int64_t now_us) const { return !Remaining(now_us); }
    constexpr std::uint32_t Delay(std::uint32_t requested_ms, std::int64_t now_us) const {
        return std::min(requested_ms, Remaining(now_us));
    }
    constexpr bool TransportFailureCanRetry() { return ++consecutive_failures_ < 3; }
    constexpr void ReceivedWarming() { consecutive_failures_ = 0; }
private:
    std::int64_t deadline_;
    unsigned consecutive_failures_ = 0;
};
}  // namespace companion_prepare
