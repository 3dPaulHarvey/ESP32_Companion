#include "session_probe.h"
#include "session_policy.h"
#include "numeric_log.h"
#if CONFIG_COMPANION_STANDALONE
#include "cloud_prepare_policy.h"
#endif
#if CONFIG_COMPANION_GEMINI_SETUP_PROBE
#include "gemini_setup.h"
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
#include "gemini_voice.h"
#if CONFIG_COMPANION_FOLLOWUP
#include "gemini_conversation.h"
#endif
#if COMPANION_QUESTION_FIXTURE
#include "question_fixture.h"
#endif
#include "audio_service.h"
#endif

#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <strings.h>
#include <mutex>
#include <sys/time.h>

#include <esp_crt_bundle.h>
#include <esp_heap_caps.h>
#include <esp_http_client.h>
#include <esp_log.h>
#include <esp_mac.h>
#include <esp_netif_sntp.h>
#include <esp_timer.h>
#include <mbedtls/platform_util.h>
#include <nvs.h>
#include <wifi_manager.h>
#include <freertos/task.h>

#if !CONFIG_MBEDTLS_CERTIFICATE_BUNDLE || !CONFIG_MBEDTLS_HAVE_TIME_DATE || CONFIG_ESP_TLS_INSECURE
#error "The session probe requires certificate bundle, validity-date checks and secure TLS."
#endif
#if CONFIG_LOG_MAXIMUM_LEVEL > 3
#error "The credential-bearing probe requires INFO-or-lower compiled logging."
#endif

