#include "no_audio_codec.h"

#include <esp_log.h>
#include <algorithm>
#include <cmath>
#include <cstring>
#include <esp_timer.h>
#include <esp_heap_caps.h>
#include <esp_attr.h>
#if CONFIG_COMPANION_FOLLOWUP
#include "audio/duplex_capture.h"
#include "audio/local_capture_config.h"
#endif
#if CONFIG_COMPANION_HARDWARE_DIAGNOSTICS
#include <memory>
#include <new>
#endif

#define TAG "NoAudioCodec"

namespace {
void ConvertInputPcm(const int32_t* input, int16_t* output, size_t samples) {
    for (size_t i = 0; i < samples; ++i) {
        const int32_t value = input[i] >> 12;
        output[i] = value > INT16_MAX ? INT16_MAX : value < -INT16_MAX ? -INT16_MAX : static_cast<int16_t>(value);
    }
}
}  // namespace

NoAudioCodecSimplex::~NoAudioCodecSimplex() {
    if (rx_handle_ != nullptr) {
        ESP_ERROR_CHECK(i2s_channel_disable(rx_handle_));
    }
    if (tx_handle_ != nullptr) {
        ESP_ERROR_CHECK(i2s_channel_disable(tx_handle_));
    }
#if CONFIG_COMPANION_FOLLOWUP
    if (duplex_) { duplex_->~DuplexCapture(); heap_caps_free(duplex_); }
#endif
}

NoAudioCodecSimplex::NoAudioCodecSimplex(int input_sample_rate, int output_sample_rate, gpio_num_t spk_bclk, gpio_num_t spk_ws, gpio_num_t spk_dout, gpio_num_t mic_sck, gpio_num_t mic_ws, gpio_num_t mic_din) {
    input_sample_rate_ = input_sample_rate;
    output_sample_rate_ = output_sample_rate;

    // Create a new channel for speaker
    i2s_chan_config_t chan_cfg = {
        .id = (i2s_port_t)0,
        .role = I2S_ROLE_MASTER,
        .dma_desc_num = AUDIO_CODEC_DMA_DESC_NUM,
        .dma_frame_num = AUDIO_CODEC_DMA_FRAME_NUM,
        .auto_clear_after_cb = true,
        .auto_clear_before_cb = false,
        .intr_priority = 0,
    };
    ESP_ERROR_CHECK(i2s_new_channel(&chan_cfg, &tx_handle_, nullptr));

    i2s_std_config_t std_cfg = {
        .clk_cfg = {
            .sample_rate_hz = (uint32_t)output_sample_rate_,
            .clk_src = I2S_CLK_SRC_DEFAULT,
            .ext_clk_freq_hz = 0,
            .mclk_multiple = I2S_MCLK_MULTIPLE_256,

        },
        .slot_cfg = {
            .data_bit_width = I2S_DATA_BIT_WIDTH_32BIT,
            .slot_bit_width = I2S_SLOT_BIT_WIDTH_AUTO,
            .slot_mode = I2S_SLOT_MODE_MONO,
            .slot_mask = I2S_STD_SLOT_LEFT,
            .ws_width = I2S_DATA_BIT_WIDTH_32BIT,
            .ws_pol = false,
            .bit_shift = true,
            .left_align = true,
            .big_endian = false,
            .bit_order_lsb = false

        },
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = spk_bclk,
            .ws = spk_ws,
            .dout = spk_dout,
            .din = I2S_GPIO_UNUSED,
            .invert_flags = {
                .mclk_inv = false,
                .bclk_inv = false,
                .ws_inv = false
            }
        }
    };
    ESP_ERROR_CHECK(i2s_channel_init_std_mode(tx_handle_, &std_cfg));

    // Create a new channel for MIC
    chan_cfg.id = (i2s_port_t)1;
    ESP_ERROR_CHECK(i2s_new_channel(&chan_cfg, nullptr, &rx_handle_));
    std_cfg.clk_cfg.sample_rate_hz = (uint32_t)input_sample_rate_;
    std_cfg.gpio_cfg.bclk = mic_sck;
    std_cfg.gpio_cfg.ws = mic_ws;
    std_cfg.gpio_cfg.dout = I2S_GPIO_UNUSED;
    std_cfg.gpio_cfg.din = mic_din;
    ESP_ERROR_CHECK(i2s_channel_init_std_mode(rx_handle_, &std_cfg));
#if CONFIG_COMPANION_FOLLOWUP
    i2s_event_callbacks_t tx_callbacks{};
    tx_callbacks.on_sent = OnDuplexSent;
    i2s_event_callbacks_t rx_callbacks{};
    rx_callbacks.on_recv = OnDuplexReceived;
    ESP_ERROR_CHECK(i2s_channel_register_event_callback(tx_handle_, &tx_callbacks, this));
    ESP_ERROR_CHECK(i2s_channel_register_event_callback(rx_handle_, &rx_callbacks, this));
