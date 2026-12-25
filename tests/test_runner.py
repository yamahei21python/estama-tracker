"""Tests for runner.py safeguards: DB verification, business-date
archive, staged upload promotion, and the single-instance lock.

Self-contained: builds a tiny DB from schema.sql in a temp dir.
Run: python3 tests/test_runner.py
"""
import atexit
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
SCRATCH = Path(tempfile.mkdtemp(prefix="estama-runner-test-"))
atexit.register(shutil.rmtree, SCRATCH, True)
JST = ZoneInfo("Asia/Tokyo")

(SCRATCH / "app").mkdir(parents=True)
os.environ["ESTAMA_VM_BASE"] = str(SCRATCH)

sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("runner", ROOT / "runner.py")
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)

import runtrack.env as rt_env  # noqa: E402
import runtrack.archive as rt_arc  # noqa: E402

# tiny DB: 2 shops, 3 snapshot rows on business date 2026-10-26
db = SCRATCH / "app" / "estama.db"
con = sqlite3.connect(db)
con.executescript((ROOT / "app" / "schema.sql").read_text())
con.execute("INSERT INTO shops VALUES (1, '店A', '梅田', NULL, NULL)")
con.execute("INSERT INTO shops VALUES (2, '店B', '難波', NULL, NULL)")
for i, cast in enumerate(("a", "b", "c")):
    con.execute(
        "INSERT INTO snapshots (shop_id, cast_name, status_norm, target_date,"
        " fetched_time) VALUES (1, ?, 'available', '2026-10-26', ?)",
        (cast, f"1{i}:00"))
con.commit()
con.close()
(SCRATCH / "app" / "shops.json").write_text('{"shops": []}')

from harness import check, fails  # noqa: E402


stats = r.verify_db(db)
check("verify ok on good DB", stats["shops"] == 2 and stats["snapshots"] == 3)

bad = SCRATCH / "app" / "bad.db"
data = bytearray(db.read_bytes())
for i in range(100, 400):
    data[i] = 0xFF
bad.write_bytes(bytes(data))
try:
    r.verify_db(bad)
    check("verify refuses corrupt DB", False)
except Exception:
    check("verify refuses corrupt DB", True)

now = datetime(2026, 10, 27, 10, 0, tzinfo=JST)
key = r.maybe_archive(now)
check("archive fires for closed business date", key == "archive/estama-2026-10-26.db")
check("archive object exists", (SCRATCH / "r2_local" / "archive" / "estama-2026-10-26.db").exists())
check("archive fires only once", r.maybe_archive(now) is None)
early = datetime(2026, 10, 26, 4, 0, tzinfo=JST)
check("no archive before the flip", r.maybe_archive(early) is None)

# a site flip before the last checkpoint leaves rows for BOTH the closed
# day and the new business date in the DB; MAX(target_date) is then the
# new date, so the archive must key on expected-1, never on MAX
flip_db = SCRATCH / "app" / "flip.db"
con = sqlite3.connect(flip_db)
con.executescript((ROOT / "app" / "schema.sql").read_text())
con.execute("INSERT INTO shops VALUES (1, '店A', '梅田', NULL, NULL)")
for d in ("2026-10-26", "2026-10-27"):
    con.execute(
        "INSERT INTO snapshots (shop_id, cast_name, status_norm,"
        " target_date, fetched_time) VALUES (1, 'a', 'available', ?, '10:00')",
        (d,))
con.commit()
con.close()
orig_db, orig_state = rt_env.DB, rt_env.STATE_FILE
rt_env.DB = flip_db
rt_env.STATE_FILE = SCRATCH / "archive_state_flip.json"
# archive モジュールは import 時に binding されるので直接 patch
orig_arc_db, orig_arc_state = rt_arc.DB, rt_arc.STATE_FILE
rt_arc.DB = flip_db
rt_arc.STATE_FILE = SCRATCH / "archive_state_flip.json"
try:
    key_flip = r.maybe_archive(now)
