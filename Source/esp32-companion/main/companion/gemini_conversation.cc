#include "gemini_conversation.h"
#include "gemini_setup_policy.h"
#include "gemini_voice.h"
#include "question_audio.h"
#include "session_probe.h"
#include "transport_write_policy.h"
#include "question_stream.h"
#include "live_barge_policy.h"
#include "response_recovery_policy.h"
#include "numeric_log.h"
#if COMPANION_QUESTION_FIXTURE
#include "question_fixture.h"
#endif
#include "audio_service.h"
#include <algorithm>
#include <atomic>
#include <cstring>
#include <cerrno>
#include <esp_tls.h>
#include <esp_crt_bundle.h>
#include <esp_heap_caps.h>
#include <esp_log.h>
#include <esp_timer.h>
#include <esp_transport_ssl.h>
#include <esp_transport_ws.h>
#include <esp_vad.h>
#include <mbedtls/platform_util.h>
#include <wifi_manager.h>
#include <freertos/task.h>

#if !CONFIG_MBEDTLS_CERTIFICATE_BUNDLE || !CONFIG_MBEDTLS_HAVE_TIME_DATE || CONFIG_ESP_TLS_INSECURE || !COMPANION_WS_LOGS_DISABLED
#error "Conversation transport requires verified TLS and compiled-out private transport logs."
#endif