#endif
    ESP_LOGI(TAG, "Simplex channels created");
}

int NoAudioCodecSimplex::Write(const int16_t* data, int samples) {
    std::lock_guard<std::mutex> lock(data_if_mutex_);
    std::vector<int32_t> buffer(samples);

    // output_volume_: 0-100
    // volume_factor_: 0-65536
    int32_t volume_factor = pow(double(output_volume_) / 100.0, 2) * 65536;
    for (int i = 0; i < samples; i++) {
        int64_t temp = int64_t(data[i]) * volume_factor; // 使用 int64_t 进行乘法运算
        if (temp > INT32_MAX) {
            buffer[i] = INT32_MAX;
        } else if (temp < INT32_MIN) {
            buffer[i] = INT32_MIN;
        } else {
            buffer[i] = static_cast<int32_t>(temp);
        }
    }

    size_t bytes_written;
    ESP_ERROR_CHECK(i2s_channel_write(tx_handle_, buffer.data(), samples * sizeof(int32_t), &bytes_written, portMAX_DELAY));
    return bytes_written / sizeof(int32_t);
}

#if CONFIG_COMPANION_GEMINI_VOICE_PROBE
esp_err_t NoAudioCodecSimplex::WriteDiagnosticPcm(const int16_t* data, size_t samples,
                                          size_t& written, uint32_t timeout_ms) {
    written = 0;
    if (!data || !samples || samples > 480 || timeout_ms > 250) return ESP_ERR_INVALID_ARG;
    std::lock_guard<std::mutex> lock(data_if_mutex_);
    std::unique_ptr<int32_t[]> buffer(new (std::nothrow) int32_t[samples]);
    if (!buffer) return ESP_ERR_NO_MEM;
    const int32_t factor = pow(double(output_volume_) / 100.0, 2) * 65536;
    for (size_t i = 0; i < samples; ++i) {
        // Same 16-to-32-bit slot conversion and saved volume as normal output.
        const int64_t value = int64_t(data[i]) * factor;
        buffer[i] = value > INT32_MAX ? INT32_MAX : value < INT32_MIN ? INT32_MIN : static_cast<int32_t>(value);
    }
    size_t bytes = 0;
    const auto error = i2s_channel_write(tx_handle_, buffer.get(), samples * sizeof(int32_t), &bytes, timeout_ms);
    written = std::min(bytes / sizeof(int32_t), samples);
    return bytes % sizeof(int32_t) ? ESP_FAIL : error;
}

esp_err_t NoAudioCodecSimplex::FlushPlayback() {
    std::lock_guard<std::mutex> lock(data_if_mutex_);
    auto error = i2s_channel_disable(tx_handle_);
    if (error != ESP_OK) return error;
#if CONFIG_COMPANION_FOLLOWUP
    portENTER_CRITICAL(&duplex_mux_);
    if (duplex_ && duplex_->active) duplex_->muted_us = esp_timer_get_time();
    portEXIT_CRITICAL(&duplex_mux_);
#endif
    // Disabling alone leaves old data in the DMA buffers. Explicitly preload
    // every descriptor with zero before restarting the channel.
    const int32_t silence[AUDIO_CODEC_DMA_FRAME_NUM]{};
    for (unsigned i = 0; i < AUDIO_CODEC_DMA_DESC_NUM && error == ESP_OK; ++i) {
        size_t loaded = 0;
        error = i2s_channel_preload_data(tx_handle_, silence, sizeof(silence), &loaded);
        if (error == ESP_OK && loaded != sizeof(silence)) error = ESP_FAIL;
    }
    const auto enabled = i2s_channel_enable(tx_handle_);
    return error == ESP_OK ? enabled : error;
}
#endif