finally:
    rt_env.DB, rt_env.STATE_FILE = orig_db, orig_state
    rt_arc.DB, rt_arc.STATE_FILE = orig_arc_db, orig_arc_state
check("archive keys on closed date even after a site flip",
      key_flip == "archive/estama-2026-10-26.db")
check("archive records the closed date in state", json.loads(
    (SCRATCH / "archive_state_flip.json").read_text()
)["last_archived"] == "2026-10-26")

r.upload_db()
live = SCRATCH / "r2_local" / "estama.db"
check("live key exists after upload", live.exists())
check("upload writes the live DB only (one object, no staging key)",
      sorted(p.name for p in (SCRATCH / "r2_local").iterdir())
      == ["archive", "estama.db"])
con = sqlite3.connect(live)
check("uploaded DB readable with 3 rows",
      con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 3)
con.close()

# upload_db: a failed post-write verification retries once, then
# restores the previous live blob so the branch never keeps a bad DB.
import runtrack.storage_ops as sto  # noqa: E402
import runtrack.heartbeat as rt_hb  # noqa: E402
from runtrack.db import local_max_run_id as rt_local_max_run_id  # noqa: E402
puts, restores = [], []
orig = (sto.backend_name, sto.storage_put, sto.storage_verify,
        sto.gh_live_blob, sto.gh_restore)
sto.backend_name = lambda: "github"
sto.storage_put = lambda key, f: puts.append(key)
sto.storage_verify = lambda key, f: False
sto.gh_live_blob = lambda key: "prevsha"
sto.gh_restore = lambda key, sha: restores.append((key, sha))
try:
    r.upload_db()
    check("upload raises when verification keeps failing", False)
except IOError:
    check("upload raises when verification keeps failing", True)
finally:
    (sto.backend_name, sto.storage_put, sto.storage_verify,
     sto.gh_live_blob, sto.gh_restore) = orig
check("failed verification retries the upload once",
      puts == ["estama.db", "estama.db"])
check("failed verification restores the previous live blob",
      restores == [("estama.db", "prevsha")])

# no previous blob (first publish ever): the bad live key is deleted so
# the next run does not mistake an unverifiable object for a good one
deletes = []
orig = (sto.backend_name, sto.storage_put, sto.storage_verify,
        sto.gh_live_blob, sto.gh_restore, sto.storage_delete)
sto.backend_name = lambda: "github"
sto.storage_put = lambda key, f: None
sto.storage_verify = lambda key, f: False
sto.gh_live_blob = lambda key: None
sto.gh_restore = lambda key, sha: None
sto.storage_delete = lambda key: deletes.append(key)
try:
    r.upload_db()
    check("upload raises (no previous blob)", False)
except IOError:
    check("upload raises (no previous blob)", True)
finally:
    (sto.backend_name, sto.storage_put, sto.storage_verify,
     sto.gh_live_blob, sto.gh_restore, sto.storage_delete) = orig
check("failed verification with no previous blob deletes the live key",
      deletes == ["estama.db"])

holder = subprocess.Popen(
    [sys.executable, "-c",
     f"import fcntl,time; f=open({str(SCRATCH / 'runner.lock')!r},'w');"
     " fcntl.flock(f, fcntl.LOCK_EX); print('locked', flush=True); time.sleep(8)"],
    stdout=subprocess.PIPE, text=True)
# wait for the holder to actually own the lock instead of sleeping a
# fixed second: same guarantee, no idle time in the suite
assert holder.stdout.readline().strip() == "locked", "lock holder did not start"
env = dict(os.environ, ESTAMA_VM_BASE=str(SCRATCH))
p = subprocess.run([sys.executable, str(ROOT / "runner.py"), "checkpoint"],
                   capture_output=True, text=True, env=env, timeout=30)
check("overlap run exits 0 with SKIP", p.returncode == 0 and "SKIP" in p.stdout)
holder.terminate()
holder.wait(timeout=10)

