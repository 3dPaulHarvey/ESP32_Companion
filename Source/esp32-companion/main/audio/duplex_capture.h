#pragma once

#include <algorithm>
#include <array>
#include <cmath>
#include <cstddef>
#include <cstdint>

// Fixed storage, allocated in internal RAM by the codec because DMA callbacks
// access it. Callbacks only copy samples/counters under the codec's spinlock;
// all FIR work happens on the one microphone consumer task.
struct DuplexCapture {
    static constexpr unsigned kBlock = 240;
    static constexpr unsigned kMicCapacity = 960, kRefCapacity = 2880;
    static constexpr unsigned kTaps = 16, kReferenceCopy = 376;
    std::array<int16_t, kMicCapacity> mic{};
    std::array<int16_t, kRefCapacity> reference{};
    std::array<int16_t, kReferenceCopy> scratch{};
    std::array<std::array<int32_t, kTaps>, 2> coefficients{};
    std::uint64_t mic_written = 0, mic_read = 480, ref_written = 0;
    std::int64_t mic_origin_us = 0, ref_origin_us = 0, muted_us = 0;
    bool active = false, failed = false, filter_ready = false;
    unsigned first_fraction = 0;

    void Reset() {
        std::fill(mic.begin(), mic.end(), 0);
        std::fill(reference.begin(), reference.end(), 0);
        std::fill(scratch.begin(), scratch.end(), 0);
        mic_written = ref_written = 0;
        // The first DMA frame can begin before arming. Drop 30ms so both
        // independently clocked channels have a complete timestamp origin.
        mic_read = 480;
        mic_origin_us = ref_origin_us = muted_us = 0;
        failed = filter_ready = false;
    }

    void BuildFilter(unsigned fraction) {
        constexpr double pi = 3.14159265358979323846;
        constexpr double cutoff = 0.30;  // 7.2kHz; reject aliasing above 8kHz.
        first_fraction = fraction;
        for (unsigned phase = 0; phase < 2; ++phase) {
            const double position = ((fraction + phase * 1000) % 2000) / 2000.0;
            double taps[kTaps], total = 0;
            for (unsigned i = 0; i < kTaps; ++i) {
                const double x = static_cast<double>(i) - 7.0 - position;
                const double sinc = std::abs(x) < 1e-9 ? 2 * cutoff : std::sin(2 * pi * cutoff * x) / (pi * x);
                taps[i] = sinc * (0.5 - 0.5 * std::cos(2 * pi * i / (kTaps - 1)));
                total += taps[i];
            }
            int32_t quantized = 0;
            for (unsigned i = 0; i < kTaps; ++i) {
                coefficients[phase][i] = static_cast<int32_t>(std::lround(taps[i] * 32768.0 / total));
                quantized += coefficients[phase][i];
            }
            coefficients[phase][7] += 32768 - quantized;
        }
        filter_ready = true;
    }

    void Resample(int16_t* output, unsigned fraction) const {
        for (unsigned i = 0; i < kBlock; ++i) {
            const unsigned offset = (fraction + i * 3000) / 2000;
            int64_t sum = 0;
            for (unsigned tap = 0; tap < kTaps; ++tap)
                sum += static_cast<int64_t>(scratch[offset + tap]) * coefficients[i & 1][tap];
            output[i] = static_cast<int16_t>(std::clamp<int64_t>(sum / 32768, -32768, 32767));
        }
    }
};
