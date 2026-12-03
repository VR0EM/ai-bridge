"""The `bridge` command: on, off, status, note, tail, jobs, result, cancel."""
from __future__ import annotations

import argparse
import time

from . import config, jobs, store


def cmd_status(_args) -> None:
    state = "ON" if store.is_enabled() else "OFF"
    active = jobs.active_jobs()
    print(f"Bridge: {state}")
    print(f"Data:   {store.HOME}")
    print(f"Log:    {len(store.read_all())} messages")
    print(f"Jobs:   {len(active)} queued or running")


def cmd_on(_args) -> None:
    store.set_enabled(True)
    print("Bridge is ON.")


def cmd_off(_args) -> None:
    store.set_enabled(False)
    stopped = jobs.cancel_all("Bridge was switched off.")
    print("Bridge is OFF. Agents can no longer use the bridge.")
    if stopped:
        print(f"Stopped {len(stopped)} running or queued Gemini job(s).")


def cmd_note(args) -> None:
    entry = store.append("human", " ".join(args.text), args.thread)
    print(f"Saved as message #{entry['id']}.")


def cmd_tail(args) -> None:
    args.n = max(1, args.n)
    args.thread = store.check_thread(args.thread)
    entries = store.read_all()
    if args.thread:
        entries = [e for e in entries if e.get("thread") == args.thread]
    last_id = 0
    if entries:
        print(store.format_entries(entries[-args.n:]))
        last_id = entries[-1]["id"]
    if not args.follow:
        return
    try:
        while True:
            time.sleep(1)
            new = [e for e in store.read_all() if e["id"] > last_id]
            if args.thread:
                new = [e for e in new if e.get("thread") == args.thread]
            if new:
                print(store.format_entries(new), flush=True)
                last_id = new[-1]["id"]
    except KeyboardInterrupt:
        pass


def cmd_jobs(args) -> None:
    found = jobs.list_jobs(args.n)
    print("\n".join(jobs.summary_line(j) for j in found) if found else "No jobs yet.")


def cmd_result(args) -> None:
    job, text = jobs.result(args.job_id)
    print(jobs.summary_line(job))
    for key in ("warning", "error"):
        if job.get(key):
            print(f"{key}: {job[key]}")
    if text:
        print()
        print(text)


def cmd_clean(args) -> None:
    days = config.load()["retention_days"] if args.days is None else args.days
    if days <= 0:
        print("retention_days is 0: keeping all jobs. Use --days N to clean anyway.")
        return
    r = jobs.clean(days, dry_run=args.dry_run)
    verb = "Would remove" if args.dry_run else "Removed"
    print(f"{verb} {len(r['removed'])} finished job(s) older than {days} days "
          f"({r['freed_bytes'] / 1e6:.1f} MB).")
    if r["kept_for_review"]:
        print(f"Kept {len(r['kept_for_review'])} coder job(s) whose changes still wait for "
              f"approve or reject: {', '.join(r['kept_for_review'])}")


def cmd_cancel(args) -> None:
    print(jobs.summary_line(jobs.cancel(args.job_id)))


def cmd_install(_args) -> None:
    from . import installer
    for line in installer.install():
        print(line)
    print("\nDone. Restart the Claude desktop app (Cmd+Q) and Antigravity to load the bridge.")
    print("Check everything with: bridge doctor --deep")


def cmd_uninstall(args) -> None:
    from . import installer
    for line in installer.uninstall(purge=args.purge):
        print(line)


def cmd_doctor(args) -> None:
    from . import doctor
    if args.fix:
        for line in doctor.fix():
            print(line)
        print()
    results = doctor.checks()
    if args.deep:
        print("Running live checks (about 30 seconds)...\n")
        results += doctor.deep_checks()
    raise SystemExit(doctor.report(results))


def cmd_ui(args) -> None:
    from . import ui
    ui.serve(open_browser=not args.no_browser, port=args.port, live=args.live)


def cmd_report(args) -> None:
    from . import activity
    print(activity.report_text(activity.report(args.days)))


def main() -> None:
    store.ensure_home()
    p = argparse.ArgumentParser(prog="bridge", description="Manage the Claude-Gemini bridge.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="show status").set_defaults(func=cmd_status)
    sub.add_parser("on", help="turn the bridge on").set_defaults(func=cmd_on)
    sub.add_parser("off", help="turn the bridge off and stop all Gemini jobs").set_defaults(func=cmd_off)
    n = sub.add_parser("note", help="write a message to the log yourself")
    n.add_argument("text", nargs="+")
    n.add_argument("-t", "--thread")
    n.set_defaults(func=cmd_note)
    t = sub.add_parser("tail", help="show the latest messages")
    t.add_argument("-n", type=int, default=20)
    t.add_argument("-f", "--follow", action="store_true", help="keep following live")
    t.add_argument("-t", "--thread")
    t.set_defaults(func=cmd_tail)
    j = sub.add_parser("jobs", help="list Gemini jobs")
    j.add_argument("-n", type=int, default=20)
    j.set_defaults(func=cmd_jobs)
    r = sub.add_parser("result", help="show the result of a Gemini job")
    r.add_argument("job_id")
    r.set_defaults(func=cmd_result)
    c = sub.add_parser("cancel", help="cancel a Gemini job")
    c.add_argument("job_id")
    c.set_defaults(func=cmd_cancel)
    k = sub.add_parser("clean", help="remove finished Gemini jobs older than retention_days")
    k.add_argument("--days", type=int, help="override retention_days for this run")
    k.add_argument("--dry-run", action="store_true", help="only show what would be removed")
    k.set_defaults(func=cmd_clean)
    sub.add_parser("install", help="register the bridge in Claude Code, Claude desktop and Antigravity"
                   ).set_defaults(func=cmd_install)
    u = sub.add_parser("uninstall", help="remove all registrations (keeps your data unless --purge)")
    u.add_argument("--purge", action="store_true", help="also delete ~/.ai-bridge")
    u.set_defaults(func=cmd_uninstall)
    d = sub.add_parser("doctor", help="check the installation and explain how to fix problems")
    d.add_argument("--deep", action="store_true", help="also do tiny live calls to Gemini and Claude")
    d.add_argument("--fix", action="store_true", help="repair the bridge's own setup first")
    d.set_defaults(func=cmd_doctor)
    g = sub.add_parser("ui", help="open the local settings panel in your browser")
    g.add_argument("--no-browser", action="store_true", help="only print the link")
    g.add_argument("--port", type=int, default=0, help="fixed port (default: a random free port)")
    g.add_argument("--live", action="store_true",
                   help="open the small live window that shows what Gemini is doing")
    g.set_defaults(func=cmd_ui)
    rp = sub.add_parser("report", help="what Gemini did through the bridge (jobs, questions, images)")
    rp.add_argument("--days", type=int, default=30, help="how far back (default 30)")
    rp.set_defaults(func=cmd_report)
    args = p.parse_args()
    try:
        args.func(args)
    except ValueError as e:
        raise SystemExit(f"Error: {e}")


if __name__ == "__main__":
    main()