namespace {
constexpr char kTag[] = "CompanionSession";
constexpr char kUrl[] = "https://esp32-companion-control.stiener.workers.dev/device/session";
constexpr char kNamespace[] = "companion";
constexpr char kCredentialKey[] = "device_auth";
enum class Kind { Session, Wrong, Missing, Gemini, Voice, Question, Fixture, Conversation, ConversationFixture, LiveConversation
#if COMPANION_QUESTION_FIXTURE
    , LiveConversationFixture
#endif
};
bool IsLiveFixture(Kind kind) {
#if COMPANION_QUESTION_FIXTURE
    return kind == Kind::LiveConversationFixture;
#else
    (void)kind;
    return false;
#endif
}
bool IsLiveConversation(Kind kind) { return kind == Kind::LiveConversation || IsLiveFixture(kind); }
bool IsConversation(Kind kind) { return kind == Kind::Conversation || kind == Kind::ConversationFixture || IsLiveConversation(kind); }
const char* KindName(Kind kind) {
    if (IsLiveFixture(kind)) return "live_conversation_fixture";
    if (IsLiveConversation(kind)) return "live_conversation";
    return IsConversation(kind) ? (kind == Kind::Conversation ? "conversation" : "conversation_fixture") : kind == Kind::Session ? "session" : kind == Kind::Wrong ? "wrong" : kind == Kind::Missing ? "missing" : kind == Kind::Gemini ? "gemini" : kind == Kind::Question ? "question" : kind == Kind::Fixture ? "fixture" : "voice";
}
bool IsQuestion(Kind kind) { return kind == Kind::Question || kind == Kind::Fixture || IsConversation(kind); }
std::atomic<bool> busy{false};
std::atomic<bool> device_configured{false};
std::atomic<CompanionSessionProbe::ConnectionPhase> connection_phase{CompanionSessionProbe::ConnectionPhase::Idle};
std::mutex last_diagnostic_mutex;
CompanionSessionProbe::LastDiagnosticResult last_diagnostic;
#if CONFIG_COMPANION_STANDALONE
constexpr char kPrepareUrl[] = "https://esp32-companion-control.stiener.workers.dev/device/prepare";
std::mutex cloud_prepare_mutex;
CompanionSessionProbe::CloudPrepareResult cloud_prepare_result;
std::atomic<bool> cloud_prepare_cancelled{false};
std::int64_t cloud_prepare_started_us = 0, cloud_ready_until_us = 0, cloud_retry_until_us = 0;
#endif
#if CONFIG_COMPANION_MICROPHONE_PREP
std::atomic<bool> calibration_guard{false};
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
std::atomic<bool> question_capture_guard{false}, question_cancelled{false};
std::uint32_t pending_capture_id = 0;
#endif
#if CONFIG_COMPANION_FOLLOWUP
std::atomic<bool> conversation_active{false};
std::atomic<bool> live_conversation_active{false};
std::atomic<unsigned> conversation_turn{0};
std::atomic<std::uint32_t> followup_capture_id{0};
std::atomic<std::uint32_t> live_capture_id{0};
std::atomic<std::int64_t> conversation_owner_until{0};
std::atomic<bool> conversation_pc_owner{true}, conversation_succeeded{false};
#if CONFIG_COMPANION_STANDALONE
struct LastConversation {
    bool valid = false, fixture = false, pc_owner = true;
    unsigned job = 0;
    int http = 0;
    CompanionConversation::Result result{};
};
std::mutex last_conversation_mutex;
LastConversation last_conversation;
unsigned conversation_job = 0;
#endif
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
std::atomic<CompanionSessionProbe::VoiceStage> voice_stage{CompanionSessionProbe::VoiceStage::Idle};
#endif
std::atomic<std::int64_t> retry_until_us{0};
Kind pending_kind = Kind::Session;
companion_session::CredentialFrame provision_frame;

struct Credential {
    char value[65]{};
    ~Credential() { mbedtls_platform_zeroize(value, sizeof(value)); }
};
bool LoadCredential(Credential& output) {
    nvs_handle_t handle;
    if (nvs_open(kNamespace, NVS_READONLY, &handle) != ESP_OK) return false;
    size_t length = sizeof(output.value);
    const auto error = nvs_get_str(handle, kCredentialKey, output.value, &length);
    nvs_close(handle);
    return error == ESP_OK && length == 65 && output.value[64] == 0 &&
        companion_session::ValidCredential(std::string_view(output.value, 64));
}
bool StoreCredential(const char* value) {
    nvs_handle_t handle;
    if (nvs_open(kNamespace, NVS_READWRITE, &handle) != ESP_OK) return false;
    auto error = nvs_set_str(handle, kCredentialKey, value);
    if (error == ESP_OK) error = nvs_commit(handle);
    nvs_close(handle);
    return error == ESP_OK;
}

struct Headers {
    char content_type[64]{};
    char cache[24]{};
    char revision[40]{};
    char challenge[64]{};
    char retry[12]{};
    bool invalid = false;
    template <size_t N> void Copy(char (&target)[N], const char* value) {
        const size_t length = std::strlen(value);
        if (target[0] || length >= N) { invalid = true; return; }
        std::memcpy(target, value, length + 1);
    }
    bool Valid() const {
        return !invalid && (std::strcmp(content_type, "application/json") == 0 ||
            std::strcmp(content_type, "application/json; charset=utf-8") == 0) &&
            std::strcmp(cache, "no-store") == 0 && std::strcmp(revision, "gemini-session-v1") == 0;
    }
};
esp_err_t OnHttpEvent(esp_http_client_event_t* event) {
    if (event->event_id != HTTP_EVENT_ON_HEADER || !event->user_data || !event->header_key || !event->header_value) return ESP_OK;
    auto& headers = *static_cast<Headers*>(event->user_data);
    const auto key = event->header_key;
    if (!strcasecmp(key, "Content-Type")) headers.Copy(headers.content_type, event->header_value);
    else if (!strcasecmp(key, "Cache-Control")) headers.Copy(headers.cache, event->header_value);
    else if (!strcasecmp(key, "X-Companion-Revision")) headers.Copy(headers.revision, event->header_value);
    else if (!strcasecmp(key, "WWW-Authenticate")) headers.Copy(headers.challenge, event->header_value);
    else if (!strcasecmp(key, "Retry-After")) headers.Copy(headers.retry, event->header_value);
    return ESP_OK;
}

struct HttpClient {
    esp_http_client_handle_t handle = nullptr;
    ~HttpClient() {
        if (handle) {
            esp_http_client_delete_header(handle, "Authorization");
            esp_http_client_cleanup(handle);
        }
    }
};
struct ResponseBody {
    char* data = nullptr;
    bool Allocate() {
        data = static_cast<char*>(heap_caps_calloc(1, companion_session::kBodyLimit + 2, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
        return data != nullptr;
    }
    ~ResponseBody() {
        if (data) { mbedtls_platform_zeroize(data, companion_session::kBodyLimit + 2); heap_caps_free(data); }
    }
};
struct Authorization {
    char value[72]{};
    ~Authorization() { mbedtls_platform_zeroize(value, sizeof(value)); }
};
struct Result {
    bool ok = false;
    int http_status = 0;
    const char* reason = "unavailable";
    companion_session::SessionMetadata metadata{};
#if CONFIG_COMPANION_GEMINI_SETUP_PROBE
    CompanionGeminiSetup::Result gemini{};
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
    companion_voice::AudioState audio{};
    uint32_t played_samples = 0, playback_ms = 0;
    unsigned rms = 0;
#endif
#if CONFIG_COMPANION_FOLLOWUP
    CompanionConversation::Result conversation{};
#endif
};

std::int64_t UnixTimeUs() {
    timeval now{};
    return gettimeofday(&now, nullptr) == 0 ? static_cast<std::int64_t>(now.tv_sec) * 1000000 + now.tv_usec : 0;
}

bool EnsureTime(const std::atomic<bool>* cancelled = nullptr) {
    // Only the admitted session task accesses this cache. A recent successful
    // sync avoids a network round trip while retaining strict token/TLS dates.
    static companion_session::RecentTimeSync recent_sync;
    const auto started = esp_timer_get_time();
    if (recent_sync.CanReuse(started, UnixTimeUs())) {
        ESP_LOGI(kTag, "TIME reused=1 age_ms=%lu elapsed_ms=%lu", static_cast<unsigned long>(recent_sync.AgeUs(started) / 1000),
            static_cast<unsigned long>((esp_timer_get_time() - started) / 1000));
        return true;
    }
    const auto before = std::time(nullptr);
    ESP_LOGI(kTag, "TIME syncing deadline_ms=15000 previous_unix_s=%lu", static_cast<unsigned long>(std::max<time_t>(0, before)));
    esp_sntp_config_t config = ESP_NETIF_SNTP_DEFAULT_CONFIG_MULTIPLE(2,
        ESP_SNTP_SERVER_LIST("time.google.com", "pool.ntp.org"));
    if (esp_netif_sntp_init(&config) != ESP_OK) {
        recent_sync.Complete(false, esp_timer_get_time(), UnixTimeUs());
        ESP_LOGI(kTag, "TIME synced ok=0 reused=0 elapsed_ms=%lu reason=init_failed",
            static_cast<unsigned long>((esp_timer_get_time() - started) / 1000));
        return false;
    }
    esp_err_t error = ESP_ERR_TIMEOUT;
    if (cancelled) {
        // Preparation may be cancelled to enter Wi-Fi setup. Keep SNTP under
        // the same single TLS/session owner, but make this wait interruptible.
        const auto until = esp_timer_get_time() + 15000000;
        while (!cancelled->load() && esp_timer_get_time() < until) {
            error = esp_netif_sntp_sync_wait(pdMS_TO_TICKS(250));
            if (error != ESP_ERR_TIMEOUT) break;
        }
    } else error = esp_netif_sntp_sync_wait(pdMS_TO_TICKS(15000));
    esp_netif_sntp_deinit();
    const auto after = std::time(nullptr);
    const bool ok = recent_sync.Complete(error == ESP_OK, esp_timer_get_time(), UnixTimeUs());
    ESP_LOGI(kTag, "TIME synced ok=%d reused=0 correction_s=%ld unix_s=%lu elapsed_ms=%lu", ok,
        static_cast<long>(std::clamp<int64_t>(after - before, -2147483647, 2147483647)), static_cast<unsigned long>(std::max<time_t>(0, after)),
        static_cast<unsigned long>((esp_timer_get_time() - started) / 1000));
    return ok;
}

#if CONFIG_COMPANION_STANDALONE
struct PrepareHttpResult {
    companion_prepare::Reply reply{};
    int http = 0;
    const char* reason = "cloud_prepare_network";
    bool transient = false;
};

PrepareHttpResult FetchCloudPreparation(std::int64_t attempt_deadline) {
    PrepareHttpResult result;
    if (cloud_prepare_cancelled.load()) { result.reason = "cancelled"; return result; }
    if (!WifiManager::GetInstance().IsConnected()) { result.reason = "wifi_lost"; return result; }
    Credential credential;
    if (!LoadCredential(credential)) { result.reason = "credential_required"; return result; }
    const auto request_deadline = std::min<std::int64_t>(attempt_deadline,
        esp_timer_get_time() + companion_prepare::kHttpTimeoutMs * 1000LL);
    Headers headers;
    esp_http_client_config_t config{};
    config.url = kPrepareUrl;
    config.method = HTTP_METHOD_POST;
    config.timeout_ms = companion_prepare::RemainingMs(request_deadline, esp_timer_get_time());
    if (!config.timeout_ms) { result.reason = "cloud_prepare_timeout"; return result; }
    config.crt_bundle_attach = esp_crt_bundle_attach;
    config.skip_cert_common_name_check = false;
    config.disable_auto_redirect = true;
    config.buffer_size = 1024;
    config.buffer_size_tx = 1024;
    config.event_handler = OnHttpEvent;
    config.user_data = &headers;
    config.user_agent = "ESP32-Companion-Prepare/0.1";
    HttpClient client;
    client.handle = esp_http_client_init(&config);
    if (!client.handle) { result.reason = "allocation_failed"; return result; }
    Authorization authorization;
    std::memcpy(authorization.value, "Bearer ", 7);
    std::memcpy(authorization.value + 7, credential.value, 64);
    if (esp_http_client_set_header(client.handle, "Authorization", authorization.value) != ESP_OK ||
        esp_http_client_set_header(client.handle, "Content-Length", "0") != ESP_OK) {
        result.reason = "header_failed"; return result;
    }
    if (esp_http_client_open(client.handle, 0) != ESP_OK) {
        result.transient = true; return result;
    }
    auto remaining_ms = companion_prepare::RemainingMs(request_deadline, esp_timer_get_time());
    if (!remaining_ms || cloud_prepare_cancelled.load()) {
        result.reason = cloud_prepare_cancelled.load() ? "cancelled" : "cloud_prepare_network";
        result.transient = !cloud_prepare_cancelled.load(); return result;
    }
    esp_http_client_set_timeout_ms(client.handle, remaining_ms);
    const auto length = esp_http_client_fetch_headers(client.handle);
    result.http = esp_http_client_get_status_code(client.handle);
    if (length < 0) { result.transient = true; return result; }
    if (result.http == 401 || result.http == 403) { result.reason = "cloud_prepare_unauthorized"; return result; }
    if (!headers.Valid() || length > static_cast<std::int64_t>(companion_prepare::kBodyLimit)) {
        result.reason = "cloud_prepare_invalid"; return result;
    }
    struct Body {
        char data[companion_prepare::kBodyLimit + 2]{};
        ~Body() { mbedtls_platform_zeroize(data, sizeof(data)); }
    } body;
    std::size_t used = 0;
    while (true) {
        if (cloud_prepare_cancelled.load()) { result.reason = "cancelled"; return result; }
        remaining_ms = companion_prepare::RemainingMs(request_deadline, esp_timer_get_time());
        if (!remaining_ms) { result.transient = true; return result; }
        esp_http_client_set_timeout_ms(client.handle, std::min<std::uint32_t>(1000, remaining_ms));
        const auto count = esp_http_client_read(client.handle, body.data + used,
            companion_prepare::kBodyLimit + 1 - used);
        if (count < 0) { result.transient = true; return result; }
        used += count;
        if (used > companion_prepare::kBodyLimit) { result.reason = "cloud_prepare_invalid"; return result; }
        if (!count) {
            if (esp_http_client_is_complete_data_received(client.handle)) break;
            vTaskDelay(pdMS_TO_TICKS(10));
        }
    }
    result.reply = companion_prepare::Parse(result.http, std::string_view(body.data, used), headers.retry);
    result.reason = result.reply.kind == companion_prepare::ReplyKind::Ready ? "ready" :
        result.reply.kind == companion_prepare::ReplyKind::Warming ? "warming" :
        result.reply.kind == companion_prepare::ReplyKind::Throttled ? "cloud_prepare_rate_limited" :
        result.reply.kind == companion_prepare::ReplyKind::Unavailable ? "cloud_prepare_unavailable" : "cloud_prepare_invalid";
    return result;
}

void RunCloudPreparation() {
    using State = CompanionSessionProbe::CloudPrepareState;
    using Kind = companion_prepare::ReplyKind;
    std::int64_t started;
    { std::lock_guard<std::mutex> lock(cloud_prepare_mutex); started = cloud_prepare_started_us; }
    companion_prepare::Budget budget(started);
    PrepareHttpResult result;
    std::uint32_t cooldown_ms = companion_prepare::kFailureCooldownMs;
    CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::TimeSync);
    const bool time_ready = EnsureTime(&cloud_prepare_cancelled);
    if (!time_ready) result.reason = "time_sync_failed";
    else {
        CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::CloudWarmup);
        while (!cloud_prepare_cancelled.load() && !budget.Expired(esp_timer_get_time())) {
            result = FetchCloudPreparation(budget.deadline());
            {
                std::lock_guard<std::mutex> lock(cloud_prepare_mutex);
                cloud_prepare_result.http = result.http;
            }
            if (result.reply.kind == Kind::Ready) break;
            std::uint32_t delay_ms = companion_prepare::kPollMs;
            if (result.reply.kind == Kind::Warming) budget.ReceivedWarming();
            else if (!result.transient || !budget.TransportFailureCanRetry()) {
                if (result.reply.retry_ms) cooldown_ms = result.reply.retry_ms;
                break;
            }
            const auto delay_until = esp_timer_get_time() +
                budget.Delay(delay_ms, esp_timer_get_time()) * 1000LL;
            while (!cloud_prepare_cancelled.load() && esp_timer_get_time() < delay_until) {
                if (!WifiManager::GetInstance().IsConnected()) break;
                vTaskDelay(pdMS_TO_TICKS(100));
            }
        }
    }
    const auto finished = esp_timer_get_time();
    const bool wifi_ready = WifiManager::GetInstance().IsConnected();
    CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::Idle);
    {
        std::lock_guard<std::mutex> lock(cloud_prepare_mutex);
        const bool cancelled = cloud_prepare_cancelled.load();
        const bool ready = !cancelled && !budget.Expired(finished) && result.reply.kind == Kind::Ready && wifi_ready;
        cloud_ready_until_us = ready ? finished + companion_prepare::kReadyFreshUs : 0;
        cloud_retry_until_us = ready || cancelled ? 0 : finished + cooldown_ms * 1000LL;
        // FetchCloudPreparation has destroyed its HTTP/TLS owner before this
        // release. Publish Ready only after admission can acquire that owner.
        busy.store(false);
        cloud_prepare_result.state = cancelled ? State::Idle : ready ? State::Ready : State::Failed;
        ++cloud_prepare_result.sequence;
        cloud_prepare_result.http = result.http;
        cloud_prepare_result.elapsed_ms = static_cast<std::uint32_t>((finished - started) / 1000);
        cloud_prepare_result.retry_ms = ready || cancelled ? 0 : cooldown_ms;
        const char* reason = cancelled ? "cancelled" : ready ? "ready" :
            budget.Expired(finished) ? "cloud_prepare_timeout" : !wifi_ready ? "wifi_lost" : result.reason;
        std::snprintf(cloud_prepare_result.reason, sizeof(cloud_prepare_result.reason), "%s", reason);
        ESP_LOGI("CloudPrepare", "RESULT state=%u http=%d reason=%s elapsed_ms=%lu cooldown_ms=%lu no_audio_upload=1 no_session=1",
            static_cast<unsigned>(cloud_prepare_result.state), result.http, reason,
            static_cast<unsigned long>(cloud_prepare_result.elapsed_ms), static_cast<unsigned long>(cloud_prepare_result.retry_ms));
    }
    vTaskDelete(nullptr);
}
#endif

