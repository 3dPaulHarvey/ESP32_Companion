#include "audio_service.h"
#include "stream_buffer_policy.h"
#include <esp_log.h>
#include <cstring>
#include <algorithm>
#include <new>
#include <esp_timer.h>
#include "wake_words/afe_wake_word.h"
#include "companion/numeric_log.h"

#if CONFIG_COMPANION_HARDWARE_DIAGNOSTICS
#include "local_capture_config.h"
#include <cmath>
#include <cstdint>
#include <esp_heap_caps.h>
#endif
#if CONFIG_COMPANION_FOLLOWUP
#include "companion/speech_endpoint_policy.h"
#include "companion/barge_in_policy.h"
#include <esp_aec.h>
#include <esp_vad.h>

struct BargeInCapture {
    std::shared_ptr<companion_question::QuestionStream> stream;
    // Access only while holding AudioService::local_capture_mutex_.
    AudioPcmStream* playback = nullptr;
    aec_handle_t* aec = nullptr;
    vad_handle_t vad = nullptr;
    int16_t* aligned = nullptr;
    unsigned frame_samples = 0;
    int16_t mic[240]{}, reference[240]{}, vad_frame[320]{};
    bool Initialize() {
        // VOIP mode includes nonlinear residual echo suppression; the pinned
        // 2.3.1 library does not provide the newer FD modes.
        aec = aec_create(16000, 4, 1, AEC_MODE_VOIP_LOW_COST);
        if (!aec) return false;
        frame_samples = aec_get_chunksize(aec);
        if (!frame_samples || frame_samples > 512) return false;
        aligned = static_cast<int16_t*>(heap_caps_aligned_alloc(16,
            frame_samples * 3 * sizeof(int16_t), MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
        vad = vad_create(VAD_MODE_3);
        return aligned && vad;
    }
    void ReleaseDsp() {
        if (aec) { aec_destroy(aec); aec = nullptr; }
        if (vad) { vad_destroy(vad); vad = nullptr; }
        if (aligned) {
            std::fill(aligned, aligned + frame_samples * 3, 0);
            heap_caps_free(aligned); aligned = nullptr;
        }
        std::fill(mic, mic + 240, 0);
        std::fill(reference, reference + 240, 0);
        std::fill(vad_frame, vad_frame + 320, 0);
    }
    ~BargeInCapture() { ReleaseDsp(); }
};
#endif

#define RATE_CVT_CFG(_src_rate, _dest_rate, _channel)        \
    (esp_ae_rate_cvt_cfg_t)                                  \
    {                                                        \
        .src_rate        = (uint32_t)(_src_rate),            \
        .dest_rate       = (uint32_t)(_dest_rate),           \
        .channel         = (uint8_t)(_channel),              \
        .bits_per_sample = ESP_AUDIO_BIT16,                  \
        .complexity      = 2,                                \
        .perf_type       = ESP_AE_RATE_CVT_PERF_TYPE_SPEED,  \
    }

#define OPUS_DEC_CFG(_sample_rate)                 \
    (esp_opus_dec_cfg_t)                            \
    {                                               \
        .sample_rate = (uint32_t)(_sample_rate),    \
        .channel = ESP_AUDIO_MONO,                  \
        .frame_duration = ESP_OPUS_DEC_FRAME_DURATION_60_MS, \
        .self_delimited = false,                   \
    }

#define TAG "AudioService"

AudioService::AudioService() {
    event_group_ = xEventGroupCreate();
    ESP_ERROR_CHECK(event_group_ ? ESP_OK : ESP_ERR_NO_MEM);
}

AudioService::~AudioService() {
    if (event_group_ != nullptr) {
        vEventGroupDelete(event_group_);
    }
    if (opus_decoder_ != nullptr) {
        esp_opus_dec_close(opus_decoder_);
    }
    if (output_resampler_ != nullptr) {
        esp_ae_rate_cvt_close(output_resampler_);
    }
}

void AudioService::Initialize(AudioCodec* codec) {
    codec_ = codec;
    codec_->Start();

    SetDecodeSampleRate(codec_->output_sample_rate());
}

void AudioService::Start() {
    xEventGroupClearBits(event_group_, AS_EVENT_WAKE_WORD_RUNNING);
#if CONFIG_COMPANION_HARDWARE_DIAGNOSTICS
    xEventGroupClearBits(event_group_, AS_EVENT_LOCAL_CAPTURE_RUNNING);
#endif
#if CONFIG_COMPANION_FOLLOWUP
    xEventGroupClearBits(event_group_, AS_EVENT_QUESTION_STREAM_RUNNING | AS_EVENT_BARGE_IN_RUNNING);
#endif
    ESP_ERROR_CHECK(xTaskCreatePinnedToCore([](void* arg) {
        static_cast<AudioService*>(arg)->AudioInputTask();
        vTaskDelete(nullptr);
    }, "audio_input", 2048 * 3, this, 8, nullptr, 0) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_ERROR_CHECK(xTaskCreate([](void* arg) {
        static_cast<AudioService*>(arg)->AudioOutputTask();
        vTaskDelete(nullptr);
    }, "audio_output", 2048 * 2, this, 4, nullptr) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_ERROR_CHECK(xTaskCreate([](void* arg) {
        static_cast<AudioService*>(arg)->CueDecoderTask();
        vTaskDelete(nullptr);
    }, "cue_decoder", 2048 * 12, this, 2, nullptr) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
}

bool AudioService::ReadAudioData(std::vector<int16_t>& data, int samples) {
    data.resize(samples);
    return codec_->InputData(data);
}

void AudioService::AudioInputTask() {
#if CONFIG_COMPANION_HARDWARE_DIAGNOSTICS
    int64_t level_window_start_us = 0;
    uint64_t level_square_sum = 0;
    uint32_t level_samples = 0;
    uint32_t level_clipped = 0;
    int32_t level_peak = 0;
    auto report_mic_levels = [&](const std::vector<int16_t>& data) {
        if (data.empty()) {
            return;
        }
        const int64_t now_us = esp_timer_get_time();
        if (level_window_start_us == 0) {
            level_window_start_us = now_us;
        }
        // The installed I2S microphone is mono.
        for (size_t i = 0; i < data.size(); ++i) {
            const int32_t sample = data[i];
            const int32_t magnitude = sample < 0 ? -sample : sample;
            level_square_sum += static_cast<uint64_t>(magnitude) * magnitude;
            ++level_samples;
            if (magnitude > level_peak) {
                level_peak = magnitude;
            }
            // The existing codec clips negative overflow to -32767.
            if (magnitude >= 32767) {
                ++level_clipped;
            }
        }
        if (now_us - level_window_start_us >= 1000000) {
            const uint32_t rms = static_cast<uint32_t>(
                std::sqrt(static_cast<double>(level_square_sum) / level_samples));
            ESP_LOGI("MicDiagnostics", "Mic level: samples=%lu rms=%lu peak=%ld clipped=%lu",
                static_cast<unsigned long>(level_samples), static_cast<unsigned long>(rms),
                static_cast<long>(level_peak), static_cast<unsigned long>(level_clipped));
            level_window_start_us = 0;
            level_square_sum = 0;
            level_samples = 0;
            level_clipped = 0;
            level_peak = 0;
        }
    };
#endif

    while (true) {
        EventBits_t input_mask = AS_EVENT_WAKE_WORD_RUNNING;
#if CONFIG_COMPANION_HARDWARE_DIAGNOSTICS
        input_mask |= AS_EVENT_LOCAL_CAPTURE_RUNNING;
#endif
#if CONFIG_COMPANION_FOLLOWUP
        input_mask |= AS_EVENT_QUESTION_STREAM_RUNNING | AS_EVENT_BARGE_IN_RUNNING;
#endif
        EventBits_t bits = xEventGroupWaitBits(event_group_, input_mask,
            pdFALSE, pdFALSE, portMAX_DELAY);

#if CONFIG_COMPANION_FOLLOWUP
        if (bits & AS_EVENT_BARGE_IN_RUNNING) {
            RunBargeIn();
            continue;
        }
        if (bits & AS_EVENT_QUESTION_STREAM_RUNNING) {
            RunQuestionStream();
            continue;
        }
#endif
#if CONFIG_COMPANION_HARDWARE_DIAGNOSTICS
        // This task is the sole microphone reader for wake and question PCM.
        if (bits & AS_EVENT_LOCAL_CAPTURE_RUNNING) {
            RunLocalCapture();
            continue;
        }
#endif
        /* Feed the wake word */
        if (bits & AS_EVENT_WAKE_WORD_RUNNING) {
            std::vector<int16_t> data;
            int samples = wake_word_->GetFeedSize();
            if (samples > 0) {
                if (ReadAudioData(data, samples)) {
#if CONFIG_COMPANION_HARDWARE_DIAGNOSTICS
                    report_mic_levels(data);
#endif
                    // Keep draining the microphone and advancing AFE, but do
                    // not let our error beeps become wake-word input. This
                    // gate remains effective if the UI rearms wake meanwhile.
                    if (IsErrorToneBusy() || IsConnectionCueBusy()) std::fill(data.begin(), data.end(), 0);
                    wake_word_->Feed(data);
                    continue;
                }
            }
        }

        ESP_LOGE(TAG, "Should not be here, bits: %lx", bits);
        break;
    }

    ESP_LOGW(TAG, "Audio input task stopped");
}

#if CONFIG_COMPANION_HARDWARE_DIAGNOSTICS
bool AudioService::BeginLocalCapture(uint32_t request_id, bool retain_question) {
    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    if (IsErrorToneBusy() || IsConnectionCueBusy()) return false;
#if CONFIG_COMPANION_FOLLOWUP
    if (question_stream_ || (barge_in_ && !barge_in_->stream->finished.load(std::memory_order_acquire))) return false;
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    if (question_audio_) return false;
#else
    if (retain_question) return false;
#endif
    if (codec_ == nullptr || local_capture_requested_ || local_capture_result_ready_) {
        return false;
    }
    if (codec_->input_sample_rate() != LocalPcmCaptureBuffer::kSampleRate || codec_->input_channels() != 1) {
        return false;
    }
    const EventBits_t bits = xEventGroupGetBits(event_group_);
    if (bits & AS_EVENT_WAKE_WORD_RUNNING) {
        return false;
    }
    local_capture_request_id_ = request_id;
#if CONFIG_COMPANION_STANDALONE
    local_capture_recording_id_.store(0);
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    local_capture_retain_question_ = retain_question;
#endif
    ++local_capture_generation_;
    local_capture_cancel_requested_ = false;
    local_capture_requested_ = true;
    xEventGroupSetBits(event_group_, AS_EVENT_LOCAL_CAPTURE_RUNNING);
    return true;
}

bool AudioService::PollLocalCaptureResult(LocalPcmCaptureResult& result) {
    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    if (!local_capture_result_ready_) {
        return false;
    }
    result = local_capture_result_;
    local_capture_result_ready_ = false;
    return true;
}

void AudioService::CancelLocalCapture(uint32_t request_id) {
    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    if (local_capture_requested_ && local_capture_request_id_ == request_id) {
        local_capture_cancel_requested_ = true;
    }
}

#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
std::unique_ptr<companion_question::Pcm> AudioService::TakeQuestionAudio(uint32_t request_id) {
    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    if (!question_audio_ || question_audio_->request() != request_id) return nullptr;
    return std::move(question_audio_);
}
void AudioService::DiscardQuestionAudio(uint32_t request_id) {
    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    if (question_audio_ && question_audio_->request() == request_id) question_audio_.reset();
}
#endif

void AudioService::RunLocalCapture() {
    uint32_t request_id;
    uint32_t generation;
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    static_assert(companion_question::kSamples == companion_capture::kSamples);
    bool retain_question;
    std::unique_ptr<companion_question::Pcm> retained;
#endif
    {
        std::lock_guard<std::mutex> lock(local_capture_mutex_);
        if (!local_capture_requested_) {
            xEventGroupClearBits(event_group_, AS_EVENT_LOCAL_CAPTURE_RUNNING);
            return;
        }
        request_id = local_capture_request_id_;
        generation = local_capture_generation_;
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
        retain_question = local_capture_retain_question_;
#endif
    }

    const int64_t started_us = esp_timer_get_time();
    LocalPcmCaptureResult result;
    result.request_id = request_id;
    {
        // Local/calibration segments are erased before metadata publication.
        // Only an explicit question can move this allocation to its session.
        struct CaptureStorage {
            int16_t* data = static_cast<int16_t*>(heap_caps_malloc(
                companion_capture::kBytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
            ~CaptureStorage() {
                if (data != nullptr) {
                    volatile int16_t* wipe = data;
                    for (size_t i = 0; i < companion_capture::kSamples; ++i) {
                        wipe[i] = 0;
                    }
                    heap_caps_free(data);
                }
            }
        } storage;
        LocalPcmCaptureBuffer capture(storage.data, companion_capture::kSamples, companion_capture::kSamples);
#if CONFIG_COMPANION_MICROPHONE_PREP
        struct RawChunk {
            std::unique_ptr<int32_t[]> data{new (std::nothrow) int32_t[320]};
            ~RawChunk() { if (data) { volatile int32_t* wipe = data.get(); for (unsigned i = 0; i < 320; ++i) wipe[i] = 0; } }
        } raw;
        microphone_pcm::Headroom headroom(companion_capture::kPcmShift);
        bool recording_reported = false;
#endif
        LocalPcmCaptureStatus status = LocalPcmCaptureStatus::Success;
        if (!capture.valid()) {
            status = LocalPcmCaptureStatus::AllocationFailed;
#if CONFIG_COMPANION_MICROPHONE_PREP
        } else if (!raw.data) {
            status = LocalPcmCaptureStatus::AllocationFailed;
#endif
        } else if (codec_ == nullptr || codec_->input_sample_rate() != LocalPcmCaptureBuffer::kSampleRate ||
                   codec_->input_channels() != 1) {
            status = LocalPcmCaptureStatus::UnsupportedFormat;
        } else {
            int16_t chunk[320];
            while (!capture.complete()) {
                {
                    std::lock_guard<std::mutex> lock(local_capture_mutex_);
                    if (local_capture_generation_ != generation || local_capture_cancel_requested_) {
                        status = LocalPcmCaptureStatus::Cancelled;
                    }
                }
                if (status != LocalPcmCaptureStatus::Success) {
                    break;
                }
                if (esp_timer_get_time() - started_us >= companion_capture::kWorkerTimeoutMs * 1000LL) {
                    status = LocalPcmCaptureStatus::Timeout;
                    break;
                }
                const size_t requested = std::min<size_t>(320, capture.remaining_input_samples());
                size_t received = 0;
#if CONFIG_COMPANION_MICROPHONE_PREP
                const esp_err_t read_result = codec_->ReadLocalCaptureRaw(raw.data.get(), requested, received, 100);
#else
                const esp_err_t read_result = codec_->ReadLocalCaptureInput(chunk, requested, received, 100);
#endif
                if (read_result == ESP_ERR_NOT_SUPPORTED) {
                    status = LocalPcmCaptureStatus::UnsupportedFormat;
                    break;
                }
                if (read_result == ESP_ERR_NO_MEM) {
                    status = LocalPcmCaptureStatus::AllocationFailed;
                    break;
                }
                if ((read_result != ESP_OK && read_result != ESP_ERR_TIMEOUT) || received > requested) {
                    status = LocalPcmCaptureStatus::ReadError;
                    break;
                }
                if (received > 0) {
#if CONFIG_COMPANION_MICROPHONE_PREP
                    const auto discard = std::min(received, capture.discard_remaining());
                    if (!recording_reported && discard < received) {
                        recording_reported = true;
#if CONFIG_COMPANION_STANDALONE
                        local_capture_recording_id_.store(request_id);
#endif
                        ESP_LOGI("MicrophonePrep", "RECORDING request=%lu duration_ms=%u",
                            static_cast<unsigned long>(request_id), companion_capture::kDurationMs);
                    }
                    for (size_t i = 0; i < received; ++i) {
                        chunk[i] = microphone_pcm::Convert(raw.data[i], companion_capture::kPcmShift);
                        if (i >= discard) headroom.Feed(raw.data[i]);
                    }
#endif
                    capture.Feed(chunk, received);
                } else {
                    // A finite read with no data is retried until the service
                    // watchdog/cancel request; do not terminate the input task.
                    vTaskDelay(pdMS_TO_TICKS(1));
                }
                if (esp_timer_get_time() - started_us >= companion_capture::kWorkerTimeoutMs * 1000LL) {
                    status = LocalPcmCaptureStatus::Timeout;
                    break;
                }
            }
        }
        result = capture.Result(request_id, status, static_cast<uint32_t>((esp_timer_get_time() - started_us) / 1000));
#if CONFIG_COMPANION_MICROPHONE_PREP
        result.microphone = headroom.Result();
#endif
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
        if (result.success && retain_question) {
            retained.reset(new (std::nothrow) companion_question::Pcm(request_id, storage.data));
            if (retained) storage.data = nullptr;
            else { result.success = false; result.status = LocalPcmCaptureStatus::AllocationFailed; }
        }
#endif
    }

    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    if (local_capture_requested_ && local_capture_generation_ == generation) {
        // A cancellation arriving after the final read but before publication
        // still receives a failure acknowledgment, with honest sample count.
        if (local_capture_cancel_requested_) {
            result.success = false;
            result.status = LocalPcmCaptureStatus::Cancelled;
        }
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
        if (!result.success) retained.reset();
        question_audio_ = std::move(retained);
#endif
        xEventGroupClearBits(event_group_, AS_EVENT_LOCAL_CAPTURE_RUNNING);
        local_capture_result_ = result;
#if CONFIG_COMPANION_STANDALONE
        local_capture_recording_id_.store(0);
#endif
        local_capture_result_ready_ = true;
        local_capture_requested_ = false;
        local_capture_cancel_requested_ = false;
    }
}
#endif

#if CONFIG_COMPANION_FOLLOWUP
bool AudioService::BeginQuestionStream(uint32_t request_id) {
    if (!request_id || IsDiagnosticPcmBusy()) return false;
    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    if (IsErrorToneBusy() || IsConnectionCueBusy()) return false;
    if (codec_ == nullptr || local_capture_requested_ || local_capture_result_ready_ || question_audio_ || question_stream_ ||
        (barge_in_ && !barge_in_->stream->finished.load(std::memory_order_acquire)) ||
        codec_->input_sample_rate() != 16000 || codec_->input_channels() != 1 ||
        (xEventGroupGetBits(event_group_) & AS_EVENT_WAKE_WORD_RUNNING)) return false;
    try {
        question_stream_ = std::make_shared<companion_question::QuestionStream>(request_id);
    } catch (const std::bad_alloc&) {
        return false;
    }
    if (!question_stream_->ready()) { question_stream_.reset(); return false; }
#if CONFIG_COMPANION_STANDALONE
    local_capture_recording_id_.store(0);
#endif
    xEventGroupSetBits(event_group_, AS_EVENT_QUESTION_STREAM_RUNNING);
    return true;
}

#if COMPANION_QUESTION_FIXTURE
bool AudioService::BeginQuestionStreamFixture(uint32_t request_id, const int16_t* pcm, size_t samples, bool speech) {
    if (!request_id || IsDiagnosticPcmBusy()) return false;
    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    if (IsErrorToneBusy() || IsConnectionCueBusy()) return false;
    if (local_capture_requested_ || local_capture_result_ready_ || question_audio_ || question_stream_ ||
        (barge_in_ && !barge_in_->stream->finished.load(std::memory_order_acquire)) ||
        (xEventGroupGetBits(event_group_) & AS_EVENT_WAKE_WORD_RUNNING)) return false;
    auto stream = companion_question::QuestionStream::FromFixture(request_id, pcm, samples);
    if (!stream) return false;
    struct Publication {
        AudioService* audio;
        std::shared_ptr<companion_question::QuestionStream> stream;
        size_t samples;
        bool speech;
    };
    auto* publication = new (std::nothrow) Publication{this, stream, samples, speech};
    if (!publication) return false;
    question_stream_ = stream;
    const auto created = xTaskCreate([](void* argument) {
        std::unique_ptr<Publication> context(static_cast<Publication*>(argument));
        auto& state = *context->stream;
        const auto started = esp_timer_get_time();
        const auto deadline = started + static_cast<std::int64_t>(context->samples) * 1000000 / 16000 + 1000000;
        state.recording_started_us.store(started, std::memory_order_release);
#if CONFIG_COMPANION_STANDALONE
        context->audio->local_capture_recording_id_.store(state.request());
#endif
        size_t produced = 0;
        while (produced < context->samples && !state.cancelled.load(std::memory_order_acquire) && esp_timer_get_time() < deadline) {
            const auto count = std::min<size_t>(320, context->samples - produced);
            const auto target = started + static_cast<std::int64_t>(produced + count) * 1000000 / 16000;
            while (esp_timer_get_time() < target && !state.cancelled.load(std::memory_order_acquire)) vTaskDelay(1);
            if (state.cancelled.load(std::memory_order_acquire) || esp_timer_get_time() >= deadline) break;
            produced += count;
            if (context->speech) {
                state.available_samples.store(produced, std::memory_order_release);
                state.speech_started.store(true, std::memory_order_release);
            }
        }
        auto& result = state.result;
        result.captured_samples = produced;
        result.published_samples = context->speech ? produced : 0;
        result.elapsed_ms = static_cast<unsigned>((esp_timer_get_time() - started) / 1000);
        result.success = produced == context->samples;
        result.reason = result.success ? (context->speech ? "fixture_speech" : "quiet_timeout") : "fixture_timeout";
        // These fixtures bypass microphone/VAD deliberately; do not invent
        // speech-frame or endpoint metrics for the synthetic publication.
        std::uint64_t squares = 0;
        for (size_t i = 0; i < produced; ++i) {
            const int sample = state.data()[i];
            const unsigned magnitude = sample < 0 ? -sample : sample;
            result.peak = std::max(result.peak, magnitude);
            if (sample == -32768 || sample == 32767) ++result.clipped;
            squares += static_cast<std::uint64_t>(static_cast<std::int64_t>(sample) * sample);
        }
        result.rms = produced ? static_cast<unsigned>(std::sqrt(static_cast<double>(squares) / produced)) : 0;
        if (context->speech && result.success) state.speech_end_us.store(esp_timer_get_time(), std::memory_order_release);
        {
            std::lock_guard<std::mutex> capture_lock(context->audio->local_capture_mutex_);
            if (state.cancelled.load(std::memory_order_acquire)) { result.success = false; result.reason = "cancelled"; }
#if CONFIG_COMPANION_STANDALONE
            context->audio->local_capture_recording_id_.store(0);
#endif
            ESP_LOGI("QuestionStream", "FIXTURE request=%lu success=%d reason=%s samples=%u published_samples=%u elapsed_ms=%u microphone=0",
                static_cast<unsigned long>(state.request()), result.success, result.reason, result.captured_samples,
                result.published_samples, result.elapsed_ms);
            state.finished.store(true, std::memory_order_release);
        }
        // Destroy the shared ownership before deleting the FreeRTOS task;
        // vTaskDelete does not unwind this C++ stack.
        context.reset();
        vTaskDelete(nullptr);
    }, "question_fixture_stream", 3072, publication, 3, nullptr);
    if (created != pdPASS) {
        question_stream_.reset();
        delete publication;
        return false;
    }
    return true;
}
#endif

std::shared_ptr<companion_question::QuestionStream> AudioService::GetQuestionStream(uint32_t request_id) {
    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    return question_stream_ && question_stream_->request() == request_id ? question_stream_ : nullptr;
}

void AudioService::CancelQuestionStream(uint32_t request_id) {
    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    if (question_stream_ && question_stream_->request() == request_id)
        question_stream_->cancelled.store(true, std::memory_order_release);
    if (barge_in_ && barge_in_->stream->request() == request_id) {
        // Use the same lock as speech acceptance: no later microphone frame
        // can touch a playback owner after its capture has been cancelled.
        barge_in_->playback = nullptr;
        if (!barge_in_->stream->finished.load(std::memory_order_acquire))
            barge_in_->stream->cancelled.store(true, std::memory_order_release);
    }
}

bool AudioService::ReleaseQuestionStream(uint32_t request_id) {
    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    if (question_stream_ && question_stream_->request() == request_id) {
        if (!question_stream_->finished.load(std::memory_order_acquire)) {
            question_stream_->cancelled.store(true, std::memory_order_release);
            return false;
        }
        question_stream_.reset();
    }
    if (barge_in_ && barge_in_->stream->request() == request_id) {
        barge_in_->playback = nullptr;
        if (!barge_in_->stream->finished.load(std::memory_order_acquire)) {
            barge_in_->stream->cancelled.store(true, std::memory_order_release);
            return false;
        }
        // The producer publishes finished only after closing DMA capture and
        // releasing DSP storage. Drop the service's last retention now; the
        // stream securely erases PCM when its remaining network owner exits.
        barge_in_.reset();
    }
    return true;
}

std::shared_ptr<companion_question::QuestionStream> AudioService::BeginBargeIn(uint32_t request_id, AudioPcmStream& playback) {
    // Flush the local wait phrase before arming DMA-reference capture. Flushing
    // after BeginDuplexCapture would mute that listener's reference history.
    if (!StopConnectionCueForReply()) return nullptr;
    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    if (IsErrorToneBusy()) return nullptr;
    if (!request_id || !codec_ || codec_->input_sample_rate() != 16000 || codec_->output_sample_rate() != 24000 ||
        local_capture_requested_ || local_capture_result_ready_ || question_audio_ ||
        (question_stream_ && !question_stream_->finished.load(std::memory_order_acquire)) ||
        (barge_in_ && !barge_in_->stream->finished.load(std::memory_order_acquire)) ||
        (xEventGroupGetBits(event_group_) & AS_EVENT_WAKE_WORD_RUNNING)) {
        ESP_LOGW("BargeIn", "DISABLED reason=capture_busy_or_format");
        return nullptr;
    }
    std::shared_ptr<BargeInCapture> capture;
    try {
        capture = std::make_shared<BargeInCapture>();
        capture->stream = std::make_shared<companion_question::QuestionStream>(request_id);
    } catch (const std::bad_alloc&) {
        ESP_LOGW("BargeIn", "DISABLED reason=allocation_failed");
        return nullptr;
    }
    if (!capture->stream->ready() || !capture->Initialize() || !codec_->BeginDuplexCapture()) {
        ESP_LOGW("BargeIn", "DISABLED reason=aec_or_reference_allocation_failed internal_free=%u",
            static_cast<unsigned>(heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)));
        return nullptr;
    }
    capture->playback = &playback;
    barge_in_ = capture;
    xEventGroupSetBits(event_group_, AS_EVENT_BARGE_IN_RUNNING);
    ESP_LOGI("BargeIn", "ARM request=%lu aec=voip_low_cost frame_samples=%u reference=dma trigger_ms=200 pre_roll_ms=320",
        static_cast<unsigned long>(request_id), capture->frame_samples);
    return capture->stream;
}

void AudioService::EndBargeIn(uint32_t request_id, bool keep_capture) {
    std::lock_guard<std::mutex> lock(local_capture_mutex_);
    if (!barge_in_ || barge_in_->stream->request() != request_id) return;
    auto& capture = *barge_in_;
    // Acceptance and pointer access are serialized here, closing the race
    // between normal playback completion and the final microphone decision.
    capture.playback = nullptr;
    if (capture.stream->finished.load(std::memory_order_acquire)) return;
    if (!keep_capture || !capture.stream->speech_started.load(std::memory_order_acquire))
        capture.stream->cancelled.store(true, std::memory_order_release);
}

void AudioService::RunBargeIn() {
    std::shared_ptr<BargeInCapture> capture;
    {
        std::lock_guard<std::mutex> lock(local_capture_mutex_);
        capture = barge_in_;
    }
    if (!capture) { xEventGroupClearBits(event_group_, AS_EVENT_BARGE_IN_RUNNING); return; }
    auto& stream = *capture->stream;
    auto& result = stream.result;
    companion_barge::Gate gate;
    companion_audio::QuestionPublisher publisher(stream.pcm_, companion_question::QuestionStream::kCapacitySamples,
        stream.PreRoll(), companion_question::QuestionStream::kPreRollSamples);
    const auto started = esp_timer_get_time();
    const auto deadline = started + 42000000;
    uint64_t raw_squares = 0, ref_squares = 0, clean_squares = 0;
    unsigned raw_samples = 0, aec_used = 0, vad_used = 0;
    int64_t last_speech = 0;
    result.reason = "monitoring";
    stream.recording_started_us.store(started, std::memory_order_release);
    bool healthy = true;
    while (healthy && !gate.finished()) {
        if (stream.cancelled.load(std::memory_order_acquire)) { result.reason = "cancelled"; break; }
        if (esp_timer_get_time() >= deadline) { result.reason = "capture_timeout"; break; }
        size_t received = 0;
        const auto error = codec_->ReadDuplexCapture(capture->mic, capture->reference, 240, received, 100);
        if (error == ESP_ERR_TIMEOUT && !received) continue;
        if (error != ESP_OK || received != 240) { result.reason = "reference_discontinuity"; break; }
        raw_samples += received;
        for (unsigned i = 0; i < received && healthy && !gate.finished(); ++i) {
            const int64_t raw = capture->mic[i], reference = capture->reference[i];
            raw_squares += raw * raw; ref_squares += reference * reference;
            capture->aligned[aec_used] = capture->mic[i];
            capture->aligned[capture->frame_samples + aec_used] = capture->reference[i];
            if (++aec_used != capture->frame_samples) continue;
            aec_used = 0;
            auto* cleaned = capture->aligned + capture->frame_samples * 2;
            aec_process(capture->aec, capture->aligned, capture->aligned + capture->frame_samples, cleaned);
            for (unsigned sample = 0; sample < capture->frame_samples && healthy && !gate.finished(); ++sample) {
                capture->vad_frame[vad_used++] = cleaned[sample];
                if (vad_used != companion_barge::kFrameSamples) continue;
                vad_used = 0;
                // A cue can be truncated just before this fresh AEC listener
                // starts. Keep its room decay out of both VAD and pre-roll.
                // AEC itself continues; no playback or capture budget is delayed.
                const bool cue_echo = companion_connection_cue::SuppressResidualEcho(esp_timer_get_time(),
                    connection_cue_quiet_until_us_.load(std::memory_order_acquire), gate.accepted());
                if (cue_echo) std::fill(capture->vad_frame, capture->vad_frame + companion_barge::kFrameSamples, 0);
                const bool speech = !cue_echo && vad_process(capture->vad, capture->vad_frame, 16000, 20) == VAD_SPEECH;
                if (speech) last_speech = esp_timer_get_time();
                const auto decision = gate.Feed(speech);
                result.captured_samples += 320;
                for (const int value : capture->vad_frame) {
                    const unsigned magnitude = value < 0 ? -value : value;
                    result.peak = std::max(result.peak, magnitude);
                    if (value == -32768 || value == 32767) ++result.clipped;
                    clean_squares += static_cast<uint64_t>(static_cast<int64_t>(value) * value);
                }
                if (decision == companion_barge::Decision::SpeechStarted) {
                    std::lock_guard<std::mutex> lock(local_capture_mutex_);
                    if (!capture->playback || stream.cancelled.load(std::memory_order_acquire)) {
                        result.reason = "cancelled"; healthy = false; break;
                    }
                    if (!publisher.Feed(capture->vad_frame, 320, true)) { result.reason = "capture_limit"; healthy = false; break; }
                    stream.available_samples.store(publisher.published(), std::memory_order_release);
                    stream.speech_started.store(true, std::memory_order_release);
                    capture->playback->interrupted.store(true, std::memory_order_release);
                    audio_queue_cv_.notify_all();
                    ESP_LOGI("BargeIn", "SPEECH request=%lu pre_roll_samples=%u mono_us=%s",
                        static_cast<unsigned long>(stream.request()), static_cast<unsigned>(publisher.published()),
                        companion_log::Decimal(esp_timer_get_time()).data());
                } else {
                    if (!publisher.Feed(capture->vad_frame, 320, gate.accepted())) { result.reason = "capture_limit"; healthy = false; break; }
                    if (publisher.published()) stream.available_samples.store(publisher.published(), std::memory_order_release);
                }
                if (gate.finished()) {
                    result.success = true;
                    result.reason = decision == companion_barge::Decision::Timeout ? "monitor_timeout" :
                        decision == companion_barge::Decision::Limit ? "utterance_limit" : "speech_end";
                    if (gate.accepted()) stream.speech_end_us.store(last_speech, std::memory_order_release);
                }
            }
        }
    }
    codec_->EndDuplexCapture();
    publisher.Seal();
    std::fill(stream.PreRoll(), stream.PreRoll() + companion_question::QuestionStream::kPreRollSamples, 0);
    capture->ReleaseDsp();
    result.published_samples = publisher.published();
    result.elapsed_ms = (esp_timer_get_time() - started) / 1000;
    result.frames = gate.frames(); result.speech_frames = gate.speech_frames(); result.longest = gate.run();
    result.endpoint = static_cast<unsigned>(gate.decision());
    result.rms = result.captured_samples ? static_cast<unsigned>(std::sqrt(static_cast<double>(clean_squares) / result.captured_samples)) : 0;
    const unsigned raw_rms = raw_samples ? static_cast<unsigned>(std::sqrt(static_cast<double>(raw_squares) / raw_samples)) : 0;
    const unsigned ref_rms = raw_samples ? static_cast<unsigned>(std::sqrt(static_cast<double>(ref_squares) / raw_samples)) : 0;
    {
        std::lock_guard<std::mutex> lock(local_capture_mutex_);
        capture->playback = nullptr;
        if (stream.cancelled.load(std::memory_order_acquire) && (result.success || !std::strcmp(result.reason, "monitoring"))) {
            result.success = false; result.reason = "cancelled";
        }
        ESP_LOGI("BargeIn", "CAPTURE request=%lu success=%d reason=%s accepted=%d samples=%u elapsed_ms=%u raw_rms=%u ref_rms=%u clean_rms=%u peak=%u clipped=%u",
            static_cast<unsigned long>(stream.request()), result.success, result.reason, stream.speech_started.load(),
            result.published_samples, result.elapsed_ms, raw_rms, ref_rms, result.rms, result.peak, result.clipped);
        xEventGroupClearBits(event_group_, AS_EVENT_BARGE_IN_RUNNING);
        stream.finished.store(true, std::memory_order_release);
    }
}

void AudioService::RunQuestionStream() {
    static_assert(companion_question::QuestionStream::kCapacitySamples == companion_endpoint::kMaximumSamples);
    static_assert(companion_question::QuestionStream::kPreRollSamples == companion_endpoint::kPreRollFrames * companion_endpoint::kFrameSamples);
    std::shared_ptr<companion_question::QuestionStream> stream;
    {
        std::lock_guard<std::mutex> lock(local_capture_mutex_);
        stream = question_stream_;
    }
    if (!stream) { xEventGroupClearBits(event_group_, AS_EVENT_QUESTION_STREAM_RUNNING); return; }
    using companion_endpoint::Decision;
    companion_endpoint::Policy endpoint;
    const auto started = esp_timer_get_time();
    const auto deadline = started + static_cast<std::int64_t>(companion_endpoint::kCaptureDeadlineMs) * 1000;
    std::int64_t last_speech_us = 0;
    struct Vad {
        vad_handle_t handle = vad_create(VAD_MODE_3);
        ~Vad() { if (handle) vad_destroy(handle); }
    } vad;
    struct Raw {
        std::unique_ptr<int32_t[]> data{new (std::nothrow) int32_t[320]};
        ~Raw() { if (data) { volatile int32_t* wipe = data.get(); for (unsigned i = 0; i < 320; ++i) wipe[i] = 0; } }
    } raw;
    int16_t frame[320]{};
    std::size_t frame_used = 0, published = 0;
    companion_audio::QuestionPublisher publisher(stream->pcm_, companion_question::QuestionStream::kCapacitySamples,
        stream->PreRoll(), companion_question::QuestionStream::kPreRollSamples);
    unsigned warmup = LocalPcmCaptureBuffer::kDiscardSamples;
    std::uint64_t squares = 0;
    auto& result = stream->result;
    result.reason = "capturing";
    if (!vad.handle) result.reason = "vad_allocation_failed";
    else if (!raw.data) result.reason = "allocation_failed";
    else if (!codec_ || codec_->input_sample_rate() != 16000 || codec_->input_channels() != 1) result.reason = "unsupported_format";
    else {
        while (!endpoint.finished()) {
            if (stream->cancelled.load(std::memory_order_acquire)) { result.reason = "cancelled"; break; }
            if (esp_timer_get_time() >= deadline) { result.reason = "capture_timeout"; break; }
            const std::size_t requested = warmup ? std::min<unsigned>(320, warmup) : 320 - frame_used;
            std::size_t received = 0;
            const auto error = codec_->ReadLocalCaptureRaw(raw.data.get(), requested, received, 100);
            if ((error != ESP_OK && error != ESP_ERR_TIMEOUT) || received > requested) { result.reason = "read_error"; break; }
            if (!received) { vTaskDelay(1); continue; }
            if (warmup) { warmup -= received; continue; }
            if (!stream->recording_started_us.load(std::memory_order_relaxed)) {
                stream->recording_started_us.store(esp_timer_get_time(), std::memory_order_release);
#if CONFIG_COMPANION_STANDALONE
                local_capture_recording_id_.store(stream->request());
#endif
                ESP_LOGI("QuestionStream", "RECORDING request=%lu max_ms=%u quiet_ms=%u silence_ms=%u",
                    static_cast<unsigned long>(stream->request()), companion_endpoint::kMaximumDurationMs,
                    companion_endpoint::kQuietMs, companion_endpoint::kSilenceMs);
            }
            for (std::size_t i = 0; i < received; ++i) frame[frame_used++] = microphone_pcm::Convert(raw.data[i], companion_capture::kPcmShift);
            if (frame_used != 320) continue;
            frame_used = 0;
            const bool previously_started = publisher.speech_started();
            const bool speech = vad_process(vad.handle, frame, 16000, 20) == VAD_SPEECH;
            if (speech) last_speech_us = esp_timer_get_time();
            const auto decision = endpoint.Feed(speech);
            result.captured_samples += 320;
            for (const int sample : frame) {
                const unsigned magnitude = sample < 0 ? -sample : sample;
                result.peak = std::max(result.peak, magnitude);
                if (sample == -32768 || sample == 32767) ++result.clipped;
                squares += static_cast<std::uint64_t>(static_cast<std::int64_t>(sample) * sample);
            }
            if (!publisher.Feed(frame, 320, endpoint.speech_started())) { result.reason = "capture_limit"; break; }
            published = publisher.published();
            if (published) {
                stream->available_samples.store(published, std::memory_order_release);
                if (!previously_started) {
                    stream->speech_started.store(true, std::memory_order_release);
                    ESP_LOGI("QuestionStream", "SPEECH request=%lu pre_roll_samples=%u mono_us=%s",
                        static_cast<unsigned long>(stream->request()), static_cast<unsigned>(published), companion_log::Decimal(esp_timer_get_time()).data());
                }
            }
            if (endpoint.finished()) {
                result.success = true;
                result.reason = decision == Decision::Quiet ? "quiet_timeout" : decision == Decision::Limit ? "utterance_limit" : "speech_end";
                if (endpoint.speech_started()) stream->speech_end_us.store(last_speech_us, std::memory_order_release);
            }
        }
    }
    result.published_samples = published;
    result.elapsed_ms = static_cast<unsigned>((esp_timer_get_time() - started) / 1000);
    result.frames = endpoint.frames(); result.speech_frames = endpoint.speech_frames(); result.longest = endpoint.longest();
    result.endpoint = static_cast<unsigned>(endpoint.decision());
    result.rms = result.captured_samples ? static_cast<unsigned>(std::sqrt(static_cast<double>(squares) / result.captured_samples)) : 0;
    publisher.Seal();
    std::fill(frame, frame + 320, 0);
    std::fill(stream->PreRoll(), stream->PreRoll() + companion_question::QuestionStream::kPreRollSamples, 0);
    {
        std::lock_guard<std::mutex> lock(local_capture_mutex_);
        // Cancellation through the service API is serialized with terminal
        // publication, including one arriving after the final I2S read.
        if (stream->cancelled.load(std::memory_order_acquire)) { result.success = false; result.reason = "cancelled"; }
        ESP_LOGI("QuestionStream", "CAPTURE request=%lu success=%d reason=%s captured_samples=%u published_samples=%u frames=%u speech_frames=%u longest=%u elapsed_ms=%u rms=%u peak=%u clipped=%u",
            static_cast<unsigned long>(stream->request()), result.success, result.reason, result.captured_samples, result.published_samples,
            result.frames, result.speech_frames, result.longest, result.elapsed_ms, result.rms, result.peak, result.clipped);
        xEventGroupClearBits(event_group_, AS_EVENT_QUESTION_STREAM_RUNNING);
#if CONFIG_COMPANION_STANDALONE
        local_capture_recording_id_.store(0);
#endif
        stream->finished.store(true, std::memory_order_release);
    }
}
#endif

void AudioService::AudioOutputTask() {
    while (true) {
        std::unique_lock<std::mutex> lock(audio_queue_mutex_);
        audio_queue_cv_.wait(lock, [this]() { return !audio_playback_queue_.empty(); });
        auto task = std::move(audio_playback_queue_.front());
        audio_playback_queue_.pop_front();
        output_in_progress_ = true;
        bool connection_cue_wrote_audio = false;
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
        const bool diagnostic_can_write = !diagnostic_error_ && !diagnostic_stop_;
#endif
        audio_queue_cv_.notify_all();
        lock.unlock();
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
        if (task->connection_cue_pcm) {
            bool healthy = true;
            size_t played = 0;
            const auto deadline = esp_timer_get_time() +
                static_cast<int64_t>(task->connection_cue_samples) * 1000000 / 24000 + 750000;
            const int16_t silence[companion_connection_cue::kWriteSamples]{};
            for (size_t offset = 0; healthy && offset < task->connection_cue_samples + companion_connection_cue::kTailSamples;) {
                if (connection_cue_cancelled_.load(std::memory_order_acquire)) break;
                const bool tail = offset >= task->connection_cue_samples;
                const auto count = std::min<size_t>(companion_connection_cue::kWriteSamples,
                    (tail ? task->connection_cue_samples + companion_connection_cue::kTailSamples : task->connection_cue_samples) - offset);
                size_t written = 0;
                healthy = esp_timer_get_time() < deadline && codec_->WriteDiagnosticPcm(
                    tail ? silence : task->connection_cue_pcm + offset, count, written, 100) == ESP_OK && written == count;
                if (!tail) played += written;
                offset += count;
            }
            const bool cancelled = connection_cue_cancelled_.load(std::memory_order_acquire);
            connection_cue_wrote_audio = played > 0;
            if ((!healthy || cancelled) && codec_->FlushPlayback() != ESP_OK) healthy = false;
            ESP_LOGI(TAG, "CONNECTION_CUE finished=1 cancelled=%d ok=%d played_samples=%u", cancelled, healthy,
                static_cast<unsigned>(played));
        } else if (task->error_tone) {
            // The output owner also owns feedback. Short bounded writes keep
            // a failed audio peripheral from stranding the feedback gate.
            bool healthy = true;
            const auto deadline = esp_timer_get_time() + 1000000;
            for (size_t offset = 0; healthy && offset < task->pcm.size(); offset += 480) {
                size_t written = 0;
                const auto count = std::min<size_t>(480, task->pcm.size() - offset);
                healthy = esp_timer_get_time() < deadline &&
                    codec_->WriteDiagnosticPcm(task->pcm.data() + offset, count, written, 100) == ESP_OK &&
                    written == count;
            }
            if (!healthy) {
                codec_->FlushPlayback();
                ESP_LOGW(TAG, "Feedback tone output failed; discarded");
            }
        } else if (task->diagnostic_pcm) {
            size_t written = 0;
            const auto error = diagnostic_can_write
                ? codec_->WriteDiagnosticPcm(task->pcm.data(), task->pcm.size(), written, 250) : ESP_FAIL;
            std::fill(task->pcm.begin(), task->pcm.end(), 0);
            lock.lock();
            if (!task->diagnostic_silence) diagnostic_written_ += written;
            if (diagnostic_can_write && (error != ESP_OK || written != task->pcm.size())) diagnostic_error_ = true;
            lock.unlock();
        } else
#endif
        { codec_->OutputData(task->pcm); }
        lock.lock();
        output_in_progress_ = false;
        if (task->connection_cue_pcm) {
            if (connection_cue_wrote_audio) connection_cue_quiet_until_us_.store(
                esp_timer_get_time() + companion_connection_cue::kWakeQuietUs, std::memory_order_release);
            connection_cue_active_.store(false, std::memory_order_release);
        }
        if (task->error_tone) {
            error_tone_quiet_until_us_.store(esp_timer_get_time() + companion_feedback::kWakeQuietUs,
                std::memory_order_release);
            error_tone_active_.store(false, std::memory_order_release);
        }
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
        if (diagnostic_abandoned_ && audio_playback_queue_.empty()) {
            diagnostic_playback_ = false; diagnostic_abandoned_ = false;
        }
#endif
        audio_queue_cv_.notify_all();
    }
}

void AudioService::CueDecoderTask() {
    while (true) {
        std::unique_lock<std::mutex> lock(audio_queue_mutex_);
        audio_queue_cv_.wait(lock, [this]() {
            return (!audio_decode_queue_.empty() && audio_playback_queue_.size() < MAX_PLAYBACK_TASKS_IN_QUEUE);
        });

        /* Decode the audio from decode queue */
        if (!audio_decode_queue_.empty() && audio_playback_queue_.size() < MAX_PLAYBACK_TASKS_IN_QUEUE) {
            decode_in_progress_ = true;
            auto packet = std::move(audio_decode_queue_.front());
            audio_decode_queue_.pop_front();
            audio_queue_cv_.notify_all();
            lock.unlock();

            auto task = std::make_unique<AudioTask>();

            SetDecodeSampleRate(packet->sample_rate);
            if (opus_decoder_ != nullptr) {
                task->pcm.resize(decoder_frame_size_);
                esp_audio_dec_in_raw_t raw = {
                    .buffer = (uint8_t *)(packet->payload.data()),
                    .len = (uint32_t)(packet->payload.size()),
                    .consumed = 0,
                    .frame_recover = ESP_AUDIO_DEC_RECOVERY_NONE,
                };
                esp_audio_dec_out_frame_t out_frame = {
                    .buffer = (uint8_t *)(task->pcm.data()),
                    .len = (uint32_t)(task->pcm.size() * sizeof(int16_t)),
                    .decoded_size = 0,
                };
                esp_audio_dec_info_t dec_info = {};
                std::unique_lock<std::mutex> decoder_lock(decoder_mutex_);
                auto ret = esp_opus_dec_decode(opus_decoder_, &raw, &out_frame, &dec_info);
                decoder_lock.unlock();
                if (ret == ESP_AUDIO_ERR_OK) {
                    task->pcm.resize(out_frame.decoded_size / sizeof(int16_t));
                    if (decoder_sample_rate_ != codec_->output_sample_rate() && output_resampler_ != nullptr) {
                        uint32_t target_size = 0;
                        esp_ae_rate_cvt_get_max_out_sample_num(output_resampler_, task->pcm.size(), &target_size);
                        std::vector<int16_t> resampled(target_size);
                        uint32_t actual_output = target_size;
                        esp_ae_rate_cvt_process(output_resampler_, (esp_ae_sample_t)task->pcm.data(), task->pcm.size(),
                                                (esp_ae_sample_t)resampled.data(), &actual_output);
                        resampled.resize(actual_output);
                        task->pcm = std::move(resampled);
                    }
                    lock.lock();
                    audio_playback_queue_.push_back(std::move(task));
                    audio_queue_cv_.notify_all();
                } else {
                    ESP_LOGE(TAG, "Failed to decode audio after resize, error code: %d", ret);
                    lock.lock();
                }
            } else {
                ESP_LOGE(TAG, "Audio decoder is not configured");
                lock.lock();
            }
            decode_in_progress_ = false;
            audio_queue_cv_.notify_all();
        }
    }

}

void AudioService::SetDecodeSampleRate(int sample_rate) {
    if (decoder_sample_rate_ == sample_rate) {
        return;
    }
    std::unique_lock<std::mutex> decoder_lock(decoder_mutex_);
    if (opus_decoder_ != nullptr) {
        esp_opus_dec_close(opus_decoder_);
        opus_decoder_ = nullptr;
    }
    decoder_lock.unlock();
    esp_opus_dec_cfg_t opus_dec_cfg = OPUS_DEC_CFG(sample_rate);
    auto ret = esp_opus_dec_open(&opus_dec_cfg, sizeof(esp_opus_dec_cfg_t), &opus_decoder_);
    if (opus_decoder_ == nullptr) {
        ESP_LOGE(TAG, "Failed to create audio decoder, error code: %d", ret);
        return;
    }
    decoder_sample_rate_ = sample_rate;
    decoder_frame_size_ = decoder_sample_rate_ / 1000 * 60;

    if (decoder_sample_rate_ != codec_->output_sample_rate()) {
        ESP_LOGI(TAG, "Resampling audio from %d to %d", decoder_sample_rate_, codec_->output_sample_rate());
        if (output_resampler_ != nullptr) {
            esp_ae_rate_cvt_close(output_resampler_);
            output_resampler_ = nullptr;
        }
        esp_ae_rate_cvt_cfg_t output_resampler_cfg = RATE_CVT_CFG(
            decoder_sample_rate_, codec_->output_sample_rate(), ESP_AUDIO_MONO);
        auto resampler_ret = esp_ae_rate_cvt_open(&output_resampler_cfg, &output_resampler_);
        if (output_resampler_ == nullptr) {
            ESP_LOGE(TAG, "Failed to create output resampler, error code: %d", resampler_ret);
        }
    }
}

bool AudioService::PushPacketToDecodeQueue(std::unique_ptr<AudioCuePacket> packet) {
    std::unique_lock<std::mutex> lock(audio_queue_mutex_);
    if (IsErrorToneBusy() || IsConnectionCueBusy()) return false;
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
    if (diagnostic_playback_) return false;
#endif
    audio_queue_cv_.wait(lock, [this]() {
        return audio_decode_queue_.size() < MAX_DECODE_PACKETS_IN_QUEUE;
    });
    // A feedback task may have acquired the now-empty output while this
    // producer was asleep waiting for decode capacity.
    if (IsErrorToneBusy() || IsConnectionCueBusy()) return false;
    audio_decode_queue_.push_back(std::move(packet));
    audio_queue_cv_.notify_all();
    return true;
}

void AudioService::EnableWakeWordDetection(bool enable) {
    if (!wake_word_) {
        return;
    }

    ESP_LOGD(TAG, "%s wake word detection", enable ? "Enabling" : "Disabling");
    if (enable) {
        if (!wake_word_initialized_) {
            if (!wake_word_->Initialize(models_list_)) {
                ESP_LOGE(TAG, "Failed to initialize wake word");
                return;
            }
            wake_word_initialized_ = true;
        }
        wake_word_->Start();
        xEventGroupSetBits(event_group_, AS_EVENT_WAKE_WORD_RUNNING);
    } else {
        wake_word_->Stop();
        xEventGroupClearBits(event_group_, AS_EVENT_WAKE_WORD_RUNNING);
    }
}

void AudioService::SetCallbacks(AudioServiceCallbacks& callbacks) {
    callbacks_ = callbacks;
}

void AudioService::PlaySound(const std::string_view& ogg) {
    const uint8_t* buf = reinterpret_cast<const uint8_t*>(ogg.data());
    size_t size = ogg.size();
    size_t offset = 0;

    auto find_page = [&](size_t start)->size_t {
        for (size_t i = start; i + 4 <= size; ++i) {
            if (buf[i] == 'O' && buf[i+1] == 'g' && buf[i+2] == 'g' && buf[i+3] == 'S') return i;
        }
        return static_cast<size_t>(-1);
    };

    bool seen_head = false;
    bool seen_tags = false;
    int sample_rate = 16000; // 默认值

    while (true) {
        size_t pos = find_page(offset);
        if (pos == static_cast<size_t>(-1)) break;
        offset = pos;
        if (offset + 27 > size) break;

        const uint8_t* page = buf + offset;
        uint8_t page_segments = page[26];
        size_t seg_table_off = offset + 27;
        if (seg_table_off + page_segments > size) break;

        size_t body_size = 0;
        for (size_t i = 0; i < page_segments; ++i) body_size += page[27 + i];

        size_t body_off = seg_table_off + page_segments;
        if (body_off + body_size > size) break;

        // Parse packets using lacing
        size_t cur = body_off;
        size_t seg_idx = 0;
        while (seg_idx < page_segments) {
            size_t pkt_len = 0;
            size_t pkt_start = cur;
            bool continued = false;
            do {
                uint8_t l = page[27 + seg_idx++];
                pkt_len += l;
                cur += l;
                continued = (l == 255);
            } while (continued && seg_idx < page_segments);

            if (pkt_len == 0) continue;
            const uint8_t* pkt_ptr = buf + pkt_start;

            if (!seen_head) {
                // 解析OpusHead包
                if (pkt_len >= 19 && std::memcmp(pkt_ptr, "OpusHead", 8) == 0) {
                    seen_head = true;
                    // OpusHead结构：[0-7] "OpusHead", [8] version, [9] channel_count, [10-11] pre_skip
                    // [12-15] input_sample_rate, [16-17] output_gain, [18] mapping_family
                    if (pkt_len >= 12) {
                        uint8_t version = pkt_ptr[8];
                        uint8_t channel_count = pkt_ptr[9];
                        if (pkt_len >= 16) {
                            // 读取输入采样率 (little-endian)
                            sample_rate = pkt_ptr[12] | (pkt_ptr[13] << 8) |
                                        (pkt_ptr[14] << 16) | (pkt_ptr[15] << 24);
                            ESP_LOGI(TAG, "OpusHead: version=%d, channels=%d, sample_rate=%d",
                                   version, channel_count, sample_rate);
                        }
                    }
                }
                continue;
            }
            if (!seen_tags) {
                // Expect OpusTags in second packet
                if (pkt_len >= 8 && std::memcmp(pkt_ptr, "OpusTags", 8) == 0) {
                    seen_tags = true;
                }
                continue;
            }

            // Audio packet (Opus)
            auto packet = std::make_unique<AudioCuePacket>();
            packet->sample_rate = sample_rate;
            packet->payload.resize(pkt_len);
            std::memcpy(packet->payload.data(), pkt_ptr, pkt_len);
            PushPacketToDecodeQueue(std::move(packet));
        }

        offset = body_off + body_size;
    }
}

bool AudioService::IsErrorToneBusy() const {
    return error_tone_active_.load(std::memory_order_acquire) ||
        esp_timer_get_time() < error_tone_quiet_until_us_.load(std::memory_order_acquire);
}

bool AudioService::IsConnectionCueBusy() const {
    return connection_cue_active_.load(std::memory_order_acquire) ||
        esp_timer_get_time() < connection_cue_quiet_until_us_.load(std::memory_order_acquire);
}

void AudioService::PrepareConnectionCue(uint32_t capture_id) {
    std::lock_guard<std::mutex> lock(audio_queue_mutex_);
    connection_cue_request_ = capture_id;
}

void AudioService::CancelConnectionCue() {
    std::lock_guard<std::mutex> lock(audio_queue_mutex_);
    connection_cue_request_ = 0;
    connection_cue_cancelled_.store(true, std::memory_order_release);
    audio_queue_cv_.notify_all();
}

bool AudioService::StopConnectionCueForReply() {
    std::unique_lock<std::mutex> lock(audio_queue_mutex_);
    connection_cue_request_ = 0;
    connection_cue_cancelled_.store(true, std::memory_order_release);
    audio_queue_cv_.notify_all();
    // Owner writes are bounded to100ms, with20ms normal cancellation granularity.
    // Real speech never waits for the entire cached utterance to finish.
    return audio_queue_cv_.wait_for(lock, std::chrono::milliseconds(250), [this]() {
        return !connection_cue_active_.load(std::memory_order_acquire);
    });
}

bool AudioService::TryPlayConnectionCue(uint32_t capture_id, const int16_t* pcm, size_t samples, bool require_capture) {
#if CONFIG_COMPANION_FOLLOWUP
    if (!capture_id || !pcm || !samples || samples > companion_connection_cue::kMaxSamples || !codec_ ||
        codec_->output_sample_rate() != 24000 || codec_->output_channels() != 1) return false;
    std::unique_lock<std::mutex> capture_lock(local_capture_mutex_, std::try_to_lock);
    if (!capture_lock.owns_lock() || local_capture_requested_ || local_capture_result_ready_ || question_audio_ || barge_in_ ||
        (xEventGroupGetBits(event_group_) & AS_EVENT_WAKE_WORD_RUNNING)) return false;
    if (require_capture) {
        if (!question_stream_ || question_stream_->request() != capture_id ||
            !question_stream_->finished.load(std::memory_order_acquire) || !question_stream_->result.success ||
            !question_stream_->speech_started.load(std::memory_order_acquire) ||
            question_stream_->cancelled.load(std::memory_order_acquire)) return false;
    } else if (question_stream_) return false; // Explicit no-microphone fixed greeting only.
    std::unique_lock<std::mutex> lock(audio_queue_mutex_, std::try_to_lock);
    if (!lock.owns_lock() || connection_cue_request_ != capture_id || IsErrorToneBusy() || IsConnectionCueBusy() ||
        diagnostic_playback_ || output_in_progress_ || decode_in_progress_ ||
        !audio_decode_queue_.empty() || !audio_playback_queue_.empty()) return false;
    try {
        auto task = std::make_unique<AudioTask>();
        task->connection_cue_pcm = pcm;
        task->connection_cue_samples = samples;
        audio_playback_queue_.push_back(std::move(task));
    } catch (const std::bad_alloc&) { return false; }
    connection_cue_request_ = 0;
    connection_cue_cancelled_.store(false, std::memory_order_release);
    connection_cue_active_.store(true, std::memory_order_release);
    audio_queue_cv_.notify_all();
    return true;
#else
    (void)capture_id; (void)pcm; (void)samples; (void)require_capture;
    return false;
#endif
}

bool AudioService::TryPlayErrorTone(companion_feedback::ErrorTone tone) {
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
    const auto samples = companion_feedback::ToneSamples(tone);
    if (!samples || !codec_ || codec_->output_sample_rate() != static_cast<int>(companion_feedback::kToneSampleRate) ||
        codec_->output_channels() != 1) return false;
#if CONFIG_COMPANION_HARDWARE_DIAGNOSTICS
    // Lock order is capture then output. Try-lock means even a concurrent
    // capture teardown cannot hold up the UI merely to produce a beep.
    std::unique_lock<std::mutex> capture_lock(local_capture_mutex_, std::try_to_lock);
    if (!capture_lock.owns_lock() || local_capture_requested_ || local_capture_result_ready_) return false;
#if CONFIG_COMPANION_GEMINI_QUESTION_PROBE
    if (question_audio_) return false;
#endif
#if CONFIG_COMPANION_FOLLOWUP
    if (question_stream_ || barge_in_) return false;
#endif
#endif
    std::unique_lock<std::mutex> lock(audio_queue_mutex_, std::try_to_lock);
    if (!lock.owns_lock() || IsErrorToneBusy() || IsConnectionCueBusy() || esp_timer_get_time() < next_error_tone_us_ ||
        diagnostic_playback_ || output_in_progress_ || decode_in_progress_ ||
        !audio_decode_queue_.empty() || !audio_playback_queue_.empty()) return false;
    try {
        auto task = std::make_unique<AudioTask>();
        task->pcm.resize(samples);
        if (!companion_feedback::FillTone(tone, task->pcm.data(), task->pcm.size())) return false;
        task->error_tone = true;
        audio_playback_queue_.push_back(std::move(task));
    } catch (const std::bad_alloc&) {
        return false;
    }
    error_tone_active_.store(true, std::memory_order_release);
    next_error_tone_us_ = esp_timer_get_time() + companion_feedback::kToneCooldownUs;
    audio_queue_cv_.notify_all();
    return true;
#else
    (void)tone;
    return false;
#endif
}

bool AudioService::IsIdle() {
    if (IsErrorToneBusy() || IsConnectionCueBusy()) return false;
#if CONFIG_COMPANION_HARDWARE_DIAGNOSTICS
    {
        std::lock_guard<std::mutex> capture_lock(local_capture_mutex_);
        if (local_capture_requested_) {
            return false;
        }
#if CONFIG_COMPANION_FOLLOWUP
        if (question_stream_ && !question_stream_->finished.load(std::memory_order_acquire)) return false;
        if (barge_in_ && !barge_in_->stream->finished.load(std::memory_order_acquire)) return false;
#endif
    }
#endif
    std::lock_guard<std::mutex> lock(audio_queue_mutex_);
#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
    if (diagnostic_playback_ || output_in_progress_ || decode_in_progress_) return false;
#endif
    return !output_in_progress_ && !decode_in_progress_ && audio_decode_queue_.empty() && audio_playback_queue_.empty();
}

#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
bool AudioService::IsDiagnosticPcmBusy() {
    std::lock_guard<std::mutex> lock(audio_queue_mutex_);
    return diagnostic_playback_ || connection_cue_active_.load(std::memory_order_acquire);
}

bool AudioService::PlayDiagnosticPcm(const int16_t* pcm, size_t samples, uint32_t& played) {
    played = 0;
    if (!pcm || !samples || samples > 24000 * 20 || codec_->output_sample_rate() != 24000 || codec_->output_channels() != 1) return false;
    if (!StopConnectionCueForReply()) return false;
    std::unique_lock<std::mutex> lock(audio_queue_mutex_);
    if (IsErrorToneBusy() || diagnostic_playback_ || output_in_progress_ || decode_in_progress_ ||
        !audio_decode_queue_.empty() || !audio_playback_queue_.empty()) return false;
    diagnostic_playback_ = true; diagnostic_error_ = false; diagnostic_stop_ = false; diagnostic_written_ = 0;
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(samples / 24 + 2000);
    size_t offset = 0;
    // 80 ms of trailing silence exceeds this board's 60 ms DMA capacity.
    // Waiting for these writes lets the last real samples leave the speaker
    // before the UI returns to READY and wake detection is rearmed.
    while (offset < samples + 1920 && !diagnostic_error_) {
        if (!audio_queue_cv_.wait_until(lock, deadline, [this]() {
            return diagnostic_error_ || audio_playback_queue_.size() < MAX_PLAYBACK_TASKS_IN_QUEUE;
        })) { diagnostic_error_ = true; break; }
        if (diagnostic_error_) break;
        const bool silence = offset >= samples;
        const size_t count = std::min<size_t>(480, (silence ? samples + 1920 : samples) - offset);
        auto task = std::make_unique<AudioTask>();
        task->diagnostic_pcm = true; task->diagnostic_silence = silence;
        if (silence) task->pcm.assign(count, 0);
        else task->pcm.assign(pcm + offset, pcm + offset + count);
        audio_playback_queue_.push_back(std::move(task));
        offset += count;
        audio_queue_cv_.notify_all();
    }
    if (!audio_queue_cv_.wait_until(lock, deadline, [this]() {
        return diagnostic_error_ || (audio_playback_queue_.empty() && !output_in_progress_);
    })) diagnostic_error_ = true;
    if (diagnostic_error_) {
        for (auto& task : audio_playback_queue_) std::fill(task->pcm.begin(), task->pcm.end(), 0);
        audio_playback_queue_.clear();
        audio_queue_cv_.notify_all();
        audio_queue_cv_.wait_for(lock, std::chrono::milliseconds(500), [this]() { return !output_in_progress_; });
    }
    played = diagnostic_written_;
    const bool success = !diagnostic_error_ && !output_in_progress_ && played == samples;
    diagnostic_abandoned_ = output_in_progress_;
    if (!diagnostic_abandoned_) diagnostic_playback_ = false;
    return success;
}

bool AudioService::PlayStreamingPcm(const int16_t* pcm, size_t capacity_samples, AudioPcmStream& stream, uint32_t& played) {
    played = 0;
    struct CompletionTime {
        AudioPcmStream& stream;
        ~CompletionTime() { stream.done_us.store(esp_timer_get_time(), std::memory_order_release); }
    } completion{stream};
    stream.done_us.store(0, std::memory_order_relaxed);
    if (!pcm || !capacity_samples || capacity_samples > 24000 * 20 || !codec_ ||
        codec_->output_sample_rate() != 24000 || codec_->output_channels() != 1) return false;
    if (!StopConnectionCueForReply()) return false;
    std::unique_lock<std::mutex> lock(audio_queue_mutex_);
    if (IsErrorToneBusy() || diagnostic_playback_ || output_in_progress_ || decode_in_progress_ ||
        !audio_decode_queue_.empty() || !audio_playback_queue_.empty()) return false;
    diagnostic_playback_ = true; diagnostic_error_ = false; diagnostic_stop_ = false; diagnostic_written_ = 0;
    stream.started_us.store(0, std::memory_order_relaxed);
    stream.underruns.store(0, std::memory_order_relaxed);
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(30);
    auto stopped = [&]() {
        return diagnostic_error_ || stream.cancelled.load(std::memory_order_acquire) || stream.interrupted.load(std::memory_order_acquire) ||
            std::chrono::steady_clock::now() >= deadline;
    };
    // Small responses may finish before the prebuffer is full. Longer ones
    // begin after 120 ms, while the network continues appending validated PCM.
    companion_audio::PlaybackPrefix prefix(capacity_samples);
    bool stalled = false;
    while (!stopped()) {
        const bool complete = stream.finished.load(std::memory_order_acquire);
        const auto available = stream.available_samples.load(std::memory_order_acquire);
        const auto slice = prefix.Next(available, complete);
        if (slice.action == companion_audio::PlaybackAction::Invalid) { diagnostic_error_ = true; break; }
        if (slice.action == companion_audio::PlaybackAction::Complete) break;
        if (slice.action == companion_audio::PlaybackAction::Wait) {
            if (!stalled && prefix.consumed() && audio_playback_queue_.empty() && !output_in_progress_) {
                stalled = true;
                stream.underruns.fetch_add(1, std::memory_order_relaxed);
            }
            audio_queue_cv_.wait_for(lock, std::chrono::milliseconds(10));
            continue;
        }
        if (audio_playback_queue_.size() >= MAX_PLAYBACK_TASKS_IN_QUEUE) {
            audio_queue_cv_.wait_for(lock, std::chrono::milliseconds(10));
            continue;
        }
        std::unique_ptr<AudioTask> task;
        try {
            task = std::make_unique<AudioTask>();
            task->pcm.assign(pcm + slice.offset, pcm + slice.offset + slice.samples);
        } catch (const std::bad_alloc&) {
            diagnostic_error_ = true; break;
        }
        task->diagnostic_pcm = true;
        if (!prefix.consumed()) stream.started_us.store(esp_timer_get_time(), std::memory_order_release);
        audio_playback_queue_.push_back(std::move(task));
        if (!prefix.Commit(slice.samples)) { diagnostic_error_ = true; break; }
        stalled = false;
        audio_queue_cv_.notify_all();
    }
    if (stream.cancelled.load(std::memory_order_acquire) || std::chrono::steady_clock::now() >= deadline ||
        (!prefix.consumed() && !stream.interrupted.load(std::memory_order_acquire))) diagnostic_error_ = true;
    // Flush the same 80 ms tail as the complete-buffer diagnostic path. This
    // happens once at EOF, never between incoming chunks or on cancellation.
    for (unsigned tail = 0; tail < 1920 && !stopped(); tail += 480) {
        while (!stopped() && audio_playback_queue_.size() >= MAX_PLAYBACK_TASKS_IN_QUEUE)
            audio_queue_cv_.wait_for(lock, std::chrono::milliseconds(10));
        if (stopped()) break;
        std::unique_ptr<AudioTask> task;
        try {
            task = std::make_unique<AudioTask>();
            task->pcm.assign(480, 0);
        } catch (const std::bad_alloc&) {
            diagnostic_error_ = true; break;
        }
        task->diagnostic_pcm = true; task->diagnostic_silence = true;
        audio_playback_queue_.push_back(std::move(task));
        audio_queue_cv_.notify_all();
    }
    while (!stopped() && (!audio_playback_queue_.empty() || output_in_progress_))
        audio_queue_cv_.wait_for(lock, std::chrono::milliseconds(10));
    if (stream.cancelled.load(std::memory_order_acquire) || std::chrono::steady_clock::now() >= deadline) diagnostic_error_ = true;
    if (diagnostic_error_ || stream.interrupted.load(std::memory_order_acquire)) {
        diagnostic_stop_ = true;
        for (auto& task : audio_playback_queue_) std::fill(task->pcm.begin(), task->pcm.end(), 0);
        audio_playback_queue_.clear();
        audio_queue_cv_.notify_all();
        audio_queue_cv_.wait_for(lock, std::chrono::milliseconds(500), [this]() { return !output_in_progress_; });
        if (!output_in_progress_) {
            lock.unlock();
            const auto flushed = codec_->FlushPlayback();
            lock.lock();
            if (flushed != ESP_OK) diagnostic_error_ = true;
        }
    }
    played = diagnostic_written_;
    const bool interrupted = stream.interrupted.load(std::memory_order_acquire) && !stream.cancelled.load(std::memory_order_acquire);
    const bool success = !diagnostic_error_ && !output_in_progress_ && (interrupted || played == prefix.consumed());
    diagnostic_abandoned_ = output_in_progress_;
    if (!diagnostic_abandoned_) diagnostic_playback_ = false;
    return success;
}
#endif

void AudioService::SetModelsList(srmodel_list_t* models_list) {
    models_list_ = models_list;
    if (models_list_ && esp_srmodel_filter(models_list_, ESP_WN_PREFIX, nullptr)) {
        wake_word_ = std::make_unique<AfeWakeWord>();
    } else {
        wake_word_.reset();
    }

    if (wake_word_) {
        wake_word_->OnWakeWordDetected([this](const std::string& wake_word) {
            if (IsErrorToneBusy() || IsConnectionCueBusy()) {
                // AFE stops itself before calling us. An in-flight detection
                // discarded during feedback must not silently disarm wake.
                if (IsWakeWordRunning()) wake_word_->Start();
                return;
            }
            if (callbacks_.on_wake_word_detected) {
                callbacks_.on_wake_word_detected(wake_word);
            }
        });
    }
}
