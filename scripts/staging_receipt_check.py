"""Run only against a controlled staging tenant. No visitor addresses in reports."""

import argparse
import math
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4, UUID
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parents[1] / "docs" / "receipts"
DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def config(env):
    values = [
        env.get("STAGING_" + key, "").strip()
        for key in ("BASE_URL", "WIDGET_KEY", "ADMIN_TOKEN", "TEST_DOMAIN")
    ]
    base, widget, admin, domain = values
    url = urlsplit(base)
    if (
        not all(values)
        or not DOMAIN.fullmatch(domain.lower())
        or url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or "\\" in base
        or any(c.isspace() for c in base + widget + admin)
    ):
        raise ValueError("Invalid settings")
    return base.rstrip("/"), widget, admin, domain.lower()


def now():
    return datetime.now(timezone.utc)


def lookup(client, headers, rid):
    matches = []
    for offset in range(0, 10000, 100):
        response = client.get(
            "/callbacks", headers=headers, params={"limit": 100, "offset": offset}
        )
        response.raise_for_status()
        page = response.json()
        if not isinstance(page, list):
            raise ValueError("Unexpected staff response")
        matches.extend(row for row in page if row["request_id"] == rid)
        if len(page) < 100 or matches:
            return matches
    raise ValueError("Request outside staging search window")


def check_one(client, widget, staff, domain, drill, seen, restore):
    if not DOMAIN.fullmatch(domain):
        raise ValueError("Invalid test domain")
    rid = str(uuid4())
    body = dict(
        request_id=rid,
        email=f"receipt-{rid}@{domain}",
        contact_permission=True,
        message="Synthetic receipt check",
    )
    eastern = ZoneInfo("America/New_York")
    start = time.monotonic()
    stamp = now()
    row = dict(
        id=rid,
        submitted=stamp.isoformat(),
        local=stamp.astimezone().isoformat(),
        eastern=stamp.astimezone(eastern).isoformat(),
        api="-",
        provider="unknown",
        accepted="-",
        seconds=None,
        duplicate=False,
        missing=True,
        ok=False,
    )
    try:
        for i in range(2 if drill == "replay" else 1):
            response = client.post("/webhook/callback", headers=widget, json=body)
            response.raise_for_status()
            if not i:
                row["api"] = now().isoformat()
            reply = response.json()
            if reply.get("request_id") != rid or reply.get("received") is not True:
                return row
        if drill == "provider-down":
            pending = lookup(client, staff, rid)
            if (
                len(pending) != 1
                or pending[0]["status"] != "pending"
                or pending[0].get("provider_message_id")
                or pending[0]["attempts"] != 1
            ):
                return row
            row["provider"] = "pending"
            if not restore():
                return row
            callback_id = UUID(pending[0]["id"])
            client.post(f"/callbacks/{callback_id}/retry", headers=staff).raise_for_status()
        while True:
            matches = lookup(client, staff, rid)
            if len(matches) > 1:
                row["duplicate"] = True
                return row
            if matches:
                item = matches[0]
                provider = item.get("provider_status")
                row["provider"] = (
                    provider
                    if provider
                    in {
                        "provider_accepted",
                        "pending",
                        "unknown",
                        "stub",
                        "timeout",
                        "throttled",
                        "rejected",
                        "missing_admin",
                        "in_progress",
                        "unavailable",
                        "rate_limited",
                    }
                    else "unknown"
                )
                if item["status"] == "accepted":
                    record = item.get("provider_message_id")
                    if (
                        not isinstance(record, str)
                        or not record.strip()
                        or not item.get("accepted_at")
                    ):
                        return row
                    accepted = datetime.fromisoformat(item["accepted_at"])
                    seconds = (accepted - stamp).total_seconds()
                    expected = 2 if drill == "provider-down" else 1
                    row.update(
                        accepted=accepted.isoformat(),
                        seconds=seconds,
                        missing=False,
                        duplicate=record in seen or item["attempts"] > expected,
                    )
                    seen.add(record)
                    row["ok"] = (
                        not row["duplicate"]
                        and row["provider"] == "provider_accepted"
                        and item["attempts"] == expected
                        and 0 <= seconds <= 60
                        and time.monotonic() - start <= 60
                    )
                    return row
                if item["status"] == "failed":
                    return row
            if time.monotonic() - start >= 60:
                return row
            time.sleep(1)
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return row


def summarize(rows, drill):
    latencies = sorted(r["seconds"] for r in rows if r["seconds"] is not None)

    def percentile(p):
        return f"{latencies[math.ceil(len(latencies) * p) - 1]:.3f}s" if latencies else "n/a"

    passed = bool(rows) and all(r["ok"] for r in rows)
    lines = [
        f"# {drill} · {'PASS' if passed else 'FAIL'}",
        "",
        "One acceptance means one application record with a unique provider ID. Confirm actual inbox count separately.",
        "",
        f"Requests {len(rows)} · duplicates or extra attempts {sum(r['duplicate'] for r in rows)} · missing {sum(r['missing'] for r in rows)}",
        f"Acceptance latency p50 {percentile(0.5)} · p95 {percentile(0.95)} · max {percentile(1)}",
        "",
        "| Request ID | Submitted UTC | API 2xx UTC | Accepted UTC | Provider | Seconds | One acceptance | Within target |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r['id']} | {r['submitted']} | {r['api']} | {r['accepted']} | {r['provider']} | {r['seconds']} | {not r['duplicate'] and not r['missing']} | {r['ok']} |"
        )
    if drill == "after-hours":
        lines.extend(["", "## Submission clocks", ""])
        lines.extend(f"- {r['id']} local {r['local']} US Eastern {r['eastern']}" for r in rows)
    return passed, "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=10)
    parser.add_argument(
        "--drill", choices=["normal", "replay", "after-hours", "provider-down"], default="normal"
    )
    args = parser.parse_args(argv)
    if args.count < 1:
        parser.error("Choose a positive request count")
    try:
        base, key, token, domain = config(os.environ)
    except ValueError:
        parser.error(
            "Set STAGING_BASE_URL, STAGING_WIDGET_KEY, STAGING_ADMIN_TOKEN and STAGING_TEST_DOMAIN. HTTPS and a bare test domain are required."
        )
    widget = {"X-Widget-Key": key}
    staff = {"Authorization": "Bearer " + token}

    def restored():
        return (
            input("Pending verified. Restore the staging provider, then enter RETRY: ") == "RETRY"
        )

    seen = set()
    rows = []
    with httpx.Client(base_url=base, timeout=12, follow_redirects=False, trust_env=False) as client:
        try:
            client.get("/callbacks", params={"limit": 1}, headers=staff).raise_for_status()
        except httpx.HTTPError:
            parser.error("Staging admin preflight failed. No requests sent.")
        for _ in range(args.count):
            if (
                args.drill == "provider-down"
                and input("Disable staging provider. Enter DOWN when ready: ") != "DOWN"
            ):
                parser.error("Provider drill cancelled")
            rows.append(check_one(client, widget, staff, domain, args.drill, seen, restored))
    passed, report = summarize(rows, args.drill)
    ROOT.mkdir(exist_ok=True, parents=True)
    with (ROOT / f"{now().date()}.md").open("a", encoding="utf8") as out:
        out.write(report + "\n")
    print(report)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