Result FetchSession(Kind kind, ResponseBody& body, std::string_view& temporary) {
    Result result;
    if (!WifiManager::GetInstance().IsConnected()) { result.reason = "wifi_required"; return result; }
    Credential credential;
    if (kind != Kind::Missing && !LoadCredential(credential)) { result.reason = "credential_required"; return result; }
    CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::TimeSync);
    if (!EnsureTime()) { result.reason = "time_sync_failed"; return result; }
    ESP_LOGI(kTag, "TIME ready certificate_dates=verified");
    CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::Session);
    if (!body.Allocate()) { result.reason = "allocation_failed"; return result; }
    Headers headers;
    esp_http_client_config_t config{};
    config.url = kUrl;
    config.method = HTTP_METHOD_POST;
    config.timeout_ms = 5000;
    config.crt_bundle_attach = esp_crt_bundle_attach;
    config.skip_cert_common_name_check = false;
    config.disable_auto_redirect = true;
    config.buffer_size = 1024;
    config.buffer_size_tx = 1024;
    config.event_handler = OnHttpEvent;
    config.user_data = &headers;
    config.user_agent = "ESP32-Companion-Device-Check/0.1";
    HttpClient client;
    client.handle = esp_http_client_init(&config);
    if (!client.handle) { result.reason = "client_init_failed"; return result; }
    Authorization authorization;
    if (kind != Kind::Missing) {
        std::memcpy(authorization.value, "Bearer ", 7);
        std::memcpy(authorization.value + 7, credential.value, 64);
        if (kind == Kind::Wrong) authorization.value[7] = authorization.value[7] == '0' ? '1' : '0';
        if (esp_http_client_set_header(client.handle, "Authorization", authorization.value) != ESP_OK) {
            result.reason = "header_failed"; return result;
        }
    }
    if (esp_http_client_set_header(client.handle, "Content-Length", "0") != ESP_OK) {
        result.reason = "header_failed"; return result;
    }
    const auto deadline_us = esp_timer_get_time() + 15000000;
    if (esp_http_client_open(client.handle, 0) != ESP_OK) { result.reason = "https_open_failed"; return result; }
    const auto length = esp_http_client_fetch_headers(client.handle);
    result.http_status = esp_http_client_get_status_code(client.handle);
    if (length < 0 || esp_timer_get_time() >= deadline_us) { result.reason = "headers_failed"; return result; }
    if (result.http_status == 429) {
        int seconds = 0;
        for (const char* c = headers.retry; *c && seconds <= 60; ++c) {
            if (*c < '0' || *c > '9') { seconds = 0; break; }
            seconds = seconds * 10 + *c - '0';
        }
        if (seconds >= 1 && seconds <= 60) retry_until_us.store(esp_timer_get_time() + seconds * 1000000LL);
        result.reason = "rate_limited"; return result;
    }
    const int expected = kind == Kind::Wrong || kind == Kind::Missing ? 401 : 200;
    if (result.http_status != expected) { result.reason = "unexpected_http_status"; return result; }
    if (!headers.Valid()) { result.reason = "unexpected_headers"; return result; }
    if (length > static_cast<int64_t>(companion_session::kBodyLimit)) { result.reason = "oversized_response"; return result; }
    size_t used = 0;
    // fetch_headers may already have cached the entire body. Always drain
    // esp_http_client_read before trusting its transport-complete flag.
    while (true) {
        const auto remaining_ms = (deadline_us - esp_timer_get_time()) / 1000;
        if (remaining_ms <= 0) { result.reason = "response_timeout"; return result; }
        esp_http_client_set_timeout_ms(client.handle, static_cast<int>(std::min<int64_t>(1000, remaining_ms)));
        const auto capacity = companion_session::kBodyLimit + 1 - used;
        const int count = esp_http_client_read(client.handle, body.data + used, std::min<size_t>(1024, capacity));
        if (count < 0) { result.reason = "response_read_failed"; return result; }
        used += count;
        if (used > companion_session::kBodyLimit) { result.reason = "oversized_response"; return result; }
        if (!count) {
            if (esp_http_client_is_complete_data_received(client.handle)) break;
            vTaskDelay(pdMS_TO_TICKS(10));
        }
    }
    const std::string_view payload(body.data, used);
    if (kind == Kind::Session || kind == Kind::Gemini || kind == Kind::Voice || IsQuestion(kind)) {
        companion_session::SessionDiagnostics diagnostics;
        if (!companion_session::ValidateSession(payload, static_cast<int64_t>(std::time(nullptr)) * 1000,
                std::string_view(credential.value, 64), result.metadata, &temporary, &diagnostics)) {
            ESP_LOGW(kTag, "SESSION_VALIDATION reason=%s body_bytes=%u temporary_bytes=%u start_delta_s=%ld expiry_delta_s=%ld",
                diagnostics.reason, static_cast<unsigned>(used), static_cast<unsigned>(diagnostics.temporary_bytes),
                static_cast<long>(std::clamp<int64_t>(diagnostics.start_delta_ms / 1000, -2147483647, 2147483647)),
                static_cast<long>(std::clamp<int64_t>(diagnostics.expiry_delta_ms / 1000, -2147483647, 2147483647)));
            result.reason = "invalid_session_response"; return result;
        }
    } else if (payload != "{\"error\":\"unauthorized\"}" || std::strcmp(headers.challenge, "Bearer realm=\"esp32-companion\"") != 0) {
        result.reason = "invalid_rejection_response"; return result;
    }
    result.ok = true;
    result.reason = "verified";
    return result;
}

