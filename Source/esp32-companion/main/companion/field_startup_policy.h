#pragma once

namespace companion_field {

// One optional preparation per boot. Idle, elapsed time and Wi-Fi reconnects
// never create more cloud work; a new explicit wake may request another try.
class StartupPolicy {
public:
    constexpr bool BootDue(bool automatic, bool connected, bool configured,
                           bool enabled, bool locally_idle) const {
        return !boot_attempted_ && automatic && connected && configured && enabled && locally_idle;
    }
    constexpr void Begin(bool wake_requested) {
        boot_attempted_ = true;
        active_ = true;
        wake_requested_ = wake_requested_ || wake_requested;
    }
    constexpr void QueueWake() { if (active_) wake_requested_ = true; }
    constexpr bool active() const { return active_; }
    constexpr bool wants_capture() const { return active_ && wake_requested_; }
    constexpr void Finish() { active_ = wake_requested_ = false; }
    constexpr void Cancel() { Finish(); }
private:
    bool boot_attempted_ = false;
    bool active_ = false;
    bool wake_requested_ = false;
};

}  // namespace companion_field
