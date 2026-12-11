#pragma once

#include <algorithm>
#include <cstdint>

namespace companion_live_session {
inline constexpr std::int64_t kIdleWindowUs = 30000000, kSessionLimitUs = 240000000;

enum class Status { Ready, CaptureActive, TurnActive, IdleExpired, SessionExpired, InvalidClock };

// A connection may be warm between wakes, but neither an idle wake nor a
// completed reply extends its absolute lifetime. The transport remains the
// owner of cancellation, connectivity and provider expiry handling.
class Policy {
public:
    explicit constexpr Policy(std::int64_t started_us) : started_us_(started_us) {}
    constexpr Status status(std::int64_t now_us) const {
        if (started_us_ < 0 || now_us < started_us_ || now_us < last_event_us_) return Status::InvalidClock;
        if (now_us - started_us_ >= kSessionLimitUs) return Status::SessionExpired;
        if (turn_active_) return Status::TurnActive;
        if (capture_active_) return Status::CaptureActive;
        if (idle_until_us_ && now_us >= idle_until_us_) return Status::IdleExpired;
        return Status::Ready;
    }
    // A wake admitted before idle expiry owns its bounded listening window.
    // Keep the old idle deadline until real speech starts: a quiet wake must
    // not extend the connection's idle lifetime or consume a turn.
    constexpr bool BeginCapture(std::int64_t admitted_us) {
        if (status(admitted_us) != Status::Ready) return false;
        capture_active_ = true;
        last_event_us_ = admitted_us;
        return true;
    }
    constexpr void DiscardCapture() { capture_active_ = false; }
    constexpr bool BeginTurn(std::int64_t now_us) {
        const auto state = status(now_us);
        if (state != Status::Ready && state != Status::CaptureActive) return false;
        capture_active_ = false;
        turn_active_ = true;
        idle_until_us_ = 0;
        last_event_us_ = now_us;
        return true;
    }
    constexpr bool CompleteTurn(std::int64_t now_us) {
        if (status(now_us) != Status::TurnActive) return false;
        ++turns_;
        turn_active_ = false;
        last_event_us_ = now_us;
        idle_until_us_ = now_us + std::min(kIdleWindowUs, kSessionLimitUs - (now_us - started_us_));
        return true;
    }
    constexpr unsigned turns() const { return turns_; }
    constexpr bool capture_active() const { return capture_active_; }
    constexpr bool turn_active() const { return turn_active_; }
    constexpr std::int64_t idle_deadline_us() const { return idle_until_us_; }
    constexpr std::int64_t remaining_us(std::int64_t now_us) const {
        const auto state = status(now_us);
        if (state != Status::Ready && state != Status::CaptureActive && state != Status::TurnActive) return 0;
        const auto session_left = kSessionLimitUs - (now_us - started_us_);
        return idle_until_us_ && !capture_active_ ? std::min(session_left, idle_until_us_ - now_us) : session_left;
    }
private:
    std::int64_t started_us_ = 0, last_event_us_ = 0, idle_until_us_ = 0;
    unsigned turns_ = 0;
    bool turn_active_ = false, capture_active_ = false;
};
}  // namespace companion_live_session
