# Supervised walkthrough

1. On a disposable stack, use a synthetic active organization with a generated widget key. Leave email credentials unset and SMS disabled. Use a synthetic administrator. See the [runbook](docs/RUNBOOK.md).
2. Open /intake?k=YOUR_WIDGET_KEY and confirm the correct brand and unchecked permission field. Avoid real visitor details. Use an example.com address.
3. Show that the form requires consent. Submit once. Explain that the acknowledgment means the request was saved. With sending disabled the staff queue should show pending.
4. Sign in as that organization's administrator. Review GET /callbacks?status=pending and GET /leads/export.csv. Confirm there is one request and no appointment. Explain the reconciliation process.
5. Return the client link to its original destination. Remove the synthetic record with the data endpoint.

Historical HTML examples live in legacy-demos. The compatibility demo routes remain available. Keep them away from real leads. Do not present sample case studies as verified customer outcomes.
