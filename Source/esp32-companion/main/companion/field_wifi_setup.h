#pragma once
#include <cstdint>
#include <memory>
#include "field_wifi_policy.h"

namespace companion {
class FieldWifiSetup {
public:
    struct View {
        companion_field_wifi::Stage stage = companion_field_wifi::Stage::Idle;
        char ssid[32]{};
        char password[9]{};  // Show only on the physical LCD; never log it.
        const char* url = "192.168.4.1";
        unsigned remaining_seconds = 0;
        bool failed = false;
    };
    FieldWifiSetup();
    ~FieldWifiSetup();
    FieldWifiSetup(const FieldWifiSetup&) = delete;
    FieldWifiSetup& operator=(const FieldWifiSetup&) = delete;
    // Call after WifiManager.Initialize() has created the default event loop.
    bool Initialize();
    // All public calls belong to the main diagnostic loop. Station/AP changes
    // execute on the ESP default event loop, never the audio or HTTP task.
    void Poll(std::int64_t now_us, bool busy, bool allow_setup);
    void Request();
    void Cancel();
    bool WantsSetup() const;
    bool Active() const;
    View GetView() const;  // Fixed-size copy; no borrowed mutable strings.
private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};
}  // namespace companion
