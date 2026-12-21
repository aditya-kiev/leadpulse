# LeadPulse release baseline

## Reproduction

Base 405b760. On a clean Python 3.12.10 virtual environment install requirements.txt and ruff==0.17.8. The clean reinstall resolved bcrypt 4.3.0. Run disposable PostgreSQL 16 and Redis 7 under Compose, binding only 127.0.0.1. Use fresh databases with no live tenants or worker. Set DATABASE_URL and TEST_DATABASE_URL to the same disposable asyncpg URL and REDIS_URL to the disposable Redis URL. Do not load customer .env files.

Run once in a single release job before starting app or worker replicas. Never migrate from each worker. For CI the service containers start empty per job.

```sh
python -m alembic upgrade head
python -m alembic check
ruff check
ruff format --check
python -m pytest -q --junitxml=junit.xml
python -m pytest -q -m real_infra
for i in $(seq 1 10); do
  python -m pytest -q app/tests/test_crm_worker.py::test_worker_drains_queued_push || exit 1
done
```

Local migration 001 through 004_password_reset_tokens completed without collision. Alembic detected no drift. JUnit is for synthetic CI inputs only.

Run | Passed | Warnings | Wall time
---|---:|---:|---:
Before | 366 | 421 | 99.96s
After, including service instrumentation | 370 | 371 | 43.19s

Timing is environment dependent. Remaining warnings include naive UTC and deprecated Redis close calls. Unawaited coroutine and pytest unraisable warnings now fail tests. SQLAlchemy add and buffered result methods are synchronous. Session mocks now reflect that. The CRM retry test uses an isolated queue key and passed ten separate invocations. The vertical-prompt test passed in the suite with graph cache reset, stub model and patched state load. Independent flake probability remains unverified.

## Coverage boundaries

The default conftest patches the model constructor in its library namespace (already imported aliases can require separate patches), database session factory, auth mode and four route limits. Tests can substitute their own factories. The real_infra marker keeps auth on and bypasses the default session and limit mocks. Four marked HTTP checks use real tenant keys, PostgreSQL and Redis for auth, isolation, persistent readback and tenant rate limiting. They substitute inference at run_agent, so they cannot prove provider behavior. No live AI, SMS or mail acceptance test.

A temporary observer recorded pytest node IDs on PostgreSQL before_cursor_execute and successful async Redis commands to the isolated port. Of 370 tests, 79 used SQL, 49 Redis and 24 both. Union 104. The remaining 266 are unit, mock-only or no observed service I/O. A connection alone does not prove that every assertion uses live dependencies. The four strict gates are a subset. Existing legacy mode and fake-limiter tests remain intact.

## Historical secret review

Gitleaks 8.30.1, redacted, full unshallowed history including all branch heads. 25 preexisting findings. The exact commit, file, rule and line inventory is in .gitleaksignore. These fingerprints apply only to historical occurrences. A new occurrence must fail. No path or rule is globally excluded.

- demo-insurance-pro.html and demo-realestate-pro.html line 478, 192593c5ef875fea031fc62abae4253f4cc19c27. Same hardcoded API key, removed in 53be3dfb9c82b0d696c428d3303832d33d8e8a83. No exact copy in current tracked files. Treat as exposed and rotate. Rotation UNVERIFIED.
- 22 test findings include encryption fixtures and synthetic redaction cases. One .env.example finding at 34314a16 line 47 was attributed to an empty example field by the scanner. No vendor credentials validated. Additional history pattern searches covered provider key prefixes, bearer literals, encoded keys and password assignments. Review scripts/onboard_client.py at 0d6aab9, scripts/backfill_tenants.py and app/api/auth.py at 9bc0397 and .env.example at 7ac2198 when rotating deployment credentials.
- A local mirror removed the two obsolete root-level demo paths. git fsck --full --strict passed, all-object byte search returned zero exact key matches and unfiltered Gitleaks results dropped to 23. The two older fix branch tips lose those files. Main, baseline, audit and release branch file trees are unchanged. No rewritten history was published. The mirror predates this PR. Refresh before any separately approved publication. After rewriting, review changed fingerprints instead of globally ignoring tests.

GitHub protection lookup returned 404 Branch not protected. Existing PR #2 should remain separate. Its meeting node derives confirmation locally and its migration also descends from 004. No merge or live release is implied by these checks.
