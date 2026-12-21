# Chat costs and limits

Checked on 2026-12-21 against [Google deprecations](https://ai.google.dev/gemini-api/docs/deprecations) and [standard paid API pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.5-flash-lite). Google routes the deprecated 2.5 Flash alias to 3.5 Flash-Lite. Set GEMINI_MODEL=gemini-3.5-flash-lite. For standard text generation set GEMINI_INPUT_PER_MILLION=0.30 and GEMINI_OUTPUT_PER_MILLION=2.50 in USD. Update both when switching models. Output includes thinking. Grounding, caching discounts and other optional services are outside this estimate. Missing vendor metadata can undercount spend. Verify with billing exports.

LLM_PROVIDER=gemini is supported. Anthropic is reserved and unimplemented. Use free projects only for synthetic demos. Set up paid processing and review data terms before using any real lead data.

UTC Redis limits default to DAILY_MESSAGE_CAP=500 model-bound messages and DAILY_LLM_CALL_CAP=1000 attempts per tenant. Override either on organizations. Zero disables that activity. PLATFORM_DAILY_LLM_CALL_CAP=2000 covers all shared-key attempts together. Deterministic contact and safety turns bypass model quotas. Production blocks model use during quota storage outages. Use persistent Redis without eviction. Losing Redis counters resets limits. Notification attempts are deduplicated daily and inbox receipt is unverified.

Each model turn records calls and summed tokens in usage_logs. Use conversation_usage with tenant and session IDs to aggregate the stored rows. No inference occurs on the callback form.
