#include "field_wifi_setup.h"
#include <atomic>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <string>
#include <driver/gpio.h>
#include <esp_event.h>
#include <esp_http_server.h>
#include <esp_log.h>
#include <esp_mac.h>
#include <esp_netif.h>
#include <esp_random.h>
#include <esp_timer.h>
#include <esp_wifi.h>
#include <cJSON.h>
#include <mbedtls/platform_util.h>
#include <lwip/ip_addr.h>
#include <nvs.h>
#include <ssid_manager.h>
#include <wifi_manager.h>

namespace {
constexpr char kTag[] = "FieldWifi";
constexpr char kOrigin[] = "http://192.168.4.1";
ESP_EVENT_DEFINE_BASE(FIELD_WIFI_EVENT);
enum class Operation : int32_t { None, Start, OpenPortal, Stop, ResumeStation };
enum class Completion { None, Started, Stopped, Saved, Failed };
// Entire page is served by the robot. No scripts, fonts or credentials leave
// this access point. The token protects mutations from unrelated browser tabs.
constexpr char kPage[] = R"HTML(<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Robot Wi-Fi setup</title><style>body{font:18px system-ui;max-width:26em;margin:2em auto;padding:0 1em;background:#111827;color:#f9fafb}h1{font-size:1.5em}label{display:block;margin-top:1em}input,button{box-sizing:border-box;width:100%;font:inherit;padding:.7em;border-radius:.4em;margin-top:.35em}button{background:#60a5fa;border:0;color:#111827;font-weight:bold;cursor:pointer}p{line-height:1.5}.muted{color:#cbd5e1}#cancel{background:#374151;color:white}#result{min-height:3em}</style><h1>Connect your robot</h1><p>Enter the name and password of your <b>2.4 GHz Wi-Fi</b>. Your phone can stay on this setup network without internet.</p><form id="setup"><label>Wi-Fi name<input id="ssid" autocomplete="off" required maxlength="32"></label><label>Wi-Fi password<input id="password" type="password" autocomplete="new-password" maxlength="64"></label><p class="muted">Leave the password blank only for an open network. Hotel and public networks that require a sign-in page are not supported.</p><button id="save">Connect robot</button></form><button id="cancel">Cancel setup</button><p id="result" role="status"></p><p class="muted">Setup closes after five minutes. Hold the robot's BOOT button for three seconds to open it again.</p><script>const token='{{TOKEN}}',result=document.getElementById('result'),save=document.getElementById('save'),cancel=document.getElementById('cancel');async function send(path,data){save.disabled=cancel.disabled=true;try{const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...data,token})});const d=await r.json();if(!r.ok||!d.accepted)throw Error();result.textContent=path==='/save'?'Settings received. The robot is reconnecting. You can return your phone to its usual Wi-Fi. If the robot cannot connect, setup will reopen.':'Setup closed. The robot will retry its saved Wi-Fi.';document.getElementById('password').value=''}catch(e){result.textContent='Could not apply settings. Check the Wi-Fi name and password, then try again.';save.disabled=cancel.disabled=false}}document.getElementById('setup').onsubmit=e=>{e.preventDefault();send('/save',{ssid:document.getElementById('ssid').value,password:document.getElementById('password').value})};cancel.onclick=()=>send('/cancel',{});</script></html>)HTML";

bool ReadHeader(httpd_req_t* request, const char* name, char* target, std::size_t capacity) {
    const auto length = httpd_req_get_hdr_value_len(request, name);
    if (length >= capacity) return false;
    target[0] = 0;
    return !length || httpd_req_get_hdr_value_str(request, name, target, capacity) == ESP_OK;
}
void CommonHeaders(httpd_req_t* request) {
    httpd_resp_set_hdr(request, "Cache-Control", "no-store");
    httpd_resp_set_hdr(request, "Connection", "close");
    httpd_resp_set_hdr(request, "X-Content-Type-Options", "nosniff");
    httpd_resp_set_hdr(request, "Referrer-Policy", "no-referrer");
    httpd_resp_set_hdr(request, "Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'");
}
esp_err_t Reply(httpd_req_t* request, const char* status, const char* body) {
    CommonHeaders(request);
    httpd_resp_set_status(request, status);
    httpd_resp_set_type(request, "application/json");
    return httpd_resp_send(request, body, HTTPD_RESP_USE_STRLEN);
}
bool VerifiedStoredCredentials(const char* ssid, const char* password) {
    nvs_handle_t handle;
    if (nvs_open("wifi", NVS_READONLY, &handle) != ESP_OK) return false;
    bool matched = false;
    for (unsigned index = 0; index < 10 && !matched; ++index) {
        char ssid_key[12], password_key[16], saved_ssid[33]{}, saved_password[65]{};
        std::snprintf(ssid_key, sizeof(ssid_key), index ? "ssid%u" : "ssid", index);
        std::snprintf(password_key, sizeof(password_key), index ? "password%u" : "password", index);
        std::size_t ssid_size = sizeof(saved_ssid), password_size = sizeof(saved_password);
        matched = nvs_get_str(handle, ssid_key, saved_ssid, &ssid_size) == ESP_OK &&
            nvs_get_str(handle, password_key, saved_password, &password_size) == ESP_OK &&
            std::strcmp(saved_ssid, ssid) == 0 && std::strcmp(saved_password, password) == 0;
        mbedtls_platform_zeroize(saved_password, sizeof(saved_password));
    }
    nvs_close(handle);
    return matched;
}
}  // namespace

