#pragma once
#include "gemini_setup.h"
#include "followup_policy.h"
#include "live_session_policy.h"
#include "conversation_metrics.h"
#include <string_view>

namespace CompanionConversation {
struct Result : Metrics {
    bool ok = false;
    const char* reason = "unavailable";
    CompanionGeminiSetup::Result connection{};
    unsigned completed_turns = 0, followup_captures = 0, quiet_discards = 0;
    unsigned interrupted_turns = 0;
    unsigned write_calls = 0, write_waits = 0, short_writes = 0;
    const char* cleanup_reason = "none";
};
Result Run(std::string_view temporary, companion_question::Pcm& first, bool fixture = false,
           companion_session::Endpoint endpoint = companion_session::Endpoint::Gemini);
Result RunLive(std::string_view temporary, std::uint32_t first_capture_id, bool fixture = false,
               companion_session::Endpoint endpoint = companion_session::Endpoint::Gemini);
}
