#include "../main/companion/cloud_prepare_policy.h"

#include <array>

namespace {
using namespace companion_prepare;
constexpr auto Ready(std::string_view body, std::string_view retry = {}) {
    return Parse(200, body, retry).kind == ReplyKind::Ready;
}
constexpr auto Invalid(int status, std::string_view body, std::string_view retry = {}) {
    return Parse(status, body, retry).kind == ReplyKind::Invalid;
}
constexpr bool FixedDeadlineCannotBeExtendedByProgress() {
    Budget budget(1000000);
    for (std::int64_t now = 2000000; now < 121000000; now += 2000000) {
        budget.ReceivedWarming();
        if (budget.Expired(now)) return false;
    }
    return budget.deadline() == 121000000 && budget.Expired(121000000) &&
        budget.Delay(2000, 120500000) == 500 && budget.Delay(2000, 121000000) == 0;
}
constexpr bool TransientRetriesAreBounded() {
    Budget budget(0);
    return budget.TransportFailureCanRetry() && budget.TransportFailureCanRetry() &&
        !budget.TransportFailureCanRetry() && !budget.TransportFailureCanRetry();
}
constexpr bool WarmingResetsOnlyConsecutiveNetworkFailures() {
    Budget budget(0);
    if (!budget.TransportFailureCanRetry() || !budget.TransportFailureCanRetry()) return false;
    budget.ReceivedWarming();
    return budget.TransportFailureCanRetry() && budget.TransportFailureCanRetry() &&
        !budget.TransportFailureCanRetry() && budget.Expired(kAttemptTimeoutUs);
}
constexpr bool OversizeRejected() {
    std::array<char, kBodyLimit + 1> body{};
    return Invalid(200, std::string_view(body.data(), body.size()));
}

static_assert(Ready(R"({"state":"ready"})"));
static_assert(Ready(" { \"state\" : \"ready\" } \n"));
static_assert(!Ready(R"({"state":"warming"})"));
static_assert(!Ready(R"({"state":"ready","retry_after_ms":2000})"));
static_assert(!Ready(R"({"state":"ready"})", "2"));
static_assert(!Ready(R"({"state":"ready","state":"ready"})"));
static_assert(!Ready(R"({"state":"ready","url":"https://invalid.test"})"));
static_assert(!Ready(R"({"state":"ready"}null)"));
static_assert(!Ready(R"({"state":"rea\u0064y"})"));
static_assert(!Ready(R"({"state":{"value":"ready"}})"));
static_assert(!Ready(R"([{"state":"ready"}])"));
static_assert(!Ready("{\"state\":\"rea\ndy\"}"));
static_assert(!Ready(std::string_view("{\"state\":\"ready\"}\0extra", sizeof("{\"state\":\"ready\"}\0extra") - 1)));
static_assert(OversizeRejected());
static_assert(Parse(202, R"({"state":"warming","retry_after_ms":2000})", "2").kind == ReplyKind::Warming);
static_assert(Parse(202, R"({"retry_after_ms":2000,"state":"warming"})", "2").retry_ms == 2000);
static_assert(Invalid(202, R"({"state":"warming","retry_after_ms":2000})", "3"));
static_assert(Invalid(202, R"({"state":"warming","retry_after_ms":2000})"));
static_assert(Invalid(202, R"({"state":"warming","retry_after_ms":02000})", "2"));
static_assert(Invalid(202, R"({"state":"warming","retry_after_ms":2000.0})", "2"));
static_assert(Invalid(202, R"({"state":"warming","retry_after_ms":2e3})", "2"));
static_assert(Invalid(202, R"({"state":"warming","retry_after_ms":"2000"})", "2"));
static_assert(Invalid(202, R"({"state":"warming","retry_after_ms":2000,"state":"warming"})", "2"));
static_assert(Invalid(202, R"({"state":"warming"})", "2"));
static_assert(Parse(503, R"({"state":"unavailable","retry_after_ms":30000})", "30").kind == ReplyKind::Unavailable);
static_assert(Invalid(503, R"({"state":"unavailable","retry_after_ms":2000})", "2"));
static_assert(Parse(429, R"({"state":"unavailable","retry_after_ms":1000})", "1").retry_ms == 1000);
static_assert(Parse(429, R"({"state":"unavailable","retry_after_ms":60000})", "60").kind == ReplyKind::Throttled);
static_assert(Invalid(429, R"({"state":"unavailable","retry_after_ms":61000})", "61"));
static_assert(Invalid(429, R"({"state":"unavailable","retry_after_ms":0})", "0"));
static_assert(Invalid(429, R"({"state":"unavailable","retry_after_ms":-1000})", "1"));
static_assert(Invalid(429, R"({"state":"unavailable","retry_after_ms":1001})", "1"));
static_assert(Invalid(429, R"({"state":"unavailable","retry_after_ms":999999999999999999})", "60"));
static_assert(Invalid(401, R"({"state":"ready"})"));
static_assert(Invalid(302, R"({"state":"ready"})"));
static_assert(RetrySeconds("30") == 30 && RetrySeconds("60") == 60);
static_assert(!RetrySeconds("02") && !RetrySeconds("0") && !RetrySeconds("61") && !RetrySeconds(" 2"));
static_assert(!RetrySeconds("2\r\n") && !RetrySeconds("Wed, 21 Oct 2026 07:28:00 GMT"));
static_assert(Fresh(11000000, 1000000) && Fresh(11000000, 10999999));
static_assert(!Fresh(11000000, 11000000) && !Fresh(11000000, 999999) && !Fresh(11000000, -1));
static_assert(RemainingMs(30000000, 0) == 30000 && RemainingMs(30000000, 29999999) == 1);
static_assert(!RemainingMs(30000000, 30000000) && !RemainingMs(30000000, 30000001));
static_assert(FixedDeadlineCannotBeExtendedByProgress());
static_assert(TransientRetriesAreBounded());
static_assert(WarmingResetsOnlyConsecutiveNetworkFailures());
}  // namespace
