#include "../main/companion/field_startup_policy.h"

namespace {
using companion_field::StartupPolicy;
constexpr bool BootNeedsUsableNetworkAndIdleOwner() {
    StartupPolicy p;
    return !p.BootDue(false, true, true, true, true) &&
        !p.BootDue(true, false, true, true, true) &&
        !p.BootDue(true, true, false, true, true) &&
        !p.BootDue(true, true, true, false, true) &&
        !p.BootDue(true, true, true, true, false) &&
        p.BootDue(true, true, true, true, true);
}
constexpr bool IdleOrReconnectNeverKeepsGpuWarm() {
    StartupPolicy p; p.Begin(false); p.Finish();
    return !p.BootDue(true, false, true, true, true) &&
        !p.BootDue(true, true, true, true, true) && !p.wants_capture();
}
constexpr bool BootPreparationNeverOpensMicrophone() {
    StartupPolicy p; p.Begin(false); return p.active() && !p.wants_capture();
}
constexpr bool WakeDuringBootCanContinueAfterReady() {
    StartupPolicy p; p.Begin(false); p.QueueWake();
    return p.active() && p.wants_capture();
}
constexpr bool CancellationDropsWakeAndNeverAutoRetries() {
    StartupPolicy p; p.Begin(true); p.Cancel(); p.QueueWake();
    return !p.active() && !p.wants_capture() && !p.BootDue(true, true, true, true, true);
}
constexpr bool ExplicitLaterWakeCanPrepareAgain() {
    StartupPolicy p; p.Begin(false); p.Finish(); p.Begin(true);
    return p.active() && p.wants_capture();
}
static_assert(BootNeedsUsableNetworkAndIdleOwner());
static_assert(IdleOrReconnectNeverKeepsGpuWarm());
static_assert(BootPreparationNeverOpensMicrophone());
static_assert(WakeDuringBootCanContinueAfterReady());
static_assert(CancellationDropsWakeAndNeverAutoRetries());
static_assert(ExplicitLaterWakeCanPrepareAgain());
}
