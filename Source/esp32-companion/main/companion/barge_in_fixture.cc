#include "barge_in_fixture.h"

#if COMPANION_QUESTION_FIXTURE && CONFIG_COMPANION_STANDALONE
#include "question_fixture.h"
#include "numeric_log.h"
#include "audio_service.h"
#include <algorithm>
#include <atomic>
#include <cstring>
#include <memory>
#include <new>
#include <esp_heap_caps.h>
#include <esp_log.h>
#include <esp_timer.h>
#include <freertos/task.h>
#include <mbedtls/platform_util.h>

namespace {
constexpr char kTag[] = "BargeInFixture";
constexpr std::size_t kRepeatSamples = companion_question::kSamples * 3 / 2;
constexpr std::size_t kOutputSamples = kRepeatSamples * 2;
static_assert(kOutputSamples <= 24000 * 10);
std::atomic<bool> busy{false}, cancel_requested{false};
std::atomic<std::uint32_t> sequence{0};
// Static lifetime permits cancellation from the UI without borrowing the
// asynchronous worker's stack. Only one fixture may own this object at a time.
AudioPcmStream playback;

struct Fixture {
    std::int16_t* output = nullptr;
    std::shared_ptr<companion_question::QuestionStream> input;
    std::uint32_t request = 0;
    ~Fixture() {
        if (output) {
            mbedtls_platform_zeroize(output, kOutputSamples * sizeof(*output));
            heap_caps_free(output);
        }
    }
};

// Barge-in has its own bounded input producer. This helper must not rearm
// wake detection while that producer still owns the microphone.
bool WaitForCapture(const std::shared_ptr<companion_question::QuestionStream>& input,
                    std::int64_t deadline) {
    while (!input->finished.load(std::memory_order_acquire)) {
        if (esp_timer_get_time() >= deadline) return false;
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    return true;
}

void Run(Fixture& fixture) {
    auto& audio = AudioService::GetInstance();
    const auto started = esp_timer_get_time();
    ESP_LOGI(kTag, "BEGIN request=%lu samples=%u duration_ms=%u microphone=1 no_cloud=1 mono_us=%s",
        static_cast<unsigned long>(fixture.request), static_cast<unsigned>(kOutputSamples),
        static_cast<unsigned>(kOutputSamples / 24), companion_log::Decimal(started).data());
    std::uint32_t played = 0;
    const bool playback_ok = audio.PlayStreamingPcm(fixture.output, kOutputSamples, playback, played);
    const bool cancelled = cancel_requested.load(std::memory_order_acquire);
    // Detach the playback object immediately. An accepted utterance continues
    // to its ordinary silence endpoint for physical capture verification.
    audio.EndBargeIn(fixture.request, !cancelled);
    const bool accepted = fixture.input->speech_started.load(std::memory_order_acquire);
    const bool interrupted = playback.interrupted.load(std::memory_order_acquire);
    const auto endpoint_deadline = esp_timer_get_time() + 11000000;
    while (!fixture.input->finished.load(std::memory_order_acquire) &&
           !cancel_requested.load(std::memory_order_acquire) &&
           esp_timer_get_time() < endpoint_deadline) vTaskDelay(pdMS_TO_TICKS(10));
    audio.EndBargeIn(fixture.request, false);
    const bool joined = WaitForCapture(fixture.input, esp_timer_get_time() + 2000000);
    if (!joined) {
        // Fail closed: the UI must keep its ownership guard until reset. The
        // producer retains its own shared storage, so no stack is abandoned.
        ESP_LOGE(kTag, "RESULT request=%lu ok=0 reason=capture_cleanup_timeout cleanup=0 no_cloud=1",
            static_cast<unsigned long>(fixture.request));
        return;
    }
    const auto& capture = fixture.input->result;
    const bool final_cancelled = cancel_requested.load(std::memory_order_acquire);
    const bool completed = playback_ok && played == kOutputSamples;
    // Normal disarm cancels an unaccepted monitor; an early monitor error or
    // missing microphone coverage must never pass a speaker-only trial.
    constexpr unsigned minimum_monitor_ms = kOutputSamples / 24 - 250;
    const bool capture_ok = accepted ? capture.success :
        capture.frames * 20 >= minimum_monitor_ms && capture.elapsed_ms >= minimum_monitor_ms &&
        std::strcmp(capture.reason, "cancelled") == 0;
    const bool healthy = !final_cancelled && playback_ok && (completed || interrupted) && capture_ok;
    ESP_LOGI(kTag, "RESULT request=%lu ok=%d accepted=%d interrupted=%d cancelled=%d playback_ok=%d played_samples=%lu expected_samples=%u capture_ok=%d capture_reason=%s published_samples=%u frames=%u speech_frames=%u endpoint=%u rms=%u peak=%u clipped=%u elapsed_ms=%u playback_done_us=%s internal_free=%u cleanup=1 no_cloud=1",
        static_cast<unsigned long>(fixture.request), healthy, accepted, interrupted, final_cancelled,
        playback_ok, static_cast<unsigned long>(played), static_cast<unsigned>(kOutputSamples),
        capture.success, capture.reason, capture.published_samples, capture.frames,
        capture.speech_frames, capture.endpoint, capture.rms, capture.peak, capture.clipped,
        static_cast<unsigned>((esp_timer_get_time() - started) / 1000),
        companion_log::Decimal(playback.done_us.load(std::memory_order_acquire)).data(),
        static_cast<unsigned>(heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)));
    audio.ReleaseQuestionStream(fixture.request);
    fixture.input.reset();
    busy.store(false, std::memory_order_release);
}
}  // namespace

