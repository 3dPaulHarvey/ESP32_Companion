#include "hardware_diagnostics.h"

#include "audio_service.h"
#include "assets.h"
#include "assets/sounds.h"
#include "audio_codec.h"
#include "board.h"
#include "display.h"
#include "local_companion_cycle.h"
#include "audio/local_pcm_capture.h"
#include "audio/local_capture_config.h"
#include "audio/calibration_lease.h"
#include "companion/wake_question_policy.h"
#include "companion/standalone_policy.h"
#include "companion/response_recovery_policy.h"
#include "companion/diagnostic_notice_policy.h"
#include "companion/numeric_log.h"
#if CONFIG_COMPANION_STANDALONE
#include "companion/question_stream.h"
#include "companion/connection_cue_policy.h"
#include "companion/field_startup_policy.h"
#include "companion/field_wifi_setup.h"
#include "connection_cue_data.h"
#include "companion/speech_endpoint_policy.h"
#include "companion/live_session_policy.h"
#if COMPANION_QUESTION_FIXTURE
#include "companion/question_fixture.h"
#include "companion/barge_in_fixture.h"
#endif
#endif
#include <cstring>
#if CONFIG_COMPANION_SESSION_PROBE
#include "companion/session_probe.h"
#endif

#include <atomic>
#include <algorithm>
#include <cstdio>
#include <fcntl.h>
#include <unistd.h>

#include <esp_flash.h>
#include <esp_event.h>
#include <esp_heap_caps.h>
#include <esp_log.h>
#include <esp_partition.h>
#include <esp_timer.h>
#include <esp_wifi.h>
#include <driver/usb_serial_jtag.h>
#include <driver/usb_serial_jtag_vfs.h>
#include <wifi_manager.h>

namespace {
constexpr char kTag[] = "HardwareDiagnostics";
#if CONFIG_COMPANION_STANDALONE
// Developer synthetic images never automatically upload room audio.
#if COMPANION_QUESTION_FIXTURE
constexpr bool kAutomaticWake = false;
#else
constexpr bool kAutomaticWake = true;
#endif
void PrintResponsePolicy() {
    ESP_LOGI("LiveConversation", "RESPONSE_POLICY first_audio_ms=%u stall_ms=%u generation_ms=%u setup_ms=%u completion_grace_ms=%u",
        static_cast<unsigned>(companion_response::kFirstAudioTimeoutUs / 1000),
        static_cast<unsigned>(companion_response::kAudioStallTimeoutUs / 1000),
        static_cast<unsigned>(companion_response::kGenerationTimeoutUs / 1000),
        static_cast<unsigned>(companion_response::kSetupTimeoutUs / 1000),
        static_cast<unsigned>(companion_response::kCompletionGraceUs / 1000));
}
#endif
#if CONFIG_COMPANION_SESSION_PROBE
constexpr char kCloudMode[] = "manual-session-probe";
#else
constexpr char kCloudMode[] = "disabled";
#endif
ESP_EVENT_DEFINE_BASE(DIAGNOSTIC_WIFI_EVENT);
const char* diagnostic_status = "BOOT";
std::int64_t diagnostic_state_started_us = 0;

void SetStatus(Display& display, const char* status) {
    if (std::strcmp(diagnostic_status, status)) {
        diagnostic_status = status;
        diagnostic_state_started_us = esp_timer_get_time();
    }
    display.SetStatus(status);
}

void PrintMemory() {
    ESP_LOGI(kTag, "HEAP internal_free=%u internal_min=%u internal_largest=%u psram_total=%u psram_free=%u",
        static_cast<unsigned>(heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)),
        static_cast<unsigned>(heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)),
        static_cast<unsigned>(heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)),
        static_cast<unsigned>(heap_caps_get_total_size(MALLOC_CAP_SPIRAM)),
        static_cast<unsigned>(heap_caps_get_free_size(MALLOC_CAP_SPIRAM)));
}

void PrintFlashLayout() {
    uint32_t flash_size = 0;
    ESP_ERROR_CHECK(esp_flash_get_size(nullptr, &flash_size));
    ESP_LOGI(kTag, "FLASH bytes=%lu", static_cast<unsigned long>(flash_size));
    for (const char* name : {"nvs", "otadata", "phy_init", "ota_0", "ota_1", "assets"}) {
        auto partition = esp_partition_find_first(ESP_PARTITION_TYPE_ANY, ESP_PARTITION_SUBTYPE_ANY, name);
        if (partition != nullptr) {
            ESP_LOGI(kTag, "PARTITION %s offset=0x%lx size=0x%lx", name,
                static_cast<unsigned long>(partition->address), static_cast<unsigned long>(partition->size));
        } else {
            ESP_LOGE(kTag, "PARTITION missing: %s", name);
        }
    }
}

void SetFace(Display& display, FaceState face, const char* label, const char* status = nullptr) {
    // Keep state transitions compatible with serial tools; the OLED now uses
    // the full screen for diagnostics instead of an animated face.
    SetStatus(display, status ? status : (face == FaceState::Listening ? "LISTENING"
        : (face == FaceState::Speaking ? "CUE" : "READY")));
    ESP_LOGI(kTag, "FACE %s", label);
}

void PrintHelp() {
    ESP_LOGI(kTag, "COMMANDS h=help n=synthetic-cycle x=cancel-capture d=display-cycle t=local-cue w=WiFi-start o=WiFi-off r=disconnect/retry s=status");
#if CONFIG_COMPANION_STANDALONE
    ESP_LOGI(kTag, "FIELD_COMMANDS J=prepare-cloud-no-audio W=phone-WiFi-setup BOOT-hold-3s=phone-setup");
#endif
}

void PrintCapturePolicy() {
    ESP_LOGI("LocalCompanion", "CAPTURE_POLICY samples=%u bytes=%u duration_ms=%u sample_rate=16000 worker_timeout_ms=%u pcm_shift=%u",
        static_cast<unsigned>(companion_capture::kSamples), static_cast<unsigned>(companion_capture::kBytes),
        companion_capture::kDurationMs, companion_capture::kWorkerTimeoutMs, companion_capture::kPcmShift);
#if CONFIG_COMPANION_MICROPHONE_PREP
    ESP_LOGI("MicrophonePrep", "FEATURE enabled=1 capture_only=1 wake_shift=12 audio_upload=0");
    ESP_LOGI("MicrophonePrep", "CALIBRATOR_PROTOCOL version=1 lease_ms=10000 recording_event=1");
#endif
#if CONFIG_COMPANION_CLOUD_WAKE
    ESP_LOGI("CloudWake", "FEATURE version=1 single_turn=1 lease_ms=10000 window_ms=60000 boot_armed=0");
#endif
}

const char* WifiEventName(WifiEvent event) {
    switch (event) {
        case WifiEvent::Scanning: return "scanning";
        case WifiEvent::Connecting: return "connecting";
        case WifiEvent::Connected: return "connected";
        case WifiEvent::Disconnected: return "disconnected";
        case WifiEvent::ConfigModeEnter: return "config-enter";
        case WifiEvent::ConfigModeExit: return "config-exit";
    }
    return "unknown";
}
}  // namespace

[[noreturn]] void RunHardwareDiagnostics() {
    // IDF's nonblocking VFS read checks the driver's RX ring buffer even when
    // its default polling backend is selected. Install the RX driver explicitly.
    auto usb_config = USB_SERIAL_JTAG_DRIVER_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&usb_config));
    usb_serial_jtag_vfs_use_driver();
#if CONFIG_COMPANION_STANDALONE
    ESP_LOGI(kTag, "MODE standalone companion; cloud=%s; WiFi=auto", kCloudMode);
#else
    ESP_LOGI(kTag, "MODE local diagnostics; cloud=%s; WiFi=off", kCloudMode);
#endif
    auto& board = Board::GetInstance();
    auto& display = *board.GetDisplay();
    auto& codec = *board.GetAudioCodec();
    // Local asset loading binds models to this existing service instance.
    auto& audio = AudioService::GetInstance();
    audio.Initialize(&codec);
    ESP_LOGI(kTag, "AUDIO input=%dHz/%dch output=%dHz/%dch reference=%d",
        codec.input_sample_rate(), codec.input_channels(), codec.output_sample_rate(),
        codec.output_channels(), codec.input_reference());
    ESP_ERROR_CHECK(codec.input_sample_rate() == 16000 && codec.output_sample_rate() == 24000
        ? ESP_OK : ESP_ERR_INVALID_STATE);
    PrintFlashLayout();

    SetStatus(display, "BOOT");
    display.SetDiagnostics("Audio ready", "Loading wake", "Please wait");

    std::atomic<uint32_t> wake_count{0};
    AudioServiceCallbacks callbacks;
    callbacks.on_wake_word_detected = [&wake_count](const std::string&) {
        // Called from the AFE fetch task: let the diagnostic loop own re-arming/UI.
        wake_count.fetch_add(1, std::memory_order_relaxed);
    };
    audio.SetCallbacks(callbacks);
    const bool applied = Assets::GetInstance().Apply();
    if (!applied || !audio.IsAfeWakeWord()) {
        ESP_LOGE(kTag, "FAIL local wake model missing/invalid; flash generated English assets");
        SetStatus(display, "ERROR");
        display.SetDiagnostics("Wake model", "Missing assets", "Reflash assets");
        while (true) { vTaskDelay(pdMS_TO_TICKS(1000)); }
    }
    audio.Start();
    audio.EnableWakeWordDetection(true);
    if (!audio.IsWakeWordRunning()) {
        ESP_LOGE(kTag, "FAIL wake detector did not initialize");
        SetStatus(display, "ERROR");
        display.SetDiagnostics("Wake detector", "Start failed", "Restart device");
        while (true) { vTaskDelay(pdMS_TO_TICKS(1000)); }
    }

    setvbuf(stdin, nullptr, _IONBF, 0);
    const int input_flags = fcntl(STDIN_FILENO, F_GETFL, 0);
    ESP_ERROR_CHECK(input_flags >= 0 && fcntl(STDIN_FILENO, F_SETFL, input_flags | O_NONBLOCK) == 0
        ? ESP_OK : ESP_FAIL);
    PrintHelp();
    PrintMemory();
    PrintCapturePolicy();
    ESP_LOGI(kTag, "WAKE_READY count=0 phrase=Hi,ESP WiFi=off cloud=%s", kCloudMode);
#if CONFIG_COMPANION_SESSION_PROBE
    CompanionSessionProbe::Initialize();
#endif

    auto& wifi = WifiManager::GetInstance();
    bool wifi_active = false;
    bool wifi_connected = false;
    bool wifi_stop_pending = false;
#if CONFIG_COMPANION_FOLLOWUP
    bool wifi_stop_after_conversation = false;