# run_log: SKIP does not write a run_log row (permanent fix round 2)
con = sqlite3.connect(db)
rows_after_skip = con.execute(
    "SELECT job, status, detail FROM run_log ORDER BY run_id").fetchall()
check("SKIP does not write run_log",
      not any(r[0] == "checkpoint" and r[1] == "skip" for r in rows_after_skip))
con.close()

# run_log open/close lifecycle
con = sqlite3.connect(db)
rid = r.run_log_open("prune")
r.run_log_close(rid, "ok", "banned=0")
row = con.execute(
    "SELECT job, status, detail, finished_at FROM run_log WHERE run_id=?",
    (rid,)).fetchone()
check("run_log open/close lifecycle",
      row[0] == "prune" and row[1] == "ok" and row[2] == "banned=0"
      and row[3] is not None)
con.close()

# publish failure after a good job: the run row must say fail (the
# artifact is stale) and main() must exit non-zero for cron
orig = (r.JOBS, r.publish, sys.argv)
# Patch the registry, not the raw function: main() dispatches by JOBS.
r.JOBS = {**r.JOBS,
          "checkpoint": r.Job(lambda: "snapshots +1", True)}
r.publish = lambda: (_ for _ in ()).throw(IOError("boom"))
sys.argv = ["runner.py", "checkpoint"]
try:
    rc = r.main()
finally:
    r.JOBS, r.publish, sys.argv = orig
con = sqlite3.connect(db)
st = con.execute("SELECT status, detail FROM run_log"
                 " ORDER BY run_id DESC LIMIT 1").fetchone()
con.close()
check("publish failure exits 1 and marks the run fail",
      rc == 1 and st[0] == "fail" and "publish failed" in st[1])

# scrape_log: per-shop audit links back to its run via ESTAMA_RUN_ID
sys.path.insert(0, str(ROOT / "app"))
from common import log_scrape  # noqa: E402

os.environ["ESTAMA_RUN_ID"] = str(rid)
log_scrape(db, 40900, "ok", 42)
log_scrape(db, 39488, "fail", 0, "HTTP 503")
os.environ.pop("ESTAMA_RUN_ID")
log_scrape(db, 30039, "empty", 0)
con = sqlite3.connect(db)
rows = con.execute(
    "SELECT run_id, shop_id, status, rows, detail FROM scrape_log"
    " ORDER BY log_id").fetchall()
check("scrape_log links run + records outcomes",
      rows[0][0] == rid and rows[0][1] == 40900 and rows[0][3] == 42
      and rows[1][2] == "fail" and "503" in rows[1][4]
      and rows[2][0] is None and rows[2][2] == "empty")
con.close()

# heartbeat stats come from the uploaded snapshot, not the local DB
# (2026-12-13 deadlock: a local-only run_log row pushed the heartbeat
# ahead of the published DB and the guard refused every later upload)
captured = {}
orig_put = rt_hb.storage_put
rt_hb.storage_put = lambda key, path: captured.update(
    json.loads(Path(path).read_text()))
try:
    rt_hb.write_heartbeat(
        "checkpoint", "uploaded stats",
        uploaded={"max_run_id": 999, "snapshots": 12345, "db_bytes": 678})
finally:
    rt_hb.storage_put = orig_put
check("heartbeat carries uploaded snapshot stats",
      captured.get("max_run_id") == 999
      and captured.get("snapshots") == 12345
      and captured.get("db_bytes") == 678)
check("verify_db stats include max_run_id of that file",
      r.verify_db(db)["max_run_id"] == rt_local_max_run_id())

# pre-run pull check runs once per process: main() checks before
# run_log_open, the job's own call must not pull again and erase the row
import runtrack.jobs as rt_jobs  # noqa: E402
import runtrack.state as rt_state  # noqa: E402
pull_checks = []
orig_pull_check = rt_jobs._pull_if_remote_newer
rt_jobs._pull_if_remote_newer = lambda: pull_checks.append(1) or True
rt_state.PRE_RUN_PULL_DONE = False
try:
    rt_jobs._pre_run_pull()
    rt_jobs._pre_run_pull()
