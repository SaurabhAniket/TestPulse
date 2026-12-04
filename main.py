"""TestPulse: webhook ingest + release-readiness API. Run: uvicorn main:app --port 8000"""
import hashlib, hmac, json, os, sqlite3, statistics
from collections import defaultdict
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles

DB = os.getenv("DB_PATH", "testpulse.db")
SECRET = os.getenv("WEBHOOK_SECRET", "")                 # empty = signature check off
READY = float(os.getenv("READY_THRESHOLD", "0.98"))      # min pass rate to ship
WINDOW = int(os.getenv("FLAKY_WINDOW", "30"))            # runs of history per test
FLAKY_MIN = float(os.getenv("FLAKY_MIN_SCORE", "0.05"))
STATUS = {"passed": "passed", "pass": "passed", "ok": "passed", "success": "passed",
          "skipped": "skipped", "skip": "skipped", "pending": "skipped"}  # anything else = failed

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, build_id TEXT NOT NULL, suite TEXT NOT NULL,
  branch TEXT, commit_sha TEXT, ci_url TEXT, env TEXT, started_at TEXT, duration_s REAL,
  total INT, passed INT, failed INT, skipped INT, UNIQUE(build_id, suite));
CREATE TABLE IF NOT EXISTS results(id INTEGER PRIMARY KEY, run_id INT REFERENCES runs(id) ON DELETE CASCADE,
  test_key TEXT, name TEXT, status TEXT, duration_s REAL, retries INT, error TEXT, artifacts TEXT);