Result Perform(Kind kind, [[maybe_unused]] std::uint32_t capture_id) {
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    auto question = kind == Kind::Question || kind == Kind::Conversation ? AudioService::GetInstance().TakeQuestionAudio(capture_id) : nullptr;
#if COMPANION_QUESTION_FIXTURE
    if (kind == Kind::Fixture || kind == Kind::ConversationFixture) question = MakeQuestionFixture();
#endif
    if (IsQuestion(kind) && !IsLiveConversation(kind) && (!question || !question->data() || question_cancelled.load())) {
        Result missing; missing.reason = question_cancelled.load() ? "cancelled" : "capture_unavailable"; return missing;
    }
#endif
    ResponseBody body;
    std::string_view temporary;
    // HTTP client, its TLS context, device credential and Authorization buffer
    // are destroyed before a Gemini transport is allocated.
    const auto session_started = esp_timer_get_time();
    auto result = FetchSession(kind, body, temporary);
    ESP_LOGI(kTag, "FETCH elapsed_ms=%lu ok=%d http=%d reason=%s", static_cast<unsigned long>((esp_timer_get_time() - session_started) / 1000),
        result.ok, result.http_status, result.reason);
#if CONFIG_COMPANION_FOLLOWUP
    if (result.ok && IsConversation(kind)) {
        if (result.metadata.start_in_seconds < 20) { result.ok = false; result.reason = "session_window_too_short"; return result; }
        if (IsLiveConversation(kind)) result.conversation = CompanionConversation::RunLive(temporary, capture_id, IsLiveFixture(kind), result.metadata.endpoint);
        else result.conversation = CompanionConversation::Run(temporary, *question, kind == Kind::ConversationFixture, result.metadata.endpoint);
        result.ok = result.conversation.ok; result.reason = result.conversation.reason;
        result.gemini = result.conversation.connection;
        return result;
    }
#endif
#if CONFIG_COMPANION_GEMINI_SETUP_PROBE
    if (result.ok && kind == Kind::Gemini) {
        if (result.metadata.start_in_seconds < 20) { result.ok = false; result.reason = "session_window_too_short"; return result; }
        result.gemini = CompanionGeminiSetup::Verify(temporary, result.metadata.endpoint);
        result.ok = result.gemini.ok;
        result.reason = result.gemini.reason;
    }
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
    if (result.ok && (kind == Kind::Voice || IsQuestion(kind))) {
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
        if (IsQuestion(kind) && question_cancelled.load()) { result.ok = false; result.reason = "cancelled"; return result; }
#endif
        if (result.metadata.start_in_seconds < 20) { result.ok = false; result.reason = "session_window_too_short"; return result; }
        CompanionGeminiVoice::Reply reply(result.metadata.endpoint);
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
        if (IsQuestion(kind)) result.gemini = CompanionGeminiSetup::ReceiveQuestion(temporary, reply, *question, result.metadata.endpoint);
        else
#endif
        result.gemini = CompanionGeminiSetup::ReceiveGreeting(temporary, reply, result.metadata.endpoint);
        result.ok = result.gemini.ok;
        result.reason = result.gemini.reason;
        result.audio = reply.state;
        result.rms = reply.rms();
        if (result.ok) {
            // The cloud transport is already closed. Only the established
            // audio output task writes PCM; the UI loop owns expressions.
            voice_stage.store(CompanionSessionProbe::VoiceStage::Speaking);
            const auto started = esp_timer_get_time();
            result.ok = AudioService::GetInstance().PlayDiagnosticPcm(
                reply.samples(), reply.state.bytes / sizeof(int16_t), result.played_samples);
            // Keep wake detection disabled while the microphone's DMA history
            // passes the final speaker samples. This is local settling time.
            if (result.ok) vTaskDelay(pdMS_TO_TICKS(150));
            result.playback_ms = static_cast<uint32_t>((esp_timer_get_time() - started) / 1000);
            if (!result.ok) result.reason = "playback_failed";
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
            if (IsQuestion(kind) && question_cancelled.load()) { result.ok = false; result.reason = "cancelled"; }
#endif
        }
    }
#endif
    return result;
}

