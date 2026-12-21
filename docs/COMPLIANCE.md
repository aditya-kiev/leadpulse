# Pilot data handling

This document is not legal advice. Counsel review is required before client use.

## Flow and control

The client controls its lead records and decides permitted uses, recipients and retention under a signed agreement. Confirm ownership, deletion obligations, residency, breach notice, backups and processor terms in the SOW and DPA. Obtain approval for the actual vendor list. No certification or insurance coverage is asserted.

The hosted form submits name, email, optional message, request ID and permission to FastAPI. Postgres stores the request with server time and tenant. Resend can receive staff and visitor addresses in an alert. Staff can export records. The form does not call a language model. Chat may send free text containing personal information to Gemini despite contact interception. Chat histories, CRM retries, staff exports and mailboxes require access controls. Avoid sensitive information. Mask query strings and request bodies at proxies. Review error reporting and tracing before enabling them.

| Potential subprocessor | Purpose and checks |
|---|---|
| Render | Application hosting and logs. Check region and retention |
| Neon | Postgres storage and recovery |
| Upstash | Redis sessions, rate counters and CRM queues |
| Resend | Transactional alerts and delivery events |
| Google Gemini | Optional chat. Paid project and approved data terms required |
| Twilio | Optional messaging. SMS disabled by default and excluded from pilot |
| GitHub Actions | Backup processing and encrypted artifacts |
| Sentry and CRM providers | Optional telemetry and export destinations requiring review |

Actual deployment, residency and contractual coverage remain unverified. Disable unused integrations. Assign a named administrator and review access when staff change.

## Consent and scope

The client must obtain and document appropriate permission, maintain opt-outs, and have counsel review TCPA and other applicable obligations. Email permission applies only to the stated request. Do not infer consent for calls, texts, marketing or onward sale. Never advise on insurance, bind coverage, recommend housing by protected traits or provide legal, financing or tax advice. Escalate sensitive topics to qualified staff.

## Retention and deletion

RETENTION_DAYS defaults to zero, leaving automatic deletion disabled pending an agreed period. With a positive value, the daily scheduler processes up to 500 expired accepted or reconciled callbacks and 500 old tenant chats without remaining callbacks per pass. Age uses the last update. Pending, failed and alerting records need human review. Monitor backlog and scheduler logs. Keep a register of deletion requests and authorized holds. Check external vendors, stale caches, in-flight CRM work, anonymous sessions, exports, independent logs and backups separately.

Use the authenticated export and deletion routes described in the runbook. Operational audit logs record action, actor and tenant. Restrict log access and define log retention. Encrypted backup artifacts expire after 90 days subject to repository settings. Replay erasures before restoring service.