CREATE INDEX IF NOT EXISTS ix_res ON results(test_key, run_id);
"""

def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c

with db() as _c:
    _c.executescript(SCHEMA)

app = FastAPI(title="TestPulse")

def iso(s):
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if d.tzinfo is None: d = d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        d = datetime.now(timezone.utc)
    return d.astimezone(timezone.utc).isoformat(timespec="seconds")

@app.post("/webhook/runs", status_code=201)
async def ingest(req: Request):
    raw = await req.body()
    if SECRET:
        sig = req.headers.get("x-signature", "").removeprefix("sha256=")
        good = hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, good):
            raise HTTPException(401, "Invalid X-Signature")
    try:
        p = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "Body is not valid JSON")
    if not isinstance(p, dict) or not p.get("build_id") or not isinstance(p.get("tests"), list):
        raise HTTPException(422, "build_id and tests[] are required")
    suite = p.get("suite") or "default"
    rows = []
    for t in p["tests"]:
        if not isinstance(t, dict) or not t.get("name"): continue
        rows.append((f"{t.get('suite') or suite}::{t['name']}", t["name"],
                     STATUS.get(str(t.get("status", "")).lower(), "failed"),
                     float(t.get("duration_ms") or 0) / 1000, int(t.get("retries") or 0),
                     (t.get("error") or "")[:4000], json.dumps(t.get("artifacts") or [])))
    n = lambda s: sum(r[2] == s for r in rows)
    dur = p.get("duration_s") or sum(r[3] for r in rows)
    with db() as c:
        c.execute("DELETE FROM runs WHERE build_id=? AND suite=?", (str(p["build_id"]), suite))  # re-sends replace
        cur = c.execute("INSERT INTO runs(build_id,suite,branch,commit_sha,ci_url,env,started_at,duration_s,total,passed,failed,skipped)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (str(p["build_id"]), suite, p.get("branch"), p.get("commit_sha"), p.get("ci_url"),
                         json.dumps(p.get("environment") or {}), iso(p.get("started_at")), dur,
                         len(rows), n("passed"), n("failed"), n("skipped")))
        c.executemany("INSERT INTO results(run_id,test_key,name,status,duration_s,retries,error,artifacts) VALUES(?,?,?,?,?,?,?,?)",
                      [(cur.lastrowid, *r) for r in rows])
    return {"run_id": cur.lastrowid, "tests": len(rows)}

def flaky_stats(c, suite=None, branch=None):
    """Flake score = (pass/fail flips + passes that needed a retry) / runs seen, over the last WINDOW runs."""
    q = """SELECT test_key, status, retries FROM (
             SELECT r.test_key, r.status, r.retries,
                    ROW_NUMBER() OVER (PARTITION BY r.test_key ORDER BY ru.started_at DESC) rn
             FROM results r JOIN runs ru ON ru.id = r.run_id
             WHERE r.status != 'skipped' AND (:s IS NULL OR ru.suite = :s) AND (:b IS NULL OR ru.branch = :b))
           WHERE rn <= :w ORDER BY test_key, rn DESC"""
    hist = defaultdict(list)
    for r in c.execute(q, {"s": suite, "b": branch, "w": WINDOW}):
        hist[r["test_key"]].append((r["status"], r["retries"]))
    out = {}
    for k, h in hist.items():
        flips = sum(a[0] != b[0] for a, b in zip(h, h[1:]))
        retried = sum(s == "passed" and rt > 0 for s, rt in h)
        score = min(1.0, (flips + retried) / len(h)) if len(h) >= 3 else 0.0
        out[k] = {"test_key": k, "score": round(score, 3), "runs": len(h), "flips": flips, "retried_passes": retried,
                  "failures": sum(s == "failed" for s, _ in h), "flaky": score >= FLAKY_MIN and flips + retried > 0,
                  "history": "".join("p" if s == "passed" else "f" for s, _ in h[-12:])}
    return out

def run_row(r):
    d = dict(r)
    d["env"] = json.loads(d["env"] or "{}")
    d["pass_rate"] = round(d["passed"] / max(d["total"] - d["skipped"], 1), 4)
    return d

@app.get("/api/filters")
def filters():
    with db() as c:
        return {"suites": [r[0] for r in c.execute("SELECT DISTINCT suite FROM runs ORDER BY 1")],
                "branches": [r[0] for r in c.execute("SELECT DISTINCT branch FROM runs WHERE branch IS NOT NULL ORDER BY 1")]}

@app.get("/api/trends")
def trends(suite: str | None = None, branch: str | None = None, limit: int = 40):
    with db() as c:
        rows = c.execute("SELECT * FROM runs WHERE (:s IS NULL OR suite=:s) AND (:b IS NULL OR branch=:b) "
                         "ORDER BY started_at DESC LIMIT :l", {"s": suite, "b": branch, "l": limit}).fetchall()
    return [run_row(r) for r in reversed(rows)]

@app.get("/api/overview")
def overview(suite: str | None = None, branch: str | None = None):
    with db() as c:
        runs = c.execute("SELECT * FROM runs WHERE (:s IS NULL OR suite=:s) AND (:b IS NULL OR branch=:b) "
                         "ORDER BY started_at DESC LIMIT 20", {"s": suite, "b": branch}).fetchall()
        if not runs: return {"empty": True}
        latest = run_row(runs[0])
        flaky = flaky_stats(c, suite, branch)
        fails = [r["test_key"] for r in c.execute("SELECT test_key FROM results WHERE run_id=? AND status='failed'", (latest["id"],))]
    blockers = [k for k in fails if not flaky.get(k, {}).get("flaky")]
    if blockers or latest["pass_rate"] < READY:
        verdict = "hold"
        reason = (f"{len(blockers)} failing test(s) with no flake history" if blockers
                  else f"Pass rate {latest['pass_rate']:.1%} is below the {READY:.0%} bar")
    elif fails:
        verdict, reason = "caution", f"{len(fails)} failure(s), all with a flaky history. Re-run before sign-off."
    else:
        verdict, reason = "ship", "No failures in the latest run"
    prev = runs[1]["passed"] / max(runs[1]["total"] - runs[1]["skipped"], 1) if len(runs) > 1 else None
    med = statistics.median(r["duration_s"] for r in runs)
    return {"latest": latest, "verdict": verdict, "reason": reason, "blockers": blockers, "threshold": READY,
            "pass_delta": None if prev is None else round(latest["pass_rate"] - prev, 4),
            "duration_median": med, "flaky_count": sum(f["flaky"] for f in flaky.values())}

@app.get("/api/flaky")
def flaky(suite: str | None = None, branch: str | None = None):
    with db() as c:
        s = [f for f in flaky_stats(c, suite, branch).values() if f["flaky"]]
    return sorted(s, key=lambda f: -f["score"])[:50]

@app.get("/api/runs")
def runs(suite: str | None = None, branch: str | None = None, limit: int = 25):
    return trends(suite, branch, limit)[::-1]

@app.get("/api/runs/{run_id}")
def run_detail(run_id: int):
    with db() as c:
        r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not r: raise HTTPException(404, "Run not found")
        fl = flaky_stats(c, r["suite"])
        res = [dict(x) for x in c.execute("SELECT * FROM results WHERE run_id=? AND status!='passed' ORDER BY status, name", (run_id,))]
    for x in res:
        x["artifacts"] = json.loads(x["artifacts"] or "[]")
        x["flaky"] = fl.get(x["test_key"], {}).get("flaky", False)
        x["flake_score"] = fl.get(x["test_key"], {}).get("score", 0)
    return {"run": run_row(r), "results": res}

app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static"), html=True))