bool Request(Kind kind, [[maybe_unused]] std::uint32_t capture_id = 0
#if CONFIG_COMPANION_FOLLOWUP
        , CompanionSessionProbe::ConversationOwner owner = CompanionSessionProbe::ConversationOwner::Desktop
#endif
        ) {
#if CONFIG_COMPANION_MICROPHONE_PREP
    if (calibration_guard.load()) { ESP_LOGW(kTag, "REQUEST_REJECTED reason=calibrator_owned"); return false; }
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    if (question_capture_guard.load() && !IsLiveConversation(kind)) { ESP_LOGW(kTag, "REQUEST_REJECTED reason=question_capture_owned"); return false; }
#endif
    if (esp_timer_get_time() < retry_until_us.load()) { ESP_LOGW(kTag, "REQUEST_REJECTED reason=retry_window"); return false; }
    bool expected = false;
    if (!busy.compare_exchange_strong(expected, true)) { ESP_LOGW(kTag, "REQUEST_REJECTED reason=busy"); return false; }
    CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::TimeSync);
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
    if (kind == Kind::Voice || IsQuestion(kind)) voice_stage.store(IsLiveConversation(kind)
        ? CompanionSessionProbe::VoiceStage::LiveListening : CompanionSessionProbe::VoiceStage::Connecting);
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    pending_capture_id = capture_id;
    if (IsQuestion(kind)) question_cancelled.store(false);
#endif
    pending_kind = kind;
#if CONFIG_COMPANION_FOLLOWUP
    conversation_active.store(IsConversation(kind));
    live_conversation_active.store(IsLiveConversation(kind));
    conversation_turn.store(IsConversation(kind) ? 1 : 0);
    followup_capture_id.store(0);
    live_capture_id.store(0);
    conversation_owner_until.store(esp_timer_get_time() + companion_followup::kOwnerLeaseUs);
    conversation_pc_owner.store(owner == CompanionSessionProbe::ConversationOwner::Desktop);
    if (IsConversation(kind)) conversation_succeeded.store(false);
#if CONFIG_COMPANION_STANDALONE
    if (IsConversation(kind)) ++conversation_job;