#endif
    std::atomic<bool> wifi_stop_complete{false};
    esp_event_handler_instance_t stop_handler = nullptr;
    uint32_t handled_wakes = 0;
    LocalCompanionCycle cycle(companion_capture::kControllerTimeoutUs);
    uint32_t voice_cycles = 0;
    uint32_t serial_cycles = 0;
    const char* cycle_source = "none";
    int face_step = 0;
    int64_t face_deadline = 0;
    int64_t memory_deadline = esp_timer_get_time() + 10000000;
    bool capture_request_pending = false;
    bool capture_start_failed = false;
    bool wake_armed = true;
    companion_feedback::Notice failure_notice;
    const char* last_failure_label = nullptr;
    std::int64_t failure_visible_until = 0;
    std::int64_t diagnostics_due = 0;
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
    std::uint32_t diagnostic_result_sequence = 0;
#endif
    MicrophoneCalibrationLease calibration_lease;
#if CONFIG_COMPANION_CLOUD_WAKE
    companion_wake::Arm cloud_wake;
#endif
#if CONFIG_COMPANION_FOLLOWUP
    bool arm_conversation = false, conversation_capture = false, followup_capture = false, conversation_active_ui = false;
    auto reported_conversation_stage = CompanionSessionProbe::VoiceStage::Idle;
    unsigned reported_conversation_turn = 0;
#endif
#if CONFIG_COMPANION_STANDALONE
    companion_standalone::Policy standalone;
    companion_field::StartupPolicy field_startup;
    companion::FieldWifiSetup field_wifi;
    bool field_wifi_was_active = false;
    bool field_cue_played = false;
    std::int64_t field_prepare_deadline_us = 0;
    bool conversation_capture_autonomous = false, conversation_active_autonomous = false;
    uint32_t recording_reported = 0;
    bool live_ui_active = false, live_recording_reported = false, live_capture_reported = false, live_pause_pending = false;
    companion_connection_cue::Policy connection_cue;
    uint32_t live_capture_sequence = 0x10000000;
    uint32_t live_cleanup_id = 0;
    std::shared_ptr<companion_question::QuestionStream> live_capture;
    auto live_reported_stage = CompanionSessionProbe::VoiceStage::Idle;
    unsigned live_reported_turn = 0;
#if COMPANION_QUESTION_FIXTURE
    bool live_fixture_mode = false;
    bool barge_fixture_active = false;
    unsigned live_fixture_input = 0;
#endif
    const char* idle_status = nullptr;
    ESP_LOGI("Standalone", "FEATURE version=1 boot_wifi=1 auto_wake=%d max_turns=2 pc_heartbeat=0 control_lease_ms=10000 failure_cooldown_ms=5000", kAutomaticWake);
    PrintResponsePolicy();
    ESP_LOGI("LiveConversation", "CONNECTION_CUE_FEATURE enabled=%d samples=%u first_capture_only=1",
        !companion_connection_cue::kPcm.empty(), static_cast<unsigned>(companion_connection_cue::kPcm.size()));
    ESP_LOGI("LiveConversation", "FEATURE version=1 enabled=%d auto_wake=%d boot_session_requests=0 stream_input=1 stream_output=1 max_turns=0 quiet_ms=10000 silence_ms=600 max_capture_ms=10000 idle_ms=30000 session_ms=240000 pcm_shift=15 wake_shift=12 input_rate=16000 output_rate=24000",
        kAutomaticWake, kAutomaticWake);
    ESP_LOGI("FieldMode", "FEATURE prepare_on_boot=%d prepare_on_wake=1 idle_polling=0 ask_now_unchanged=1 wifi_phone_setup=1", kAutomaticWake);
#endif
    bool manual_voice_active = false;
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    bool question_capture = false;
    bool manual_question_active = false;
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
    bool manual_voice_speaking = false;
    auto manual_reported_stage = CompanionSessionProbe::VoiceStage::Idle;
#endif
    uint32_t capture_request_id = 0;
    uint32_t completed_reported = 0;
    const char* abort_reason = "none";
    ESP_LOGI("LocalCompanion", "STATE IDLE mode=bounded-pcm-capture capture=%s cloud=%s", companion_capture::kLabel, kCloudMode);
    ESP_LOGI("Diagnostics", "FEATURE screen=4_rows face=0 refresh_ms=200 error_tones=3 quiet_normal=1");

    auto note_failure = [&](const char* reason, std::int64_t now) {
        const auto tone = companion_feedback::ClassifyFailure(reason);
        if (tone == companion_feedback::ErrorTone::None) return;
        last_failure_label = companion_feedback::FailureLabel(reason);
        failure_visible_until = now + 15000000;
        failure_notice.Queue(tone, now);
        ESP_LOGI("Diagnostics", "FAILURE category=%u reason=%s", static_cast<unsigned>(tone), reason);
    };

    auto start_wifi = [&]() {
#if CONFIG_COMPANION_FOLLOWUP
        if (wifi_stop_after_conversation) {
            ESP_LOGW(kTag, "WIFI shutdown queued; wait for WIFI off"); return false;
        }
#endif
        if (wifi_stop_pending) {
            ESP_LOGW(kTag, "WIFI shutdown pending; wait for WIFI off");
            return false;
        }
        if (!wifi.IsInitialized()) {
            WifiManagerConfig config;
            config.language = "en-US";
            config.station_scan_min_interval_seconds = 5;
            config.station_scan_max_interval_seconds = 30;
            ESP_ERROR_CHECK(wifi.Initialize(config) ? ESP_OK : ESP_FAIL);
#if CONFIG_COMPANION_STANDALONE
            if (!field_wifi.Initialize()) ESP_LOGE("FieldMode", "WIFI_SETUP unavailable reason=initialization_failed");
#endif
            wifi.SetEventCallback([](WifiEvent event) {
                ESP_LOGI(kTag, "WIFI event=%s cloud=%s", WifiEventName(event), kCloudMode);
            });
            // The existing manager holds its mutex while unregistering Wi-Fi
            // callbacks during StopStation(). Dispatch shutdown on their own
            // default loop to avoid event-loop/manager lock inversion.
            ESP_ERROR_CHECK(esp_event_handler_instance_register(DIAGNOSTIC_WIFI_EVENT, 0,
                [](void* context, esp_event_base_t, int32_t, void*) {
                    WifiManager::GetInstance().StopStation();
                    static_cast<std::atomic<bool>*>(context)->store(true, std::memory_order_release);
                }, &wifi_stop_complete, &stop_handler));
        }
        if (!wifi_active) {
            wifi.StartStation();
            wifi_active = true;
            ESP_LOGI(kTag, "WIFI started with saved credentials; cloud=%s", kCloudMode);
        }
        return true;
    };

    auto arm_wake = [&]() {
#if CONFIG_COMPANION_STANDALONE
        if (field_wifi.Active() || field_startup.wants_capture()) return;
#endif
        if (!capture_request_pending && !manual_voice_active && !calibration_lease.held() && !wake_armed) {
            audio.EnableWakeWordDetection(true);
            wake_armed = true;
            ESP_LOGI(kTag, "WAKE_READY count=%lu WiFi=%s cloud=%s",
                static_cast<unsigned long>(handled_wakes), wifi_active ? "on" : "off", kCloudMode);
        }
    };

    auto on_transition = [&](LocalCompanionState previous) {
        ESP_LOGI("LocalCompanion", "STATE %s -> %s cycle=%lu source=%s",
            LocalCompanionCycle::StateName(previous), LocalCompanionCycle::StateName(cycle.state()),
            static_cast<unsigned long>(cycle.started()), cycle_source);
        switch (cycle.state()) {
            case LocalCompanionState::WakeDetected:
                failure_notice.Clear();
                last_failure_label = nullptr;
                audio.EnableWakeWordDetection(false);
                wake_armed = false;
                face_step = 0;
                SetFace(display, FaceState::Listening, "wake-detected");
                break;
            case LocalCompanionState::Listening:
                SetFace(display, FaceState::Listening, "listening/pcm-capture");
                capture_request_id = cycle.started();
                capture_request_pending = audio.BeginLocalCapture(capture_request_id
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
                    , question_capture
#endif
                );
                capture_start_failed = !capture_request_pending;
                if (capture_request_pending) {
                    ESP_LOGI("LocalCompanion", "CAPTURE_BEGIN request=%lu target_samples=%u bytes=%u sample_rate=16000 warmup_samples=3200",
                        static_cast<unsigned long>(capture_request_id), static_cast<unsigned>(companion_capture::kSamples),
                        static_cast<unsigned>(companion_capture::kBytes));
                } else {
                    ESP_LOGE("LocalCompanion", "CAPTURE_START_FAILED request=%lu", static_cast<unsigned long>(capture_request_id));
                    note_failure("capture_unavailable", esp_timer_get_time());
                }
                break;
            case LocalCompanionState::Speaking:
                if (
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
                    question_capture
#else
                    false
#endif
                ) {
                    // Question completion is visual. Advance the legacy state
                    // immediately instead of playing/waiting for its cue.
                    SetFace(display, FaceState::Idle, "question-complete", "CONNECTING");
                    cycle.FinishCue(esp_timer_get_time());
                } else {
                    SetFace(display, FaceState::Speaking, "speaking/local-cue");
                    audio.PlaySound(companion_sounds::kPopup);
                }
                break;
            case LocalCompanionState::Idle:
                SetFace(display, FaceState::Idle, "idle/blink");
                if (capture_request_pending) { audio.CancelLocalCapture(capture_request_id); }
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
                if (question_capture) {
                    question_capture = false;
                    CompanionSessionProbe::SetQuestionCaptureGuard(false);
#if CONFIG_COMPANION_FOLLOWUP
                    if (followup_capture) {
                        followup_capture = false;
                        if (cycle.completed() != completed_reported && CompanionSessionProbe::SubmitFollowupCapture(capture_request_id)) {
                            SetFace(display, FaceState::Idle, "checking/follow-up", "CHECKING");
                            ESP_LOGI("CompanionConversation", "CAPTURE_HANDOFF request=%lu after_turn=%u", static_cast<unsigned long>(capture_request_id), CompanionSessionProbe::ConversationTurn());
                        } else audio.DiscardQuestionAudio(capture_request_id);
                    } else {
                    const bool wants_conversation = conversation_capture;
                    conversation_capture = false;
                    const bool requested = cycle.completed() != completed_reported && (wants_conversation
                        ? CompanionSessionProbe::RequestConversation(capture_request_id
#if CONFIG_COMPANION_STANDALONE
                            , conversation_capture_autonomous ? CompanionSessionProbe::ConversationOwner::Standalone : CompanionSessionProbe::ConversationOwner::Desktop
#endif
                        ) : CompanionSessionProbe::RequestQuestion(capture_request_id));
#else
                    const bool requested = cycle.completed() != completed_reported && CompanionSessionProbe::RequestQuestion(capture_request_id);
#endif
                    if (requested) {
                        manual_voice_active = true; manual_question_active = true; manual_voice_speaking = false;
#if CONFIG_COMPANION_FOLLOWUP
                        conversation_active_ui = wants_conversation;
                        if (wants_conversation) {
#if CONFIG_COMPANION_STANDALONE
                            conversation_active_autonomous = conversation_capture_autonomous;
#endif
                            manual_question_active = false;
                            reported_conversation_stage = CompanionSessionProbe::VoiceStage::Idle;
                        }
#endif
                        SetFace(display, FaceState::Idle, "connecting/Gemini-question", "CONNECTING");
                        ESP_LOGI("CompanionQuestion", "UI state=CONNECTING wake_armed=0");
                    } else {
                        audio.DiscardQuestionAudio(capture_request_id);
                        ESP_LOGI("CompanionQuestion", "CAPTURE_DISCARDED request=%lu input_cleared=1", static_cast<unsigned long>(capture_request_id));
#if CONFIG_COMPANION_STANDALONE
                        if (wants_conversation && conversation_capture_autonomous) standalone.Finished(esp_timer_get_time(), false);
#endif
                    }
#if CONFIG_COMPANION_STANDALONE
                    conversation_capture_autonomous = false;
#endif
#if CONFIG_COMPANION_FOLLOWUP
                    }
#endif
                }
#endif
                if (cycle.completed() != completed_reported) {
                    completed_reported = cycle.completed();
                    ESP_LOGI("LocalCompanion", "CYCLE_COMPLETE cycle=%lu completed=%lu source=%s voice_started=%lu serial_started=%lu aborted=%lu",
                        static_cast<unsigned long>(cycle.started()), static_cast<unsigned long>(cycle.completed()),
                        cycle_source, static_cast<unsigned long>(voice_cycles), static_cast<unsigned long>(serial_cycles),
                        static_cast<unsigned long>(cycle.aborted()));
                } else {
                    ESP_LOGW("LocalCompanion", "CYCLE_ABORTED cycle=%lu aborted=%lu source=%s reason=%s",
                        static_cast<unsigned long>(cycle.started()), static_cast<unsigned long>(cycle.aborted()), cycle_source, abort_reason);
                }
                arm_wake();
                break;
        }
    };
    auto begin_cycle = [&](int64_t now, const char* source) {
#if CONFIG_COMPANION_STANDALONE
        if (field_wifi.Active() || field_startup.active()) return;
#endif
        const auto previous = cycle.state();
        if (manual_voice_active || (source[0] == 'v' && calibration_lease.held()) || capture_request_pending ||
#if CONFIG_COMPANION_STANDALONE
            live_cleanup_id ||
#endif
            !cycle.BeginWake(now)) {
            ESP_LOGI("LocalCompanion", "WAKE_IGNORED source=%s state=%s", source,
                LocalCompanionCycle::StateName(cycle.state()));
            return;
        }
        cycle_source = source;
        abort_reason = "none";
        if (source[0] == 'v') { ++voice_cycles; } else { ++serial_cycles; }
        on_transition(previous);
    };

    [[maybe_unused]] auto begin_question = [&](int64_t now, const char* source) {
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
        if (manual_voice_active || question_capture || calibration_lease.held() || capture_request_pending ||
            cycle.state() != LocalCompanionState::Idle || CompanionSessionProbe::IsBusy() || !audio.IsIdle()) {
            ESP_LOGW("CompanionQuestion", "REQUEST_REJECTED reason=local_busy"); return false;
        }
        if (!wifi.IsConnected()) { ESP_LOGW("CompanionQuestion", "REQUEST_REJECTED reason=wifi_required"); return false; }
        question_capture = true;
        CompanionSessionProbe::SetQuestionCaptureGuard(true);
        ESP_LOGI("CompanionQuestion", "CAPTURE_REQUESTED explicit_start=1 samples=64000");
        begin_cycle(now, source);
        return true;
#else
        (void)now; (void)source;
        return false;
#endif
    };