namespace {
constexpr char kTag[] = "CompanionConversation";
std::atomic<std::uint32_t> barge_capture_sequence{0x20000000};
struct PrivateBuffer {
    char* data;
    std::size_t size;
    explicit PrivateBuffer(std::size_t capacity) : data(static_cast<char*>(heap_caps_calloc(1, capacity,
        MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT))), size(capacity) {}
    ~PrivateBuffer() { if (data) { mbedtls_platform_zeroize(data, size); heap_caps_free(data); } }
};
struct Playback {
    const int16_t* pcm;
    std::size_t samples;
    std::uint32_t played = 0;
    bool ok = false;
    std::atomic<bool> done{false};
};
struct StreamingPlayback {
    const int16_t* pcm = nullptr;
    std::size_t capacity_samples = 0;
    AudioPcmStream stream;
    std::uint32_t played = 0;
    bool ok = false;
    std::atomic<bool> done{false};
};

class Conversation {
public:
    CompanionConversation::Result result{};
    explicit Conversation(bool fixture, bool live, companion_session::Endpoint endpoint)
        : reply_(endpoint),
          session_deadline_(esp_timer_get_time() + (live ? companion_live_session::kSessionLimitUs : companion_followup::kSessionLimitUs)),
          endpoint_(endpoint),
          fixture_(fixture), live_(live), tag_(live ? "LiveConversation" : kTag) {}
    bool Connect(std::string_view temporary) {
        const auto started = esp_timer_get_time();
        if (!Alive()) return false;
        if (!path_.data || !message_.data || !upload_.data || !reply_.ready()) return Fail("allocation_failed");
        std::size_t length = 0;
        if (!companion_gemini::EncodePath(temporary, path_.data, path_.size, length, endpoint_)) return Fail("invalid_temporary_credential");
        tls_ = esp_transport_ssl_init();
        if (!tls_) return Fail("tls_init_failed");
        esp_transport_ssl_crt_bundle_attach(tls_, esp_crt_bundle_attach);
        const auto host = companion_session::Host(endpoint_);
        esp_transport_ssl_set_common_name(tls_, host);
        writer_ = esp_transport_init();
        if (!writer_) return Fail("writer_init_failed");
        esp_transport_set_context_data(writer_, this);
        esp_transport_set_func(writer_,
            [](esp_transport_handle_t t, const char* host, int port, int timeout) { return esp_transport_connect(Self(t).tls_, host, port, timeout); },
            [](esp_transport_handle_t t, char* data, int size, int timeout) { return esp_transport_read(Self(t).tls_, data, size, timeout); },
            [](esp_transport_handle_t t, const char* data, int size, int timeout) { return Self(t).WriteComplete(data, size, timeout); },
            [](esp_transport_handle_t t) { return esp_transport_close(Self(t).tls_); },
            [](esp_transport_handle_t t, int timeout) { return esp_transport_poll_read(Self(t).tls_, timeout); },
            // TLS writes below include their own socket readiness poll under
            // WriteAll's absolute budget. A separate one-shot poll here would
            // bypass that recovery path on a transient no-progress result.
            [](esp_transport_handle_t t, int timeout) { auto& self = Self(t); return self.write_poisoned_ ? -1 : self.WriteTimeout(timeout) > 0 ? 1 : 0; },
            nullptr);
        esp_transport_set_parent_transport_func(writer_, [](esp_transport_handle_t t) { return Self(t).tls_; });
        ws_ = esp_transport_ws_init(writer_);
        if (!ws_) return Fail("websocket_init_failed");
        esp_transport_ws_config_t config{};
        config.ws_path = path_.data; config.user_agent = "ESP32-Companion-Conversation/0.1";
        config.propagate_control_frames = true;
        if (esp_transport_ws_set_config(ws_, &config) != ESP_OK) return Fail("websocket_config_failed");
        ESP_LOGI("CompanionGemini", "CONNECT_BEGIN no_question=0 no_audio_upload=0 conversation=1 voice_bridge=%d audio_limit=%u psram_free=%u",
            endpoint_ == companion_session::Endpoint::VoiceBridge, static_cast<unsigned>(reply_.capacity()),
            static_cast<unsigned>(heap_caps_get_free_size(MALLOC_CAP_SPIRAM)));
        CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::Transport);
        const int connected = esp_transport_connect(ws_, host, 443, 8000);
        result.connection.upgrade_http = esp_transport_ws_get_upgrade_request_status(ws_);
        if (connected || result.connection.upgrade_http != 101) return Fail("websocket_upgrade_failed");
        const auto upgrade_ms = static_cast<unsigned>((esp_timer_get_time() - started) / 1000);
        CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::Setup);
        char setup[] = "{\"setup\":{\"model\":\"models/gemini-3.8-live\"}}";
        const bool sent = Send(1, setup, sizeof(setup) - 1, 3000);
        mbedtls_platform_zeroize(setup, sizeof(setup));
        if (!sent) return Fail("setup_send_failed");
        const auto deadline = esp_timer_get_time() + companion_response::kSetupTimeoutUs;
        while (!result.connection.setup_ack && esp_timer_get_time() < deadline) if (!Pump(100)) return false;
        if (result.connection.setup_ack) ESP_LOGI(tag_, "CONNECTION_TIMING upgrade_ms=%u ready_ms=%u",
            upgrade_ms, static_cast<unsigned>((esp_timer_get_time() - started) / 1000));
        if (!result.connection.setup_ack) return Fail("setup_timeout");
        if (endpoint_ == companion_session::Endpoint::VoiceBridge) {
            char status[sizeof(companion_voice::kBridgeStatusRequest)];
            std::memcpy(status, companion_voice::kBridgeStatusRequest, sizeof(status));
            if (!Send(1, status, sizeof(status) - 1, 1000)) return Fail("bridge_status_send_failed");
        }
        return true;
    }
    ~Conversation() {
        if (ws_) { esp_transport_close(ws_); esp_transport_destroy(ws_); }
        if (writer_) esp_transport_destroy(writer_);
        if (tls_) esp_transport_destroy(tls_);
        mbedtls_platform_zeroize(scratch_, sizeof(scratch_));
        mbedtls_platform_zeroize(control_, sizeof(control_));
    }
    bool Alive() {
        if (CompanionSessionProbe::QuestionCancelled()) return Fail("cancelled");
        if (!WifiManager::GetInstance().IsConnected()) return Fail("wifi_lost");
        if (esp_timer_get_time() < session_deadline_) return true;
        session_expired_ = true;
        return Fail("session_timeout");
    }
    bool SessionExpired() const { return session_expired_; }
    bool Turn(companion_question::Pcm& input, unsigned number) {
        if (!Alive()) return false;
        if (!input.data() || number == 0 || number > companion_followup::kMaxTurns) return Fail("invalid_input");
        reply_.Clear();
        auto& turn = result.ForTurn(number);
        active_turn_ = number;
        CompanionSessionProbe::SetConversationStage(CompanionSessionProbe::VoiceStage::Connecting, number);
        const auto upload_started = esp_timer_get_time();
        turn_started_us_ = upload_started;
        const auto upload_deadline = upload_started + 12000000;
        for (std::size_t offset = 0; offset < companion_question::kSamples; offset += companion_question::kChunkSamples) {
            if (!Alive()) return false;
            if (esp_timer_get_time() >= upload_deadline) return Fail("audio_upload_timeout");
            const auto count = std::min(companion_question::kChunkSamples, companion_question::kSamples - offset);
            const auto size = companion_question::EncodeFrame(input.data() + offset, count, upload_.data, upload_.size);
            if (!size) return Fail("audio_encode_failed");
            const auto send_started = esp_timer_get_time();
            const bool sent = Send(1, upload_.data, size, 1000);
            const auto send_ms = static_cast<unsigned>((esp_timer_get_time() - send_started) / 1000);
            turn.max_send_ms = std::max(turn.max_send_ms, send_ms);
            if (send_ms >= 250) ++turn.slow_sends;
            turn.upload_ms = (esp_timer_get_time() - upload_started) / 1000;
            if (!sent) return Alive() ? Fail("audio_send_failed") : false;
            mbedtls_platform_zeroize(upload_.data, upload_.size);
            result.RecordInput(number, count * 2);
            // The write already used part of this 40 ms audio slot. Anchor
            // each slot to its own send start, without catching up in bursts
            // after a slow write or adding write time to every interval.
            const auto next = send_started + companion_question::kChunkMs * 1000;
            // Even an over-budget write must service the receive side once
            // so a run of slow sends cannot starve replies/control frames.
            do {
                if (!Pump(static_cast<int>(std::max<int64_t>(1, (next - esp_timer_get_time()) / 1000)))) return false;
            } while (esp_timer_get_time() < next);
        }
        char end[sizeof(companion_question::kEnd)];
        std::memcpy(end, companion_question::kEnd, sizeof(end));
        const bool ended = Send(1, end, sizeof(end) - 1, 1000);
        mbedtls_platform_zeroize(end, sizeof(end)); input.Clear();
        if (!ended) return Alive() ? Fail("audio_end_failed") : false;
        turn.input_ended = true;
        turn.upload_ms = (esp_timer_get_time() - upload_started) / 1000;
        ESP_LOGI(tag_, "INPUT turn=%u bytes=%u chunks=%u stream_ended=1 input_cleared=1", number, turn.input_bytes, turn.input_chunks);
        companion_response::Watchdog response(endpoint_ == companion_session::Endpoint::Gemini);
        response.Start(esp_timer_get_time());
        while (!reply_.state.generation_complete && !reply_.state.turn_complete) {
            const auto now = esp_timer_get_time();
            response.Observe(now, reply_.state.bytes, reply_.state.generation_complete, reply_.state.turn_complete);
            const auto failure = response.Check(now);
            if (failure != companion_response::Failure::None) return Fail(companion_response::Reason(failure));
            if (!Pump(100)) return false;
        }
        if (!reply_.state.bytes) return Fail("empty_audio_turn");
        turn.audio_bytes = reply_.state.bytes; turn.audio_chunks = reply_.state.chunks;
        turn.duration_ms = turn.audio_bytes / 48; turn.rms = reply_.rms(); turn.peak = reply_.state.peak; turn.clipped = reply_.state.clipped;
        CompanionSessionProbe::SetConversationStage(CompanionSessionProbe::VoiceStage::Speaking, number);
        Playback playback{reply_.samples(), reply_.state.bytes / 2};
        const auto started = esp_timer_get_time();
        turn.playback_start_ms = static_cast<unsigned>((started - upload_started) / 1000);
        ESP_LOGI(tag_, "PLAYBACK_BEGIN turn=%u since_upload_ms=%u generation_complete=%d turn_complete=%d mono_us=%s",
            number, turn.playback_start_ms, reply_.state.generation_complete, reply_.state.turn_complete, companion_log::Decimal(started).data());
        if (xTaskCreate([](void* context) {
                auto& playback = *static_cast<Playback*>(context);
                playback.ok = AudioService::GetInstance().PlayDiagnosticPcm(playback.pcm, playback.samples, playback.played);
                playback.done.store(true, std::memory_order_release); vTaskDelete(nullptr);
            }, "conversation_pcm", 4096, &playback, 3, nullptr) != pdPASS) return Fail("playback_task_failed");
        // generationComplete freezes the PCM buffer. Gemini may defer
        // turnComplete until its assumed realtime playback finishes. Play
        // that audio now, and keep receiving until BOTH playback and the
        // server turn finish. Providers omitting generationComplete retain
        // the previous turnComplete fallback.
        bool healthy = true;
        while (!playback.done.load(std::memory_order_acquire)) {
            if (healthy) healthy = Pump(50);
            else vTaskDelay(pdMS_TO_TICKS(10));
        }
        result.RecordPlayback(number, playback.played);
        const auto settle = esp_timer_get_time() + 150000;
        while (healthy && esp_timer_get_time() < settle) healthy = Pump(20);
        turn.playback_ms = (esp_timer_get_time() - started) / 1000;
        if (!healthy) return false;
        const auto deadline = esp_timer_get_time() + companion_response::kCompletionGraceUs;
        while (!reply_.state.turn_complete && esp_timer_get_time() < deadline) if (!Pump(50)) return false;
        turn.turn_complete = reply_.state.turn_complete;
        if (!turn.turn_complete) return Fail("completion_timeout");
        if (!playback.ok || turn.played_samples * 2 != turn.audio_bytes) return Fail("playback_failed");
        ++result.completed_turns;
        ESP_LOGI(tag_, "TURN turn=%u complete=1 audio_bytes=%u chunks=%u sample_rate=24000 played_samples=%u duration_ms=%u rms=%u peak=%u clipped=%u playback_ms=%u",
            number, turn.audio_bytes, turn.audio_chunks, turn.played_samples, turn.duration_ms, turn.rms, turn.peak, turn.clipped, turn.playback_ms);
        ESP_LOGI(tag_, "TIMING turn=%u upload_ms=%u first_audio_ms=%u generation_complete_ms=%u turn_complete_ms=%u playback_start_ms=%u",
            number, turn.upload_ms, turn.first_audio_ms, turn.generation_complete_ms, turn.turn_complete_ms, turn.playback_start_ms);
        return true;
    }
    bool UploadLive(const std::shared_ptr<companion_question::QuestionStream>& input, unsigned number,
                    companion_live_barge::UploadCursor& upload, bool allow_end) {
        auto& turn = result.ForTurn(number);
        if (input->cancelled.load(std::memory_order_acquire)) return Fail("capture_cancelled");
        const bool captured = input->finished.load(std::memory_order_acquire);
        const auto available = input->available_samples.load(std::memory_order_acquire);
        if (!upload.Valid(available, companion_question::QuestionStream::kCapacitySamples)) return Fail("invalid_capture_prefix");
        if (captured && !input->result.success) return Fail(input->result.reason);
        const auto count = turn.input_ended ? 0 : upload.Next(available, captured, esp_timer_get_time());
        if (count) {
            const auto size = companion_question::EncodeFrame(input->data() + upload.samples, count, upload_.data, upload_.size);
            if (!size) return Fail("audio_encode_failed");
            const auto started = esp_timer_get_time();
            const bool sent = Send(1, upload_.data, size, 1000);
            const auto send_ms = static_cast<unsigned>((esp_timer_get_time() - started) / 1000);
            turn.max_send_ms = std::max(turn.max_send_ms, send_ms);
            if (send_ms >= 250) ++turn.slow_sends;
            mbedtls_platform_zeroize(upload_.data, upload_.size);
            if (!sent) return Fail("audio_send_failed");
            upload.Sent(count, started);
            if (active_turn_ == number) turn_started_us_ = upload.started_us;
            result.RecordInput(number, count * 2);
        }
        if (allow_end && !turn.input_ended && upload.EndReady(available, captured)) {
            char end[sizeof(companion_question::kEnd)];
            std::memcpy(end, companion_question::kEnd, sizeof(end));
            const bool ended = Send(1, end, sizeof(end) - 1, 1000);
            mbedtls_platform_zeroize(end, sizeof(end));
            if (!ended) return Fail("audio_end_failed");
            turn.input_ended = true;
            turn.upload_ms = static_cast<unsigned>((esp_timer_get_time() - upload.started_us) / 1000);
            upload.response = companion_response::Watchdog(endpoint_ == companion_session::Endpoint::Gemini);
            upload.response.Start(esp_timer_get_time());
            CompanionSessionProbe::SetConversationStage(CompanionSessionProbe::VoiceStage::Thinking, number);
            ESP_LOGI(tag_, "INPUT turn=%u request=%lu bytes=%u chunks=%u ended=1 upload_ms=%u live=1", number,
                static_cast<unsigned long>(input->request()), turn.input_bytes, turn.input_chunks, turn.upload_ms);
        }
        return true;
    }
    // The AudioService retains producers until they publish finished. On every
    // terminal path, detach any playback pointer before its stack owner exits.
    void ReleaseLiveInput(const std::shared_ptr<companion_question::QuestionStream>& input, bool cancel) {
        if (!input) return;
        auto& audio = AudioService::GetInstance();
        if (cancel) {
            input->cancelled.store(true, std::memory_order_release);
            audio.EndBargeIn(input->request(), false);
            audio.CancelQuestionStream(input->request());
            while (!input->finished.load(std::memory_order_acquire)) vTaskDelay(pdMS_TO_TICKS(5));
        }
        audio.ReleaseQuestionStream(input->request());
    }
    bool LiveTurn(const std::shared_ptr<companion_question::QuestionStream>& input, unsigned number,
                  companion_live_barge::UploadCursor& upload,
                  std::shared_ptr<companion_question::QuestionStream>& next_input,
                  companion_live_barge::UploadCursor& next_upload) {
        if (!input || !input->ready() || !number) return Fail("invalid_input");
        // The previous LiveTurn consumed its logical turnComplete and joined
        // playback. Its pending input cursor remains intact across this reset.
        reply_.Clear();
        // Bound one response's protocol traffic without imposing a cumulative
        // byte/message quota on otherwise healthy longer conversations.
        response_bytes_ = 0;
        response_messages_ = 0;
        active_turn_ = number;
        turn_started_us_ = upload.started_us;
        auto& turn = result.ForTurn(number);
        struct UploadHealth {
            const char* tag;
            CompanionConversation::Turn& turn;
            ~UploadHealth() {
                if (turn.input_chunks) ESP_LOGI(tag, "UPLOAD_HEALTH turn=%u bytes=%u chunks=%u ended=%d upload_ms=%u max_send_ms=%u slow_sends=%u",
                    turn.number, turn.input_bytes, turn.input_chunks, turn.input_ended, turn.upload_ms, turn.max_send_ms, turn.slow_sends);
            }
        } upload_health{tag_, turn};
        auto& audio = AudioService::GetInstance();
        companion_live_barge::Handoff handoff;
        companion_live_barge::EarlyResponse early_response;
        StreamingPlayback playback;
        playback.pcm = reply_.samples();
        playback.capacity_samples = reply_.capacity() / 2;
        std::shared_ptr<companion_question::QuestionStream> barge;
        bool playback_started = false, healthy = true, listener_attached = false, server_reported = false;
        auto end_listener = [&](bool keep) {
            if (listener_attached) {
                audio.EndBargeIn(barge->request(), keep);
                listener_attached = false;
            }
            if (barge && (!keep || !barge->speech_started.load(std::memory_order_acquire))) {
                barge->cancelled.store(true, std::memory_order_release);
                while (!barge->finished.load(std::memory_order_acquire)) vTaskDelay(pdMS_TO_TICKS(5));
                audio.ReleaseQuestionStream(barge->request());
            }
        };
        auto accept_barge = [&]() {
            if (!barge || handoff.local() || !barge->speech_started.load(std::memory_order_acquire)) return true;
            handoff.AcceptLocal();
            playback.stream.interrupted.store(true, std::memory_order_release);
            // EndBargeIn serializes acceptance with detaching the pointer. An
            // accepted capture keeps recording independently of old playback.
            end_listener(true);
            next_input = barge;
            CompanionSessionProbe::SetConversationStage(CompanionSessionProbe::VoiceStage::LiveListening, number + 1);
            ESP_LOGI(tag_, "BARGE_IN turn=%u accepted=1 next_turn=%u request=%lu limit=0", number,
                number + 1, static_cast<unsigned long>(barge->request()));
            if (endpoint_ == companion_session::Endpoint::VoiceBridge) {
                // Local audio has already stopped. Invalidate pending cloned
                // speech before uploading the next input, even when Google's
                // original response finished before local playback did.
                char interrupt[companion_gemini::kVoiceBridgeInterrupt.size() + 1]{};
                std::memcpy(interrupt, companion_gemini::kVoiceBridgeInterrupt.data(), sizeof(interrupt) - 1);
                const bool sent = Send(1, interrupt, sizeof(interrupt) - 1, 1000);
                mbedtls_platform_zeroize(interrupt, sizeof(interrupt));
                if (!sent) return Fail("voice_interrupt_send_failed");
            }
            return true;
        };
        auto join_playback = [&](bool cancel) {
            if (!playback_started) return;
            if (cancel) playback.stream.cancelled.store(true, std::memory_order_release);
            while (!playback.done.load(std::memory_order_acquire)) vTaskDelay(pdMS_TO_TICKS(5));
        };
        while (healthy) {
            early_response.Observe(reply_.state.interrupted, playback_started, handoff.local());
            if (!Alive() || !UploadLive(input, number, upload, true)) { healthy = false; break; }
            handoff.ObserveServer(reply_.state.interrupted, reply_.state.turn_complete);
            // The initial recording is sealed before output starts. A separate
            // AEC-backed listener now owns the mic during this reply.
            if (turn.input_ended && reply_.state.bytes && !playback_started && !handoff.interrupted()) {
                playback.stream.available_samples.store(reply_.state.bytes / 2, std::memory_order_release);
                playback.stream.finished.store(reply_.state.generation_complete || reply_.state.turn_complete, std::memory_order_release);
                if (!fixture_) {
                    const auto request = barge_capture_sequence.fetch_add(1, std::memory_order_relaxed) + 1;
                    barge = audio.BeginBargeIn(request, playback.stream);
                    listener_attached = barge != nullptr;
                    if (!barge) ESP_LOGW(tag_, "BARGE_IN turn=%u armed=0 reason=unavailable", number);
                }
                if (xTaskCreate([](void* context) {
                        auto& p = *static_cast<StreamingPlayback*>(context);
                        p.ok = AudioService::GetInstance().PlayStreamingPcm(p.pcm, p.capacity_samples, p.stream, p.played);
                        p.done.store(true, std::memory_order_release); vTaskDelete(nullptr);
                    }, "live_pcm", 4096, &playback, 3, nullptr) != pdPASS) {
                    Fail("playback_task_failed"); healthy = false; break;
                }
                playback_started = true;
            }
            if (!accept_barge()) { healthy = false; break; }
            if (reply_.state.interrupted && !server_reported) {
                server_reported = true;
                playback.stream.interrupted.store(true, std::memory_order_release);
                // Keep an acceptance that raced the server event; otherwise a
                // fresh follow-up capture will start after this turn closes.
                end_listener(true);
                if (!accept_barge()) { healthy = false; break; }
                ESP_LOGI(tag_, "BARGE_IN turn=%u server_interrupted=1", number);
            }
            if (playback_started) {
                if (!handoff.interrupted()) {
                    playback.stream.available_samples.store(reply_.state.bytes / 2, std::memory_order_release);
                    if (reply_.state.generation_complete || reply_.state.turn_complete)
                        playback.stream.finished.store(true, std::memory_order_release);
                }
                const auto started = playback.stream.started_us.load(std::memory_order_acquire);
                if (started && !turn.playback_start_ms) {
                    turn.playback_start_ms = static_cast<unsigned>((started - upload.started_us) / 1000);
                    const auto speech_end = input->speech_end_us.load(std::memory_order_acquire);
                    turn.end_to_playback_ms = speech_end && started >= speech_end ? static_cast<unsigned>((started - speech_end) / 1000) : 0;
                    if (!handoff.interrupted()) CompanionSessionProbe::SetConversationStage(CompanionSessionProbe::VoiceStage::Speaking, number);
                }
                if (playback.done.load(std::memory_order_acquire)) {
                    if (!playback.ok) { Fail("playback_failed"); healthy = false; break; }
                    // Serialize disarm with one last acceptance check, so speech
                    // at the end of a reply is not lost to a polling race.
                    end_listener(true);
                    if (!accept_barge()) { healthy = false; break; }
                }
            }
            // Send the new microphone prefix immediately to trigger server VAD.
            // Its EOF waits for the old turn boundary and the next LiveTurn.
            if (next_input && handoff.next_action() == companion_live_barge::NextAction::UploadPrefix &&
                !UploadLive(next_input, number + 1, next_upload, handoff.may_end_next_input())) { healthy = false; break; }
            // Automatic server VAD may already be preparing the next reply.
            // Once the old boundary arrives, never Pump another message under
            // its validator while the interrupted speaker task is winding down.
            if (!handoff.may_receive_current_response()) join_playback(false);
            if (early_response.reset_ready(reply_.state.turn_complete)) {
                if (!early_response.Reset()) { Fail("early_response_limit"); healthy = false; break; }
                reply_.Clear();
                upload.response.DiscardUnheard();
                handoff = companion_live_barge::Handoff{};
                server_reported = false;
                turn.first_audio_ms = turn.generation_complete_ms = turn.turn_complete_ms = 0;
                ESP_LOGI(tag_, "BARGE_IN turn=%u early_response=1 discarded=%u", number, early_response.discarded());
                continue;
            }
            const bool playback_done = !playback_started || playback.done.load(std::memory_order_acquire);
            if (handoff.current_done(turn.input_ended, playback_done)) break;
            const auto now = esp_timer_get_time();
            upload.response.Observe(now, reply_.state.bytes, reply_.state.generation_complete,
                                    reply_.state.turn_complete, handoff.interrupted());
            const auto response_failure = upload.response.Check(now);
            if (response_failure != companion_response::Failure::None) {
                Fail(companion_response::Reason(response_failure)); healthy = false; break;
            }
            if (!Pump(10)) { healthy = false; break; }
            if (!upload.started_us && reply_.state.bytes) { Fail("unsolicited_audio"); healthy = false; break; }
        }
        end_listener(healthy);
        if (healthy) healthy = accept_barge();
        join_playback(!healthy);
        result.RecordPlayback(number, playback.played);
        if (!healthy) {
            ReleaseLiveInput(next_input, true);
            next_input.reset();
            return false;
        }
        turn.turn_complete = reply_.state.turn_complete;
        turn.interrupted = handoff.interrupted();
        turn.audio_bytes = reply_.state.bytes; turn.audio_chunks = reply_.state.chunks;
        turn.duration_ms = turn.audio_bytes / 48;
        turn.rms = reply_.rms(); turn.peak = reply_.state.peak; turn.clipped = reply_.state.clipped;
        turn.underruns = playback.stream.underruns.load();
        const auto playback_at = playback.stream.started_us.load();
        const auto playback_done = playback.stream.done_us.load(std::memory_order_acquire);
        turn.playback_ms = playback_at && playback_done >= playback_at ? static_cast<unsigned>((playback_done - playback_at) / 1000) : 0;
        if (!turn.input_ended || !turn.turn_complete || (!turn.interrupted && turn.played_samples * 2 != turn.audio_bytes))
            return Fail("incomplete_live_turn");
        ++result.completed_turns;
        if (turn.interrupted) ++result.interrupted_turns;
        ESP_LOGI(tag_, "TURN turn=%u audio_bytes=%u chunks=%u played_samples=%u duration_ms=%u rms=%u peak=%u clipped=%u playback_ms=%u underruns=%u interrupted=%d",
            number, turn.audio_bytes, turn.audio_chunks, turn.played_samples, turn.duration_ms, turn.rms, turn.peak, turn.clipped,
            turn.playback_ms, turn.underruns, turn.interrupted);
        ESP_LOGI(tag_, "TIMING turn=%u upload_ms=%u first_audio_ms=%u generation_complete_ms=%u turn_complete_ms=%u playback_start_ms=%u end_to_playback_ms=%u",
            number, turn.upload_ms, turn.first_audio_ms, turn.generation_complete_ms, turn.turn_complete_ms, turn.playback_start_ms, turn.end_to_playback_ms);
        return true;
    }
    bool Live(std::uint32_t capture_id) {
        companion_live_session::Policy policy(session_deadline_ - companion_live_session::kSessionLimitUs);
        auto& audio = AudioService::GetInstance();
        auto input = audio.GetQuestionStream(capture_id);
        if (!input) return Fail("capture_unavailable");
        companion_live_barge::UploadCursor upload;
        while (input) {
            if (!input->ready()) return Fail("capture_unavailable");
            // A capture accepted before idle expiry retains its complete
            // speech-start window. Its silence still leaves the old idle
            // deadline intact, and the absolute session limit always applies.
            if (!policy.capture_active() && !policy.BeginCapture(esp_timer_get_time())) {
                ReleaseLiveInput(input, true);
                result.reason = policy.status(esp_timer_get_time()) == companion_live_session::Status::IdleExpired
                    ? "idle_timeout" : "session_limit";
                break;
            }
            while (!input->available_samples.load(std::memory_order_acquire) && !input->finished.load(std::memory_order_acquire)) {
                if (!Pump(20) || go_away_) {
                    ReleaseLiveInput(input, true);
                    if (go_away_) { result.reason = "provider_going_away"; return true; }
                    return false;
                }
            }
            if (input->finished.load(std::memory_order_acquire) && !input->result.success) {
                const auto reason = input->result.reason;
                ReleaseLiveInput(input, true);
                return Fail(reason);
            }
            const bool quiet = input->finished.load(std::memory_order_acquire) && !input->available_samples.load(std::memory_order_acquire);
            if (!quiet) {
                if (!policy.BeginTurn(esp_timer_get_time())) {
                    ReleaseLiveInput(input, true); result.reason = "session_limit"; break;
                }
                std::shared_ptr<companion_question::QuestionStream> next_input;
                companion_live_barge::UploadCursor next_upload;
                if (!LiveTurn(input, policy.turns() + 1, upload, next_input, next_upload)) {
                    ReleaseLiveInput(input, true);
                    ReleaseLiveInput(next_input, true);
                    return false;
                }
                ReleaseLiveInput(input, false);
                if (!policy.CompleteTurn(esp_timer_get_time())) {
                    ReleaseLiveInput(next_input, true); result.reason = "session_limit"; break;
                }
                if (go_away_) {
                    ReleaseLiveInput(next_input, true);
                    result.reason = "provider_going_away"; break;
                }
                ++result.followup_captures;
                if (next_input) {
                    input = std::move(next_input);
                    upload = next_upload;
                    continue;
                }
                CompanionSessionProbe::SetConversationStage(CompanionSessionProbe::VoiceStage::FollowupRequested, policy.turns() + 1);
            } else {
                policy.DiscardCapture();
                ++result.quiet_discards;
                ReleaseLiveInput(input, false);
                if (!result.completed_turns) { result.reason = "quiet_timeout"; break; }
                CompanionSessionProbe::SetConversationStage(CompanionSessionProbe::VoiceStage::WarmIdle, policy.turns() + 1);
                ESP_LOGI(tag_, "WARM remaining_ms=%u turns=%u connection_open=1",
                    static_cast<unsigned>(policy.remaining_us(esp_timer_get_time()) / 1000), policy.turns());
            }
            input.reset(); upload = {}; capture_id = 0;
            while (!go_away_) {
                // Consume a published wake before evaluating idle expiry. Its
                // submission timestamp, not this task's polling delay, decides
                // whether it was admitted within the idle window.
                capture_id = CompanionSessionProbe::TakeLiveCaptureId();
                const auto waiting_state = policy.status(esp_timer_get_time());
                // A producer may publish between the first empty read and
                // expiry being observed. Recheck after observing expiry so a
                // capture published before the deadline is not abandoned.
                if (!capture_id && waiting_state != companion_live_session::Status::Ready)
                    capture_id = CompanionSessionProbe::TakeLiveCaptureId();
                if (capture_id) {
                    input = audio.GetQuestionStream(capture_id);
                    if (!input) return Fail("capture_unavailable");
                    const auto now = esp_timer_get_time();
                    const auto submitted = input->submitted_us.load(std::memory_order_acquire);
                    const auto admitted = submitted ? submitted : now;
                    const auto admission_state = policy.status(admitted);
                    if (admitted > now || admission_state == companion_live_session::Status::InvalidClock) {
                        ReleaseLiveInput(input, true);
                        return Fail("invalid_input");
                    }
                    if (!policy.BeginCapture(admitted)) {
                        ReleaseLiveInput(input, true);
                        input.reset(); capture_id = 0;
                    }
                    break;
                }
                if (waiting_state != companion_live_session::Status::Ready) break;
                if (!Pump(50)) {
                    if (!std::strcmp(result.reason, "session_timeout")) { result.reason = "session_limit"; return true; }
                    return false;
                }
                if (go_away_) break;
            }
            if (!capture_id) result.reason = go_away_ ? "provider_going_away" :
                policy.status(esp_timer_get_time()) == companion_live_session::Status::SessionExpired ? "session_limit" : "idle_timeout";
        }
        return true;
    }
    std::unique_ptr<companion_question::Pcm> Followup(unsigned after_turn, bool fixture) {
        ++result.followup_captures;
        std::unique_ptr<companion_question::Pcm> input;
#if COMPANION_QUESTION_FIXTURE
        if (fixture) {
            CompanionSessionProbe::SetConversationStage(CompanionSessionProbe::VoiceStage::FollowupListening, after_turn);
            input = MakeFollowupFixture(after_turn >= companion_followup::kMaxTurns);
            ESP_LOGI(tag_, "FIXTURE_CAPTURE after_turn=%u microphone=0", after_turn);
        } else
#endif
        {
            (void)fixture;
            CompanionSessionProbe::RequestFollowupCapture();
            const auto deadline = esp_timer_get_time() + 8000000;
            std::uint32_t pending_id = 0;
            while (esp_timer_get_time() < deadline) {
                if (!Pump(50)) return nullptr;
                if (!pending_id) pending_id = CompanionSessionProbe::TakeFollowupCaptureId();
                // Finish any late metadata message under the previous turn's
                // completed validator before resetting it for a new answer.
                if (pending_id && !frames_.active() && frames_.message_size() == 0) {
                    input = AudioService::GetInstance().TakeQuestionAudio(pending_id); break;
                }
            }
        }
        if (!input || !input->data()) { Fail("followup_capture_unavailable"); return nullptr; }
        struct Vad { vad_handle_t handle = vad_create(VAD_MODE_3); ~Vad() { if (handle) vad_destroy(handle); } } vad;
        if (!vad.handle) { Fail("vad_allocation_failed"); return nullptr; }
        companion_followup::SpeechGate gate;
        int16_t frame[companion_followup::kFrameSamples];
        for (unsigned offset = 0; offset < companion_question::kSamples; offset += companion_followup::kFrameSamples) {
            std::memcpy(frame, input->data() + offset, sizeof(frame));
            gate.Feed(vad_process(vad.handle, frame, 16000, companion_followup::kFrameMs) == VAD_SPEECH);
        }
        mbedtls_platform_zeroize(frame, sizeof(frame));
        ESP_LOGI(tag_, "VAD after_turn=%u frames=%u speech_frames=%u longest=%u accepted=%d mode=3", after_turn,
            gate.frames(), gate.positives(), gate.longest(), gate.speech());
        if (!Alive()) return nullptr;
        if (!gate.valid()) { Fail("invalid_vad_frames"); return nullptr; }
        if (!gate.speech()) {
            ++result.quiet_discards; input->Clear(); result.reason = "quiet_timeout";
            ESP_LOGI(tag_, "DISCARD after_turn=%u reason=quiet_timeout input_cleared=1 audio_uploaded=0", after_turn);
            return nullptr;
        }
        if (!companion_followup::CanUploadFollowup(after_turn, gate)) {
            input->Clear(); result.reason = "turn_limit";
            ESP_LOGI(tag_, "DISCARD after_turn=%u reason=turn_limit input_cleared=1 audio_uploaded=0", after_turn);
            return nullptr;
        }
        return input;
    }
    bool Close() {
        if (!ws_ || closed_) return closed_;
        // A partially written frame cannot be followed by a new close frame.
        // Abort this stream; the next physical wake uses a fresh connection.
        if (write_poisoned_) return Fail("write_stream_aborted");
        closing_ = true;
        char close[] = {0x03, static_cast<char>(0xe8)};
        result.connection.close_sent = Send(8, close, sizeof(close), 1000);
        if (!result.connection.close_sent) return Fail("close_send_failed");
        const auto deadline = esp_timer_get_time() + 3000000;
        while (!closed_ && esp_timer_get_time() < deadline) if (!Pump(100, true)) return false;
        if (!closed_) return Fail("close_timeout");
        return result.connection.close_code == 0 || result.connection.close_code == 1000 || result.connection.close_code == 1001 || Fail("unexpected_close_code");
    }