#endif
#endif
    const auto created = xTaskCreate([](void*) {
        const auto kind = pending_kind;
        const auto started = esp_timer_get_time();
        ESP_LOGI(kTag, "REQUEST_BEGIN kind=%s no_audio_upload=%d", KindName(kind), !IsQuestion(kind));
#if CONFIG_COMPANION_FOLLOWUP
        if (IsConversation(kind)) ESP_LOGI(IsLiveConversation(kind) ? "LiveConversation" : "CompanionConversation", "OWNER mode=%s heartbeat_required=%d",
            conversation_pc_owner.load() ? "desktop" : "standalone", conversation_pc_owner.load());
#endif
        const auto result = Perform(kind,
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
            pending_capture_id
#else
            0
#endif
        );
#if CONFIG_COMPANION_FOLLOWUP
        // Fetch/validation can fail before RunLive acquires the initial
        // producer. Signal that producer too; the UI releases its completed
        // storage after observing Finished, without freeing a running worker.
        if (IsLiveConversation(kind)) AudioService::GetInstance().CancelQuestionStream(pending_capture_id);
#endif
#if CONFIG_COMPANION_GEMINI_SETUP_PROBE
        if (kind == Kind::Gemini) {
            ESP_LOGI("CompanionGemini", "RESULT ok=%d upgrade_http=%d setup_ack=%d close_sent=%d close_ack=%d close_code=%u ack_bytes=%u elapsed_ms=%lu cleanup=1 no_question=1 no_audio_upload=1",
                result.gemini.ok, result.gemini.upgrade_http, result.gemini.setup_ack, result.gemini.close_sent,
                result.gemini.close_ack, result.gemini.close_code, result.gemini.ack_bytes,
                static_cast<unsigned long>(result.gemini.elapsed_ms));
        }
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
        if ((kind == Kind::Voice || IsQuestion(kind)) && !IsConversation(kind)) {
            ESP_LOGI(IsQuestion(kind) ? "CompanionQuestion" : "CompanionVoice", "RESULT ok=%d http=%d reason=%s upgrade_http=%d setup_ack=%d prompt_sent=%d turn_complete=%d close_sent=%d close_ack=%d close_code=%u audio_bytes=%u chunks=%u sample_rate=24000 played_samples=%lu duration_ms=%u rms=%u peak=%u clipped=%u playback_ms=%lu elapsed_ms=%lu cleanup=1 no_audio_upload=%d",
                result.ok, result.http_status, result.reason, result.gemini.upgrade_http, result.gemini.setup_ack,
                result.gemini.prompt_sent, result.audio.turn_complete, result.gemini.close_sent, result.gemini.close_ack,
                result.gemini.close_code, static_cast<unsigned>(result.audio.bytes), result.audio.chunks,
                static_cast<unsigned long>(result.played_samples), static_cast<unsigned>(result.audio.bytes / 48),
                result.rms, result.audio.peak, result.audio.clipped, static_cast<unsigned long>(result.playback_ms),
                static_cast<unsigned long>((esp_timer_get_time() - started) / 1000), !IsQuestion(kind));
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
            if (IsQuestion(kind)) ESP_LOGI("CompanionQuestion", "INPUT bytes=%u chunks=%u stream_ended=%d sample_rate=16000 input_cleared=1",
                result.gemini.input_bytes, result.gemini.input_chunks, result.gemini.input_ended);
#endif
        }
#endif
#if CONFIG_COMPANION_FOLLOWUP
        if (IsConversation(kind)) {
            const auto& c = result.conversation;
            const char* tag = IsLiveConversation(kind) ? "LiveConversation" : "CompanionConversation";
            for (unsigned i = 0; !IsLiveConversation(kind) && i < c.turns.size(); ++i) {
                const auto& t = c.turns[i];
                if (t.upload_ms || t.input_chunks) ESP_LOGI(tag, "UPLOAD_HEALTH turn=%u bytes=%u chunks=%u ended=%d upload_ms=%u max_send_ms=%u slow_sends=%u",
                    t.number, t.input_bytes, t.input_chunks, t.input_ended, t.upload_ms, t.max_send_ms, t.slow_sends);
            }
            ESP_LOGI(tag, "CLEANUP reason=%s", c.cleanup_reason);
            ESP_LOGI(tag, "WRITE_STATS calls=%u waits=%u partials=%u question_retries=0", c.write_calls, c.write_waits, c.short_writes);
            ESP_LOGI(tag, "RESULT ok=%d http=%d reason=%s upgrade_http=%d setup_ack=%d close_sent=%d close_ack=%d close_code=%u turns=%u followup_captures=%u quiet_discards=%u elapsed_ms=%lu cleanup=1 same_connection=1 fixture=%d interrupted_turns=%u",
                result.ok, result.http_status, result.reason, c.connection.upgrade_http, c.connection.setup_ack,
                c.connection.close_sent, c.connection.close_ack, c.connection.close_code, c.completed_turns,
                c.followup_captures, c.quiet_discards, static_cast<unsigned long>((esp_timer_get_time() - started) / 1000),
                kind == Kind::ConversationFixture || IsLiveFixture(kind), c.interrupted_turns);
            conversation_active.store(false);
            live_conversation_active.store(false);
            const auto abandoned_live = live_capture_id.exchange(0);
            if (abandoned_live) AudioService::GetInstance().CancelQuestionStream(abandoned_live);
            conversation_succeeded.store(result.ok);
#if CONFIG_COMPANION_STANDALONE
            {
                std::lock_guard<std::mutex> lock(last_conversation_mutex);
                last_conversation = {true, kind == Kind::ConversationFixture || IsLiveFixture(kind), conversation_pc_owner.load(), conversation_job, result.http_status, c};
                last_conversation.result.reason = result.reason;
                last_conversation.result.ok = result.ok;
            }
#endif
            const auto abandoned = followup_capture_id.exchange(0);
            if (abandoned) AudioService::GetInstance().DiscardQuestionAudio(abandoned);
        }
#endif
        ESP_LOGI(kTag, "RESULT kind=%s ok=%d http=%d reason=%s temporary_bytes=%u start_in_s=%d expires_in_s=%d elapsed_ms=%lu discarded=1",
            KindName(kind), result.ok, result.http_status, result.reason,
            static_cast<unsigned>(result.metadata.temporary_bytes), result.metadata.start_in_seconds,
            result.metadata.expires_in_seconds, static_cast<unsigned long>((esp_timer_get_time() - started) / 1000));
        CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::Idle);
        if (kind == Kind::Voice || IsQuestion(kind)) {
            // Publish only the final outcome, after transport/audio cleanup.
            // Copy the reason so the UI never borrows a task-owned pointer.
            std::lock_guard<std::mutex> lock(last_diagnostic_mutex);
            ++last_diagnostic.sequence;
            last_diagnostic.ok = result.ok;
            last_diagnostic.http = result.http_status;
            std::snprintf(last_diagnostic.reason, sizeof(last_diagnostic.reason), "%s", result.reason);
            const char* cleanup_reason = "none";
#if CONFIG_COMPANION_FOLLOWUP
            if (IsConversation(kind)) cleanup_reason = result.conversation.cleanup_reason;
#endif
            std::snprintf(last_diagnostic.cleanup_reason, sizeof(last_diagnostic.cleanup_reason), "%s", cleanup_reason);
        }
        busy.store(false);
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
        if (kind == Kind::Voice || IsQuestion(kind)) voice_stage.store(CompanionSessionProbe::VoiceStage::Finished);
#endif
        vTaskDelete(nullptr);
    }, "session_probe", (kind == Kind::Voice || IsQuestion(kind) || kind == Kind::Gemini) ? 16384 : 12288, nullptr, 1, nullptr);
    if (created != pdPASS) {
        CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::Idle);
        busy.store(false);
#if CONFIG_COMPANION_FOLLOWUP
        conversation_active.store(false);
        live_conversation_active.store(false);
        live_capture_id.store(0);
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
        if (kind == Kind::Voice || IsQuestion(kind)) voice_stage.store(CompanionSessionProbe::VoiceStage::Idle);
#endif
        ESP_LOGE(kTag, "REQUEST_REJECTED reason=task_allocation_failed");
    }
    return created == pdPASS;
}
}  // namespace