bool StartBargeInFixture() {
    bool expected = false;
    if (!busy.compare_exchange_strong(expected, true, std::memory_order_acq_rel)) return false;
    cancel_requested.store(false, std::memory_order_release);
    playback.available_samples.store(0, std::memory_order_relaxed);
    playback.finished.store(false, std::memory_order_relaxed);
    playback.cancelled.store(false, std::memory_order_relaxed);
    playback.interrupted.store(false, std::memory_order_relaxed);
    playback.started_us.store(0, std::memory_order_relaxed);
    playback.done_us.store(0, std::memory_order_relaxed);
    playback.underruns.store(0, std::memory_order_relaxed);
    auto fail = [](const char* reason) {
        ESP_LOGE(kTag, "REJECTED reason=%s no_cloud=1", reason);
        busy.store(false, std::memory_order_release);
        return false;
    };
    if (!AudioService::GetInstance().IsIdle()) return fail("audio_busy");
    std::unique_ptr<Fixture> fixture(new (std::nothrow) Fixture);
    auto source = MakeQuestionFixture();
    if (!fixture || !source || !source->data()) return fail("fixture_allocation_failed");
    fixture->output = static_cast<std::int16_t*>(heap_caps_malloc(kOutputSamples * sizeof(std::int16_t),
        MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
    if (!fixture->output) return fail("output_allocation_failed");
    // Exact 3:2 interpolation from the existing public 16 kHz fixture. Repeat
    // it twice so both initial convergence and sustained playback are tested.
    for (std::size_t i = 0; i < kRepeatSamples; ++i) {
        const std::size_t source_index = i * 2 / 3;
        const int fraction = static_cast<int>(i * 2 % 3);
        const int a = source->data()[source_index];
        const int b = source->data()[std::min(source_index + 1, companion_question::kSamples - 1)];
        const auto sample = static_cast<std::int16_t>((a * (3 - fraction) + b * fraction) / 3);
        fixture->output[i] = fixture->output[kRepeatSamples + i] = sample;
    }
    source.reset();
    fixture->request = 0xb0000000u | ((sequence.fetch_add(1, std::memory_order_relaxed) + 1) & 0x0fffffffu);
    fixture->input = AudioService::GetInstance().BeginBargeIn(fixture->request, playback);
    if (!fixture->input) return fail("barge_monitor_unavailable");
    playback.available_samples.store(kOutputSamples, std::memory_order_release);
    playback.finished.store(true, std::memory_order_release);
    if (xTaskCreate([](void* opaque) {
            std::unique_ptr<Fixture> owned(static_cast<Fixture*>(opaque));
            Run(*owned);
            owned.reset();
            vTaskDelete(nullptr);
        }, "barge_fixture", 6144, fixture.get(), 3, nullptr) != pdPASS) {
        AudioService::GetInstance().EndBargeIn(fixture->request, false);
        if (!WaitForCapture(fixture->input, esp_timer_get_time() + 2000000)) {
            ESP_LOGE(kTag, "REJECTED reason=task_cleanup_timeout cleanup=0 no_cloud=1");
            return false;
        }
        AudioService::GetInstance().ReleaseQuestionStream(fixture->request);
        return fail("task_allocation_failed");
    }
    fixture.release();
    return true;
}

bool BargeInFixtureBusy() { return busy.load(std::memory_order_acquire); }

void CancelBargeInFixture() {
    if (!busy.load(std::memory_order_acquire)) return;
    cancel_requested.store(true, std::memory_order_release);
    playback.cancelled.store(true, std::memory_order_release);
}
#endif