namespace companion {
struct FieldWifiSetup::Impl {
    companion_field_wifi::Policy policy;
    std::mutex mutex;
    View view;
    std::atomic<Completion> completed{Completion::None};
    std::atomic<Operation> continuation{Operation::None};
    Completion resume_completion = Completion::Stopped;  // Event-loop task only.
    std::atomic<bool> portal_open{false}, resume_station{true}, request_pending{false};
    std::atomic<std::int64_t> request_after{0}, opened_at{0};
    std::atomic<bool> saved_networks{false};
    bool initialized = false, failed = false, save_requested = false;
    char csrf[33]{}, pending_ssid[33]{}, pending_password[65]{};
    httpd_handle_t server = nullptr;
    esp_netif_t* ap_netif = nullptr;
    esp_event_handler_instance_t event_handler = nullptr;

    static esp_err_t Page(httpd_req_t* request) {
        auto& self = *static_cast<Impl*>(request->user_ctx);
        if (!self.portal_open.load()) return Reply(request, "503 Service Unavailable", "{\"accepted\":false}");
        char host[80];
        if (!ReadHeader(request, "Host", host, sizeof(host)) || !companion_field_wifi::AllowedHost(host)) {
            CommonHeaders(request); httpd_resp_set_status(request, "302 Found");
            httpd_resp_set_hdr(request, "Location", kOrigin);
            return httpd_resp_send(request, nullptr, 0);
        }
        std::string page(kPage);
        {
            std::lock_guard<std::mutex> lock(self.mutex);
            page.replace(page.find("{{TOKEN}}"), 9, self.csrf);
        }
        CommonHeaders(request); httpd_resp_set_type(request, "text/html; charset=utf-8");
        return httpd_resp_send(request, page.data(), page.size());
    }