finally:
    rt_jobs._pull_if_remote_newer = orig_pull_check
    rt_state.PRE_RUN_PULL_DONE = False
check("pre-run pull check runs once per process", len(pull_checks) == 1)

# pull must not leave a stale -journal beside the replaced DB: a hot
# journal from a killed run rolls back onto the new file and truncates
# it (2026-12-22 outage). Old DB + sidecars are quarantined, not lost.
from runtrack.db import local_db_state  # noqa: E402
check("local_db_state ok/missing/unreadable",
      local_db_state(db) == "ok"
      and local_db_state(SCRATCH / "app" / "nope.db") == "missing"
      and local_db_state(bad) == "unreadable")
Path(str(db) + "-journal").write_bytes(b"stale journal")
sto.job_pull()
check("pull removes stale journal from beside the DB",
      not Path(str(db) + "-journal").exists())
quarantined = sorted((SCRATCH / "staging").glob("estama-quarantine-*.db"))
check("pull quarantines old DB with its journal",
      len(quarantined) == 1
      and Path(str(quarantined[0]) + "-journal").exists())
check("pulled DB intact after replace", local_db_state(db) == "ok")

# an unreadable local DB recovers via pull instead of being treated as
# empty (run_id 0) and overwritten hourly
db.write_bytes(b"not a database" * 100)
check("corrupt local DB reads unreadable", local_db_state(db) == "unreadable")
check("pre-run pull recovers unreadable local DB",
      sto._pull_if_remote_newer() is True and local_db_state(db) == "ok")
check("corrupt local DB quarantined on recovery",
      len(sorted((SCRATCH / "staging").glob("estama-quarantine-*.db"))) == 2)

# a previous run killed during upload leaves heartbeat behind local;
# the next job publishes that backlog before scraping (2026-12-25)
backlog_uploads = []
orig_hb_read, orig_upload = rt_jobs.read_heartbeat, rt_jobs.upload_db
rt_jobs.upload_db = lambda: backlog_uploads.append(1) or {}
try:
    rt_state.CURRENT_RUN_ID = 10
    rt_jobs.read_heartbeat = lambda: {"max_run_id": 9}
    rt_jobs._publish_unpublished_backlog()
    check("no backlog publish when heartbeat is current",
          backlog_uploads == [])
    rt_jobs.read_heartbeat = lambda: {"max_run_id": 7}
    rt_jobs._publish_unpublished_backlog()
    check("backlog published when heartbeat lags local runs",
          backlog_uploads == [1])
finally:
    rt_jobs.read_heartbeat, rt_jobs.upload_db = orig_hb_read, orig_upload
    rt_state.CURRENT_RUN_ID = None

# a zero-row checkpoint (quiet morning) publishes instead of failing
counts = iter([100, 100])
saved = {k: getattr(rt_jobs, k) for k in
         ("_pre_run_pull", "_publish_unpublished_backlog",
          "_archive_best_effort", "snapshot_count", "run_scraper",
          "_db_retention_best_effort")}
try:
    rt_jobs._pre_run_pull = lambda: None
    rt_jobs._publish_unpublished_backlog = lambda: None
    rt_jobs._archive_best_effort = lambda: None
    rt_jobs.snapshot_count = lambda db: next(counts)
    rt_jobs.run_scraper = lambda *a, **k: None
    rt_jobs._db_retention_best_effort = lambda: None
    detail = rt_jobs.job_checkpoint()
    check("zero-row checkpoint returns +0 detail",
          detail == "snapshots +0 (100 -> 100)")
finally:
    for k, v in saved.items():
        setattr(rt_jobs, k, v)

print("\nRESULT:", "ALL PASS" if not fails else f"FAILURES: {fails}")
sys.exit(1 if fails else 0)