#if CONFIG_COMPANION_FOLLOWUP
bool IRAM_ATTR NoAudioCodecSimplex::OnDuplexReceived(i2s_chan_handle_t, i2s_event_data_t* event, void* context) {
    auto& codec = *static_cast<NoAudioCodecSimplex*>(context);
    const auto now = esp_timer_get_time();
    portENTER_CRITICAL_ISR(&codec.duplex_mux_);
    auto* capture = codec.duplex_;
    if (capture && capture->active && !capture->failed) {
        if (!event || !event->dma_buf || event->size != DuplexCapture::kBlock * sizeof(int32_t)) capture->failed = true;
        else {
            if (!capture->mic_written) capture->mic_origin_us = now - 15000;
            const auto expected = capture->mic_origin_us + static_cast<int64_t>(capture->mic_written + DuplexCapture::kBlock) * 1000000 / 16000;
            // A delayed/lost DMA callback must not silently change alignment.
            if (now - expected > 5000 || expected - now > 5000) capture->failed = true;
            const auto* input = static_cast<const int32_t*>(event->dma_buf);
            for (unsigned i = 0; i < DuplexCapture::kBlock; ++i) {
                const int32_t value = input[i] >> companion_capture::kPcmShift;
                capture->mic[(capture->mic_written + i) % DuplexCapture::kMicCapacity] =
                    value > 32767 ? 32767 : value < -32768 ? -32768 : static_cast<int16_t>(value);
            }
            capture->mic_written += DuplexCapture::kBlock;
            if (capture->mic_written > capture->mic_read + DuplexCapture::kMicCapacity) capture->failed = true;
        }
    }
    portEXIT_CRITICAL_ISR(&codec.duplex_mux_);
    return false;
}

bool IRAM_ATTR NoAudioCodecSimplex::OnDuplexSent(i2s_chan_handle_t, i2s_event_data_t* event, void* context) {
    auto& codec = *static_cast<NoAudioCodecSimplex*>(context);
    const auto now = esp_timer_get_time();
    portENTER_CRITICAL_ISR(&codec.duplex_mux_);
    auto* capture = codec.duplex_;
    if (capture && capture->active && !capture->failed && !capture->muted_us) {
        if (!event || !event->dma_buf || event->size != DuplexCapture::kBlock * sizeof(int32_t)) capture->failed = true;
        else {
            if (!capture->ref_written) capture->ref_origin_us = now - 10000;
            const auto expected = capture->ref_origin_us + static_cast<int64_t>(capture->ref_written + DuplexCapture::kBlock) * 1000000 / 24000;
            if (now - expected > 5000 || expected - now > 5000) capture->failed = true;
            const auto* input = static_cast<const int32_t*>(event->dma_buf);
            for (unsigned i = 0; i < DuplexCapture::kBlock; ++i)
                capture->reference[(capture->ref_written + i) % DuplexCapture::kRefCapacity] = static_cast<int16_t>(input[i] >> 16);
            capture->ref_written += DuplexCapture::kBlock;
        }
    }
    portEXIT_CRITICAL_ISR(&codec.duplex_mux_);
    return false;
}