    static esp_err_t Submit(httpd_req_t* request) {
        auto& self = *static_cast<Impl*>(request->user_ctx);
        char host[80], origin[80], content_type[80];
        if (!ReadHeader(request, "Host", host, sizeof(host)) || !companion_field_wifi::AllowedHost(host) ||
            !ReadHeader(request, "Origin", origin, sizeof(origin)) || !companion_field_wifi::AllowedOrigin(origin) ||
            !ReadHeader(request, "Content-Type", content_type, sizeof(content_type)) ||
            (std::strcmp(content_type, "application/json") && std::strcmp(content_type, "application/json; charset=utf-8"))) {
            return Reply(request, "403 Forbidden", "{\"accepted\":false}");
        }
        const bool save = !std::strcmp(request->uri, "/save");
        if ((!save && std::strcmp(request->uri, "/cancel")) || !self.portal_open.load() ||
            !request->content_len || request->content_len > 512 || self.request_pending.load()) {
            return Reply(request, "400 Bad Request", "{\"accepted\":false}");
        }
        struct Body { char value[513]{}; ~Body() { mbedtls_platform_zeroize(value, sizeof(value)); } } body;
        std::size_t offset = 0;
        const auto deadline = esp_timer_get_time() + 5000000;
        while (offset < request->content_len && esp_timer_get_time() < deadline) {
            const int count = httpd_req_recv(request, body.value + offset, request->content_len - offset);
            if (count <= 0) break;
            offset += static_cast<std::size_t>(count);
        }
        // cJSON stores strings as NUL-terminated buffers. Reject embedded NUL
        // encodings rather than silently saving a truncated SSID/password.
        if (offset != request->content_len || std::strlen(body.value) != offset ||
            std::strstr(body.value, "\\u0000")) {
            return Reply(request, "400 Bad Request", "{\"accepted\":false}");
        }
        const char* end = nullptr;
        cJSON* json = cJSON_ParseWithLengthOpts(body.value, offset + 1, &end, true);
        if (!cJSON_IsObject(json) || cJSON_GetArraySize(json) != (save ? 3 : 1)) {
            cJSON_Delete(json); return Reply(request, "400 Bad Request", "{\"accepted\":false}");
        }
        cJSON* token = cJSON_GetObjectItemCaseSensitive(json, "token");
        cJSON* ssid = cJSON_GetObjectItemCaseSensitive(json, "ssid");
        cJSON* password = cJSON_GetObjectItemCaseSensitive(json, "password");
        bool accepted = false;
        {
            std::lock_guard<std::mutex> lock(self.mutex);
            accepted = self.portal_open.load() && !self.request_pending.load() &&
                cJSON_IsString(token) && token->valuestring &&
                std::strlen(token->valuestring) == 32 && std::strcmp(token->valuestring, self.csrf) == 0 &&
                (!save || (cJSON_IsString(ssid) && cJSON_IsString(password) && ssid->valuestring && password->valuestring &&
                    companion_field_wifi::ValidCredentials(ssid->valuestring, password->valuestring)));
            if (accepted) {
                if (save) {
                    std::snprintf(self.pending_ssid, sizeof(self.pending_ssid), "%s", ssid->valuestring);
                    std::snprintf(self.pending_password, sizeof(self.pending_password), "%s", password->valuestring);
                }
                self.save_requested = save;
                self.request_after.store(esp_timer_get_time() + 500000);
                self.request_pending.store(true);
            }
        }
        if (cJSON_IsString(password) && password->valuestring)
            mbedtls_platform_zeroize(password->valuestring, std::strlen(password->valuestring));
        cJSON_Delete(json);
        return Reply(request, accepted ? "200 OK" : "400 Bad Request",
                     accepted ? "{\"accepted\":true}" : "{\"accepted\":false}");
    }

    void StopPortal() {
        portal_open.store(false);
        if (server) { httpd_stop(server); server = nullptr; }
        esp_wifi_stop();
        if (ap_netif) { esp_netif_destroy_default_wifi(ap_netif); ap_netif = nullptr; }
        std::lock_guard<std::mutex> lock(mutex);
        mbedtls_platform_zeroize(csrf, sizeof(csrf));
        mbedtls_platform_zeroize(view.password, sizeof(view.password));
    }

