#include "../main/audio/duplex_capture.h"
#include <cassert>
#include <cmath>

int main() {
    constexpr double pi = 3.14159265358979323846;
    DuplexCapture capture;
    int16_t output[DuplexCapture::kBlock]{};
    for (unsigned fraction : {0u, 499u, 999u, 1000u, 1999u}) {
        capture.BuildFilter(fraction);
        capture.scratch.fill(12345);
        capture.Resample(output, fraction);
        for (const auto value : output) assert(value == 12345);
        for (unsigned i = 0; i < capture.scratch.size(); ++i)
            capture.scratch[i] = static_cast<int16_t>(12000 * std::sin(2 * pi * 1000 * i / 24000));
        capture.Resample(output, fraction);
        double error = 0;
        for (unsigned i = 0; i < DuplexCapture::kBlock; ++i) {
            const double expected = 12000 * std::sin(2 * pi * 1000 * (7 + fraction / 2000.0 + 1.5 * i) / 24000);
            error += (output[i] - expected) * (output[i] - expected);
        }
        assert(std::sqrt(error / DuplexCapture::kBlock) < 60);
        // Frequencies above the 16k Nyquist limit must not alias strongly into
        // the AEC reference and be mistaken for independently arriving sound.
        for (unsigned i = 0; i < capture.scratch.size(); ++i)
            capture.scratch[i] = static_cast<int16_t>(12000 * std::sin(2 * pi * 10000 * i / 24000));
        capture.Resample(output, fraction);
        double energy = 0;
        for (const auto value : output) energy += static_cast<double>(value) * value;
        assert(std::sqrt(energy / DuplexCapture::kBlock) < 1000);
    }
    capture.mic.fill(1);
    capture.reference.fill(2);
    capture.scratch.fill(3);
    capture.mic_written = capture.ref_written = 1000;
    capture.failed = true;
    capture.Reset();
    assert(!capture.failed && !capture.filter_ready && capture.mic_read == 480);
    assert(capture.mic_written == 0 && capture.ref_written == 0);
    for (const auto value : capture.mic) assert(!value);
    for (const auto value : capture.reference) assert(!value);
    for (const auto value : capture.scratch) assert(!value);
}
