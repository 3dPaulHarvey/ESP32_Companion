#include "../main/companion/live_session_policy.h"

namespace {
using namespace companion_live_session;
constexpr std::int64_t kStart = 1000000;

constexpr bool IdleStartsAfterReply() {
    Policy policy(kStart);
    if (policy.status(kStart) != Status::Ready || !policy.BeginTurn(kStart + 1)) return false;
    if (policy.BeginTurn(kStart + 2) || policy.CompleteTurn(kStart)) return false;
    if (policy.status(kStart + 40000000) != Status::TurnActive || !policy.CompleteTurn(kStart + 40000000)) return false;
    if (policy.CompleteTurn(kStart + 40000001) || policy.turns() != 1) return false;
    return policy.idle_deadline_us() == kStart + 70000000 &&
        policy.status(kStart + 69999999) == Status::Ready && policy.remaining_us(kStart + 69999999) == 1 &&
        policy.status(kStart + 70000000) == Status::IdleExpired && !policy.BeginTurn(kStart + 70000000);
}
constexpr bool WarmWakeUsesSameBound() {
    Policy policy(kStart);
    if (!policy.BeginTurn(kStart) || !policy.CompleteTurn(kStart + 10000000)) return false;
    if (!policy.BeginTurn(kStart + 39000000)) return false;
    return policy.idle_deadline_us() == 0 && policy.turn_active() && policy.turns() == 1 &&
        policy.remaining_us(kStart + 39000000) == kSessionLimitUs - 39000000;
}
constexpr bool LifetimeNeverExtends() {
    Policy policy(kStart);
    if (!policy.BeginTurn(kStart) || !policy.CompleteTurn(kStart + kSessionLimitUs - 10000000)) return false;
    if (policy.idle_deadline_us() != kStart + kSessionLimitUs) return false;
    if (!policy.BeginTurn(kStart + kSessionLimitUs - 1)) return false;
    return policy.status(kStart + kSessionLimitUs) == Status::SessionExpired &&
        !policy.CompleteTurn(kStart + kSessionLimitUs) && policy.remaining_us(kStart + kSessionLimitUs) == 0;
}
constexpr bool ConversationContinuesPastEightTurns() {
    Policy policy(kStart);
    constexpr unsigned turns = 200;
    for (unsigned i = 0; i < turns; ++i) {
        if (!policy.BeginTurn(kStart + i * 1000000) || !policy.CompleteTurn(kStart + i * 1000000 + 1)) return false;
    }
    return policy.turns() == turns && policy.status(kStart + turns * 1000000) == Status::Ready &&
        policy.BeginTurn(kStart + turns * 1000000) && policy.remaining_us(kStart + turns * 1000000) > 0;
}
constexpr bool InvalidClockCannotAdmit() {
    Policy invalid(-1), policy(kStart);
    if (invalid.BeginTurn(0) || policy.BeginTurn(kStart - 1) || policy.CompleteTurn(kStart)) return false;
    if (!policy.BeginTurn(kStart + 100) || policy.CompleteTurn(kStart + 99)) return false;
    return policy.status(kStart + 99) == Status::InvalidClock && !policy.BeginTurn(kStart + 99);
}
constexpr bool WarmWakeReservesItsListeningWindow() {
    Policy policy(kStart);
    if (!policy.BeginTurn(kStart) || !policy.CompleteTurn(kStart + 1)) return false;
    const auto reply_end = kStart + 1;
    if (!policy.BeginCapture(reply_end + 25000000) || policy.BeginCapture(reply_end + 25000001)) return false;
    if (policy.status(reply_end + 32000000) != Status::CaptureActive ||
        policy.idle_deadline_us() != reply_end + 30000000 || policy.turns() != 1) return false;
    return policy.BeginTurn(reply_end + 32000000) && !policy.capture_active() &&
        policy.CompleteTurn(reply_end + 34000000) && policy.turns() == 2;
}
constexpr bool QuietWarmWakeDoesNotExtendIdle() {
    Policy policy(kStart);
    if (!policy.BeginTurn(kStart) || !policy.CompleteTurn(kStart + 1)) return false;
    const auto reply_end = kStart + 1;
    if (!policy.BeginCapture(reply_end + 25000000)) return false;
    policy.DiscardCapture();
    return policy.turns() == 1 && policy.idle_deadline_us() == reply_end + 30000000 &&
        policy.status(reply_end + 35000000) == Status::IdleExpired &&
        !policy.BeginCapture(reply_end + 35000000) && !policy.BeginTurn(reply_end + 35000000);
}
constexpr bool QuietAutomaticFollowupKeepsOriginalIdleDeadline() {
    Policy policy(kStart);
    if (!policy.BeginTurn(kStart) || !policy.CompleteTurn(kStart + 1)) return false;
    const auto reply_end = kStart + 1;
    if (!policy.BeginCapture(reply_end + 1)) return false;
    policy.DiscardCapture();
    return policy.turns() == 1 && policy.status(reply_end + 10000000) == Status::Ready &&
        policy.remaining_us(reply_end + 10000000) == 20000000 &&
        policy.status(reply_end + 30000000) == Status::IdleExpired;
}
constexpr bool CapturingNeverExtendsAbsoluteLifetime() {
    Policy policy(kStart);
    if (!policy.BeginTurn(kStart) || !policy.CompleteTurn(kStart + kSessionLimitUs - 10000000)) return false;
    if (!policy.BeginCapture(kStart + kSessionLimitUs - 5000000)) return false;
    if (policy.remaining_us(kStart + kSessionLimitUs - 1) != 1) return false;
    return policy.status(kStart + kSessionLimitUs) == Status::SessionExpired &&
        !policy.BeginTurn(kStart + kSessionLimitUs) && policy.remaining_us(kStart + kSessionLimitUs) == 0;
}
constexpr bool PublishedWakeBeforeDeadlineSurvivesLatePolling() {
    Policy policy(kStart);
    if (!policy.BeginTurn(kStart) || !policy.CompleteTurn(kStart + 1)) return false;
    const auto reply_end = kStart + 1;
    // The producer accepted a wake just before expiry; the consumer observes
    // its already-published capture just after expiry and uses that timestamp.
    if (policy.status(reply_end + 30050000) != Status::IdleExpired) return false;
    if (!policy.BeginCapture(reply_end + 29999999)) return false;
    return policy.BeginTurn(reply_end + 37000000) && policy.turns() == 1;
}
constexpr bool LateWakeCannotReserveListeningWindow() {
    Policy policy(kStart);
    if (!policy.BeginTurn(kStart) || !policy.CompleteTurn(kStart + 1)) return false;
    return !policy.BeginCapture(kStart + 1 + kIdleWindowUs) && !policy.capture_active();
}
static_assert(kIdleWindowUs == 30000000 && kSessionLimitUs == 240000000);
static_assert(Policy(kStart).remaining_us(kStart) == kSessionLimitUs);
static_assert(Policy(kStart).status(kStart + kSessionLimitUs - 1) == Status::Ready);
static_assert(Policy(kStart).status(kStart + kSessionLimitUs) == Status::SessionExpired);
static_assert(IdleStartsAfterReply());
static_assert(WarmWakeUsesSameBound());
static_assert(LifetimeNeverExtends());
static_assert(ConversationContinuesPastEightTurns());
static_assert(InvalidClockCannotAdmit());
static_assert(WarmWakeReservesItsListeningWindow());
static_assert(QuietWarmWakeDoesNotExtendIdle());
static_assert(QuietAutomaticFollowupKeepsOriginalIdleDeadline());
static_assert(CapturingNeverExtendsAbsoluteLifetime());
static_assert(PublishedWakeBeforeDeadlineSurvivesLatePolling());
static_assert(LateWakeCannotReserveListeningWindow());
}  // namespace