    bool StartPortal() {
        uint8_t mac[6], random[16];
        if (esp_read_mac(mac, ESP_MAC_WIFI_SOFTAP) != ESP_OK) return false;
        wifi_config_t configuration{};
        {
            std::lock_guard<std::mutex> lock(mutex);
            std::snprintf(view.ssid, sizeof(view.ssid), "Robot-%02X%02X", mac[4], mac[5]);
            std::snprintf(view.password, sizeof(view.password), "%08lu", static_cast<unsigned long>(esp_random() % 100000000));
            std::memcpy(configuration.ap.ssid, view.ssid, std::strlen(view.ssid));
            std::memcpy(configuration.ap.password, view.password, 8);
            configuration.ap.ssid_len = std::strlen(view.ssid);
            esp_fill_random(random, sizeof(random));
            for (std::size_t i = 0; i < sizeof(random); ++i) std::snprintf(csrf + 2 * i, 3, "%02x", random[i]);
        }
        mbedtls_platform_zeroize(random, sizeof(random));
        configuration.ap.authmode = WIFI_AUTH_WPA2_PSK;
        configuration.ap.max_connection = 2;
        configuration.ap.channel = 1;
        configuration.ap.pmf_cfg.capable = true;
        ap_netif = esp_netif_create_default_wifi_ap();
        if (!ap_netif) return false;
        esp_netif_ip_info_t ip{};
        IP4_ADDR(&ip.ip, 192, 168, 4, 1);
        IP4_ADDR(&ip.gw, 192, 168, 4, 1);
        IP4_ADDR(&ip.netmask, 255, 255, 255, 0);
        esp_netif_dhcps_stop(ap_netif);
        if (esp_netif_set_ip_info(ap_netif, &ip) != ESP_OK || esp_netif_dhcps_start(ap_netif) != ESP_OK ||
            esp_wifi_set_mode(WIFI_MODE_AP) != ESP_OK || esp_wifi_set_config(WIFI_IF_AP, &configuration) != ESP_OK ||
            esp_wifi_start() != ESP_OK) {
            mbedtls_platform_zeroize(configuration.ap.password, sizeof(configuration.ap.password));
            return false;
        }
        mbedtls_platform_zeroize(configuration.ap.password, sizeof(configuration.ap.password));
        httpd_config_t config = HTTPD_DEFAULT_CONFIG();
        config.max_uri_handlers = 4; config.max_open_sockets = 3;
        config.lru_purge_enable = true; config.stack_size = 6144;
        config.recv_wait_timeout = 5; config.send_wait_timeout = 5;
        config.uri_match_fn = httpd_uri_match_wildcard;
        if (httpd_start(&server, &config) != ESP_OK) return false;
        httpd_uri_t save{}; save.uri = "/save"; save.method = HTTP_POST; save.handler = Submit; save.user_ctx = this;
        httpd_uri_t cancel = save; cancel.uri = "/cancel";
        httpd_uri_t page{}; page.uri = "/*"; page.method = HTTP_GET; page.handler = Page; page.user_ctx = this;
        if (httpd_register_uri_handler(server, &save) != ESP_OK ||
            httpd_register_uri_handler(server, &cancel) != ESP_OK ||
            httpd_register_uri_handler(server, &page) != ESP_OK) return false;
        request_pending.store(false);
        opened_at.store(esp_timer_get_time());
        portal_open.store(true);
        return true;
    }

