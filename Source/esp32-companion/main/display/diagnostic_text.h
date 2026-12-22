#pragma once

#include <array>
#include <cstddef>

namespace companion_display {

// Accept local state descriptions, never provider text. Bound storage and
// replace control/non-ASCII bytes so every label remains a single line.
template <std::size_t Width>
class Line {
    static_assert(Width >= 3);

public:
    constexpr bool Assign(const char* text) {
        std::array<char, Width + 1> next{};
        std::size_t used = 0;
        if (text) {
            while (used < Width && text[used]) {
                const auto c = static_cast<unsigned char>(text[used]);
                next[used] = c >= 32 && c <= 126 ? static_cast<char>(c) : ' ';
                ++used;
            }
            if (used == Width && text[used]) {
                for (std::size_t at = Width - 3; at < Width; ++at) next[at] = '.';
            }
        }
        const bool changed = next != value_;
        value_ = next;
        return changed;
    }

    constexpr const char* c_str() const { return value_.data(); }
    constexpr bool operator==(const Line&) const = default;

private:
    std::array<char, Width + 1> value_{};
};

inline constexpr unsigned kRefreshMs = 200;
using StatusLine = Line<16>;
using DetailLine = Line<20>;

struct Frame {
    StatusLine status;
    DetailLine link;
    DetailLine detail;
    DetailLine hint;
};

}  // namespace companion_display