private:
    PrivateBuffer path_{companion_gemini::kPathCapacity}, message_{companion_voice::kMessageLimit + 1}, upload_{companion_question::kFrameCapacity};
    CompanionGeminiVoice::Reply reply_;
    companion_gemini::FrameTracker frames_{companion_voice::kMessageLimit};
    esp_transport_handle_t tls_ = nullptr, writer_ = nullptr, ws_ = nullptr;
    char scratch_[512]{}, control_[125]{};
    std::int64_t session_deadline_;
    const companion_session::Endpoint endpoint_;
    std::size_t response_bytes_ = 0, close_drain_ = 0;
    unsigned response_messages_ = 0;
    bool closed_ = false;
    bool go_away_ = false;
    bool session_expired_ = false;
    unsigned active_turn_ = 0;
    std::int64_t turn_started_us_ = 0;
    bool send_failure_reported_ = false;
    bool fixture_ = false, live_ = false, write_poisoned_ = false, closing_ = false;
    const char* tag_ = kTag;
    unsigned send_opcode_ = 0;
    std::int64_t send_deadline_ = 0;
    companion_transport::WriteResult last_write_{};
#if COMPANION_QUESTION_FIXTURE
    unsigned injected_step_ = 0;
#endif
    static Conversation& Self(esp_transport_handle_t t) { return *static_cast<Conversation*>(esp_transport_get_context_data(t)); }
    int WriteTimeout(int requested) const {
        if (!send_deadline_) return requested;
        const auto left = (send_deadline_ - esp_timer_get_time() + 999) / 1000;
        return static_cast<int>(std::max<int64_t>(0, std::min<int64_t>(requested, left)));
    }
    struct WriteIo {
        Conversation& owner;
        // Cancellation forbids more audio, but a healthy stream may still
        // send its bounded close handshake before Wi-Fi is shut down.
        bool Alive() { return owner.closing_ ? WifiManager::GetInstance().IsConnected() : owner.Alive(); }
        std::int64_t Now() { return esp_timer_get_time(); }
        bool Temporary(int value) const { return value == 0 || value == ESP_TLS_ERR_SSL_WANT_READ || value == ESP_TLS_ERR_SSL_WANT_WRITE; }
        void Pause() { vTaskDelay(1); }
        int Write(const char* data, unsigned size, int timeout) {
#if COMPANION_QUESTION_FIXTURE
            // Only public synthetic inputs exercise these controlled stalls.
            // Real TLS bytes are still emitted exactly once, in order.
            if (owner.fixture_ && owner.active_turn_ == 1 && owner.send_opcode_ == 1) {
                if (owner.injected_step_ == 0 && size <= 14) {
                    ++owner.injected_step_; ESP_LOGI(owner.tag_, "WRITE_FAULT injected=header_wait"); return 0;
                }
                if (owner.injected_step_ == 1 && size <= 14) {
                    const int sent = esp_transport_write(owner.tls_, data, std::min<unsigned>(size, 3), timeout);
                    if (sent > 0) { ++owner.injected_step_; ESP_LOGI(owner.tag_, "WRITE_FAULT injected=header_short"); }
                    return sent;
                }
                if (owner.injected_step_ == 2 && size > 125) {
                    const int sent = esp_transport_write(owner.tls_, data, 17, timeout);
                    if (sent > 0) { ++owner.injected_step_; ESP_LOGI(owner.tag_, "WRITE_FAULT injected=payload_short"); }
                    return sent;
                }
                if (owner.injected_step_ == 3) {
                    ++owner.injected_step_; ESP_LOGI(owner.tag_, "WRITE_FAULT injected=payload_want_write"); return ESP_TLS_ERR_SSL_WANT_WRITE;
                }
            }
#endif
            return esp_transport_write(owner.tls_, data, size, timeout);
        }
    };
    int WriteComplete(const char* data, int size, int timeout) {
        if (write_poisoned_ || size < 0) return -1;
        const auto write_deadline = esp_timer_get_time() + static_cast<int64_t>(WriteTimeout(timeout)) * 1000;
        const auto deadline = closing_ ? write_deadline : std::min(session_deadline_, write_deadline);
        WriteIo io{*this};
        last_write_ = companion_transport::WriteAll(data, static_cast<unsigned>(size), deadline, io);
        result.write_calls += last_write_.calls; result.write_waits += last_write_.waits; result.short_writes += last_write_.partials;
        if (last_write_.ok()) return size;
        write_poisoned_ = true;
        return -1;
    }
    bool Fail(const char* reason) { result.reason = reason; return false; }
    bool Send(unsigned opcode, char* data, std::size_t size, int timeout) {
        const auto started = esp_timer_get_time();
        send_opcode_ = opcode; send_deadline_ = started + static_cast<int64_t>(timeout) * 1000;
        last_write_ = {};
        errno = 0;
        const int sent = esp_transport_ws_send_raw(ws_, static_cast<ws_transport_opcodes_t>(opcode | 0x80), data, size, timeout);
        const int system_error = errno;
        send_deadline_ = 0;
        if (sent == static_cast<int>(size)) return true;
        write_poisoned_ = true;
        if (last_write_.ok()) {
            last_write_.status = sent == 0 ? companion_transport::WriteStatus::Timeout : companion_transport::WriteStatus::Failed;
            last_write_.last_return = sent;
        }
        if (!send_failure_reported_) {
            send_failure_reported_ = true;
            int tls_error = 0, flags = 0;
            const auto handle = esp_transport_get_error_handle(tls_);
            const int tls_status = handle ? esp_tls_get_and_clear_last_error(handle, &tls_error, &flags) : 0;
            const auto& turn = active_turn_ ? result.ForTurn(active_turn_) : result.turns[0];
            ESP_LOGW(tag_, "SEND_FAILURE turn=%u opcode=%u expected=%u returned=%d elapsed_ms=%u system_errno=%d socket_errno=%d tls_status=%d tls_error=%d tls_flags=%d input_bytes=%u input_chunks=%u wifi=%d rssi=%d internal_free=%u",
                active_turn_, opcode, static_cast<unsigned>(size), sent, static_cast<unsigned>((esp_timer_get_time() - started) / 1000),
                system_error, esp_transport_get_errno(tls_), tls_status, tls_error, flags, turn.input_bytes, turn.input_chunks,
                WifiManager::GetInstance().IsConnected(), WifiManager::GetInstance().GetRssi(),
                static_cast<unsigned>(heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)));
            ESP_LOGW(tag_, "WRITE_FAILURE status=%s written=%u calls=%u waits=%u partials=%u last_return=%d",
                companion_transport::WriteStatusName(last_write_.status), last_write_.written, last_write_.calls,
                last_write_.waits, last_write_.partials, last_write_.last_return);
        }
        return false;
    }
    bool Pump(int timeout_ms, bool closing = false) {
        if (!closing && !Alive()) return false;
        const int count = esp_transport_read(ws_, scratch_, sizeof(scratch_), frames_.active() ? 1000 : std::max(1, timeout_ms));
        if (count < 0) return Fail("websocket_read_failed");
        const auto opcode = esp_transport_ws_get_read_opcode(ws_);
        if (opcode == WS_TRANSPORT_OPCODES_NONE) return count == 0 || Fail("invalid_frame_state");
        const int length = esp_transport_ws_get_read_payload_len(ws_);
        if (!count && length > 0) return Fail("partial_frame_timeout");
        if (length < 0 || (!frames_.active() && !frames_.Begin(opcode, esp_transport_ws_get_fin_flag(ws_), length)) ||
            frames_.opcode() != static_cast<unsigned>(opcode)) return Fail("invalid_or_oversized_frame");
        const auto offset = frames_.control() ? frames_.control_size() : frames_.message_size();
        const auto capacity = frames_.control() ? sizeof(control_) : companion_voice::kMessageLimit;
        if (static_cast<std::size_t>(count) > capacity - offset) return Fail("oversized_message");
        if (count) std::memcpy((frames_.control() ? control_ : message_.data) + offset, scratch_, count);
        const auto piece = frames_.Append(count);
        if (piece == companion_gemini::PieceResult::Invalid) return Fail("invalid_frame_length");
        if (piece == companion_gemini::PieceResult::Control) {
            const auto size = frames_.control_size();
            if (frames_.opcode() == 9 && !Send(10, control_, size, 1000)) return Fail("pong_send_failed");
            if (frames_.opcode() == 8) {
                result.connection.close_code = size >= 2 ? (static_cast<unsigned char>(control_[0]) << 8) | static_cast<unsigned char>(control_[1]) : 0;
                if (!result.connection.close_sent) { Send(8, control_, size, 1000); return Fail("unexpected_server_close"); }
                closed_ = result.connection.close_ack = true;
            }
        } else if (piece == companion_gemini::PieceResult::Message) {
            response_bytes_ += frames_.message_size();
            if (++response_messages_ > (live_ ? 2048u : 512u) || response_bytes_ > (live_ ? 16u : 4u) * 1024 * 1024) return Fail("response_limit");
            bool ok = true;
            if (result.connection.close_sent) {
                close_drain_ += frames_.message_size();
                ok = close_drain_ <= companion_voice::kMessageLimit;
                if (!ok) Fail("oversized_close_drain");
            } else if (!result.connection.setup_ack) {
                ok = companion_gemini::IsSetupComplete(std::string_view(message_.data, frames_.message_size()));
                if (ok) {
                    result.connection.setup_ack = true;
                    result.connection.ack_bytes = frames_.message_size();
                    CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::Ready);
                }
                else Fail("unexpected_setup_response");
            } else {
                const bool first_audio = !reply_.state.bytes;
                const bool generated = reply_.state.generation_complete, complete = reply_.state.turn_complete;
                ok = reply_.Consume(std::string_view(message_.data, frames_.message_size()), true, live_);
                if (ok && reply_.state.go_away) go_away_ = true;
                if (!ok) Fail(reply_.reason);
                if (ok && active_turn_) {
                    auto& turn = result.ForTurn(active_turn_);
                    if (turn.input_ended && !reply_.state.bytes && !reply_.state.interrupted) {
                        if (reply_.state.bridge_status == companion_voice::BridgeStatus::Queued)
                            CompanionSessionProbe::SetConversationStage(CompanionSessionProbe::VoiceStage::Queued, active_turn_);
                        else if (reply_.state.bridge_status == companion_voice::BridgeStatus::Synthesizing)
                            CompanionSessionProbe::SetConversationStage(CompanionSessionProbe::VoiceStage::Synthesizing, active_turn_);
                    }
                    const auto elapsed = static_cast<unsigned>((esp_timer_get_time() - turn_started_us_) / 1000);
                    if (first_audio && reply_.state.bytes) turn.first_audio_ms = elapsed;
                    if (!generated && reply_.state.generation_complete) turn.generation_complete_ms = elapsed;
                    if (!complete && reply_.state.turn_complete) turn.turn_complete_ms = elapsed;
                }
            }
            mbedtls_platform_zeroize(message_.data, frames_.message_size()); frames_.ResetMessage();
            if (!ok) return false;
        }
        return true;
    }
};
}  // namespace

