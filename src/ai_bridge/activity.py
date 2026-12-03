"""What Gemini is doing right now, and what it did: for the live window and `bridge report`.

Jobs (researcher, reviewer, analyst, coder) already have their own job.json. Quick
calls (gemini_ask, gemini_image) run inside the MCP server and left no trace while
they ran, so each one gets a small file in ACTIVITY_DIR: written when it starts,
updated when it ends. A call whose process died is shown as "lost", not as running.
Only the newest KEEP files are kept; the shared log stays the full record.
"""
from __future__ import annotations

import json
import os
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import jobs, store

ACTIVITY_DIR = store.HOME / "activity"
KEEP = 50
SUMMARY_MAX = 160
STEP_MAX = 200


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _short(text: str, limit: int = SUMMARY_MAX) -> str:
    text = " ".join("".join(c if c.isprintable() else " " for c in (text or "")).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def _write(entry: dict) -> None:
    store.ensure_dir(ACTIVITY_DIR)
    store.atomic_write(ACTIVITY_DIR / f"{entry['id']}.json", json.dumps(entry))


@contextmanager
def track(kind: str, summary: str, model: str):
    """Record one quick Gemini call ('ask' or 'image') while it runs. The yielded dict
    may get a 'detail' (e.g. the image path); an exception marks the call failed."""
    entry = {"id": secrets.token_hex(8), "kind": kind, "summary": _short(summary), "model": model,
             "status": "running", "started": _now(), "finished": None, "pid": os.getpid(), "detail": None}
    try:
        _write(entry)
    except OSError:
        pass  # visibility must never break the call itself
    extra: dict = {}
    try:
        yield extra
    except BaseException:
        entry.update(status="failed", finished=_now(), detail=_short(str(extra.get("detail") or "")) or None)
        _save_quietly(entry)
        raise
    entry.update(status="done", finished=_now(), detail=_short(str(extra.get("detail") or "")) or None)
    _save_quietly(entry)


def _save_quietly(entry: dict) -> None:
    try:
        _write(entry)
        _prune()
    except OSError:
        pass


def _prune() -> None:
    files = sorted(ACTIVITY_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in files[KEEP:]:
        p.unlink(missing_ok=True)


def calls() -> list[dict]:
    """Quick calls, newest first; a running call whose process is gone becomes 'lost'."""
    if not ACTIVITY_DIR.is_dir():
        return []
    found = []
    for p in ACTIVITY_DIR.glob("*.json"):
        try:
            e = json.loads(p.read_text())
            e["started"]  # noqa: B018 (must exist)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if e.get("status") == "running" and not _alive(e.get("pid")):
            e["status"] = "lost"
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
            word = line.split(":", 1)[1].strip().upper()
            return word if word in {"APPROVE", "CHANGES_REQUESTED"} else None
    return None


def _last_steps(limit_entries: int = 400) -> dict[str, str]:
    """The newest line Gemini logged per job id (its notes while it works)."""
    steps: dict[str, str] = {}
    try:
        entries = store.read_all()[-limit_entries:]
    except (OSError, ValueError):
        return steps
    for e in entries:
        text = e.get("text") or ""
        if e.get("from") == "gemini" and text.startswith("[job "):
            head, _, rest = text.partition("] ")
            job_id = head[5:].split(" ")[0]
            if rest:
                steps[job_id] = _short(rest, STEP_MAX)
    return steps


def _job_row(job: dict, steps: dict[str, str]) -> dict:
    active = job["status"] in jobs.ACTIVE
    return {
        "id": job["id"], "kind": job["role"], "summary": _short(job.get("task", "")),
        "model": job.get("model"), "status": job["status"],
        "outcome": None if active else job_outcome(job),
        "started": job.get("started") or job.get("created"), "finished": job.get("finished"),
        "elapsed_s": _seconds(job.get("started") or job.get("created"), job.get("finished")),
        "step": steps.get(job["id"]) if active else None,
        "round": job.get("round") or 1, "branch": job.get("branch"),
        "review": (job.get("review") or {}).get("spec"),
    }


def _call_row(call: dict) -> dict:
    return {
        "id": call["id"], "kind": call["kind"], "summary": call.get("summary", ""),
        "model": call.get("model"), "status": call["status"],
        "outcome": None if call["status"] == "running" else call["status"],
        "started": call["started"], "finished": call.get("finished"),
        "elapsed_s": _seconds(call["started"], call.get("finished")),
        "step": None, "round": 1, "branch": None, "review": None, "detail": call.get("detail"),
    }


def live(recent: int = 6) -> dict:
    """What runs now and what finished last, for the live window."""
    all_jobs = jobs.list_jobs(60) if jobs.JOBS_DIR.exists() else []
    steps = _last_steps()
    rows = [_job_row(j, steps) for j in all_jobs] + [_call_row(c) for c in calls()]
    running = [r for r in rows if r["status"] in {"queued", "running"}]
    done = [r for r in rows if r["status"] not in {"queued", "running"}]
    running.sort(key=lambda r: r["started"] or "")
    done.sort(key=lambda r: r["finished"] or r["started"] or "", reverse=True)
    return {"enabled": store.is_enabled(), "running": running, "recent": done[:recent]}


READABLE = {"APPROVE": "approved the change", "CHANGES_REQUESTED": "changes requested"}


def report(days: int = 30) -> dict:
    """Gemini's share over the last `days` days: jobs still kept, plus asks and images from the log."""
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
        seconds += _seconds(job.get("started"), job.get("finished")) or 0 if job.get("started") else 0
    asks = images = 0
    try:
        for e in store.read_all():
            if e.get("from") == "claude" and recent(e.get("ts")):
                text = e.get("text") or ""
                asks += text.startswith("[question for Gemini]")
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
        if recent(c.get("started")):
            seconds += _seconds(c["started"], c.get("finished")) or 0 if c.get("finished") else 0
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
    lines.append("Jobs removed by `bridge clean` are not counted; questions come from the log, images from ~/.ai-bridge/images.")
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
