"""What Gemini is doing right now, and what it did: for the live window and `bridge report`.

Jobs (researcher, reviewer, analyst, coder) already have their own job.json; the
time Gemini worked on a job is its `work_s` (added up per round when a run stops,
so the time a coder change waits for review does not count). Quick calls
(gemini_ask, gemini_image) run inside the MCP server and left no trace while they
ran, so each one gets a small file in ACTIVITY_DIR: written when it starts,
updated when it ends. A call whose process died is marked "lost". Only the newest
KEEP finished calls are kept; the shared log stays the full record.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import jobs, store

ACTIVITY_DIR = store.HOME / "activity"
KEEP = 50
SUMMARY_MAX = 160
MAX_DAYS = 3650
READABLE = {"APPROVE": "approved the change", "CHANGES_REQUESTED": "changes requested"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _short(text: str, limit: int = SUMMARY_MAX) -> str:
    text = " ".join("".join(c if c.isprintable() else " " for c in (text or "")).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _alive(pid) -> bool:
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except PermissionError:
        return True  # it exists, it is just not ours
    except (OSError, TypeError, ValueError):
        return False
    return True


def _write(entry: dict) -> None:
    store.ensure_dir(ACTIVITY_DIR)
    store.atomic_write(ACTIVITY_DIR / f"{entry['id']}.json", json.dumps(entry))


def _save_quietly(entry: dict, prune: bool = False) -> None:
    try:
        _write(entry)
        if prune:
            _prune()
    except OSError:
        pass  # visibility must never break the call itself


def _entry(kind: str, summary: str, model: str) -> dict:
    return {"id": secrets.token_hex(8), "kind": kind, "summary": _short(summary), "model": model,
            "status": "running", "started": _now(), "finished": None, "pid": os.getpid(), "detail": None}


def _end(entry: dict, status: str, extra: dict) -> None:
    detail = extra.get("detail")
    entry.update(status=status, finished=_now(), detail=_short(str(detail)) if detail else None)


@contextmanager
def track(kind: str, summary: str, model: str):
    """Record one quick Gemini call ('ask' or 'image') while it runs. The yielded dict
    may get a 'detail' (e.g. the image path); an exception marks the call failed."""
    entry = _entry(kind, summary, model)
    _save_quietly(entry)
    extra: dict = {}
    try:
        yield extra
    except BaseException:
        _end(entry, "failed", extra)
        _save_quietly(entry, prune=True)
        raise
    _end(entry, "done", extra)
    _save_quietly(entry, prune=True)


@asynccontextmanager
async def atrack(kind: str, summary: str, model: str):
    """track() for async code: the file work runs off the event loop."""
    entry = _entry(kind, summary, model)
    await asyncio.to_thread(_save_quietly, entry)
    extra: dict = {}
    try:
        yield extra
    except BaseException:
        _end(entry, "failed", extra)
        await asyncio.to_thread(_save_quietly, entry, True)
        raise
    _end(entry, "done", extra)
    await asyncio.to_thread(_save_quietly, entry, True)


def _read_calls() -> list[tuple[Path, dict]]:
    if not ACTIVITY_DIR.is_dir():
        return []
    found = []
    for p in ACTIVITY_DIR.glob("*.json"):
        try:
            e = json.loads(p.read_text())
            e["started"]  # noqa: B018 (must exist)
            e["status"]  # noqa: B018
        except (OSError, ValueError, KeyError, TypeError):
            continue
        found.append((p, e))
    return found


def _prune() -> None:
    """Keep the newest KEEP finished calls; never remove one that still runs."""
    done = [(e.get("finished") or e["started"], p) for p, e in _read_calls() if e["status"] != "running"]
    done.sort(reverse=True)
    for _, p in done[KEEP:]:
        try:
            p.unlink()
        except OSError:
            continue


def calls() -> list[dict]:
    """Quick calls, newest first. A running call whose process is gone is marked 'lost' for good."""
    found = []
    for p, e in _read_calls():
        if e["status"] == "running" and not _alive(e.get("pid")):
            e["status"] = "lost"
            try:
                store.atomic_write(p, json.dumps(e))  # so a reused pid cannot bring it back
            except OSError:
                pass
        found.append(e)
    found.sort(key=lambda e: e["started"], reverse=True)
    return found


def _seconds(start: str | None, end: str | None = None) -> int | None:
    try:
        a = datetime.fromisoformat(start)
        b = datetime.fromisoformat(end) if end else datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return None
    return max(0, int((b - a).total_seconds()))


def job_work_seconds(job: dict) -> int | None:
    """How long Gemini worked on a job, all rounds together (None when unknown)."""
    done = job.get("work_s")
    running = _seconds(job.get("started")) if job.get("status") == "running" else 0
    if done is None and not running:
        if job.get("status") in {"approved", "rejected"}:
            return None  # an older job: its finish time is when it was approved or rejected
        if job.get("started") and job.get("finished"):
            return _seconds(job["started"], job["finished"])
        return None
    return int(done or 0) + (running or 0)


def job_outcome(job: dict) -> str:
    """One word for what came of a finished job."""
    status = job.get("status")
    if job.get("role") == "coder":
        if status == "done":
            return "awaiting review" if jobs.awaiting_review(job) else "no changes"
        return status
    if status == "done" and job.get("role") == "reviewer":
        verdict = review_verdict(job)
        if verdict:
            return verdict
    return status


def review_verdict(job: dict) -> str | None:
    """APPROVE or CHANGES_REQUESTED from the last line of a reviewer's answer, if there."""
    try:
        with open(jobs.job_dir(job["id"]) / "result.md", "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 400))
            tail = f.read().decode(errors="ignore")
    except (OSError, ValueError, KeyError):
        return None
    for line in reversed(tail.strip().splitlines()):
        line = line.strip().strip("*").strip()
        if line.upper().startswith("VERDICT:"):
            word = line.split(":", 1)[1].strip().strip("*").strip().upper()
            return word if word in READABLE else None
    return None


def _job_row(job: dict, with_outcome: bool) -> dict:
    active = job["status"] in jobs.ACTIVE
    return {
        "id": job["id"], "kind": job["role"], "summary": _short(job.get("task", "")),
        "model": job.get("model"), "status": job["status"],
        "outcome": job_outcome(job) if with_outcome and not active else None,
        "started": job.get("started") or job.get("created"), "finished": job.get("finished"),
        "elapsed_s": job_work_seconds(job), "round": job.get("round") or 1,
        "branch": job.get("branch"), "review": (job.get("review") or {}).get("spec"), "detail": None,
    }


def _call_row(call: dict) -> dict:
    running = call["status"] == "running"
    return {
        "id": call["id"], "kind": call["kind"], "summary": call.get("summary", ""),
        "model": call.get("model"), "status": call["status"],
        "outcome": None if running else call["status"],
        "started": call["started"], "finished": call.get("finished"),
        "elapsed_s": _seconds(call["started"], call.get("finished")) if running or call.get("finished") else None,
        "round": 1, "branch": None, "review": None,
        "detail": Path(call["detail"]).name if call.get("detail") and call["kind"] == "image" else None,
    }


def live(recent: int = 6) -> dict:
    """What runs now and what finished last, for the live window."""
    all_jobs = jobs.list_jobs(None) if jobs.JOBS_DIR.exists() else []
    active = [j for j in all_jobs if j["status"] in jobs.ACTIVE]
    finished = [j for j in all_jobs if j["status"] not in jobs.ACTIVE]
    all_calls = calls()
    running = ([_job_row(j, False) for j in active]
               + [_call_row(c) for c in all_calls if c["status"] == "running"])
    running.sort(key=lambda r: r["started"] or "")
    # newest finished first; outcomes (which read files) only for the ones shown
    done = ([(j.get("finished") or j.get("created") or "", "job", j) for j in finished]
            + [(c.get("finished") or c["started"], "call", c) for c in all_calls if c["status"] != "running"])
    done.sort(key=lambda t: t[0], reverse=True)
    shown = [_job_row(x, True) if kind == "job" else _call_row(x) for _, kind, x in done[:recent]]
    return {"enabled": store.is_enabled(), "running": running, "recent": shown}


def check_days(days) -> int:
    try:
        days = int(days)
    except (TypeError, ValueError):
        raise ValueError("days must be a whole number.") from None
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days must be between 1 and {MAX_DAYS}.")
    return days


def report(days: int = 30) -> dict:
    """Gemini's share over the last `days` days: jobs still kept, plus questions and images."""
    days = check_days(days)
    since = datetime.now(timezone.utc) - timedelta(days=days)

    def recent(stamp: str | None) -> bool:
        try:
            return datetime.fromisoformat(stamp) >= since
        except (TypeError, ValueError):
            return False

    roles: dict[str, dict] = {}
    seconds = 0
    for job in (jobs.list_jobs(None) if jobs.JOBS_DIR.exists() else []):
        if not recent(job.get("created")):
            continue
        r = roles.setdefault(job["role"], {"total": 0, "outcomes": {}})
        r["total"] += 1
        outcome = "running" if job["status"] in jobs.ACTIVE else job_outcome(job)
        outcome = READABLE.get(outcome, outcome)
        r["outcomes"][outcome] = r["outcomes"].get(outcome, 0) + 1
        seconds += job_work_seconds(job) or 0
    asks = images = 0
    try:
        for e in store.read_all():
            if e.get("from") == "claude" and recent(e.get("ts")):
                asks += (e.get("text") or "").startswith("[question for Gemini]")
    except (OSError, ValueError):
        pass
    # images: the files the bridge saved (also those made outside a Claude session)
    from .gemini import IMAGE_DIR, IMAGE_SUFFIXES
    if IMAGE_DIR.is_dir():
        for f in IMAGE_DIR.iterdir():
            try:
                if f.suffix.lower() in IMAGE_SUFFIXES and f.stat().st_mtime >= since.timestamp():
                    images += 1
            except OSError:
                continue
    for c in calls():
        if recent(c.get("started")) and c.get("finished"):
            seconds += _seconds(c["started"], c["finished"]) or 0
    return {"days": days, "roles": roles, "asks": asks, "images": images, "gemini_seconds": seconds,
            "jobs_total": sum(r["total"] for r in roles.values())}


def report_text(r: dict) -> str:
    lines = [f"Gemini's share, last {r['days']} days"]
    lines.append(f"  quick questions (gemini_ask): {r['asks']}")
    lines.append(f"  images (gemini_image):        {r['images']}")
    lines.append(f"  jobs:                         {r['jobs_total']}")
    for role in sorted(r["roles"]):
        info = r["roles"][role]
        parts = ", ".join(f"{n} {k}" for k, n in sorted(info["outcomes"].items(), key=lambda kv: -kv[1]))
        lines.append(f"    {role:10} {info['total']:3}  ({parts})")
    mins = r["gemini_seconds"] // 60
    lines.append(f"  time Gemini worked:           {mins // 60} h {mins % 60} min")
    lines.append(f"Not counted: jobs removed by `bridge clean`; for quick calls only the last {KEEP}. "
                 "Questions come from the log, images from ~/.ai-bridge/images.")
    return "\n".join(lines)


def provenance_file(image_path: str | Path, info: dict) -> Path:
    """Write <image>.provenance.json next to a Gemini image. The image bytes stay untouched:
    Google's own Content Credentials (C2PA) in the file would break if we edited it."""
    path = Path(image_path)
    side = path.with_name(path.name + ".provenance.json")
    store.atomic_write(side, json.dumps(info, indent=2, ensure_ascii=False))
    return side


def has_content_credentials(data: bytes) -> bool:
    """Whether the image carries a C2PA manifest (Content Credentials), as Gemini's do."""
    return b"c2pa" in data[:65536] or b"c2pa" in data[-65536:]
