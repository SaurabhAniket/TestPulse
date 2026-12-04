"""Post demo CI runs to a local TestPulse. Usage: python seed.py [http://localhost:8000]"""
import hashlib, hmac, json, os, random, sys, urllib.request
from datetime import datetime, timedelta, timezone
URL = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000") + "/webhook/runs"
SECRET = os.getenv("WEBHOOK_SECRET", "")
random.seed(7)
FLAKY = {"checkout::applies promo code": .22, "search::autocomplete shows suggestions": .15, "upload::large file progress": .12}
TESTS = {"web-e2e": ["login::valid user", "login::locked account", "checkout::applies promo code", "checkout::saves card",
                      "search::autocomplete shows suggestions", "upload::large file progress", "profile::edit avatar", "cart::remove item"],
         "api": [f"api::endpoint_{i}" for i in range(10)]}
BUILDS, now = 36, datetime.now(timezone.utc)
for b in range(BUILDS):
    last = b == BUILDS - 1
    for suite, names in TESTS.items():
        tests = []
        for n in names:
            bad = random.random() < FLAKY.get(n, 0.004)
            retried = bad and random.random() < .5
            t = {"name": n, "status": "failed" if bad and not retried else "passed", "duration_ms": random.randint(300, 9000),
                 "retries": 1 if retried else 0}
            if t["status"] == "failed":
                t["error"] = "TimeoutError: element #pay-now not visible after 5000ms\n  at checkout.spec.ts:42"
                t["artifacts"] = [{"name": "trace.zip", "url": "https://ci.example.com/artifacts/trace.zip"},
                                  {"name": "screenshot", "url": "https://placehold.co/400x240.png?text=failure"}]
            tests.append(t)
        if last and suite == "web-e2e":   # a real regression on the newest build
            tests[6].update(status="failed", error="AssertionError: expected avatar upload to return 200, got 500", artifacts=[])
        body = json.dumps({"build_id": str(4800 + b), "suite": suite, "branch": "main" if b % 5 else "release/2.4",
            "commit_sha": hashlib.sha1(str(b).encode()).hexdigest(), "ci_url": "https://ci.example.com/builds/%d" % (4800 + b),
            "started_at": (now - timedelta(hours=(BUILDS - b) * 6)).isoformat(),
            "duration_s": 240 + b * 2 + random.randint(-20, 40) if suite == "web-e2e" else 45 + random.randint(-5, 8),
            "environment": {"browser": "Chrome", "browser_version": "126.0.%d" % (6478 + b // 6), "os": "ubuntu-22.04", "node": "20.14"},
            "tests": tests}).encode()
        h = {"Content-Type": "application/json"}
        if SECRET: h["X-Signature"] = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        urllib.request.urlopen(urllib.request.Request(URL, body, h)).read()
print("seeded", BUILDS * len(TESTS), "runs")