    void Run(Operation operation) {
        // StopStation unregisters callbacks under WifiManager's lock. Running
        // here on the default event loop avoids event-loop/manager inversion.
        auto& wifi = WifiManager::GetInstance();
        if (operation == Operation::Start) {
            wifi.StopStation();
            // IDF defers handler removal to queued cleanup events. Recreating
            // the other netif in this callback would overwrite handlers still
            // marked unregistered and then lose them (including DHCP). Publish
            // the continuation only after teardown queued all its cleanups.
            continuation.store(Operation::OpenPortal);
            return;
        }
        if (operation == Operation::OpenPortal) {
            if (StartPortal()) {
                completed.store(Completion::Started);
                ESP_LOGI(kTag, "SETUP active=1 protected=1 duration_s=300 credentials_logged=0");
                return;
            }
            StopPortal();
            resume_completion = Completion::Failed;
            continuation.store(Operation::ResumeStation);
            ESP_LOGW(kTag, "SETUP start_failed=1");
            return;
        }
        if (operation == Operation::ResumeStation) {
            const bool retry_station = resume_station.load();
            if (retry_station) wifi.StartStation();
            completed.store(resume_completion);
            ESP_LOGI(kTag, "SETUP active=0 saved=%d station_retry=%d",
                     resume_completion == Completion::Saved, retry_station);
            return;
        }
        if (operation != Operation::Stop) return;
        bool saved = false, failed_save = false;
        {
            std::lock_guard<std::mutex> lock(mutex);
            if (save_requested) {
                // Station is stopped, so its scanner cannot read this vector
                // while the existing storage manager updates it.
                SsidManager::GetInstance().AddSsid(pending_ssid, pending_password);
                saved = VerifiedStoredCredentials(pending_ssid, pending_password);
                failed_save = !saved;
                if (saved) saved_networks.store(true);
            }
            save_requested = false;
            mbedtls_platform_zeroize(pending_password, sizeof(pending_password));
            mbedtls_platform_zeroize(pending_ssid, sizeof(pending_ssid));
        }
        StopPortal();
        request_pending.store(false);
        resume_completion = failed_save ? Completion::Failed : saved ? Completion::Saved : Completion::Stopped;
        continuation.store(Operation::ResumeStation);
    }
};

FieldWifiSetup::FieldWifiSetup() : impl_(std::make_unique<Impl>()) {}
FieldWifiSetup::~FieldWifiSetup() = default;

bool FieldWifiSetup::Initialize() {
    if (impl_->initialized) return true;
    if (!WifiManager::GetInstance().IsInitialized()) return false;
    gpio_config_t gpio{};
    gpio.pin_bit_mask = 1ULL << GPIO_NUM_0; gpio.mode = GPIO_MODE_INPUT;
    gpio.pull_up_en = GPIO_PULLUP_ENABLE; gpio.pull_down_en = GPIO_PULLDOWN_DISABLE;
    gpio.intr_type = GPIO_INTR_DISABLE;
    if (gpio_config(&gpio) != ESP_OK) return false;
    if (esp_event_handler_instance_register(FIELD_WIFI_EVENT, ESP_EVENT_ANY_ID,
            [](void* context, esp_event_base_t, int32_t id, void*) {
                static_cast<Impl*>(context)->Run(static_cast<Operation>(id));
            }, impl_.get(), &impl_->event_handler) != ESP_OK) return false;
    impl_->saved_networks.store(!SsidManager::GetInstance().GetSsidList().empty());
    impl_->initialized = true;
    ESP_LOGI(kTag, "FEATURE button_gpio=0 hold_ms=3000 offline_ms=60000 setup_ms=300000 phone_url=192.168.4.1");
    return true;
}

void FieldWifiSetup::Poll(std::int64_t now, bool busy, bool allow) {
    if (!impl_->initialized) return;
    impl_->resume_station.store(allow);
    // A new queued event runs after the netif handler cleanup events. Retry
    // from this loop if the queue is full; never block the event-loop task.
    const auto continuation = impl_->continuation.exchange(Operation::None);
    if (continuation != Operation::None &&
        esp_event_post(FIELD_WIFI_EVENT, static_cast<int32_t>(continuation), nullptr, 0, 0) != ESP_OK) {
        impl_->continuation.store(continuation);
    }
    const auto completion = impl_->completed.exchange(Completion::None);
    if (completion == Completion::Started) {
        impl_->policy.Started(impl_->opened_at.load()); impl_->failed = false;
    } else if (completion != Completion::None) {
        impl_->policy.Finished(now, completion == Completion::Saved);
        impl_->failed = completion == Completion::Failed;
    }
    if (impl_->request_pending.load() && now >= impl_->request_after.load()) impl_->policy.Cancel();
    const auto action = impl_->policy.Poll(now, WifiManager::GetInstance().IsConnected(), busy,
        allow, gpio_get_level(GPIO_NUM_0) == 0, impl_->saved_networks.load());
    if (action != companion_field_wifi::Action::None) {
        const auto operation = action == companion_field_wifi::Action::Start ? Operation::Start : Operation::Stop;
        if (operation == Operation::Stop) impl_->portal_open.store(false);
        if (esp_event_post(FIELD_WIFI_EVENT, static_cast<int32_t>(operation), nullptr, 0, 0) != ESP_OK) {
            // A full event queue must not strand the portal. Stay active and
            // retry a stop from the main loop on the next tick.
            if (operation == Operation::Stop) { impl_->policy.Started(now); impl_->policy.Cancel(); }
            else { impl_->policy.Finished(now); impl_->failed = true; }
        }
    }
    std::lock_guard<std::mutex> lock(impl_->mutex);
    impl_->view.stage = impl_->policy.stage();
    impl_->view.remaining_seconds = impl_->policy.remaining_seconds(now);
    impl_->view.failed = impl_->failed;
}
void FieldWifiSetup::Request() { if (impl_->initialized) impl_->policy.Request(); }
void FieldWifiSetup::Cancel() { if (impl_->initialized) impl_->policy.Cancel(); }
bool FieldWifiSetup::WantsSetup() const { return impl_->initialized && impl_->policy.wants_setup(); }
bool FieldWifiSetup::Active() const { return WantsSetup(); }
FieldWifiSetup::View FieldWifiSetup::GetView() const {
    std::lock_guard<std::mutex> lock(impl_->mutex);
    return impl_->view;
}
}  // namespace companion
