#include "gemini_setup.h"
#include "gemini_setup_policy.h"
#include "response_recovery_policy.h"
#include "session_probe.h"
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
#include "gemini_voice.h"
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
#include "question_audio.h"
#endif

#include <algorithm>
#include <cstring>
#include <esp_crt_bundle.h>
#include <esp_heap_caps.h>
#include <esp_log.h>
#include <esp_timer.h>
#include <esp_transport_ssl.h>
#include <esp_transport_ws.h>
#include <mbedtls/platform_util.h>

#if !CONFIG_MBEDTLS_CERTIFICATE_BUNDLE || !CONFIG_MBEDTLS_HAVE_TIME_DATE || CONFIG_ESP_TLS_INSECURE
#error "Gemini setup requires CA, hostname and certificate-date verification."
#endif
#if !COMPANION_WS_LOGS_DISABLED || CONFIG_LOG_MAXIMUM_LEVEL > 3
#error "Credential-bearing WebSocket transport logs must be compiled out."
#endif
static_assert(CONFIG_WS_BUFFER_SIZE >= companion_gemini::kPathCapacity + 1024,
    "WebSocket upgrade buffer must fit the largest encoded temporary token.");

namespace {
constexpr char kTag[] = "CompanionGemini";
constexpr int kTransportTimeoutMs = 8000;

struct PrivateBuffer {
    char* data;
    std::size_t capacity;
    explicit PrivateBuffer(std::size_t size) :
        data(static_cast<char*>(heap_caps_calloc(1, size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT))), capacity(size) {}
    ~PrivateBuffer() { if (data) { mbedtls_platform_zeroize(data, capacity); heap_caps_free(data); } }
    PrivateBuffer(const PrivateBuffer&) = delete;
    PrivateBuffer& operator=(const PrivateBuffer&) = delete;
};
struct Scratch {
    char data[512]{};
    char control[125]{};
    ~Scratch() { mbedtls_platform_zeroize(this, sizeof(*this)); }
};
struct Transport {
    esp_transport_handle_t tls = nullptr;
    esp_transport_handle_t ws = nullptr;
    ~Transport() {
        if (ws) { esp_transport_close(ws); esp_transport_destroy(ws); }
        if (tls) esp_transport_destroy(tls);
    }
};

// The IDF WebSocket transport masks and restores its send buffer in place.
// All payloads passed here are writable, including setup and close messages.
int Send(esp_transport_handle_t ws, unsigned opcode, char* data, std::size_t size, int timeout_ms) {
    return esp_transport_ws_send_raw(ws, static_cast<ws_transport_opcodes_t>(opcode | 0x80),
        data, static_cast<int>(size), timeout_ms);
}

CompanionGeminiSetup::Result VerifyConnection(std::string_view temporary, companion_session::Endpoint endpoint, CompanionGeminiVoice::Reply* reply = nullptr,
        [[maybe_unused]] companion_question::Pcm* input = nullptr) {
    CompanionGeminiSetup::Result result;
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    if (input && CompanionSessionProbe::QuestionCancelled()) { result.reason = "cancelled"; return result; }
#endif
    std::size_t message_limit = companion_gemini::kMessageLimit;
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
    if (reply) {
        if (!reply->ready()) { result.reason = "allocation_failed"; return result; }
        message_limit = companion_voice::kMessageLimit;
    }
#endif
    PrivateBuffer path(companion_gemini::kPathCapacity);
    PrivateBuffer message(message_limit + 1);
    Scratch scratch;
    if (!path.data || !message.data) { result.reason = "allocation_failed"; return result; }
    std::size_t path_size = 0;
    if (!companion_gemini::EncodePath(temporary, path.data, path.capacity, path_size, endpoint)) {
        result.reason = "invalid_temporary_credential"; return result;
    }
    Transport transport;
    transport.tls = esp_transport_ssl_init();
    if (!transport.tls) { result.reason = "tls_init_failed"; return result; }
    esp_transport_ssl_crt_bundle_attach(transport.tls, esp_crt_bundle_attach);
    const auto host = companion_session::Host(endpoint);
    esp_transport_ssl_set_common_name(transport.tls, host);
    transport.ws = esp_transport_ws_init(transport.tls);
    if (!transport.ws) { result.reason = "websocket_init_failed"; return result; }
    esp_transport_ws_config_t config{};
    config.ws_path = path.data;
    config.user_agent = "ESP32-Companion-Gemini-Setup/0.1";
    config.propagate_control_frames = true;
    if (esp_transport_ws_set_config(transport.ws, &config) != ESP_OK) {
        result.reason = "websocket_config_failed"; return result;
    }
    ESP_LOGI(kTag, "CONNECT_BEGIN no_question=%d no_audio_upload=%d", reply ? 0 : 1, input ? 0 : 1);
    CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::Transport);
    const int connected = esp_transport_connect(transport.ws, host, 443, kTransportTimeoutMs);
    result.upgrade_http = esp_transport_ws_get_upgrade_request_status(transport.ws);
    // The transport reports redirect statuses as positive connect results.
    // Accept only a verified 101; never follow its redirection URI.
    if (connected != 0 || result.upgrade_http != 101) { result.reason = "websocket_upgrade_failed"; return result; }
    ESP_LOGI(kTag, "UPGRADE_VERIFIED http=101");
    CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::Setup);
    char setup[] = "{\"setup\":{\"model\":\"models/gemini-3.8-live\"}}";
    if (Send(transport.ws, 1, setup, sizeof(setup) - 1, 3000) != sizeof(setup) - 1) {
        result.reason = "setup_send_failed"; return result;
    }
    mbedtls_platform_zeroize(setup, sizeof(setup));
    companion_gemini::FrameTracker frames(message_limit);
    std::size_t post_close_bytes = 0;
    std::size_t response_bytes = 0;
    unsigned response_messages = 0;
    auto deadline_us = esp_timer_get_time() + companion_response::kSetupTimeoutUs;
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
    companion_response::Watchdog response(endpoint == companion_session::Endpoint::Gemini);
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    PrivateBuffer upload(input ? companion_question::kFrameCapacity : 1);
    if (!upload.data) { result.reason = "allocation_failed"; return result; }
    std::size_t sent_samples = 0;
    std::int64_t next_audio_us = 0;