#if CONFIG_COMPANION_STANDALONE
    auto begin_live_capture = [&](bool fresh_session) {
        if (calibration_lease.held() || capture_request_pending || cycle.state() != LocalCompanionState::Idle ||
            field_wifi.Active() || live_cleanup_id || !wifi.IsConnected() || !audio.IsIdle() || (fresh_session && CompanionSessionProbe::IsBusy())) return false;
        audio.EnableWakeWordDetection(false); wake_armed = false;
        const auto id = ++live_capture_sequence;
        bool begun = false;
#if COMPANION_QUESTION_FIXTURE
        if (live_fixture_mode) {
            const auto step = live_fixture_input++ % 3;
            auto fixture = step == 0 ? MakeQuestionFixture() : MakeFollowupFixture(step == 2);
            begun = fixture && audio.BeginQuestionStreamFixture(id, fixture->data(), companion_question::kSamples, step != 2);
        } else
#endif
        begun = audio.BeginQuestionStream(id);
        if (!begun) {
            if (!fresh_session) CompanionSessionProbe::CancelQuestion();
            else { audio.EnableWakeWordDetection(true); wake_armed = true; }
            return false;
        }
        auto input = audio.GetQuestionStream(id);
        const bool requested = input && (fresh_session ?
#if COMPANION_QUESTION_FIXTURE
            (live_fixture_mode ? CompanionSessionProbe::RequestLiveConversationFixture(id) :
                CompanionSessionProbe::RequestLiveConversation(id, CompanionSessionProbe::ConversationOwner::Standalone))
#else
            CompanionSessionProbe::RequestLiveConversation(id, CompanionSessionProbe::ConversationOwner::Standalone)
#endif
            : CompanionSessionProbe::SubmitLiveCapture(id));
        if (!requested) {
            audio.CancelQuestionStream(id);
            if (!audio.ReleaseQuestionStream(id)) live_cleanup_id = id;
            if (!fresh_session) CompanionSessionProbe::CancelQuestion();
            else if (!live_cleanup_id) { audio.EnableWakeWordDetection(true); wake_armed = true; }
            return false;
        }
        live_capture = std::move(input);
        connection_cue.Begin(id, fresh_session && !field_cue_played);
        if (fresh_session && !field_cue_played) audio.PrepareConnectionCue(id);
        else audio.CancelConnectionCue();
        if (fresh_session) field_cue_played = false;
        failure_notice.Clear();
        last_failure_label = nullptr;
        live_capture_reported = live_recording_reported = false;
        live_ui_active = manual_voice_active = true;
        manual_question_active = manual_voice_speaking = false;
        live_reported_stage = CompanionSessionProbe::VoiceStage::Idle;
        live_reported_turn = 0;
        SetFace(display, FaceState::Listening, "live/microphone-warmup", "LISTENING");
        return true;
    };

    auto begin_field_prepare = [&](bool wake_requested, const char* source = "boot") {
        if (field_wifi.Active() || calibration_lease.held() || manual_voice_active || capture_request_pending ||
            cycle.state() != LocalCompanionState::Idle || !wifi.IsConnected()) return false;
        if (wake_requested && CompanionSessionProbe::CloudReady(esp_timer_get_time()))
            return begin_live_capture(true);
        if (!field_startup.active()) {
            if (!CompanionSessionProbe::RequestCloudPrepare()) return false;
            field_startup.Begin(wake_requested);
            field_cue_played = false;
            field_prepare_deadline_us = esp_timer_get_time() + 125000000;
            ESP_LOGI("FieldMode", "PREPARE_BEGIN source=%s microphone=0 idle_keepalive=0", wake_requested ? "wake" : source);
        } else if (wake_requested) field_startup.QueueWake();
        if (wake_requested) {
            audio.EnableWakeWordDetection(false); wake_armed = false;
            // One existing fixed character phrase, never captured or uploaded.
            if (!field_cue_played && !companion_connection_cue::kPcm.empty()) {
                audio.PrepareConnectionCue(companion_connection_cue::kManualRequest);
                if (audio.TryPlayConnectionCue(companion_connection_cue::kManualRequest,
                        companion_connection_cue::kPcm.data(), companion_connection_cue::kPcm.size(), false))
                    field_cue_played = true;
            }
        }
        failure_notice.Clear(); last_failure_label = nullptr;
        SetStatus(display, "VOICE WARMING");
        return true;
    };

    auto cancel_field_prepare = [&]() {
        CompanionSessionProbe::CancelCloudPrepare();
        field_startup.Cancel();
        field_cue_played = false;
        audio.CancelConnectionCue();
        handled_wakes = wake_count.load(std::memory_order_relaxed);
        if (!live_cleanup_id && cycle.state() == LocalCompanionState::Idle && audio.IsIdle()) arm_wake();
    };
