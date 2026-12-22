#pragma once
#include <cstdint>
#include <string_view>

namespace companion_field_wifi {
enum class Action { None, Start, Stop };
enum class Stage { Idle, Requested, Starting, Setup, Stopping };

// This policy never erases a saved network. Automatic setup is offered once
// per outage; an unattended timeout returns to normal station retries.
class Policy {
public:
    static constexpr std::int64_t kHoldUs = 3000000;
    static constexpr std::int64_t kOfflineUs = 60000000;
    static constexpr std::int64_t kEmptyUs = 5000000;
    static constexpr std::int64_t kSetupUs = 300000000;

    constexpr void Request() { if (stage_ == Stage::Idle) stage_ = Stage::Requested; }
    constexpr bool wants_setup() const { return stage_ != Stage::Idle; }
    constexpr Stage stage() const { return stage_; }
    constexpr void Started(std::int64_t now) { stage_ = Stage::Setup; deadline_ = now + kSetupUs; }
    constexpr void Finished(std::int64_t now, bool saved = false) {
        stage_ = Stage::Idle; offline_since_ = now; offline_tracking_ = true;
        automatic_offered_ = !saved; deadline_ = 0; stop_requested_ = false;
    }
    constexpr void Cancel() {
        if (stage_ == Stage::Requested) { stage_ = Stage::Idle; automatic_offered_ = true; }
        else if (stage_ == Stage::Setup || stage_ == Stage::Starting) stop_requested_ = true;
    }
    constexpr unsigned remaining_seconds(std::int64_t now) const {
        return stage_ == Stage::Setup && now < deadline_
            ? static_cast<unsigned>((deadline_ - now + 999999) / 1000000) : 0;
    }
    constexpr Action Poll(std::int64_t now, bool connected, bool busy,
                          bool allow, bool button_down, bool has_saved) {
        // GPIO0 is also a boot strap. A button held across boot must be
        // released before it can request setup, and one hold fires once.
        if (!button_down) {
            button_armed_ = true; button_tracking_ = false; button_fired_ = false;
        } else if (button_armed_ && !button_fired_) {
            if (!button_tracking_) { button_since_ = now; button_tracking_ = true; }
            if (now - button_since_ >= kHoldUs) {
                button_fired_ = true;
                if (stage_ == Stage::Setup) stop_requested_ = true;
                else if (allow) Request();
            }
        }
        if (connected && stage_ == Stage::Idle) {
            offline_tracking_ = false; automatic_offered_ = false;
        } else if (!offline_tracking_) {
            offline_since_ = now; offline_tracking_ = true;
        }
        if (!allow && stage_ == Stage::Requested) stage_ = Stage::Idle;
        if (stage_ == Stage::Setup && (!allow || stop_requested_ || now >= deadline_)) {
            stop_requested_ = false; stage_ = Stage::Stopping; return Action::Stop;
        }
        if (allow && stage_ == Stage::Idle && !connected && !automatic_offered_ &&
            now - offline_since_ >= (has_saved ? kOfflineUs : kEmptyUs)) {
            stage_ = Stage::Requested;
        }
        if (allow && stage_ == Stage::Requested && !busy) {
            automatic_offered_ = true; stage_ = Stage::Starting; return Action::Start;
        }
        return Action::None;
    }
private:
    Stage stage_ = Stage::Idle;
    bool automatic_offered_ = false, offline_tracking_ = false;
    bool button_armed_ = false, button_tracking_ = false, button_fired_ = false;
    bool stop_requested_ = false;
    std::int64_t offline_since_ = 0, button_since_ = 0, deadline_ = 0;
};

constexpr bool ValidCredentials(std::string_view ssid, std::string_view password) {
    if (ssid.empty() || ssid.size() > 32) return false;
    for (unsigned char byte : ssid) if (byte < 32 || byte == 127) return false;
    if (password.empty()) return true;  // A deliberately open destination AP.
    if (password.size() < 8 || password.size() > 64) return false;
    for (unsigned char byte : password) {
        if (password.size() == 64) {
            if (!((byte >= '0' && byte <= '9') || (byte >= 'a' && byte <= 'f') ||
                  (byte >= 'A' && byte <= 'F'))) return false;
        } else if (byte < 32 || byte > 126) return false;
    }
    return true;
}
constexpr bool AllowedHost(std::string_view host) {
    return host == "192.168.4.1" || host == "192.168.4.1:80";
}
constexpr bool AllowedOrigin(std::string_view origin) {
    return origin.empty() || origin == "http://192.168.4.1" || origin == "http://192.168.4.1:80";
}
}  // namespace companion_field_wifi
