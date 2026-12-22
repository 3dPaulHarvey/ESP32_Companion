#include "../main/display/diagnostic_text.h"

#include <string_view>

namespace {
using companion_display::DetailLine;
using companion_display::Frame;
using companion_display::StatusLine;

constexpr bool LongLineIsTerminatedAndEllipsized() {
    DetailLine line;
    line.Assign("1234567890123456789012345");
    return std::string_view(line.c_str()) == "12345678901234567..." && line.c_str()[20] == '\0';
}

constexpr bool ExactWidthDoesNotLoseText() {
    DetailLine line;
    line.Assign("12345678901234567890");
    return std::string_view(line.c_str()) == "12345678901234567890";
}

constexpr bool ControlAndNonAsciiBytesStayOnOneLine() {
    DetailLine line;
    line.Assign("WiFi\nOK\t\x01\x7f\xff");
    return std::string_view(line.c_str()) == "WiFi OK    ";
}

constexpr bool ShorterAndNullTextClearOldContent() {
    DetailLine line;
    line.Assign("12345678901234567890");
    if (!line.Assign("OK") || std::string_view(line.c_str()) != "OK" || line.c_str()[19] != '\0') {
        return false;
    }
    return line.Assign(nullptr) && std::string_view(line.c_str()).empty();
}

constexpr bool UnchangedTextDoesNotRequestRedraw() {
    StatusLine line;
    return line.Assign("THINKING") && !line.Assign("THINKING") && line.Assign("VOICE");
}

constexpr bool CountdownChangesOnlyItsOwnRow() {
    Frame frame;
    frame.status.Assign("WAIT");
    frame.detail.Assign("Voice busy");
    frame.hint.Assign("Retry in 5s");
    const Frame before = frame;
    frame.hint.Assign("Retry in 4s");
    return frame.status == before.status && frame.detail == before.detail && !(frame.hint == before.hint);
}

static_assert(LongLineIsTerminatedAndEllipsized());
static_assert(ExactWidthDoesNotLoseText());
static_assert(ControlAndNonAsciiBytesStayOnOneLine());
static_assert(ShorterAndNullTextClearOldContent());
static_assert(UnchangedTextDoesNotRequestRedraw());
static_assert(CountdownChangesOnlyItsOwnRow());
static_assert(companion_display::kRefreshMs == 200);
}  // namespace