bool NoAudioCodecSimplex::BeginDuplexCapture() {
    if (!duplex_) {
        void* allocation = heap_caps_malloc(sizeof(DuplexCapture), MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
        if (!allocation) return false;
        auto* created = new (allocation) DuplexCapture;
        portENTER_CRITICAL(&duplex_mux_);
        duplex_ = created;
        portEXIT_CRITICAL(&duplex_mux_);
    }
    portENTER_CRITICAL(&duplex_mux_);
    const bool active = duplex_->active;
    portEXIT_CRITICAL(&duplex_mux_);
    if (active) return false;
    duplex_->Reset();
    portENTER_CRITICAL(&duplex_mux_);
    duplex_->active = true;
    portEXIT_CRITICAL(&duplex_mux_);
    return true;
}

void NoAudioCodecSimplex::EndDuplexCapture() {
    portENTER_CRITICAL(&duplex_mux_);
    auto* finished = duplex_;
    duplex_ = nullptr;
    portEXIT_CRITICAL(&duplex_mux_);
    // The producer is the only task caller. Detaching under the ISR spinlock
    // waits for any current callback and prevents future callbacks retaining
    // this pointer. Return scarce internal RAM before publishing completion.
    if (finished) {
        finished->Reset();
        finished->~DuplexCapture();
        heap_caps_free(finished);
    }
}

esp_err_t NoAudioCodecSimplex::ReadDuplexCapture(int16_t* mic, int16_t* reference,
        size_t capacity, size_t& samples, uint32_t timeout_ms) {
    samples = 0;
    if (!mic || !reference || capacity < DuplexCapture::kBlock || timeout_ms > 100) return ESP_ERR_INVALID_ARG;
    const auto deadline = esp_timer_get_time() + static_cast<int64_t>(timeout_ms) * 1000;
    while (true) {
        bool ready = false, failed = false, active = false;
        unsigned fraction = 0;
        portENTER_CRITICAL(&duplex_mux_);
        auto* capture = duplex_;
        active = capture && capture->active;
        if (active) {
            failed = capture->failed;
            // Twenty milliseconds behind RX DMA gives the independent TX
            // callback time to publish the complete reference, including FIR
            // look-ahead. Overflow is a hard failure, never raw-audio fallback.
            if (!failed && capture->ref_written && capture->mic_written >= capture->mic_read + DuplexCapture::kBlock + 320) {
                const auto position = (capture->mic_origin_us - capture->ref_origin_us) * 48 + static_cast<int64_t>(capture->mic_read) * 3000;
                const int64_t first = position / 2000 - 7;
                fraction = position >= 0 ? static_cast<unsigned>(position % 2000) : 0;
                if (first < 0 || (capture->ref_written > DuplexCapture::kRefCapacity && static_cast<uint64_t>(first) < capture->ref_written - DuplexCapture::kRefCapacity)) failed = true;
                else if (capture->muted_us || static_cast<uint64_t>(first) + DuplexCapture::kReferenceCopy <= capture->ref_written) {
                    for (unsigned i = 0; i < DuplexCapture::kReferenceCopy; ++i) {
                        const auto index = static_cast<uint64_t>(first) + i;
                        // Flush stops the speaker immediately; any partial DMA
                        // block not completed at that boundary is discarded.
                        capture->scratch[i] = index >= capture->ref_written ? 0 : capture->reference[index % DuplexCapture::kRefCapacity];
                    }
                    for (unsigned i = 0; i < DuplexCapture::kBlock; ++i)
                        mic[i] = capture->mic[(capture->mic_read + i) % DuplexCapture::kMicCapacity];
                    capture->mic_read += DuplexCapture::kBlock;
                    ready = true;
                }
                if (failed) capture->failed = true;
            }
        }
        portEXIT_CRITICAL(&duplex_mux_);
        if (!active) return ESP_ERR_INVALID_STATE;
        if (failed) return ESP_FAIL;
        if (ready) {
            if (!capture->filter_ready) capture->BuildFilter(fraction);
            if (capture->first_fraction != fraction) return ESP_FAIL;
            capture->Resample(reference, fraction);
            samples = DuplexCapture::kBlock;
            return ESP_OK;
        }
        if (esp_timer_get_time() >= deadline) return ESP_ERR_TIMEOUT;
        vTaskDelay(1);
    }
}
#endif

int NoAudioCodecSimplex::Read(int16_t* dest, int samples) {
    size_t bytes_read;

    std::vector<int32_t> bit32_buffer(samples);
    if (i2s_channel_read(rx_handle_, bit32_buffer.data(), samples * sizeof(int32_t), &bytes_read, portMAX_DELAY) != ESP_OK) {
        ESP_LOGE(TAG, "Read Failed!");
        return 0;
    }

    samples = bytes_read / sizeof(int32_t);
    ConvertInputPcm(bit32_buffer.data(), dest, samples);
    return samples;
}

#if CONFIG_COMPANION_HARDWARE_DIAGNOSTICS
esp_err_t NoAudioCodecSimplex::ReadLocalCaptureInput(int16_t* dest, size_t capacity_samples,
                                            size_t& samples_read, uint32_t timeout_ms) {
    samples_read = 0;
    // Keep this diagnostic operation small and bounded, including its temporary.
    if (dest == nullptr || capacity_samples == 0 || capacity_samples > 320 || timeout_ms > 100) {
        return ESP_ERR_INVALID_ARG;
    }
    std::unique_ptr<int32_t[]> raw(new (std::nothrow) int32_t[capacity_samples]);
    if (!raw) {
        return ESP_ERR_NO_MEM;
    }
    size_t bytes_read = 0;
    const esp_err_t result = i2s_channel_read(rx_handle_, raw.get(), capacity_samples * sizeof(int32_t),
                                             &bytes_read, timeout_ms);
    if (result != ESP_OK && result != ESP_ERR_TIMEOUT) {
        return result;
    }
    // A timeout can contain real partial data; report only complete I2S words.
    samples_read = std::min(bytes_read / sizeof(int32_t), capacity_samples);
    ConvertInputPcm(raw.get(), dest, samples_read);
    return result;
}
#endif

#if CONFIG_COMPANION_MICROPHONE_PREP
esp_err_t NoAudioCodecSimplex::ReadLocalCaptureRaw(int32_t* dest, size_t capacity_samples,
                                          size_t& samples_read, uint32_t timeout_ms) {
    samples_read = 0;
    if (!dest || !capacity_samples || capacity_samples > 320 || timeout_ms > 100) return ESP_ERR_INVALID_ARG;
    size_t bytes = 0;
    const auto error = i2s_channel_read(rx_handle_, dest, capacity_samples * sizeof(int32_t), &bytes, timeout_ms);
    samples_read = std::min(bytes / sizeof(int32_t), capacity_samples);
    return bytes % sizeof(int32_t) ? ESP_FAIL : error;
}
#endif