namespace CompanionConversation {
Result RunLive(std::string_view temporary, std::uint32_t first_capture_id, bool fixture, companion_session::Endpoint endpoint) {
    Conversation conversation(fixture, true, endpoint);
    const bool ran = conversation.Connect(temporary) && conversation.Live(first_capture_id);
    const bool reached_limit = conversation.SessionExpired();
    const char* primary = reached_limit ? "session_limit" : conversation.result.reason;
    const bool closed = conversation.Close();
    if (!closed) conversation.result.cleanup_reason = conversation.result.reason;
    conversation.result.reason = primary;
    conversation.result.ok = (ran || reached_limit) && closed;
    conversation.result.connection.ok = conversation.result.ok;
    auto& audio = AudioService::GetInstance();
    audio.CancelQuestionStream(first_capture_id);
    audio.ReleaseQuestionStream(first_capture_id);
    return conversation.result;
}
Result Run(std::string_view temporary, companion_question::Pcm& first, bool fixture, companion_session::Endpoint endpoint) {
    Conversation conversation(fixture, false, endpoint);
    if (!conversation.Connect(temporary)) { first.Clear(); return conversation.result; }
    companion_question::Pcm* input = &first;
    std::unique_ptr<companion_question::Pcm> next;
    for (unsigned turn = 1; turn <= companion_followup::kMaxTurns; ++turn) {
        if (!conversation.Turn(*input, turn)) {
            input->Clear();
            const char* primary = conversation.result.reason;
            if (!conversation.Close()) conversation.result.cleanup_reason = conversation.result.reason;
            conversation.result.reason = primary;
            return conversation.result;
        }
        next = conversation.Followup(turn, fixture);
        if (!next) break;
        input = next.get();
    }
    const bool clean_end = !std::strcmp(conversation.result.reason, "quiet_timeout") || !std::strcmp(conversation.result.reason, "turn_limit");
    const char* primary = conversation.result.reason;
    const bool closed = conversation.Close();
    if (!closed) conversation.result.cleanup_reason = conversation.result.reason;
    if (!clean_end) conversation.result.reason = primary;
    conversation.result.ok = clean_end && closed && conversation.result.completed_turns > 0;
    conversation.result.connection.ok = conversation.result.ok;
    return conversation.result;
}
}  // namespace CompanionConversation
