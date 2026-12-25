"""Operational jobs and publication."""
from __future__ import annotations
from runtrack.env import APP, DB, DASHBOARD, SHOPS_JSON, BANNED_JSON, log
from storage import storage_put
from runtrack.db import local_max_run_id, snapshot_count
from runtrack.heartbeat import read_heartbeat
from runtrack.archive import (expected_business_date, maybe_archive,
                              _retention_best_effort, _db_retention_best_effort)
from runtrack.storage_ops import _pull_if_remote_newer
from runtrack.ban import enforce_ban, apply_bans, prune_candidates
from runtrack.scraper import run_scraper
from runtrack.storage_ops import upload_db, job_pull as _job_pull
from runtrack import state
from common import now_jst


def _pre_run_pull() -> None:
    """Pull the remote DB if another writer is ahead; once per process.

    main() calls this before inserting the run_log row so the pull
    cannot erase the row. The job functions call it again at their
    start (direct callers still get the check), but that second call
    must not pull again: the heartbeat timestamp stays newer than the
    local DB's newest ok row until a run row survives to publish, so
    a second check would pull and erase the row main() just inserted
    (run ids then never advance).
    """
    if state.PRE_RUN_PULL_DONE:
        return
    pulled = _pull_if_remote_newer()
    state.PRE_RUN_PULL_DONE = True
    if pulled:
        log("pre-run: pulled remote DB before the run")

def _publish_unpublished_backlog() -> None:
    """Upload first when a previous run never reached publish.

    A run killed during upload (VM restart, 2026-12-25) leaves the
    local DB ahead of the heartbeat. Without this, those increments
    only go out if the NEXT scrape also succeeds; publishing the
    backlog first makes each run's data durable on its own. The
    heartbeat is deliberately not written here: it stays behind
    until a full job+publish completes, so a second kill simply
    repeats this idempotent upload next run.
    """
    try:
        payload = read_heartbeat()
        remote_id = int(payload["max_run_id"]) if payload else None
    except Exception as exc:
        log(f"backlog publish skipped (heartbeat unreadable: {exc})")
        return
    if remote_id is None:
        return
    # main() already inserted this run's row, so local == remote + 1
    # is the normal state; anything beyond that is unpublished backlog.
    current = state.CURRENT_RUN_ID or local_max_run_id()
    if remote_id < current - 1:
        log(f"backlog: heartbeat run_id {remote_id} is behind local "
            f"{current - 1}; publishing unpublished increments first")
        upload_db()


def _archive_best_effort():
    try:
        maybe_archive(now_jst())
    except Exception as exc:
        log(f"archive failed (job continues): {type(exc).__name__}: {exc}")


def job_pull() -> str:
    return _job_pull()

def job_prune() -> str:
    today_bd = expected_business_date(now_jst())
    candidates = prune_candidates(DB, today_bd)
    if candidates:
        apply_bans(candidates, today_bd)
        storage_put("shops.json", SHOPS_JSON)
        storage_put("banned_shops.json", BANNED_JSON)
    else:
        log("prune: no shops qualify for a ban")
    return f"banned={len(candidates)}"
def job_checkpoint() -> str:
    _pre_run_pull()
    _publish_unpublished_backlog()
    _archive_best_effort()
    before = snapshot_count(DB)
    run_scraper(["estama_scraper.py", "--all-shops", "--import-db"])
    run_scraper(["estama_tracker.py", "rollup"])  # refresh daily_cast_status
    after = snapshot_count(DB)
    log(f"checkpoint: snapshots {before} -> {after} (+{after - before})")
    if after <= before:
        # A quiet morning can legitimately import zero rows (2026-12-26
        # 08:12 JST on GHA: 74 shops patrolled, +0). Failing the job
        # left the heartbeat stale and looked like an outage; publish
        # anyway so the heartbeat detail carries the +0 as the signal.
        log("checkpoint: WARNING imported no new rows; publishing anyway")
    # Shrink before publish so the uploaded object (and the archive of
    # tomorrow) carry the bounded DB. The archive of the closed day has
    # already been written above.
    _db_retention_best_effort()
    return f"snapshots +{after - before} ({before} -> {after})"
def publish() -> dict:
    """Upload the DB, then best-effort dashboard/notify.

    Returns the uploaded snapshot's stats (snapshots, max_run_id,
    db_bytes) for the heartbeat.
    """
    uploaded = upload_db()
    try:
        run_scraper(["estama_tracker.py", "dashboard", "--out",
                     str(DASHBOARD)])
        storage_put("dashboard.html", DASHBOARD)
        log("publish: dashboard.html uploaded")
    except Exception as exc:
        log(f"publish: dashboard skipped: {exc}")
    try:
        run_scraper(["estama_tracker.py", "notify"])
    except Exception as exc:
        log(f"publish: notify skipped: {exc}")
    return uploaded


def job_ranking() -> str:
    _pre_run_pull()
    _publish_unpublished_backlog()
    _archive_best_effort()
    run_scraper(["ranking_scraper.py", "--area", "all", "--import-db",
                 "--save-json", "--sync-watchlist",
                 "--sync-max-rank", "30"], timeout=600)
    run_scraper(["estama_tracker.py", "rollup"])  # refresh daily_cast_status
    enforce_ban()   # a sync must never resurrect a banned shop
    banned = job_prune()  # daily: ban shops w/ 20+ observed days, zero sell-outs
    # shops.json is part of the deliverable too
    storage_put("shops.json", APP / "shops.json")
    log("ranking: shops.json uploaded")
    return f"ranking sync done; {banned}"