#endif
    auto close_normal = [&]() {
        char payload[] = {0x03, static_cast<char>(0xe8)};
        if (Send(transport.ws, 8, payload, sizeof(payload), 1000) != sizeof(payload)) return false;
        result.close_sent = true;
        deadline_us = esp_timer_get_time() + (reply ? 3000000 : 2000000);
        return true;
    };
    while (esp_timer_get_time() < deadline_us) {
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
        if (reply && result.prompt_sent && !result.close_sent) {
            const auto now = esp_timer_get_time();
            response.Observe(now, reply->state.bytes, reply->state.generation_complete, reply->state.turn_complete);
            const auto failure = response.Check(now);
            if (failure != companion_response::Failure::None) { result.reason = companion_response::Reason(failure); return result; }
        }
#endif
        int timeout_ms = static_cast<int>(std::min<int64_t>(1000, (deadline_us - esp_timer_get_time()) / 1000));
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
        if (input && CompanionSessionProbe::QuestionCancelled()) { result.reason = "cancelled"; return result; }
        if (input && result.setup_ack && !result.input_ended && esp_timer_get_time() >= next_audio_us) {
            if (sent_samples < companion_question::kSamples) {
                const auto count = std::min(companion_question::kChunkSamples, companion_question::kSamples - sent_samples);
                const auto size = companion_question::EncodeFrame(input->data() + sent_samples, count, upload.data, upload.capacity);
                const auto send_started = esp_timer_get_time();
                if (!size || Send(transport.ws, 1, upload.data, size, 1000) != static_cast<int>(size)) {
                    result.reason = "audio_send_failed"; return result;
                }
                sent_samples += count; result.input_bytes += count * 2; ++result.input_chunks;
                mbedtls_platform_zeroize(upload.data, upload.capacity);
                next_audio_us = send_started + companion_question::kChunkMs * 1000;
            } else {
                char end[sizeof(companion_question::kEnd)];
                std::memcpy(end, companion_question::kEnd, sizeof(end));
                const int sent = Send(transport.ws, 1, end, sizeof(end) - 1, 1000);
                mbedtls_platform_zeroize(end, sizeof(end));
                input->Clear();
                if (sent != sizeof(end) - 1) { result.reason = "audio_end_failed"; return result; }
                result.input_ended = true; result.prompt_sent = true;
                CompanionSessionProbe::SetVoiceStage(CompanionSessionProbe::VoiceStage::Thinking);
                ESP_LOGI("CompanionQuestion", "AUDIO_SENT bytes=%u chunks=%u stream_ended=1 input_cleared=1", result.input_bytes, result.input_chunks);
                response.Start(esp_timer_get_time());
                deadline_us = esp_timer_get_time() + companion_response::kGenerationTimeoutUs +
                    static_cast<std::int64_t>(reply->capacity()) * 1000000 / 48000 + companion_response::kCompletionGraceUs;
                if (reply->state.turn_complete) {
                    if (!close_normal()) { result.reason = "close_send_failed"; return result; }
                }
            }
        }
        if (input && result.setup_ack && !result.input_ended && !frames.active()) {
            timeout_ms = static_cast<int>(std::max<int64_t>(1, std::min<int64_t>(timeout_ms, (next_audio_us - esp_timer_get_time()) / 1000)));
        }
#endif
        if (timeout_ms <= 0) break;
        const int count = esp_transport_read(transport.ws, scratch.data, sizeof(scratch.data), timeout_ms);
        if (count < 0) { result.reason = "websocket_read_failed"; return result; }
        const auto opcode = esp_transport_ws_get_read_opcode(transport.ws);
        if (opcode == WS_TRANSPORT_OPCODES_NONE) {
            if (count != 0) { result.reason = "invalid_frame_state"; return result; }
            continue;
        }
        const int length = esp_transport_ws_get_read_payload_len(transport.ws);
        if (!count && length > 0) { result.reason = "partial_frame_timeout"; return result; }
        if (length < 0 || (!frames.active() && !frames.Begin(opcode,
                esp_transport_ws_get_fin_flag(transport.ws), static_cast<size_t>(length))) ||
            frames.opcode() != static_cast<unsigned>(opcode)) {
            result.reason = "invalid_or_oversized_frame"; return result;
        }
        const auto offset = frames.control() ? frames.control_size() : frames.message_size();
        const auto capacity = frames.control() ? sizeof(scratch.control) : message_limit;
        if (static_cast<size_t>(count) > capacity - offset) { result.reason = "oversized_message"; return result; }
        if (count) std::memcpy((frames.control() ? scratch.control : message.data) + offset, scratch.data, count);
        const auto piece = frames.Append(count);
        if (piece == companion_gemini::PieceResult::Invalid) { result.reason = "invalid_frame_length"; return result; }
        if (piece == companion_gemini::PieceResult::Control) {
            const auto size = frames.control_size();
            if (frames.opcode() == 9) {
                if (Send(transport.ws, 10, scratch.control, size, 1000) != static_cast<int>(size)) {
                    result.reason = "pong_send_failed"; return result;
                }
            } else if (frames.opcode() == 8) {
                result.close_code = size >= 2 ? (static_cast<unsigned char>(scratch.control[0]) << 8) |
                    static_cast<unsigned char>(scratch.control[1]) : 0;
                if (!result.close_sent) {
                    Send(transport.ws, 8, scratch.control, size, 1000);
                    result.reason = result.setup_ack ? "closed_before_turn" : "closed_before_setup"; return result;
                }
                result.close_ack = true;
                result.ok = result.setup_ack && (result.close_code == 0 || result.close_code == 1000 || result.close_code == 1001);
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
                if (reply && (!result.prompt_sent || !reply->state.turn_complete || !reply->state.bytes)) result.ok = false;
#endif
                result.reason = result.ok ? "verified" : "unexpected_close_code";
                return result;
            }
        } else if (piece == companion_gemini::PieceResult::Message) {
            response_bytes += frames.message_size();
            if (++response_messages > 256 || response_bytes > 2 * 1024 * 1024) {
                result.reason = "response_limit"; return result;
            }
            if (result.close_sent) {
                // A server data message can already be in flight when our
                // Close is sent. Drain it without interpreting its contents;
                // only a close control frame can complete this check. Keep
                // both the aggregate drain size and close deadline bounded.
                post_close_bytes += frames.message_size();
                if (post_close_bytes > message_limit) {
                    result.reason = "oversized_close_drain"; return result;
                }
                ESP_LOGI(kTag, "CLOSE_DRAIN bytes=%u", static_cast<unsigned>(frames.message_size()));
                frames.ResetMessage();
                continue;
            }
            if (!result.setup_ack) {
                if (!companion_gemini::IsSetupComplete(std::string_view(message.data, frames.message_size()))) {
                    result.reason = "unexpected_setup_response"; return result;
                }
                result.setup_ack = true;
                CompanionSessionProbe::SetConnectionPhase(CompanionSessionProbe::ConnectionPhase::Ready);
                result.ack_bytes = frames.message_size();
                ESP_LOGI(kTag, "SETUP_ACK received=1 bytes=%u", result.ack_bytes);
                frames.ResetMessage();
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
                if (endpoint == companion_session::Endpoint::VoiceBridge) {
                    char status[sizeof(companion_voice::kBridgeStatusRequest)];
                    std::memcpy(status, companion_voice::kBridgeStatusRequest, sizeof(status));
                    if (Send(transport.ws, 1, status, sizeof(status) - 1, 1000) != sizeof(status) - 1) {
                        result.reason = "bridge_status_send_failed"; return result;
                    }
                }
                if (reply) {
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
                    if (input) {
                        next_audio_us = esp_timer_get_time();
                        deadline_us = next_audio_us + 12000000;
                        continue;
                    }
#endif
                    char prompt[sizeof(companion_voice::kGreeting)];
                    std::memcpy(prompt, companion_voice::kGreeting, sizeof(prompt));
                    if (Send(transport.ws, 1, prompt, sizeof(prompt) - 1, 3000) != sizeof(prompt) - 1) {
                        result.reason = "prompt_send_failed"; return result;
                    }
                    result.prompt_sent = true;
                    CompanionSessionProbe::SetVoiceStage(CompanionSessionProbe::VoiceStage::Thinking);
                    ESP_LOGI("CompanionVoice", "PROMPT_SENT fixed_greeting=1 no_audio_upload=1");
                    response.Start(esp_timer_get_time());
                    deadline_us = esp_timer_get_time() + companion_response::kGenerationTimeoutUs +
                        static_cast<std::int64_t>(reply->capacity()) * 1000000 / 48000 + companion_response::kCompletionGraceUs;
                    continue;
                }
#endif
            } else {
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
                const bool awaiting_first_audio = reply && !reply->state.bytes;
                if (!reply || !reply->Consume(std::string_view(message.data, frames.message_size()), input != nullptr)) {
                    result.reason = reply ? reply->reason : "unexpected_setup_response"; return result;
                }
                if (result.prompt_sent && awaiting_first_audio) {
                    if (reply->state.bytes)
                        CompanionSessionProbe::SetVoiceStage(CompanionSessionProbe::VoiceStage::Thinking);
                    else if (reply->state.bridge_status == companion_voice::BridgeStatus::Queued)
                        CompanionSessionProbe::SetVoiceStage(CompanionSessionProbe::VoiceStage::Queued);
                    else if (reply->state.bridge_status == companion_voice::BridgeStatus::Synthesizing)
                        CompanionSessionProbe::SetVoiceStage(CompanionSessionProbe::VoiceStage::Synthesizing);
                }
                frames.ResetMessage();
                if (!reply->state.turn_complete) continue;
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
                if (input && !result.input_ended) continue;
#endif
                ESP_LOGI("CompanionVoice", "TURN_COMPLETE audio_bytes=%u chunks=%u sample_rate=24000",
                    static_cast<unsigned>(reply->state.bytes), reply->state.chunks);
#else
                result.reason = "unexpected_setup_response"; return result;
#endif
            }
            if (!close_normal()) {
                result.reason = "close_send_failed"; return result;
            }
        }
    }
    result.reason = result.close_sent ? "close_timeout" : result.prompt_sent ? "turn_timeout" : "setup_timeout";
    return result;
}
}  // namespace