#endif

    while (true) {
        const int64_t now = esp_timer_get_time();
#if CONFIG_COMPANION_STANDALONE
        if (live_cleanup_id && audio.ReleaseQuestionStream(live_cleanup_id)) {
            live_cleanup_id = 0;
            if (!live_ui_active) arm_wake();
        }
#endif
#if CONFIG_COMPANION_FOLLOWUP
        if (wifi_stop_after_conversation && !CompanionSessionProbe::IsBusy()) {
            wifi_stop_after_conversation = false;
            if (wifi_active && !wifi_stop_pending) {
                wifi_stop_pending = true;
                ESP_ERROR_CHECK(esp_event_post(DIAGNOSTIC_WIFI_EVENT, 0, nullptr, 0, pdMS_TO_TICKS(100)));
            }
        }
#endif
#if CONFIG_COMPANION_STANDALONE
        if (standalone.Expire(now)) {
            handled_wakes = wake_count.load(std::memory_order_relaxed);
            ESP_LOGI("Standalone", "CONTROL_RELEASE reason=lease_expired paused=0");
        }
        if (!standalone.paused() && standalone.wifi_wanted() && !wifi_active && !wifi_stop_pending) start_wifi();
        const bool field_local_busy = manual_voice_active || capture_request_pending || calibration_lease.held() ||
            cycle.state() != LocalCompanionState::Idle || face_step || live_cleanup_id ||
            CompanionSessionProbe::IsBusy() || !audio.IsIdle();
        field_wifi.Poll(now, field_local_busy, !standalone.paused() && standalone.wifi_wanted() && !wifi_stop_pending);
        if (field_wifi.WantsSetup() && field_startup.active()) cancel_field_prepare();
        if (field_wifi.WantsSetup() && live_ui_active) CompanionSessionProbe::CancelQuestion();
        if (field_wifi.Active()) {
            if (!field_wifi_was_active) {
                cancel_field_prepare();
                failure_notice.Clear(); last_failure_label = nullptr;
                audio.EnableWakeWordDetection(false); wake_armed = false;
                ESP_LOGI("FieldMode", "WIFI_SETUP active=1 microphone=0");
            }
            SetStatus(display, "WIFI SETUP");
        } else if (field_wifi_was_active) {
            handled_wakes = wake_count.load(std::memory_order_relaxed);
            arm_wake();
            ESP_LOGI("FieldMode", "WIFI_SETUP active=0 station_retry=1");
        }
        field_wifi_was_active = field_wifi.Active();
        if (field_startup.active() && (!wifi.IsConnected() || standalone.paused() ||
                !standalone.wifi_wanted() || wifi_stop_pending)) cancel_field_prepare();
        if (field_startup.BootDue(kAutomaticWake, wifi.IsConnected(), CompanionSessionProbe::IsConfigured(),
                !standalone.paused() && standalone.wifi_wanted() && !field_wifi.Active() && !wifi_stop_pending,
                !field_local_busy)) begin_field_prepare(false);
        if (field_startup.active()) {
            const auto prepared = CompanionSessionProbe::GetCloudPrepareResult();
            if (now >= field_prepare_deadline_us) {
                cancel_field_prepare();
                note_failure("cloud_prepare_timeout", now);
                standalone.Finished(now, false); arm_wake();
            } else if (prepared.state == CompanionSessionProbe::CloudPrepareState::Ready && !CompanionSessionProbe::IsBusy()) {
                if (!field_startup.wants_capture()) {
                    field_startup.Finish();
                    SetStatus(display, "READY"); arm_wake();
                    ESP_LOGI("FieldMode", "PREPARE_READY capture_requested=0 idle_polling=0");
                } else if (audio.IsIdle() && !live_cleanup_id) {
                    const bool begun = begin_live_capture(true);
                    field_startup.Finish();
                    if (begun) ESP_LOGI("FieldMode", "PREPARE_READY capture_requested=1 ask_now_unchanged=1");
                    else {
                        field_cue_played = false; audio.CancelConnectionCue();
                        note_failure("capture_start_failed", now);
                        standalone.Finished(now, false); arm_wake();
                        ESP_LOGW("FieldMode", "PREPARE_FAILED reason=capture_start_failed");
                    }
                }
            } else if (prepared.state == CompanionSessionProbe::CloudPrepareState::Idle && !CompanionSessionProbe::IsBusy()) {
                cancel_field_prepare();
                note_failure("cloud_prepare_timeout", now);
                standalone.Finished(now, false); arm_wake();
            } else if (prepared.state == CompanionSessionProbe::CloudPrepareState::Failed) {
                field_startup.Finish();
                field_cue_played = false; audio.CancelConnectionCue();
                note_failure(prepared.reason, now);
                standalone.Finished(now, false);
                arm_wake();
                ESP_LOGI("FieldMode", "PREPARE_FAILED http=%d reason=%s retry_ms=%u", prepared.http, prepared.reason, prepared.retry_ms);
            }
        }
        // Cancellation may have waited for the cached phrase or TLS cleanup.
        // Once local audio is idle, restore the wake detector without any HTTP.
        if (!field_startup.active() && !live_cleanup_id && cycle.state() == LocalCompanionState::Idle &&
                !face_step && audio.IsIdle()) arm_wake();
#endif
#if CONFIG_COMPANION_SESSION_PROBE
        CompanionSessionProbe::Poll(now);
#endif
#if CONFIG_COMPANION_MICROPHONE_PREP
        if (calibration_lease.Expire(now)) {
            CompanionSessionProbe::SetCalibrationGuard(false);
            if (cycle.state() == LocalCompanionState::Idle) arm_wake();
            ESP_LOGI("MicrophonePrep", "CALIBRATOR_RELEASE reason=lease_expired wake_armed=%d", wake_armed);
        }
#endif
#if CONFIG_COMPANION_CLOUD_WAKE
        const auto wake_expiry = cloud_wake.Expire(now);
        if (wake_expiry != companion_wake::Arm::Expiry::None) {
            CompanionSessionProbe::SetQuestionCaptureGuard(false);
            ESP_LOGI("CloudWake", "DISARMED reason=%s", wake_expiry == companion_wake::Arm::Expiry::Window ? "window_timeout" : "lease_expired");
        }
        if (cloud_wake.waiting() && (!wifi.IsConnected() || wifi_stop_pending)) {
            cloud_wake.Disarm(); CompanionSessionProbe::SetQuestionCaptureGuard(false);
            ESP_LOGI("CloudWake", "DISARMED reason=wifi_lost");
        }
#endif
        if (wifi_stop_pending && wifi_stop_complete.exchange(false, std::memory_order_acquire)) {
            wifi_active = false;
            wifi_stop_pending = false;
            ESP_LOGI(kTag, "WIFI off; wake remains local; cloud=%s", kCloudMode);
        }
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
#if CONFIG_COMPANION_FOLLOWUP
        if (manual_voice_active && conversation_active_ui) {
            auto stage = CompanionSessionProbe::GetVoiceStage();
            const auto turn = CompanionSessionProbe::ConversationTurn();
            if (stage == CompanionSessionProbe::VoiceStage::FollowupRequested && cycle.state() == LocalCompanionState::Idle &&
                !capture_request_pending && audio.IsIdle() && CompanionSessionProbe::BeginFollowupCapture()) {
                question_capture = true; followup_capture = true;
                CompanionSessionProbe::SetQuestionCaptureGuard(true);
                const auto previous_followup = cycle.state();
                if (cycle.BeginWake(now)) {
                    cycle_source = "followup_question"; abort_reason = "none"; ++voice_cycles;
                    on_transition(previous_followup);
                } else {
                    question_capture = followup_capture = false;
                    CompanionSessionProbe::SetQuestionCaptureGuard(false);
                    CompanionSessionProbe::CancelQuestion();
                }
                stage = CompanionSessionProbe::GetVoiceStage();
            }
            if (stage != reported_conversation_stage || turn != reported_conversation_turn) {
                reported_conversation_stage = stage; reported_conversation_turn = turn;
                if (stage == CompanionSessionProbe::VoiceStage::Speaking) {
                    SetFace(display, FaceState::Speaking, "speaking/conversation", "SPEAKING");
                    ESP_LOGI("CompanionConversation", "UI state=SPEAKING turn=%u wake_armed=0", turn);
                } else if (stage == CompanionSessionProbe::VoiceStage::FollowupListening) {
                    SetFace(display, FaceState::Listening, "listening/follow-up", "FOLLOWUP");
                    ESP_LOGI("CompanionConversation", "UI state=FOLLOWUP after_turn=%u wake_armed=0", turn);
                } else if (stage == CompanionSessionProbe::VoiceStage::Connecting) {
                    SetFace(display, FaceState::Idle, "connecting/conversation", "CONNECTING");
                    ESP_LOGI("CompanionConversation", "UI state=CONNECTING turn=%u wake_armed=0", turn);
                } else if (stage == CompanionSessionProbe::VoiceStage::Thinking || stage == CompanionSessionProbe::VoiceStage::Queued ||
                           stage == CompanionSessionProbe::VoiceStage::Synthesizing) {
                    const char* status = stage == CompanionSessionProbe::VoiceStage::Queued ? "QUEUED" :
                        stage == CompanionSessionProbe::VoiceStage::Synthesizing ? "VOICE" : "THINKING";
                    SetFace(display, FaceState::Idle, "reply/conversation", status);
                    ESP_LOGI("CompanionConversation", "UI state=%s turn=%u wake_armed=0", status, turn);
                }
            }
            if (stage == CompanionSessionProbe::VoiceStage::Finished) {
                if (capture_request_pending) audio.CancelLocalCapture(capture_request_id);
                else if (cycle.state() != LocalCompanionState::Idle) {
                    abort_reason = "conversation-ended";
                    const auto previous_finished = cycle.state();
                    if (cycle.Abort()) on_transition(previous_finished);
                } else if (!audio.IsDiagnosticPcmBusy()) {
                    // A network/cancel exit can race the follow-up handoff.
                    // Release any producer-owned completed segment before rearming.
                    audio.DiscardQuestionAudio(capture_request_id);
                    CompanionSessionProbe::TakeFollowupCaptureId();
#if CONFIG_COMPANION_STANDALONE
                    if (conversation_active_autonomous) {
                        standalone.Finished(now, CompanionSessionProbe::LastConversationSucceeded());
                        ESP_LOGI("Standalone", "CONVERSATION_FINISHED ok=%d cooldown_ms=%u", CompanionSessionProbe::LastConversationSucceeded(), standalone.cooldown_ms(now));
                    }
                    conversation_active_autonomous = false;
#endif
                    manual_voice_active = conversation_active_ui = manual_voice_speaking = manual_question_active = false;
                    CompanionSessionProbe::SetQuestionCaptureGuard(false);
                    CompanionSessionProbe::AcknowledgeVoice();
                    SetFace(display, FaceState::Idle, "idle/blink"); arm_wake();
                    ESP_LOGI("CompanionConversation", "UI state=READY wake_armed=1");
                }
            }
        } else
#endif
#if CONFIG_COMPANION_STANDALONE
#if COMPANION_QUESTION_FIXTURE
        if (barge_fixture_active) {
            if (!BargeInFixtureBusy()) {
                barge_fixture_active = false;
                manual_voice_active = manual_voice_speaking = false;
                CompanionSessionProbe::SetCalibrationGuard(false);
                handled_wakes = wake_count.load(std::memory_order_relaxed);
                SetFace(display, FaceState::Idle, "barge-fixture/ready", "READY");
                arm_wake();
                ESP_LOGI("BargeInFixture", "READY wake_armed=%d", wake_armed);
            }
        } else
#endif
        if (live_ui_active) {
            auto stage = CompanionSessionProbe::GetVoiceStage();
            const bool cue_waiting = stage == CompanionSessionProbe::VoiceStage::LiveListening ||
                stage == CompanionSessionProbe::VoiceStage::Connecting || stage == CompanionSessionProbe::VoiceStage::Thinking ||
                stage == CompanionSessionProbe::VoiceStage::Queued || stage == CompanionSessionProbe::VoiceStage::Synthesizing;
            if (CompanionSessionProbe::QuestionCancelled() || !cue_waiting || !wifi.IsConnected()) {
                connection_cue.Cancel();
                audio.CancelConnectionCue();
            } else if (live_capture) {
                const bool finished = live_capture->finished.load(std::memory_order_acquire);
                const bool accepted = finished && live_capture->result.success && live_capture->speech_started.load(std::memory_order_acquire);
                if (connection_cue.Pending(live_capture->request(), finished, accepted, cue_waiting) &&
                    !companion_connection_cue::kPcm.empty() && audio.TryPlayConnectionCue(live_capture->request(),
                        companion_connection_cue::kPcm.data(), companion_connection_cue::kPcm.size())) {
                    connection_cue.Played();
                    ESP_LOGI("LiveConversation", "CONNECTION_CUE started=1 request=%lu samples=%u capture_finished=1",
                        static_cast<unsigned long>(live_capture->request()), static_cast<unsigned>(companion_connection_cue::kPcm.size()));
                }
            }
            if (live_capture && live_capture->recording_started_us.load(std::memory_order_acquire) &&
                !live_capture->finished.load(std::memory_order_acquire) && !live_recording_reported) {
                live_recording_reported = true;
                SetFace(display, FaceState::Listening, "live/recording", "ASK NOW");
                ESP_LOGI("LiveConversation", "UI state=ASK_NOW turn=%u request=%lu warm=0 mono_us=%s",
                    CompanionSessionProbe::ConversationTurn(), static_cast<unsigned long>(live_capture->request()), companion_log::Decimal(esp_timer_get_time()).data());
            }
            if (live_capture && live_capture->finished.load(std::memory_order_acquire) && !live_capture_reported) {
                live_capture_reported = true;
                const auto& cap = live_capture->result;
                ESP_LOGI("LiveConversation", "CAPTURE request=%lu captured_samples=%u published_samples=%u frames=%u speech_frames=%u longest=%u accepted=%d endpoint=%u rms=%u peak=%u clipped=%u elapsed_ms=%u reason=%s",
                    static_cast<unsigned long>(live_capture->request()), cap.captured_samples, cap.published_samples, cap.frames, cap.speech_frames,
                    cap.longest, live_capture->speech_started.load(), cap.endpoint, cap.rms, cap.peak, cap.clipped, cap.elapsed_ms, cap.reason);
                if (stage != CompanionSessionProbe::VoiceStage::Speaking && stage != CompanionSessionProbe::VoiceStage::WarmIdle &&
                    stage != CompanionSessionProbe::VoiceStage::Finished && stage != CompanionSessionProbe::VoiceStage::Thinking &&
                    stage != CompanionSessionProbe::VoiceStage::Queued && stage != CompanionSessionProbe::VoiceStage::Synthesizing) {
                    SetFace(display, FaceState::Idle, "live/connecting", "CONNECTING");
                    ESP_LOGI("LiveConversation", "UI state=CONNECTING turn=%u request=%lu warm=0 mono_us=%s",
                        CompanionSessionProbe::ConversationTurn(), static_cast<unsigned long>(live_capture->request()), companion_log::Decimal(esp_timer_get_time()).data());
                }
            }
            if (stage == CompanionSessionProbe::VoiceStage::FollowupRequested && audio.IsIdle()) {
                if (!begin_live_capture(false)) CompanionSessionProbe::CancelQuestion();
                stage = CompanionSessionProbe::GetVoiceStage();
            }
            const auto live_turn = CompanionSessionProbe::ConversationTurn();
            if (stage != live_reported_stage || live_turn != live_reported_turn) {
                live_reported_stage = stage;
                live_reported_turn = live_turn;
                manual_voice_speaking = stage == CompanionSessionProbe::VoiceStage::Speaking;
                if (stage == CompanionSessionProbe::VoiceStage::Speaking) {
                    SetFace(display, FaceState::Speaking, "live/speaking", "SPEAKING");
                    ESP_LOGI("LiveConversation", "UI state=SPEAKING turn=%u request=%lu warm=0 mono_us=%s",
                        CompanionSessionProbe::ConversationTurn(), static_cast<unsigned long>(live_capture ? live_capture->request() : 0), companion_log::Decimal(esp_timer_get_time()).data());
                } else if (stage == CompanionSessionProbe::VoiceStage::LiveListening) {
                    // Barge-in capture belongs to the audio/session owner. The
                    // UI may still hold the preceding, finished normal capture.
                    const bool current_capture = live_capture && !live_capture->finished.load(std::memory_order_acquire);
                    const bool recording = !current_capture || live_capture->recording_started_us.load(std::memory_order_acquire);
                    SetFace(display, FaceState::Listening, "live/listening", recording ? "ASK NOW" : "LISTENING");
                    ESP_LOGI("LiveConversation", "UI state=%s turn=%u request=%lu warm=0 mono_us=%s",
                        recording ? "ASK_NOW" : "LISTENING", live_turn,
                        static_cast<unsigned long>(current_capture ? live_capture->request() : 0),
                        companion_log::Decimal(esp_timer_get_time()).data());
                } else if (stage == CompanionSessionProbe::VoiceStage::Connecting) {
                    SetFace(display, FaceState::Idle, "live/connecting", "CONNECTING");
                    ESP_LOGI("LiveConversation", "UI state=CONNECTING turn=%u request=0 warm=0 mono_us=%s",
                        live_turn, companion_log::Decimal(esp_timer_get_time()).data());
                } else if (stage == CompanionSessionProbe::VoiceStage::Thinking || stage == CompanionSessionProbe::VoiceStage::Queued ||
                           stage == CompanionSessionProbe::VoiceStage::Synthesizing) {
                    const char* status = stage == CompanionSessionProbe::VoiceStage::Queued ? "QUEUED" :
                        stage == CompanionSessionProbe::VoiceStage::Synthesizing ? "VOICE" : "THINKING";
                    SetFace(display, FaceState::Idle, "live/reply", status);
                    ESP_LOGI("LiveConversation", "UI state=%s turn=%u request=0 warm=0 mono_us=%s",
                        status, live_turn, companion_log::Decimal(esp_timer_get_time()).data());
                } else if (stage == CompanionSessionProbe::VoiceStage::WarmIdle) {
                    if (live_capture) { audio.ReleaseQuestionStream(live_capture->request()); live_capture.reset(); }
                    audio.EnableWakeWordDetection(true); wake_armed = true;
                    SetFace(display, FaceState::Idle, "live/warm-ready", "READY");
                    ESP_LOGI("LiveConversation", "UI state=READY turn=%u request=0 warm=1 mono_us=%s",
                        CompanionSessionProbe::ConversationTurn(), companion_log::Decimal(esp_timer_get_time()).data());
                }
            }
            if (stage == CompanionSessionProbe::VoiceStage::Finished) {
                if (live_capture) audio.CancelQuestionStream(live_capture->request());
                const bool released = !live_capture || audio.ReleaseQuestionStream(live_capture->request());
                if (released && !audio.IsDiagnosticPcmBusy()) {
                    live_capture.reset();
                    standalone.Finished(now, live_pause_pending || CompanionSessionProbe::LastConversationSucceeded());
                    manual_voice_active = manual_voice_speaking = live_ui_active = false;
#if COMPANION_QUESTION_FIXTURE
                    live_fixture_mode = false;
#endif
                    CompanionSessionProbe::AcknowledgeVoice();
                    if (live_pause_pending) {
                        live_pause_pending = false; standalone.Pause(now);
                        ESP_LOGI("Standalone", "CONTROL paused=1 lease_ms=10000");
                    }
                    SetFace(display, FaceState::Idle, "live/idle", "READY"); arm_wake();
                    ESP_LOGI("LiveConversation", "UI state=READY turn=0 request=0 warm=0 mono_us=%s", companion_log::Decimal(esp_timer_get_time()).data());
                }
            }
        } else
#endif
        if (manual_voice_active) {
            const auto stage = CompanionSessionProbe::GetVoiceStage();
            if (stage == CompanionSessionProbe::VoiceStage::Finished) audio.CancelConnectionCue();
            if (stage != manual_reported_stage) {
                manual_reported_stage = stage;
                if (stage == CompanionSessionProbe::VoiceStage::Thinking || stage == CompanionSessionProbe::VoiceStage::Queued ||
                    stage == CompanionSessionProbe::VoiceStage::Synthesizing) {
                    const char* status = stage == CompanionSessionProbe::VoiceStage::Queued ? "QUEUED" :
                        stage == CompanionSessionProbe::VoiceStage::Synthesizing ? "VOICE" : "THINKING";
                    SetFace(display, FaceState::Idle, "reply/manual", status);
                    ESP_LOGI("CompanionVoice", "UI state=%s wake_armed=0", status);
                }
            }
            if (stage == CompanionSessionProbe::VoiceStage::Speaking && !manual_voice_speaking) {
                manual_voice_speaking = true;
                SetFace(display, FaceState::Speaking, "speaking/Gemini-greeting", "SPEAKING");
                ESP_LOGI("CompanionVoice", "UI state=SPEAKING wake_armed=0");
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
                if (manual_question_active) ESP_LOGI("CompanionQuestion", "UI state=SPEAKING wake_armed=0");
#endif
            }
            if (stage == CompanionSessionProbe::VoiceStage::Finished && !audio.IsDiagnosticPcmBusy()) {
                manual_voice_active = false; manual_voice_speaking = false;
                manual_reported_stage = CompanionSessionProbe::VoiceStage::Idle;
                CompanionSessionProbe::AcknowledgeVoice();
                SetFace(display, FaceState::Idle, "idle/blink");
                arm_wake();
                ESP_LOGI("CompanionVoice", "UI state=READY wake_armed=1");
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
                if (manual_question_active) ESP_LOGI("CompanionQuestion", "UI state=READY wake_armed=1");
                manual_question_active = false;
#endif
            }
        }
#endif
#if CONFIG_COMPANION_STANDALONE
        if (cycle.state() == LocalCompanionState::Listening && question_capture && capture_request_pending &&
            recording_reported != capture_request_id && audio.IsLocalCaptureRecording(capture_request_id)) {
            recording_reported = capture_request_id; SetStatus(display, "ASK NOW");
            ESP_LOGI("Standalone", "UI state=ASK_NOW request=%lu", static_cast<unsigned long>(capture_request_id));
        }
#endif
        LocalPcmCaptureResult capture_result;
        if (audio.PollLocalCaptureResult(capture_result)) {
            if (capture_request_pending && capture_result.request_id == capture_request_id) {
                capture_request_pending = false;  // Worker cleanup or explicit question handoff is acknowledged.
            }
            if (cycle.state() == LocalCompanionState::Listening && capture_result.request_id == cycle.started()) {
                const auto previous_capture_state = cycle.state();
                const bool valid = capture_result.success && capture_result.status == LocalPcmCaptureStatus::Success
                    && capture_result.samples == companion_capture::kSamples && capture_result.sample_rate == 16000;
                if (valid && cycle.CaptureFinished(now)) {
                    ESP_LOGI("LocalCompanion", "CAPTURE_COMPLETE request=%lu samples=%lu bytes=%lu duration_ms=%u sample_rate=16000 elapsed_ms=%lu rms=%lu peak=%ld clipped=%lu",
                        static_cast<unsigned long>(capture_result.request_id), static_cast<unsigned long>(capture_result.samples),
                        static_cast<unsigned long>(capture_result.samples * sizeof(int16_t)),
                        companion_capture::kDurationMs,
                        static_cast<unsigned long>(capture_result.elapsed_ms), static_cast<unsigned long>(capture_result.rms),
                        static_cast<long>(capture_result.peak), static_cast<unsigned long>(capture_result.clipped));
#if CONFIG_COMPANION_MICROPHONE_PREP
                    const auto& microphone = capture_result.microphone;
                    ESP_LOGI("MicrophonePrep", "HEADROOM request=%lu samples=%lu pcm_shift=%u raw_peak=%lu legacy_clipped=%lu raw_near_full_scale=%lu suggested_shift=%u dc_mean=%ld ac_rms=%lu",
                        static_cast<unsigned long>(capture_result.request_id), static_cast<unsigned long>(microphone.samples),
                        microphone.pcm_shift, static_cast<unsigned long>(microphone.raw_peak),
                        static_cast<unsigned long>(microphone.legacy_clipped), static_cast<unsigned long>(microphone.raw_near_full_scale),
                        microphone.suggested_shift, static_cast<long>(microphone.dc_mean), static_cast<unsigned long>(microphone.ac_rms));
                    for (unsigned i = 0; i < microphone.window_samples.size(); ++i) {
                        ESP_LOGI("MicrophonePrep", "WINDOW request=%lu second=%u samples=%lu rms=%lu peak=%lu clipped=%lu",
                            static_cast<unsigned long>(capture_result.request_id), i + 1,
                            static_cast<unsigned long>(microphone.window_samples[i]), static_cast<unsigned long>(microphone.window_rms[i]),
                            static_cast<unsigned long>(microphone.window_peak[i]), static_cast<unsigned long>(microphone.window_clipped[i]));
                    }
#endif
                    on_transition(previous_capture_state);
                } else {
                    abort_reason = valid ? "controller-timeout" : (capture_result.success ? "invalid-result" : LocalPcmCaptureStatusName(capture_result.status));
                    ESP_LOGW("LocalCompanion", "CAPTURE_FAILED request=%lu samples=%lu status=%s",
                        static_cast<unsigned long>(capture_result.request_id), static_cast<unsigned long>(capture_result.samples), abort_reason);
                    if (cycle.Abort()) { on_transition(previous_capture_state); }
                }
            } else {
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
                audio.DiscardQuestionAudio(capture_result.request_id);
#endif
                ESP_LOGW("LocalCompanion", "CAPTURE_RESULT_DISCARDED request=%lu state=%s status=%s",
                    static_cast<unsigned long>(capture_result.request_id), LocalCompanionCycle::StateName(cycle.state()),
                    LocalPcmCaptureStatusName(capture_result.status));
                if (cycle.state() == LocalCompanionState::Idle) { arm_wake(); }
            }
        }
        const uint32_t observed_wakes = wake_count.load(std::memory_order_relaxed);
        if (observed_wakes != handled_wakes) {
            failure_notice.Clear();
            handled_wakes = observed_wakes;
            ESP_LOGI(kTag, "WAKE_DETECTED count=%lu WiFi=%s cloud=%s",
                static_cast<unsigned long>(handled_wakes), wifi_active ? "on" : "off", kCloudMode);
#if CONFIG_COMPANION_STANDALONE
            if (field_wifi.Active()) {
                ESP_LOGI("FieldMode", "WAKE_IGNORED reason=wifi_setup");
            } else if (live_ui_active) {
                if (CompanionSessionProbe::GetVoiceStage() == CompanionSessionProbe::VoiceStage::WarmIdle && begin_live_capture(false)) {
                    ESP_LOGI("LiveConversation", "TRIGGER request=%lu wake_count=%lu reused=1 mono_us=%s",
                        static_cast<unsigned long>(live_capture->request()), static_cast<unsigned long>(handled_wakes), companion_log::Decimal(esp_timer_get_time()).data());
                }
            } else
#endif
#if CONFIG_COMPANION_CLOUD_WAKE
            if (cloud_wake.Consume(now)) {
                if (begin_question(now, "voice_question")) {
#if CONFIG_COMPANION_FOLLOWUP
                    conversation_capture = arm_conversation;
#endif
#if CONFIG_COMPANION_STANDALONE
                    conversation_capture_autonomous = false;
#endif
                    ESP_LOGI("CloudWake", "TRIGGER cycle=%lu wake_count=%lu source=model",
                        static_cast<unsigned long>(cycle.started()), static_cast<unsigned long>(handled_wakes));
                } else {
                    CompanionSessionProbe::SetQuestionCaptureGuard(false);
                    ESP_LOGI("CloudWake", "DISARMED reason=trigger_rejected");
                    begin_cycle(now, "voice");
                }
            } else
#endif
            {
#if CONFIG_COMPANION_STANDALONE
                const auto decision = standalone.Decide(now, wifi.IsConnected() && !wifi_stop_pending,
                    CompanionSessionProbe::IsConfigured(), CompanionSessionProbe::AdmissionOpen(now));
                if (kAutomaticWake && decision == companion_standalone::Policy::Decision::Cloud) {
                    if (begin_field_prepare(true)) {
                        ESP_LOGI("FieldMode", "WAKE accepted=1 preparing=%d microphone=%d", field_startup.active(), live_ui_active);
                    } else {
                        const auto prepared = CompanionSessionProbe::GetCloudPrepareResult();
                        ESP_LOGI("FieldMode", "WAKE accepted=0 prepare_retry_ms=%u", prepared.retry_ms);
                        if (prepared.state == CompanionSessionProbe::CloudPrepareState::Failed) note_failure(prepared.reason, now);
                        arm_wake();
                    }
                } else {
                    ESP_LOGI("Standalone", "WAKE_LOCAL reason=%s", !kAutomaticWake ? "diagnostic_fixture" : decision == companion_standalone::Policy::Decision::Cloud ? "local_busy" : companion_standalone::DecisionName(decision));
                    begin_cycle(now, "voice");
                }
#else
                begin_cycle(now, "voice");
#endif
            }
        }
        const auto previous = cycle.state();
        if (cycle.Tick(now)) {
            if (previous == LocalCompanionState::Listening) { abort_reason = "controller-watchdog"; }
            on_transition(previous);
        }
        if (capture_start_failed) {
            capture_start_failed = false;
            abort_reason = "capture-rejected";
            const auto failed_state = cycle.state();
            if (cycle.Abort()) { on_transition(failed_state); }
        }
        if (!manual_voice_active && face_step != 0 && now >= face_deadline && cycle.state() == LocalCompanionState::Idle) {
            if (face_step == 1) { SetFace(display, FaceState::Listening, "listening/test"); }
            if (face_step == 2) { SetFace(display, FaceState::Speaking, "speaking/test"); }
            if (face_step == 3) { SetFace(display, FaceState::Idle, "idle/blink"); }
            face_step = face_step == 3 ? 0 : face_step + 1;
            face_deadline = now + 2000000;
        }

        char command = 0;
        if (read(STDIN_FILENO, &command, 1) == 1) {
#if CONFIG_COMPANION_STANDALONE
            if (field_wifi.Active() && command != 'x' && command != 's' && command != 'h' &&
                    command != '\n' && command != '\r' && command != ' ') {
                ESP_LOGW("FieldMode", "COMMAND_REJECTED reason=wifi_setup_active");
                vTaskDelay(pdMS_TO_TICKS(1));
                continue;
            }
#endif
#if CONFIG_COMPANION_STANDALONE && COMPANION_QUESTION_FIXTURE
            if (barge_fixture_active && command != 's' && command != '=') {
                if (command == 'x') CancelBargeInFixture();
                else if (command != '\n' && command != '\r' && command != ' ')
                    ESP_LOGW("BargeInFixture", "REJECTED reason=busy");
                vTaskDelay(pdMS_TO_TICKS(1));
                continue;
            }
#endif
#if CONFIG_COMPANION_SESSION_PROBE
            if (CompanionSessionProbe::HandleSerialByte(command, now)) {
                vTaskDelay(pdMS_TO_TICKS(1));
                continue;
            }
#endif
            switch (command) {
#if CONFIG_COMPANION_STANDALONE && COMPANION_QUESTION_FIXTURE
                case 'B':
                    if (!manual_voice_active && !calibration_lease.held() && !capture_request_pending && !face_step &&
                        !live_cleanup_id && cycle.state() == LocalCompanionState::Idle &&
                        !CompanionSessionProbe::IsBusy() && audio.IsIdle()) {
                        audio.EnableWakeWordDetection(false); wake_armed = false;
                        CompanionSessionProbe::SetCalibrationGuard(true);
                        if (StartBargeInFixture() || BargeInFixtureBusy()) {
                            barge_fixture_active = manual_voice_active = manual_voice_speaking = true;
                            SetFace(display, FaceState::Speaking, "barge-fixture/speaking", "LOCAL TEST");
                        } else {
                            CompanionSessionProbe::SetCalibrationGuard(false);
                            arm_wake();
                        }
                    } else ESP_LOGW("BargeInFixture", "REJECTED reason=busy");
                    break;
                case 'F':
                    if (live_ui_active && CompanionSessionProbe::GetVoiceStage() == CompanionSessionProbe::VoiceStage::WarmIdle) {
                        if (begin_live_capture(false)) ESP_LOGI("LiveConversation", "LIVE_FIXTURE_BEGIN reused=1 microphone=0");
                    } else if (!manual_voice_active && !CompanionSessionProbe::IsBusy()) {
                        live_fixture_mode = true; live_fixture_input = 0;
                        if (begin_live_capture(true)) ESP_LOGI("LiveConversation", "LIVE_FIXTURE_BEGIN reused=0 microphone=0");
                        else live_fixture_mode = false;
                    }
                    break;
#endif
#if CONFIG_COMPANION_STANDALONE
                case 'J':
                    if (!begin_field_prepare(false, "manual")) ESP_LOGW("FieldMode", "PREPARE_REJECTED reason=busy_or_offline");
                    break;
                case 'W':
                    field_wifi.Request();
                    break;
                case 'p':
                    if (field_startup.active()) {
                        cancel_field_prepare();
                        standalone.Pause(now);
                        ESP_LOGI("Standalone", "CONTROL paused=1 lease_ms=10000");
                    } else if (live_ui_active && CompanionSessionProbe::GetVoiceStage() == CompanionSessionProbe::VoiceStage::WarmIdle) {
                        live_pause_pending = true; CompanionSessionProbe::CancelQuestion();
                        audio.EnableWakeWordDetection(false); wake_armed = false;
                    } else if (!manual_voice_active && !capture_request_pending && cycle.state() == LocalCompanionState::Idle && !CompanionSessionProbe::IsBusy()) {
                        standalone.Pause(now);
                        handled_wakes = wake_count.load(std::memory_order_relaxed);
                        ESP_LOGI("Standalone", "CONTROL paused=1 lease_ms=10000");
                    } else ESP_LOGW("Standalone", "CONTROL_REJECTED reason=busy");
                    break;
                case 'y':
                    standalone.Resume(); handled_wakes = wake_count.load(std::memory_order_relaxed);
                    ESP_LOGI("Standalone", "CONTROL paused=0 wifi_wanted=%d", standalone.wifi_wanted());
                    break;
#endif
#if CONFIG_COMPANION_CLOUD_WAKE
                case 'a':
#if CONFIG_COMPANION_FOLLOWUP
                case 'c':
#endif
                    if (!calibration_lease.held() || cloud_wake.waiting() || manual_voice_active || capture_request_pending ||
                        cycle.state() != LocalCompanionState::Idle || CompanionSessionProbe::IsBusy() || !audio.IsIdle() || !wifi.IsConnected()) {
                        ESP_LOGW("CloudWake", "ARM_REJECTED reason=control_busy_or_offline");
                    } else {
                        calibration_lease.Release(); CompanionSessionProbe::SetCalibrationGuard(false);
                        handled_wakes = wake_count.load(std::memory_order_relaxed);
                        cloud_wake.ArmOnce(now);
#if CONFIG_COMPANION_FOLLOWUP
                        arm_conversation = command == 'c';
#endif
                        CompanionSessionProbe::SetQuestionCaptureGuard(true);
                        arm_wake();
                        ESP_LOGI("CloudWake", "CONTROL armed=1 baseline_wakes=%lu lease_ms=10000 window_ms=60000", static_cast<unsigned long>(handled_wakes));
                    }
                    break;
                case 'z':
                    if (cloud_wake.waiting()) CompanionSessionProbe::SetQuestionCaptureGuard(false);
                    cloud_wake.Disarm();
                    ESP_LOGI("CloudWake", "CONTROL armed=0");
                    break;
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
#if COMPANION_QUESTION_FIXTURE
                case 'f':
                    if (!manual_voice_active && !calibration_lease.held() && !capture_request_pending &&
                        cycle.state() == LocalCompanionState::Idle && audio.IsIdle() &&
#if CONFIG_COMPANION_FOLLOWUP
                        CompanionSessionProbe::RequestConversationFixture(
#if CONFIG_COMPANION_STANDALONE
                            CompanionSessionProbe::ConversationOwner::Standalone
#else
                            CompanionSessionProbe::ConversationOwner::Desktop
#endif
                        )) {
                        conversation_active_ui = true;
                        reported_conversation_stage = CompanionSessionProbe::VoiceStage::Idle;
#else
                        CompanionSessionProbe::RequestQuestionFixture()) {
#endif
                        manual_voice_active = true; manual_question_active = true; manual_voice_speaking = false;
                        audio.EnableWakeWordDetection(false); wake_armed = false;
                        SetFace(display, FaceState::Idle, "connecting/synthetic-fixture", "CONNECTING");
                        ESP_LOGI("CompanionQuestion", "FIXTURE_BEGIN microphone=0 public_question=1");
                        ESP_LOGI("CompanionQuestion", "UI state=CONNECTING wake_armed=0");
                    }
                    break;
#endif
                case 'q':
#if CONFIG_COMPANION_CLOUD_WAKE
                    if (cloud_wake.waiting()) {
                        cloud_wake.Disarm(); CompanionSessionProbe::SetQuestionCaptureGuard(false);
                        ESP_LOGI("CloudWake", "DISARMED reason=manual_question");
                    }
#endif
                    if (begin_question(now, "question")) {
#if CONFIG_COMPANION_FOLLOWUP
                        conversation_capture = false;
#endif
#if CONFIG_COMPANION_STANDALONE
                        conversation_capture_autonomous = false;
#endif
                    }
                    break;
#endif
#if CONFIG_COMPANION_MICROPHONE_PREP
                case '[':
                    if (cycle.state() == LocalCompanionState::Idle && !capture_request_pending && !manual_voice_active && !CompanionSessionProbe::IsBusy()) {
#if CONFIG_COMPANION_CLOUD_WAKE
                        if (cloud_wake.waiting()) {
                            cloud_wake.Disarm(); CompanionSessionProbe::SetQuestionCaptureGuard(false);
                            ESP_LOGI("CloudWake", "DISARMED reason=calibration_control");
                        }
#endif
                        calibration_lease.Hold(now);
                        CompanionSessionProbe::SetCalibrationGuard(true);
                        audio.EnableWakeWordDetection(false); wake_armed = false;
                        face_step = 0;
                        ESP_LOGI("MicrophonePrep", "CALIBRATOR_CONTROL hold=1 lease_ms=10000");
                    } else ESP_LOGW("MicrophonePrep", "CALIBRATOR_REJECTED reason=busy");
                    break;
                case '=':
                    calibration_lease.Heartbeat(now);
#if CONFIG_COMPANION_CLOUD_WAKE
                    cloud_wake.Heartbeat(now);
#endif
#if CONFIG_COMPANION_FOLLOWUP
                    CompanionSessionProbe::HeartbeatConversation(now);
#endif
#if CONFIG_COMPANION_STANDALONE
                    standalone.Heartbeat(now);
#endif
                    break;
                case ']':
                    calibration_lease.Release();
                    CompanionSessionProbe::SetCalibrationGuard(false);
                    if (cycle.state() == LocalCompanionState::Idle) arm_wake();
                    ESP_LOGI("MicrophonePrep", "CALIBRATOR_CONTROL hold=0 wake_armed=%d", wake_armed);
                    break;
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
                case 'v':
                    if (calibration_lease.held() || manual_voice_active || cycle.state() != LocalCompanionState::Idle || capture_request_pending || face_step || !audio.IsIdle()) {
                        ESP_LOGW("CompanionVoice", "REQUEST_REJECTED reason=local_busy");
                    } else if (CompanionSessionProbe::RequestVoice()) {
                        manual_voice_active = true; manual_voice_speaking = false;
                        audio.EnableWakeWordDetection(false); wake_armed = false;
#if CONFIG_COMPANION_STANDALONE
                        audio.PrepareConnectionCue(companion_connection_cue::kManualRequest);
                        if (audio.TryPlayConnectionCue(companion_connection_cue::kManualRequest,
                                companion_connection_cue::kPcm.data(), companion_connection_cue::kPcm.size(), false)) {
                            ESP_LOGI("CompanionVoice", "CONNECTION_CUE started=1 manual_greeting=1 samples=%u no_audio_upload=1",
                                static_cast<unsigned>(companion_connection_cue::kPcm.size()));
                        }
#endif
                        SetFace(display, FaceState::Listening, "connecting/Gemini-greeting", "CONNECTING");
                        ESP_LOGI("CompanionVoice", "UI state=CONNECTING wake_armed=0");
                    }
                    break;
#endif
                case 'h': PrintHelp(); break;
                case 'n': begin_cycle(now, "serial"); break;
                case 'x':
#if CONFIG_COMPANION_STANDALONE
                    if (field_wifi.Active()) {
                        field_wifi.Cancel();
                        break;
                    }
                    if (field_startup.active()) {
                        cancel_field_prepare(); arm_wake();
                        ESP_LOGI("FieldMode", "PREPARE_CANCELLED microphone=0");
                        break;
                    }
#endif
#if CONFIG_COMPANION_CLOUD_WAKE
                    if (cloud_wake.waiting()) {
                        cloud_wake.Disarm(); CompanionSessionProbe::SetQuestionCaptureGuard(false);
                        ESP_LOGI("CloudWake", "DISARMED reason=cancelled");
                    }
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
                    if (manual_question_active
#if CONFIG_COMPANION_STANDALONE
                        || live_ui_active
#endif
#if CONFIG_COMPANION_FOLLOWUP
                        || conversation_active_ui
#endif
                    ) {
                        CompanionSessionProbe::CancelQuestion();
                        if (capture_request_pending) audio.CancelLocalCapture(capture_request_id);
                        ESP_LOGI("CompanionQuestion", "CANCEL_REQUESTED cleanup_pending=1");
                        break;
                    }
                    if (question_capture && (cycle.state() == LocalCompanionState::WakeDetected || cycle.state() == LocalCompanionState::Speaking)) {
                        abort_reason = "cancelled";
                        const auto cancelled_state = cycle.state();
                        if (cycle.Abort()) on_transition(cancelled_state);
                        break;
                    }
#endif
                    if (cycle.state() == LocalCompanionState::Listening && capture_request_pending) {
                        audio.CancelLocalCapture(capture_request_id);
                        ESP_LOGI("LocalCompanion", "CAPTURE_CANCEL_REQUEST request=%lu", static_cast<unsigned long>(capture_request_id));
                    } else {
                        ESP_LOGI("LocalCompanion", "COMMAND_IGNORED command=x state=%s", LocalCompanionCycle::StateName(cycle.state()));
                    }
                    break;
                case 's':
                    PrintMemory();
                    PrintCapturePolicy();
#if CONFIG_COMPANION_STANDALONE
                    ESP_LOGI("Standalone", "STATUS paused=%d wifi_wanted=%d cooldown_ms=%u admission_open=%d",
                        standalone.paused(), standalone.wifi_wanted(), standalone.cooldown_ms(now), CompanionSessionProbe::AdmissionOpen(now));
                    ESP_LOGI("Standalone", "FEATURE version=1 boot_wifi=1 auto_wake=%d max_turns=2 pc_heartbeat=0 control_lease_ms=10000 failure_cooldown_ms=5000", kAutomaticWake);
                    PrintResponsePolicy();
#endif
#if CONFIG_COMPANION_CLOUD_WAKE
                    ESP_LOGI("CloudWake", "STATUS armed=%d", cloud_wake.waiting());
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
                    ESP_LOGI("CompanionVoice", "STATUS active=%d speaking=%d wake_armed=%d playback_busy=%d",
                        manual_voice_active, manual_voice_speaking, wake_armed, audio.IsDiagnosticPcmBusy());
#endif
                    ESP_LOGI(kTag, "STATUS wakes=%lu WiFi=%s connected=%d cloud=%s",
                        static_cast<unsigned long>(handled_wakes), wifi_active ? "on" : "off", wifi.IsConnected(), kCloudMode);
                    ESP_LOGI("LocalCompanion", "STATUS state=%s started=%lu completed=%lu voice_started=%lu serial_started=%lu aborted=%lu capture=%s pending=%d",
                        LocalCompanionCycle::StateName(cycle.state()), static_cast<unsigned long>(cycle.started()),
                        static_cast<unsigned long>(cycle.completed()), static_cast<unsigned long>(voice_cycles),
                        static_cast<unsigned long>(serial_cycles), static_cast<unsigned long>(cycle.aborted()), companion_capture::kLabel, capture_request_pending);
#if CONFIG_COMPANION_SESSION_PROBE
                    CompanionSessionProbe::PrintStatus();
#endif
                    break;
                case 'd':
                    if (!manual_voice_active && cycle.state() == LocalCompanionState::Idle && !capture_request_pending) {
                        SetFace(display, FaceState::Idle, "idle/test");
                        face_step = 1;
                        face_deadline = now + 2000000;
                    } else {
                        ESP_LOGI("LocalCompanion", "COMMAND_IGNORED command=d state=%s", LocalCompanionCycle::StateName(cycle.state()));
                    }
                    break;
                case 't':
                    if (!manual_voice_active && cycle.state() == LocalCompanionState::Idle && !capture_request_pending) {
                        audio.PlaySound(companion_sounds::kPopup);
                    } else {
                        ESP_LOGI("LocalCompanion", "COMMAND_IGNORED command=t state=%s", LocalCompanionCycle::StateName(cycle.state()));
                    }
                    break;
                case 'w':
#if CONFIG_COMPANION_STANDALONE
                    standalone.NetworkCommand(true);
#endif
                    start_wifi(); break;
                case 'o':
#if CONFIG_COMPANION_STANDALONE
                    standalone.NetworkCommand(false);
                    cancel_field_prepare();
#endif
#if CONFIG_COMPANION_FOLLOWUP
                    if (wifi_active && (conversation_active_ui
#if CONFIG_COMPANION_STANDALONE
                        || live_ui_active
#endif
                    ) && CompanionSessionProbe::IsBusy()) {
                        // Let the network owner release TLS before stopping
                        // its Wi-Fi driver. Ordinary link loss still follows
                        // the bounded transport failure path.
                        wifi_stop_after_conversation = true;
                        CompanionSessionProbe::CancelQuestion();
                        ESP_LOGI(kTag, "WIFI shutdown queued; cancelling conversation first");
                        break;
                    }
#endif
                    if (wifi_active && !wifi_stop_pending) {
                        wifi_stop_pending = true;
                        ESP_ERROR_CHECK(esp_event_post(DIAGNOSTIC_WIFI_EVENT, 0, nullptr, 0, pdMS_TO_TICKS(100)));
                    } else if (!wifi_active) {
                        ESP_LOGI(kTag, "WIFI already off; cloud=%s", kCloudMode);
                    }
                    break;
                case 'r':
                    if (wifi_active && !wifi_stop_pending && wifi.IsConnected()) {
                        ESP_LOGI(kTag, "WIFI intentional disconnect; testing automatic retry");
                        ESP_ERROR_CHECK(esp_wifi_disconnect());
                    } else {
                        ESP_LOGW(kTag, "WIFI retry test needs a connected station; use w first");
                    }
                    break;
                case '\n': case '\r': case ' ': break;
                default: ESP_LOGW(kTag, "Unknown command; use h"); break;
            }
        }

        const bool connected_now = wifi_active && wifi.IsConnected();
        if (connected_now != wifi_connected) {
            wifi_connected = connected_now;
            if (connected_now) {
                // USB-powered companion: keep the radio awake for latency.
                const auto radio = esp_wifi_set_ps(WIFI_PS_NONE);
                ESP_LOGI(kTag, "WIFI_RADIO power_save=0 performance=%d", radio == ESP_OK);
                ESP_LOGI(kTag, "WIFI connected ip=%s rssi=%d cloud=%s",
                    wifi.GetIpAddress().c_str(), wifi.GetRssi(), kCloudMode);
            } else {
                ESP_LOGI(kTag, "WIFI disconnected; local audio/display/wake continue");
                // Initial Wi-Fi association and intentional shutdown are quiet.
                if (!wifi_stop_pending
#if CONFIG_COMPANION_STANDALONE
                    && standalone.wifi_wanted() && !field_wifi.Active()
#endif
                ) note_failure("wifi_lost", now);
#if CONFIG_COMPANION_STANDALONE
                cancel_field_prepare();
#endif
            }
        }
        if (now >= memory_deadline) {
            PrintMemory();
            memory_deadline = now + 10000000;
        }
#if CONFIG_COMPANION_STANDALONE
        if (!manual_voice_active && !capture_request_pending && cycle.state() == LocalCompanionState::Idle && !face_step) {
            const auto prepare = CompanionSessionProbe::GetCloudPrepareResult();
            const char* status = field_wifi.Active() ? "WIFI SETUP" : field_startup.active() ? "VOICE WARMING" :
                standalone.paused() ? "READY" : !standalone.wifi_wanted() ? "LOCAL" :
                !wifi.IsConnected() ? "WIFI..." : !CompanionSessionProbe::IsConfigured() ? "SETUP" :
                prepare.state == CompanionSessionProbe::CloudPrepareState::Failed && prepare.retry_ms ? "VOICE OFFLINE" :
                standalone.cooldown_ms(now) || !CompanionSessionProbe::AdmissionOpen(now) ? "WAIT" : "READY";
            if (!idle_status || std::strcmp(idle_status, status)) { SetStatus(display, status); idle_status = status; }
        } else idle_status = nullptr;
#endif
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
        const auto outcome = CompanionSessionProbe::GetLastDiagnosticResult();
        if (outcome.sequence != diagnostic_result_sequence) {
            diagnostic_result_sequence = outcome.sequence;
            if (outcome.ok) {
                failure_notice.Clear();
                last_failure_label = nullptr;
            } else note_failure(companion_feedback::DiagnosticReason(outcome.reason, outcome.cleanup_reason, outcome.http).data(), now);
        }
#endif
        // AudioService owns output and rejects tones while capture/playback is
        // active. The UI keeps at most one recent notice, never a beep backlog.
        const auto error_tone = failure_notice.Pending(now);
        if (error_tone != companion_feedback::ErrorTone::None && !manual_voice_active &&
            !capture_request_pending && !calibration_lease.held() && !face_step &&
            cycle.state() == LocalCompanionState::Idle
#if CONFIG_COMPANION_MICROPHONE_PREP
            && !CompanionSessionProbe::IsBusy()
#endif
#if CONFIG_COMPANION_STANDALONE
            && !live_cleanup_id && !field_wifi.Active()
#endif
            && audio.TryPlayErrorTone(error_tone)) {
            failure_notice.Played(now);
            ESP_LOGI("Diagnostics", "ERROR_TONE category=%u duration_ms=%u", static_cast<unsigned>(error_tone),
                static_cast<unsigned>(companion_feedback::ToneSamples(error_tone) * 1000 / companion_feedback::kToneSampleRate));
        }

        if (now >= diagnostics_due) {
            diagnostics_due = now + 200000;
#if CONFIG_COMPANION_STANDALONE
            if (field_wifi.Active()) {
                const auto setup = field_wifi.GetView();
                SetStatus(display, "WIFI SETUP");
                if (setup.stage == companion_field_wifi::Stage::Setup) {
                    char password_line[20]{};
                    std::snprintf(password_line, sizeof(password_line), "Pass %s", setup.password);
                    display.SetDiagnostics(setup.ssid, password_line, setup.url);
                } else {
                    display.SetDiagnostics("Please wait", "Switching WiFi", "No audio upload");
                }
                // Setup credentials belong only on the physical screen, never
                // in the generic SCREEN log below or a diagnostic report.
                vTaskDelay(pdMS_TO_TICKS(20));
                continue;
            }
#endif
            char link[32]{}, detail[40]{}, hint[32]{};
            const auto step_seconds = static_cast<unsigned>(std::max<std::int64_t>(0, now - diagnostic_state_started_us) / 1000000);
            const char* network = !wifi_active || wifi_stop_pending ? "WiFi off" : wifi.IsConnected() ? "WiFi OK" : "WiFi joining";
#if CONFIG_COMPANION_FOLLOWUP
            const auto turn = CompanionSessionProbe::ConversationTurn();
            if (CompanionSessionProbe::ConversationActive()) std::snprintf(link, sizeof(link), "%s  T%u", network, turn);
            else
#endif
            std::snprintf(link, sizeof(link), "%s", network);
            const char* explanation = "Local audio";
            std::snprintf(hint, sizeof(hint), "Step %us", step_seconds);
            const auto is_status = [&](const char* value) { return !std::strcmp(diagnostic_status, value); };
#if CONFIG_COMPANION_SESSION_PROBE
            const auto phase = CompanionSessionProbe::GetConnectionPhase();
            const auto connection_detail = [&]() {
                using Phase = CompanionSessionProbe::ConnectionPhase;
                switch (phase) {
                    case Phase::TimeSync: return "Clock sync";
                    case Phase::CloudWarmup: return "Starting voice";
                    case Phase::Session: return "Session ticket";
                    case Phase::Transport: return "Cloud link";
                    case Phase::Setup: return "Gemini setup";
                    case Phase::Ready: return "Sending audio";
                    case Phase::Idle: return "Starting cloud";
                }
                return "Starting cloud";
            };
#endif
            if (is_status("ASK NOW") || is_status("FOLLOWUP")) {
                explanation = "Mic listening";
#if CONFIG_COMPANION_STANDALONE
                if (live_capture && !live_capture->finished.load(std::memory_order_acquire) && live_capture->speech_started.load())
                    explanation = "Speech detected";
#endif
            }
#if CONFIG_COMPANION_STANDALONE
            else if (is_status("VOICE WARMING")) {
                const auto prepare = CompanionSessionProbe::GetCloudPrepareResult();
                explanation = phase == CompanionSessionProbe::ConnectionPhase::TimeSync ? "Clock sync" : "Starting voice";
                std::snprintf(hint, sizeof(hint), "Wait %lus, mic off", static_cast<unsigned long>(prepare.elapsed_ms / 1000));
            } else if (is_status("VOICE OFFLINE")) {
                const auto prepare = CompanionSessionProbe::GetCloudPrepareResult();
                explanation = last_failure_label ? last_failure_label : "Voice unavailable";
                std::snprintf(hint, sizeof(hint), "Retry in %lus", static_cast<unsigned long>((prepare.retry_ms + 999) / 1000));
            }
#endif
            else if (is_status("LISTENING")) explanation = "Mic warming up";
            else if (is_status("CONNECTING")) {
#if CONFIG_COMPANION_SESSION_PROBE
                explanation = connection_detail();
#else
                explanation = "Cloud link";
#endif
            } else if (is_status("THINKING")) explanation = "Gemini reply";
            else if (is_status("QUEUED")) explanation = "Voice queue";
            else if (is_status("VOICE")) explanation = "Cloning voice";
            else if (is_status("SPEAKING")) {
#if CONFIG_COMPANION_STANDALONE
                explanation = live_ui_active ? "Speak to cut in" : "Playing reply";
#else
                explanation = "Playing reply";
#endif
            } else if (is_status("WAIT")) {
                explanation = last_failure_label ? last_failure_label : "Retry delay";
                unsigned remaining_ms = 0;
#if CONFIG_COMPANION_STANDALONE
                remaining_ms = standalone.cooldown_ms(now);
#endif
#if CONFIG_COMPANION_SESSION_PROBE
                remaining_ms = std::max(remaining_ms, static_cast<unsigned>(CompanionSessionProbe::RetryRemainingMs(now)));
#endif
                std::snprintf(hint, sizeof(hint), "Retry in %us", (remaining_ms + 999) / 1000);
            } else if (is_status("WIFI...")) explanation = "Joining network";
            else if (is_status("SETUP")) {
                explanation = "Needs credential";
                std::snprintf(hint, sizeof(hint), "Use PC setup");
            } else if (is_status("LOCAL")) {
                explanation = "Cloud disabled";
                std::snprintf(hint, sizeof(hint), "Wake stays local");
            } else if (is_status("READY")) {
                explanation = "Wake armed";
#if CONFIG_COMPANION_STANDALONE
                if (live_ui_active) explanation = "Session open";
                if (standalone.paused()) explanation = "PC control";
#endif
                std::snprintf(hint, sizeof(hint), "Say Hi ESP");
                if (last_failure_label && now < failure_visible_until) {
                    explanation = last_failure_label;
                    std::snprintf(hint, sizeof(hint), "Last error above");
                }
            } else if (is_status("CUE")) explanation = "Local cue";
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
            if (manual_voice_active && CompanionSessionProbe::GetVoiceStage() == CompanionSessionProbe::VoiceStage::Finished)
                explanation = "Audio cleanup";
#endif
            std::snprintf(detail, sizeof(detail), "%s", explanation);
            display.SetDiagnostics(link, detail, hint);
            static char logged_status[24]{}, logged_link[32]{}, logged_detail[40]{};
            if (std::strcmp(logged_status, diagnostic_status) || std::strcmp(logged_link, link) || std::strcmp(logged_detail, detail)) {
                std::snprintf(logged_status, sizeof(logged_status), "%s", diagnostic_status);
                std::snprintf(logged_link, sizeof(logged_link), "%s", link);
                std::snprintf(logged_detail, sizeof(logged_detail), "%s", detail);
                ESP_LOGI("Diagnostics", "SCREEN state=%s link=%s detail=%s hint=%s", logged_status, logged_link, logged_detail, hint);
            }
        }
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}
