#include "../main/companion/field_wifi_policy.h"
using namespace companion_field_wifi;
namespace {
constexpr bool HeldAtBootDoesNotEnter() {
    Policy p;
    return p.Poll(0, true, false, true, true, true) == Action::None &&
        p.Poll(4000000, true, false, true, true, true) == Action::None && !p.wants_setup();
}
constexpr bool LongPressAndRelease() {
    Policy p; p.Poll(0, true, false, true, false, true);
    p.Poll(1, true, false, true, true, true);
    if (p.Poll(3000000, true, false, true, true, true) != Action::None) return false;
    if (p.Poll(3000001, true, false, true, true, true) != Action::Start) return false;
    p.Started(3000001);
    if (p.Poll(8000000, false, false, true, true, true) != Action::None) return false;
    p.Poll(8000001, false, false, true, false, true);
    p.Poll(9000000, false, false, true, true, true);
    return p.Poll(12000000, false, false, true, true, true) == Action::Stop;
}
constexpr bool BusyDefersWithoutLosingRequest() {
    Policy p; p.Request();
    return p.Poll(0, true, true, true, false, true) == Action::None && p.wants_setup() &&
        p.Poll(1, true, false, true, false, true) == Action::Start;
}
constexpr bool OneAutomaticWindowPerOutage() {
    Policy p; p.Poll(0, false, false, true, false, true);
    if (p.Poll(59999999, false, false, true, false, true) != Action::None) return false;
    if (p.Poll(60000000, false, false, true, false, true) != Action::Start) return false;
    p.Started(60000000);
    if (p.remaining_seconds(60000000) != 300) return false;
    if (p.Poll(360000000, false, false, true, false, true) != Action::Stop) return false;
    p.Finished(360000001);
    if (p.Poll(1000000000, false, false, true, false, true) != Action::None) return false;
    p.Poll(1000000001, true, false, true, false, true);
    p.Poll(1000000002, false, false, true, false, true);
    return p.Poll(1060000002, false, false, true, false, true) == Action::Start;
}
constexpr bool EmptyNetworkPromptAndSaveRecovery() {
    Policy p; p.Poll(0, false, false, true, false, false);
    if (p.Poll(5000000, false, false, true, false, false) != Action::Start) return false;
    p.Started(5000000); p.Cancel();
    if (p.Poll(5000001, false, false, true, false, false) != Action::Stop) return false;
    p.Finished(5000002, true);
    return p.Poll(65000002, false, false, true, false, true) == Action::Start;
}
constexpr bool DisabledNeverStartsAndClosesPortal() {
    Policy p; p.Request();
    if (p.Poll(0, false, false, false, false, false) != Action::None || p.wants_setup()) return false;
    p.Request(); p.Poll(1, false, false, true, false, false); p.Started(1);
    return p.Poll(2, false, true, false, false, false) == Action::Stop;
}
constexpr bool CancelPendingAndStarting() {
    Policy p; p.Request(); p.Cancel();
    if (p.wants_setup()) return false;
    p.Request(); p.Poll(0, true, false, true, false, true); p.Cancel();
    p.Started(1);
    return p.Poll(2, false, false, true, false, true) == Action::Stop;
}
constexpr bool CancelledAutomaticRequestStaysCancelled() {
    Policy p; p.Poll(0, false, true, true, false, false);
    p.Poll(5000000, false, true, true, false, false);
    if (!p.wants_setup()) return false;
    p.Cancel();
    return p.Poll(6000000, false, false, true, false, false) == Action::None && !p.wants_setup();
}
constexpr bool CancelledStartFailureCanRetryManually() {
    Policy p; p.Request(); p.Poll(0, true, false, true, false, true); p.Cancel();
    p.Finished(1); p.Request();
    if (p.Poll(2, true, false, true, false, true) != Action::Start) return false;
    p.Started(3);
    return p.Poll(4, false, false, true, false, true) == Action::None;
}
static_assert(HeldAtBootDoesNotEnter());
static_assert(LongPressAndRelease());
static_assert(BusyDefersWithoutLosingRequest());
static_assert(OneAutomaticWindowPerOutage());
static_assert(EmptyNetworkPromptAndSaveRecovery());
static_assert(DisabledNeverStartsAndClosesPortal());
static_assert(CancelPendingAndStarting());
static_assert(CancelledAutomaticRequestStaysCancelled());
static_assert(CancelledStartFailureCanRetryManually());
static_assert(ValidCredentials("Home WiFi", "correct horse"));
static_assert(ValidCredentials("Open network", ""));
static_assert(!ValidCredentials("", "password"));
static_assert(!ValidCredentials("012345678901234567890123456789012", "password"));
static_assert(!ValidCredentials("Home\n", "password"));
static_assert(!ValidCredentials("Home", "short"));
static_assert(!ValidCredentials("Home", "password\n"));
static_assert(ValidCredentials("Home", "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"));
static_assert(!ValidCredentials("Home", "x123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"));
static_assert(AllowedHost("192.168.4.1") && AllowedHost("192.168.4.1:80"));
static_assert(!AllowedHost("example.com") && !AllowedHost("192.168.4.1.evil.test"));
static_assert(AllowedOrigin("") && AllowedOrigin("http://192.168.4.1"));
static_assert(!AllowedOrigin("https://evil.test") && !AllowedOrigin("null"));
}
