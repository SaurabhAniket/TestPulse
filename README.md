# TestPulse

Self-hosted dashboard that turns CI test results into a release-readiness call: pass-rate and duration trends, flakiness scores, and per-build environment metadata next to failure artifacts.

    pip install -r requirements.txt
    uvicorn main:app --port 8000
    python seed.py            # optional demo data, then open http://localhost:8000

## Webhook: `POST /webhook/runs`

```json
{ "build_id": "4812", "suite": "web-e2e", "branch": "main", "commit_sha": "9f2c1ab...",
  "ci_url": "https://ci.example.com/builds/4812", "started_at": "2026-12-04T09:30:00Z", "duration_s": 312,
  "environment": { "browser": "Chrome", "browser_version": "126.0.6478", "os": "ubuntu-22.04" },
  "tests": [ { "name": "checkout::saves card", "status": "failed", "duration_ms": 5120, "retries": 1,
               "error": "TimeoutError ...", "artifacts": [ { "name": "trace", "url": "https://..." } ] } ] }
```

Only `build_id` and `tests[].name/status` are required. Statuses: `passed`, `failed` (anything unknown counts as failed), `skipped`. Re-sending the same `build_id` + `suite` replaces that run, so CI retries are safe.

Set `WEBHOOK_SECRET` to require `X-Signature: sha256=<HMAC-SHA256 of raw body>`. GitHub Actions step:

    - run: |
        SIG=$(openssl dgst -sha256 -hmac "$SECRET" -r results.json | cut -d' ' -f1)
        curl -fsS -X POST "$TESTPULSE_URL/webhook/runs" -H "Content-Type: application/json" -H "X-Signature: sha256=$SIG" --data-binary @results.json

(Convert your runner's report, e.g. Playwright/JUnit/pytest-json, to this shape in a small step before posting.)

## How the numbers work

- **Flake score** = (pass/fail flips + passes that needed a retry) / runs seen, over the last `FLAKY_WINDOW` (30) runs; needs 3+ runs. A test is "flaky" at score >= `FLAKY_MIN_SCORE` (0.05). A test that fails once and stays failed is a regression, not a flake.
- **Verdict**: *Hold* if any failing test has no flake history or pass rate < `READY_THRESHOLD` (0.98); *Ship with caution* if only known-flaky tests failed; otherwise *Clear to ship*.
- Data lives in SQLite (`DB_PATH`, default `testpulse.db`). Charts and UI are dependency-free, so it works air-gapped.
