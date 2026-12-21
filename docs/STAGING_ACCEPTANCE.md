# Staging acceptance

Use a dedicated non-production tenant, synthetic data and a controlled mailbox. Have the authorized operator verify the staging administrator and sender before running. The generated visitor address always ends in the configured test domain. Alerts go to the tenant administrator. The client cannot inspect that routing before submission. Never point this tool at production.

Use Python 3.12 from the repository root with dependencies installed. Set STAGING_BASE_URL to the HTTPS origin with no path, STAGING_WIDGET_KEY to the staging tenant key, STAGING_ADMIN_TOKEN to a fresh org_admin access token for that same tenant without a Bearer prefix, and STAGING_TEST_DOMAIN to the bare test domain. Inject values through a secret manager. Keep logs private. Synchronize UTC clocks and avoid concurrent test traffic in the tenant.

```sh
python -m scripts.staging_receipt_check --count 10
python -m scripts.staging_receipt_check --drill replay --count 10
python -m scripts.staging_receipt_check --drill provider-down --count 1
python -m scripts.staging_receipt_check --drill after-hours --count 10
```

Run the last command outside the agreed US Eastern office hours. The report includes local and America/New_York timestamps. Replay posts the same UUID and body twice. For provider-down, temporarily disable the staging sender before entering DOWN. Confirm the pending row has no provider receipt. Restore the sender, then enter RETRY. The same callback ID retains its provider idempotency key. The 60-second target includes operator delay. If recovery takes longer, record a failure and reconcile manually. Never create a replacement request to force a retry.

Daily reports append under docs/receipts. Only generated UUIDs, timing, status and counts appear there. Times use the client submit clock and server acceptance timestamp. Nearest-rank latency percentiles cover accepted rows. PASS requires one accepted record per request with a distinct provider message ID, the expected attempt count and completion within 60 seconds. Exit 1 indicates a failed drill. Exit 2 indicates invalid setup. An API receipt cannot prove inbox delivery or detect every downstream duplicate.

## Human sign-off

- [ ] Match every submitted request ID to a single provider acceptance and one message in the controlled inbox. Include spam and provider activity. Confirm N unique alerts even for replay and no extra alert after recovery.
- [ ] Verify correct business name, permission text, staff identity and fallback on desktop and mobile.
- [ ] Review pending, failed and stalled requests. Record manual outcomes in the weekly template using contacted, no-answer, wrong-number, spam or booked-by-client. Never infer a booking or successful contact.
- [ ] Restore the original client link, verify the old destination, reconcile outstanding requests and record the rollback time and operator. Leave traffic off until approval.