namespace CompanionGeminiSetup {
void Initialize() {
    // SDK transport_ws has an ERROR path that includes its upgrade request.
    // CMake compiles transport logs out; disable this tag at runtime as well.
    esp_log_level_set("transport_ws", ESP_LOG_NONE);
}
Result Verify(std::string_view temporary, companion_session::Endpoint endpoint) {
    const auto started = esp_timer_get_time();
    auto result = VerifyConnection(temporary, endpoint);
    // All transports and owned private buffers have already been released.
    result.elapsed_ms = static_cast<uint32_t>((esp_timer_get_time() - started) / 1000);
    return result;
}
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
Result ReceiveGreeting(std::string_view temporary, CompanionGeminiVoice::Reply& reply, companion_session::Endpoint endpoint) {
    const auto started = esp_timer_get_time();
    auto result = VerifyConnection(temporary, endpoint, &reply);
    result.elapsed_ms = static_cast<uint32_t>((esp_timer_get_time() - started) / 1000);
    return result;
}
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
Result ReceiveQuestion(std::string_view temporary, CompanionGeminiVoice::Reply& reply, companion_question::Pcm& input,
                       companion_session::Endpoint endpoint) {
    const auto started = esp_timer_get_time();
    auto result = VerifyConnection(temporary, endpoint, &reply, &input);
    input.Clear();  // Every connect/setup/send/read/cancel exit releases the question.
    result.elapsed_ms = static_cast<uint32_t>((esp_timer_get_time() - started) / 1000);
    return result;
}
#endif
}  // namespace CompanionGeminiSetup
