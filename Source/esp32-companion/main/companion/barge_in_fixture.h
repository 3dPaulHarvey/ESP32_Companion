#pragma once
#include "sdkconfig.h"

// Explicit local acoustic probe. Only the diagnostic fixture build provides
// this implementation; no microphone audio is sent to the network or host.
#if COMPANION_QUESTION_FIXTURE && CONFIG_COMPANION_STANDALONE
bool StartBargeInFixture();
bool BargeInFixtureBusy();
void CancelBargeInFixture();
#endif
