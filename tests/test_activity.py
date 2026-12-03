"""Seeing Gemini at work: the live window, the report and lasting provenance."""
import json
import os
import subprocess

import pytest

from ai_bridge import activity, coder, jobs, store


@pytest.fixture(autouse=True)
def own_activity_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "ACTIVITY_DIR", tmp_path / "activity")
    store.set_enabled(True)


def test_a_quick_call_shows_while_it_runs_and_after():
    with activity.track("ask", "is X\nbetter than Y?", "gemini-x") as extra:
        live = activity.live()
        [row] = [r for r in live["running"] if r["kind"] == "ask"]
        assert row["summary"] == "is X better than Y?" and row["status"] == "running"
        extra["detail"] = "fine"
    live = activity.live()
    assert not [r for r in live["running"] if r["kind"] == "ask"]
    [row] = [r for r in live["recent"] if r["kind"] == "ask"]
    assert row["outcome"] == "done" and activity.calls()[0]["detail"] == "fine"


def test_a_failed_call_is_marked_failed():
    with pytest.raises(RuntimeError):
        with activity.track("image", "a fox", "gemini-x"):
            raise RuntimeError("quota")
    assert [c["status"] for c in activity.calls()] == ["failed"]


def test_a_call_whose_process_died_is_not_shown_as_running():
    with activity.track("ask", "q", "m"):
        pass
    [p] = list(activity.ACTIVITY_DIR.glob("*.json"))
    e = json.loads(p.read_text())
    proc = subprocess.Popen(["true"])
    proc.wait()
    e.update(status="running", finished=None, pid=proc.pid)
    p.write_text(json.dumps(e))
    assert activity.calls()[0]["status"] == "lost"
    assert not activity.live()["running"]


def test_only_the_newest_calls_are_kept(monkeypatch):
    monkeypatch.setattr(activity, "KEEP", 3)
    for i in range(5):
        with activity.track("ask", f"q{i}", "m"):
            pass
    assert len(list(activity.ACTIVITY_DIR.glob("*.json"))) == 3


def test_tracking_never_breaks_the_call(monkeypatch):
    def boom(_entry):
        raise OSError("disk full")
    monkeypatch.setattr(activity, "_write", boom)
    with activity.track("ask", "q", "m"):
        result = 42
    assert result == 42


def test_reviewer_verdict_is_read_from_the_result(home_dir, fake_agy):
    job = jobs.create("reviewer", "look", str(home_dir), "gemini-x", None, "claude", 0, 1)
    store.atomic_write(jobs.job_dir(job["id"]) / "result.md", "Issues...\n\n**VERDICT: CHANGES_REQUESTED**\n")
    assert activity.review_verdict(job) == "CHANGES_REQUESTED"
    store.atomic_write(jobs.job_dir(job["id"]) / "result.md", "VERDICT: lol\n")
    assert activity.review_verdict(job) is None


def test_report_counts_questions_images_and_jobs(home_dir, fake_agy, tmp_path, monkeypatch):
    from ai_bridge import gemini
    monkeypatch.setattr(gemini, "IMAGE_DIR", tmp_path / "images")
    (tmp_path / "images").mkdir()
    (tmp_path / "images" / "a.jpg").write_bytes(b"x")
    (tmp_path / "images" / "a.jpg.provenance.json").write_text("{}")  # not an image
    before = activity.report(30)
    store.append("claude", "[question for Gemini] (why: check) is it ok?")
    jobs.create("researcher", "find out", None, "gemini-x", None, "claude", 0, 1)
    r = activity.report(30)
    assert r["asks"] == before["asks"] + 1
    assert r["images"] == 1
    assert r["roles"]["researcher"]["total"] == before["roles"].get("researcher", {}).get("total", 0) + 1
    text = activity.report_text(r)
    assert "quick questions" in text and "researcher" in text


def test_commit_trailer_names_gemini_and_the_job():
    assert coder.trailer("abc123", "gemini-4-neon-high") == \
        "Assisted-by: Gemini (gemini-4-neon-high) via ai-bridge job abc123"
    assert coder.trailer("abc123", "evil\nSigned-off-by: x") == "Assisted-by: Gemini (Gemini) via ai-bridge job abc123"


def test_provenance_file_sits_next_to_the_image_and_leaves_it_alone(tmp_path):
    img = tmp_path / "x.jpg"
    data = b"\xff\xd8\xff\xe0" + b"c2pa manifest" + b"\x00" * 10
    img.write_bytes(data)
    side = activity.provenance_file(img, {"made_by": "Gemini (m) via ai-bridge"})
    assert side.name == "x.jpg.provenance.json" and json.loads(side.read_text())["made_by"].startswith("Gemini")
    assert img.read_bytes() == data
    assert activity.has_content_credentials(data) and not activity.has_content_credentials(b"\xff\xd8\xff" + b"\0" * 9)
    assert (os.stat(side).st_mode & 0o777) == 0o600


def test_work_time_stops_when_the_run_stops(home_dir, fake_agy, monkeypatch):
    """Approving a coder change a day later must not count as a day of Gemini's work."""
    job = jobs.create("researcher", "find out", None, "gemini-x", None, "claude", 0, 1)
    jobs.update(job["id"], status="running", started="2026-01-01T10:00:00+00:00")
    monkeypatch.setattr(jobs, "_seconds_since", lambda _s: 120)
    jobs.update(job["id"], status="done", finished=jobs.now())
    jobs.update(job["id"], status="approved", finished=jobs.now())  # later: no extra time
    assert activity.job_work_seconds(jobs.load(job["id"])) == 120


def test_an_older_approved_job_without_work_time_counts_as_unknown():
    job = {"status": "approved", "started": "2026-01-01T10:00:00+00:00", "finished": "2026-01-03T10:00:00+00:00"}
    assert activity.job_work_seconds(job) is None


def test_a_lost_call_gets_no_growing_time_and_stays_lost():
    with activity.track("ask", "q", "m"):
        pass
    [p] = list(activity.ACTIVITY_DIR.glob("*.json"))
    e = json.loads(p.read_text())
    e.update(status="running", finished=None, pid=0)  # pid 0 would mean "my process group"
    p.write_text(json.dumps(e))
    assert activity.calls()[0]["status"] == "lost"
    assert json.loads(p.read_text())["status"] == "lost"  # written back
    [row] = activity.live()["recent"]
    assert row["elapsed_s"] is None


def test_pruning_never_removes_a_running_call(monkeypatch):
    monkeypatch.setattr(activity, "KEEP", 1)
    with activity.track("ask", "slow one", "m"):
        for i in range(3):
            with activity.track("ask", f"q{i}", "m"):
                pass
        assert [c["summary"] for c in activity.calls() if c["status"] == "running"] == ["slow one"]


def test_async_tracking():
    import asyncio

    async def run():
        async with activity.atrack("image", "a fox", "m") as extra:
            extra["detail"] = "/x/images/abc.jpg"
    asyncio.run(run())
    [row] = activity.live()["recent"]
    assert row["kind"] == "image" and row["detail"] == "abc.jpg"


@pytest.mark.parametrize("days", [0, -5, 99999999999, "abc"])
def test_report_days_are_checked(days):
    with pytest.raises(ValueError):
        activity.report(days)