namespace CompanionSessionProbe {
void SetConnectionPhase(ConnectionPhase phase) { connection_phase.store(phase); }
ConnectionPhase GetConnectionPhase() { return connection_phase.load(); }
LastDiagnosticResult GetLastDiagnosticResult() {
    std::lock_guard<std::mutex> lock(last_diagnostic_mutex);
    return last_diagnostic;
}
std::uint32_t RetryRemainingMs(std::int64_t now_us) {
    const auto deadline_us = retry_until_us.load();
    return deadline_us > now_us ? static_cast<std::uint32_t>((deadline_us - now_us + 999) / 1000) : 0;
}
#if CONFIG_COMPANION_STANDALONE
bool RequestCloudPrepare() {
    const auto now = esp_timer_get_time();
    if (!WifiManager::GetInstance().IsConnected() || !device_configured.load() ||
        now < retry_until_us.load()) return false;
#if CONFIG_COMPANION_MICROPHONE_PREP
    if (calibration_guard.load()) return false;
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    if (question_capture_guard.load()) return false;
#endif
    std::lock_guard<std::mutex> lock(cloud_prepare_mutex);
    if (cloud_prepare_result.state == CloudPrepareState::Warming)
        return !cloud_prepare_cancelled.load();
    if (cloud_prepare_result.state == CloudPrepareState::Ready && companion_prepare::Fresh(cloud_ready_until_us, now))
        return true;
    if (now < cloud_retry_until_us) return false;
    bool expected = false;
    if (!busy.compare_exchange_strong(expected, true)) return false;
    cloud_prepare_cancelled.store(false);
    cloud_prepare_started_us = now;
    cloud_ready_until_us = cloud_retry_until_us = 0;
    const auto sequence = cloud_prepare_result.sequence + 1;
    cloud_prepare_result = {};
    cloud_prepare_result.sequence = sequence;
    cloud_prepare_result.state = CloudPrepareState::Warming;
    std::snprintf(cloud_prepare_result.reason, sizeof(cloud_prepare_result.reason), "warming");
    SetConnectionPhase(ConnectionPhase::TimeSync);
    const auto created = xTaskCreate([](void*) { RunCloudPreparation(); },
        "cloud_prepare", 12288, nullptr, 1, nullptr);
    if (created != pdPASS) {
        SetConnectionPhase(ConnectionPhase::Idle);
        busy.store(false);
        cloud_prepare_result.state = CloudPrepareState::Failed;
        ++cloud_prepare_result.sequence;
        cloud_prepare_result.retry_ms = companion_prepare::kFailureCooldownMs;
        cloud_retry_until_us = now + companion_prepare::kFailureCooldownMs * 1000LL;
        std::snprintf(cloud_prepare_result.reason, sizeof(cloud_prepare_result.reason), "allocation_failed");
        return false;
    }
    ESP_LOGI("CloudPrepare", "BEGIN deadline_ms=120000 http_ms=5000 poll_ms=2000 no_audio_upload=1 no_session=1");
    return true;
}

void CancelCloudPrepare() {
    std::lock_guard<std::mutex> lock(cloud_prepare_mutex);
    cloud_prepare_cancelled.store(true);
    cloud_ready_until_us = cloud_retry_until_us = 0;
    if (cloud_prepare_result.state != CloudPrepareState::Idle) ++cloud_prepare_result.sequence;
    cloud_prepare_result.state = CloudPrepareState::Idle;
    cloud_prepare_result.retry_ms = 0;
    std::snprintf(cloud_prepare_result.reason, sizeof(cloud_prepare_result.reason), "cancelled");
    // Never release busy here: the owner may still be closing TLS or SNTP.
}

CloudPrepareResult GetCloudPrepareResult() {
    const auto now = esp_timer_get_time();
    std::lock_guard<std::mutex> lock(cloud_prepare_mutex);
    auto result = cloud_prepare_result;
    result.retry_ms = companion_prepare::RemainingMs(cloud_retry_until_us, now);
    if (result.state == CloudPrepareState::Warming)
        result.elapsed_ms = static_cast<std::uint32_t>(std::max<std::int64_t>(0, now - cloud_prepare_started_us) / 1000);
    if (result.state == CloudPrepareState::Ready && !companion_prepare::Fresh(cloud_ready_until_us, now)) {
        result.state = CloudPrepareState::Idle;
        std::snprintf(result.reason, sizeof(result.reason), "readiness_expired");
    }
    return result;
}

bool CloudReady(std::int64_t now_us) {
    if (!WifiManager::GetInstance().IsConnected()) return false;
    std::lock_guard<std::mutex> lock(cloud_prepare_mutex);
    return cloud_prepare_result.state == CloudPrepareState::Ready && companion_prepare::Fresh(cloud_ready_until_us, now_us);
}
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
#if COMPANION_QUESTION_FIXTURE
bool RequestQuestionFixture() { return WifiManager::GetInstance().IsConnected() && Request(Kind::Fixture); }
#endif
void SetQuestionCaptureGuard(bool active) { question_capture_guard.store(active); }
bool RequestQuestion(std::uint32_t capture_id) {
    if (!WifiManager::GetInstance().IsConnected()) { ESP_LOGW("CompanionQuestion", "REQUEST_REJECTED reason=wifi_required"); return false; }
    return Request(Kind::Question, capture_id);
}
void CancelQuestion() {
    question_cancelled.store(true);
    AudioService::GetInstance().CancelConnectionCue();
}
bool QuestionCancelled() { return question_cancelled.load(); }
#if CONFIG_COMPANION_FOLLOWUP
bool RequestConversation(std::uint32_t capture_id, ConversationOwner owner) {
    return WifiManager::GetInstance().IsConnected() && Request(Kind::Conversation, capture_id, owner);
}
bool RequestLiveConversation(std::uint32_t capture_id, ConversationOwner owner) {
    return capture_id && WifiManager::GetInstance().IsConnected() && Request(Kind::LiveConversation, capture_id, owner);
}
bool LiveConversationActive() { return live_conversation_active.load(); }
bool SubmitLiveCapture(std::uint32_t capture_id) {
    if (!capture_id || !live_conversation_active.load() || !conversation_active.load() || question_cancelled.load() ||
        !WifiManager::GetInstance().IsConnected()) return false;
    auto capture = AudioService::GetInstance().GetQuestionStream(capture_id);
    if (!capture) return false;
    auto stage = voice_stage.load();
    if (stage != VoiceStage::WarmIdle && stage != VoiceStage::FollowupRequested) return false;
    const auto previous_stage = stage;
    if (!voice_stage.compare_exchange_strong(stage, VoiceStage::LiveListening)) return false;
    capture->submitted_us.store(esp_timer_get_time(), std::memory_order_release);
    std::uint32_t empty = 0;
    if (live_capture_id.compare_exchange_strong(empty, capture_id)) {
        if (live_conversation_active.load() && conversation_active.load() && !question_cancelled.load()) return true;
        auto submitted = capture_id;
        live_capture_id.compare_exchange_strong(submitted, 0);
        return false;
    }
    stage = VoiceStage::LiveListening;
    voice_stage.compare_exchange_strong(stage, previous_stage);
    return false;
}
std::uint32_t TakeLiveCaptureId() { return live_capture_id.exchange(0); }
bool LastConversationSucceeded() { return conversation_succeeded.load(); }
#if COMPANION_QUESTION_FIXTURE
bool RequestConversationFixture(ConversationOwner owner) { return WifiManager::GetInstance().IsConnected() && Request(Kind::ConversationFixture, 0, owner); }
bool RequestLiveConversationFixture(std::uint32_t capture_id, ConversationOwner owner) {
    return capture_id && WifiManager::GetInstance().IsConnected() && Request(Kind::LiveConversationFixture, capture_id, owner);
}
#endif
bool ConversationActive() { return conversation_active.load(); }
unsigned ConversationTurn() { return conversation_turn.load(); }
void SetConversationStage(VoiceStage stage, unsigned turn) { conversation_turn.store(turn); voice_stage.store(stage); }
void RequestFollowupCapture() { followup_capture_id.store(0); voice_stage.store(VoiceStage::FollowupRequested); }
bool BeginFollowupCapture() {
    auto expected = VoiceStage::FollowupRequested;
    return conversation_active.load() && !question_cancelled.load() && voice_stage.compare_exchange_strong(expected, VoiceStage::FollowupListening);
}
bool SubmitFollowupCapture(std::uint32_t capture_id) {
    if (!conversation_active.load() || question_cancelled.load() || voice_stage.load() != VoiceStage::FollowupListening || !capture_id) return false;
    std::uint32_t empty = 0;
    return followup_capture_id.compare_exchange_strong(empty, capture_id);
}
std::uint32_t TakeFollowupCaptureId() { return followup_capture_id.exchange(0); }
void HeartbeatConversation(std::int64_t now_us) {
    const auto until = conversation_owner_until.load();
    if (conversation_active.load() && conversation_pc_owner.load() && !question_cancelled.load() && now_us < until)
        conversation_owner_until.store(now_us + companion_followup::kOwnerLeaseUs);
}
#endif
#endif
#if CONFIG_COMPANION_MICROPHONE_PREP
bool IsBusy() { return busy.load(); }
bool IsConfigured() { return device_configured.load(); }
bool AdmissionOpen(std::int64_t now_us) { return now_us >= retry_until_us.load(); }
void SetCalibrationGuard(bool active) { calibration_guard.store(active); }
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
bool RequestVoice() {
    if (!WifiManager::GetInstance().IsConnected()) { ESP_LOGW("CompanionVoice", "REQUEST_REJECTED reason=wifi_required"); return false; }
    return Request(Kind::Voice);
}
VoiceStage GetVoiceStage() { return voice_stage.load(); }
void SetVoiceStage(VoiceStage stage) { voice_stage.store(stage); }
void AcknowledgeVoice() { voice_stage.store(VoiceStage::Idle); }
#endif
void Initialize() {
    Credential credential;
    device_configured.store(LoadCredential(credential));
#if CONFIG_COMPANION_CLOUD_WAKE
    ESP_LOGI(kTag, "MODE manual-session-probe audio_upload=explicit_or_armed_wake boot_session_requests=0");
#elif CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    ESP_LOGI(kTag, "MODE manual-session-probe audio_upload=manual_question_only automatic_requests=0");
#else
    ESP_LOGI(kTag, "MODE manual-session-probe no_audio_upload=1 automatic_requests=0");
#endif
    ESP_LOGI(kTag, "COMMANDS g=session-check b=wrong-credential-check u=missing-credential-check provision=private-host-tool");
#if CONFIG_COMPANION_GEMINI_SETUP_PROBE
    CompanionGeminiSetup::Initialize();
    ESP_LOGI(kTag, "COMMANDS j=direct-Gemini-setup-check");
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
    ESP_LOGI("CompanionVoice", "COMMANDS v=fixed-Gemini-greeting no_audio_upload=1");
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    ESP_LOGI("CompanionQuestion", "COMMANDS q=manual-microphone-question x=cancel automatic_requests=0");
#endif
    PrintStatus();
}
void PrintStatus() {
    ESP_LOGI(kTag, "CLOCK unix_s=%lu", static_cast<unsigned long>(std::max<time_t>(0, std::time(nullptr))));
    uint8_t mac[6]{};
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    Credential credential;
    ESP_LOGI(kTag, "PROTOCOL version=1 mac=%02x:%02x:%02x:%02x:%02x:%02x configured=%d busy=%d",
        mac[0], mac[1], mac[2], mac[3], mac[4], mac[5], LoadCredential(credential), busy.load());
#if CONFIG_COMPANION_GEMINI_SETUP_PROBE
    ESP_LOGI(kTag, "FEATURES gemini_setup=1 automatic_requests=0 audio_upload=0");
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
    ESP_LOGI(kTag, "VOICE_FEATURE enabled=1 fixed_greeting=1 automatic_requests=0 audio_upload=0");
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
#if CONFIG_COMPANION_CLOUD_WAKE
    ESP_LOGI("CompanionQuestion", "FEATURE enabled=1 explicit_start=1 capture_samples=64000 audio_upload=explicit_or_armed_wake");
#else
    ESP_LOGI("CompanionQuestion", "FEATURE enabled=1 explicit_start=1 capture_samples=64000 audio_upload=manual_only");
#endif
#if COMPANION_QUESTION_FIXTURE
    ESP_LOGI("CompanionQuestion", "FIXTURE_FEATURE enabled=1 microphone=0");
#endif
#endif
#if CONFIG_COMPANION_FOLLOWUP
    ESP_LOGI("CompanionConversation", "FEATURE version=1 arm=c max_turns=2 followup_ms=4000 owner_lease_ms=10000 boot_armed=0");
    ESP_LOGI("CompanionConversation", "WRITE_POLICY version=1 resume_partial=1 frame_timeout_ms=1000 question_retries=0");
    ESP_LOGI("LiveConversation", "LIVE_FEATURE version=1 connection_during_capture=1 warm_wake=1 automatic_replay=0");
    ESP_LOGI("LiveConversation", "LIVE_STATUS active=%d pending_capture=%lu stage=%u turn=%u",
        live_conversation_active.load(), static_cast<unsigned long>(live_capture_id.load()),
        static_cast<unsigned>(voice_stage.load()), conversation_turn.load());
#endif
#if CONFIG_COMPANION_STANDALONE
    const auto preparation = GetCloudPrepareResult();
    ESP_LOGI("CloudPrepare", "STATUS state=%u sequence=%lu http=%d reason=%s elapsed_ms=%lu retry_ms=%lu",
        static_cast<unsigned>(preparation.state), static_cast<unsigned long>(preparation.sequence), preparation.http,
        preparation.reason, static_cast<unsigned long>(preparation.elapsed_ms), static_cast<unsigned long>(preparation.retry_ms));
    LastConversation last;
    { std::lock_guard<std::mutex> lock(last_conversation_mutex); last = last_conversation; }
    ESP_LOGI("Standalone", "LAST_CONVERSATION valid=%d job=%u ok=%d http=%d reason=%s turns=%u quiet_discards=%u input_bytes=%s played_samples=%s close_ack=%d close_code=%u fixture=%d owner=%s",
        last.valid, last.job, last.result.ok, last.http, last.result.reason, last.result.completed_turns,
        last.result.quiet_discards, companion_log::Decimal(last.result.input_bytes).data(), companion_log::Decimal(last.result.played_samples).data(),
        last.result.connection.close_ack, last.result.connection.close_code, last.fixture,
        last.pc_owner ? "desktop" : "standalone");
#endif
}
void Poll(std::int64_t now_us) {
    if (provision_frame.Expire(now_us)) ESP_LOGW(kTag, "PROVISION ok=0 reason=frame_timeout");
#if CONFIG_COMPANION_FOLLOWUP
    if (conversation_active.load() && conversation_pc_owner.load() && now_us >= conversation_owner_until.load() && !question_cancelled.exchange(true))
        ESP_LOGW("CompanionConversation", "OWNER_EXPIRED cancelled=1");
#endif
}
bool HandleSerialByte(char byte, std::int64_t now_us) {
    const auto event = provision_frame.Feed(byte, now_us);
    if (event == companion_session::ProvisionEvent::Ready) {
        const bool saved = !busy.load() && StoreCredential(provision_frame.credential());
        if (saved) device_configured.store(true);
        provision_frame.Reset();
        ESP_LOGI(kTag, "PROVISION ok=%d", saved);
        return true;
    }
    if (event == companion_session::ProvisionEvent::Invalid) { ESP_LOGW(kTag, "PROVISION ok=0 reason=invalid_frame"); return true; }
    if (event == companion_session::ProvisionEvent::Receiving) return true;
    if (byte == 'g') { Request(Kind::Session); return true; }
    if (byte == 'b') { Request(Kind::Wrong); return true; }
    if (byte == 'u') { Request(Kind::Missing); return true; }
#if CONFIG_COMPANION_GEMINI_SETUP_PROBE
    if (byte == 'j') { Request(Kind::Gemini); return true; }
#endif
    return false;
}
}  // namespace CompanionSessionProbe
