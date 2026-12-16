"""Run one scan:  python -m radar  [--state state] [--site site] [--settings settings.toml]"""
from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

from .filters import Matcher, load_settings
from .model import now_iso
from .notify import send_alerts
from .page import build_page
from .sources import hackernews, lists, yc, yc_directory
from .sources.ats import FETCHERS
from .state import BROAD_INTERN_RE, State
from .linkcheck import check_links

BOARD_PHASE_MINUTES = 12  # most time the scan spends checking company job boards
SERVER_STOP_AFTER_FAILS = 25  # skip a job server for the rest of the scan after this many failures in a row
SKIP_AFTER_FAILS = 5      # stop checking a board after this many failed scans in a row...
RETRY_EVERY_RUNS = 50     # ...but retry it now and then


def main(argv=None):
    ap = argparse.ArgumentParser(description="Scan for new internship postings.")
    ap.add_argument("--state", default="state")
    ap.add_argument("--site", default="site")
    ap.add_argument("--settings", default="settings.toml")
    ap.add_argument("--no-notify", action="store_true")
    ap.add_argument("--workers", type=int, default=32)
    args = ap.parse_args(argv)

    t0 = time.time()
    settings = load_settings(args.settings)
    matcher = Matcher(settings)
    state = State(args.state)
    run_ts = now_iso()
    health: dict = {"run_at": run_ts, "sources": {}, "boards": {}}
    checked_ok: set[str] = set()
    new_keys: list[str] = []

    def take(postings, source_id: str):
        quiet = state.first_run or not state.is_initialized(source_id)
        n = 0
        for p in postings:
            if not BROAD_INTERN_RE.search(p.title or ""):
                continue
            key, is_new = state.upsert(p, source_id, run_ts, quiet)
            n += 1
            if is_new and not quiet:
                new_keys.append(key)
        checked_ok.add(source_id)
        state.mark_initialized(source_id)
        return n

    # 1. community lists: postings + board discovery
    if settings.source_on("lists"):
        for name, url in lists.LISTS.items():
            sid = f"list:{name}"
            try:
                items, etag = lists.fetch_list(name, url, state.meta["list_etags"].get(name))
                state.meta["list_etags"][name] = etag
                if items is None:
                    health["sources"][sid] = {"ok": True, "note": "unchanged since last scan"}
                    continue
                n = take(lists.to_postings(name, items), sid)
                found = lists.discover_boards(items)
                state.meta["boards"].update(found)
                health["sources"][sid] = {"ok": True, "internships": n, "boards_found": len(found)}
            except Exception as e:
                health["sources"][sid] = {"ok": False, "error": str(e)[:200]}
            print(f"[{sid}] {health['sources'][sid]}")

    # 2. YC: company directory (for labels) + find hiring YC startups' job boards
    yc_index = {}
    yc_file = state.folder / "yc_index.json"
    if yc_file.exists():
        try:
            yc_index = json.loads(yc_file.read_text())
        except ValueError:
            yc_index = {}
    state.meta.setdefault("yc_boards", {})
    state.meta.setdefault("yc_probe", {})
    if settings.source_on("yc"):
        try:
            fresh, etag = yc_directory.fetch_directory(state.meta.get("yc_etag") if yc_index else None)
            state.meta["yc_etag"] = etag
            if fresh is not None:
                yc_index = fresh
                yc_file.write_text(json.dumps(yc_index, separators=(",", ":")))
            health["sources"]["yc_directory"] = {"ok": True, "note": f"{len(yc_index)} YC company names"}
        except Exception as e:
            health["sources"]["yc_directory"] = {"ok": False, "error": str(e)[:200]}
        print(f"[yc_directory] {health['sources']['yc_directory']}")
        try:
            health["sources"]["yc_board_finder"] = find_yc_boards(state, args.workers)
        except Exception as e:
            health["sources"]["yc_board_finder"] = {"ok": False, "error": str(e)[:200]}
        print(f"[yc_board_finder] {health['sources']['yc_board_finder']}")
    for b, info in state.meta["yc_boards"].items():
        state.meta["boards"].setdefault(b, info["n"])

    # 3. company job boards, checked directly
    # drop board names saved by an older version that misread a language code (".../en-us") as the board
    for b in [b for b in state.meta["boards"] if b.startswith("workday:") and re.search(r"/[a-z]{2}-[a-z]{2}$", b, re.I)]:
        del state.meta["boards"][b]
    boards = dict(state.meta["boards"])
    for b in settings.always_check:
        boards.setdefault(b, b.split(":", 1)[1].split("/")[0].split(".")[0])
    for b in settings.skip:
        boards.pop(b, None)
    fails = state.meta["fail_counts"]
    todo = []
    for b in boards:
        system = b.split(":", 1)[0]
        if system not in FETCHERS or not settings.source_on(system):
            continue
        if fails.get(b, 0) >= SKIP_AFTER_FAILS and state.meta["runs"] % RETRY_EVERY_RUNS:
            continue
        todo.append(b)

    # Some job systems answer GitHub's servers very slowly or not at all. Without a limit the scan
    # runs past the workflow's time limit and nothing is saved, so boards are checked for at most
    # BOARD_PHASE_MINUTES, and a server that keeps failing is skipped for the rest of the scan.
    deadline = time.time() + BOARD_PHASE_MINUTES * 60
    streaks: dict[str, int] = {}
    streak_lock = threading.Lock()

    def server_of(b):
        system, board = b.split(":", 1)
        if system == "workday":
            from .sources.ats import _wd_server
            return f"workday:{_wd_server(board)}"
        return system

    def run_board(b):
        srv = server_of(b)
        if time.time() > deadline or streaks.get(srv, 0) >= SERVER_STOP_AFTER_FAILS:
            return b, None
        system, board = b.split(":", 1)
        try:
            postings = FETCHERS[system](board)
        except Exception:
            with streak_lock:
                streaks[srv] = streaks.get(srv, 0) + 1
            raise
        with streak_lock:
            streaks[srv] = 0
        return b, postings

    per_system = {}
    detail_budget = {"left": 150, "used": 0}   # Workday detail lookups per scan
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(run_board, b): b for b in todo}
        for fut in as_completed(futs):
            b = futs[fut]
            system = b.split(":", 1)[0]
            stats = per_system.setdefault(system, {"boards_ok": 0, "failed": 0, "internships": 0})
            try:
                _, postings = fut.result()
                if postings is None:   # skipped: out of time, or its server kept failing
                    stats["skipped"] = stats.get("skipped", 0) + 1
                    continue
                company = boards.get(b)
                for p in postings:
                    if company and p.company.lower() in (b.split(":", 1)[1].lower(), b.split(":", 1)[1].split(".")[0].lower()):
                        p.company = company
                if system == "workday":
                    fill_workday_locations(b, postings, state, matcher, detail_budget)
                stats["internships"] += take(postings, b)
                stats["boards_ok"] += 1
                fails.pop(b, None)
            except Exception as e:
                stats["failed"] += 1
                fails[b] = fails.get(b, 0) + 1
                health["boards"][b] = str(e)[:120]
                why = str(e)[:50]
                errs = stats.setdefault("errors", {})
                errs[why] = errs.get(why, 0) + 1
    if "workday" in per_system:
        per_system["workday"]["locations_looked_up"] = detail_budget["used"]
    stopped = sorted(k for k, n in streaks.items() if n >= SERVER_STOP_AFTER_FAILS)
    for system, stats in per_system.items():
        if "errors" in stats:
            stats["errors"] = dict(sorted(stats["errors"].items(), key=lambda kv: -kv[1])[:3])
        if stats.get("skipped"):
            mine = [k for k in stopped if k.split(":")[0] == system]
            stats["note"] = (f"{stats['skipped']} boards wait for the next scan"
                             + (f" ({', '.join(mine)} kept failing)" if mine else " (out of time)"))
        health["sources"][system] = {"ok": stats["boards_ok"] > 0, **stats}
        print(f"[{system}] {stats}")

    # 4. YC jobs board
    if settings.source_on("yc"):
        try:
            n = take(yc.fetch_yc(), "yc")
            health["sources"]["yc"] = {"ok": True, "internships": n}
        except Exception as e:
            health["sources"]["yc"] = {"ok": False, "error": str(e)[:200]}
        print(f"[yc] {health['sources']['yc']}")

    # 4a. YC company jobs pages (Work at a Startup roles, no login), a batch per scan
    if settings.source_on("yc"):
        try:
            health["sources"]["yc_company_pages"] = check_yc_pages(state, take, args.workers)
        except Exception as e:
            health["sources"]["yc_company_pages"] = {"ok": False, "error": str(e)[:200]}
        print(f"[yc_company_pages] {health['sources']['yc_company_pages']}")

    # 4b. Hacker News "Who is hiring?"
    if settings.source_on("hackernews"):
        hn = state.meta["hn"]
        try:
            tid = hackernews.latest_thread_id()
            if tid and tid != hn.get("thread_id"):
                hn["thread_id"], hn["seen_ids"] = tid, []
            if tid:
                postings, read = hackernews.fetch_new_comments(tid, set(hn["seen_ids"]))
                hn["seen_ids"].extend(read)
                sid = f"hn:{tid}"
                n = take(postings, sid)
                health["sources"]["hackernews"] = {"ok": True, "internships": n, "comments_read": len(read)}
            else:
                health["sources"]["hackernews"] = {"ok": False, "error": "no current thread found"}
        except Exception as e:
            health["sources"]["hackernews"] = {"ok": False, "error": str(e)[:200]}
        print(f"[hackernews] {health['sources']['hackernews']}")

    # 5. closed postings, alerts, page
    state.mark_closed(checked_ok, run_ts)
    if settings.check_links:
        health["sources"]["link_check"] = check_links(state.records, run_ts)
        print(f"[link_check] {health['sources']['link_check']}")
    state.prune()
    state.meta["runs"] += 1
    state.meta["last_run"] = run_ts

    max_age = timedelta(days=settings.max_age_days)
    now = datetime.now(timezone.utc)
    alerts = []
    for k in new_keys:
        r = state.records.get(k)
        if not r or r.get("closed"):
            continue
        if not matches(matcher, r):
            continue
        if r.get("posted_at") and now - datetime.fromisoformat(r["posted_at"]) > max_age:
            continue
        alerts.append(r)

    repo = os.environ.get("GITHUB_REPOSITORY", "")
    page_url = os.environ.get("RADAR_PAGE_URL") or (
        f"https://{repo.split('/')[0]}.github.io/{repo.split('/')[1]}/" if "/" in repo else None)
    sent = 0
    if settings.alerts_enabled and not args.no_notify:
        sent = send_alerts(alerts, page_url, settings.max_individual_alerts)

    health["duration_s"] = round(time.time() - t0, 1)
    health["new_postings"] = len(new_keys)
    health["new_matching"] = len(alerts)
    health["alerts_sent"] = sent
    health["boards_checked"] = len(todo)
    health["boards_known"] = len(boards)
    (state.folder / "health.json").write_text(json.dumps(health, indent=1))
    state.save()

    shown = build_page(state, matcher, settings, health, args.site, repo, yc_index, state.meta["yc_boards"])
    print(f"done in {health['duration_s']}s: {len(new_keys)} new, {len(alerts)} match your settings, "
          f"{sent} alerts sent, {shown} postings on the page")
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a") as f:
            f.write(f"new_matching={len(alerts)}\n")


YC_PROBE_BUDGET = 4000        # job-board lookups per scan for YC startups (spread over a few scans)
YC_RECHECK_FOUND_DAYS = 30    # look again for a startup's board after this long...
YC_RECHECK_MISSING_DAYS = 14  # ...or sooner if none was found (they may have set one up)


def find_yc_boards(state: State, workers: int) -> dict:
    """Find the Ashby / Greenhouse / Lever boards of hiring US YC startups, a batch per scan."""
    hiring_file = state.folder / "yc_hiring.json"
    hiring = json.loads(hiring_file.read_text()) if hiring_file.exists() else None
    fresh, etag = yc_directory.fetch_hiring(state.meta.get("yc_hiring_etag") if hiring else None)
    state.meta["yc_hiring_etag"] = etag
    if fresh is not None:
        hiring = fresh
        hiring_file.write_text(json.dumps(hiring, separators=(",", ":")))
    hiring = hiring or []
    probe = state.meta["yc_probe"]
    now = datetime.now(timezone.utc)

    def due(c):
        rec = probe.get(c["s"])
        if not rec:
            return True
        days = YC_RECHECK_FOUND_DAYS if rec.get("boards") else YC_RECHECK_MISSING_DAYS
        return now - datetime.fromisoformat(rec["t"]) > timedelta(days=days)

    queue = sorted((c for c in hiring if c.get("s") and due(c)), key=lambda c: (c["s"] in probe, probe.get(c["s"], {}).get("t", "")))
    batch = queue[: max(1, YC_PROBE_BUDGET // 6)]   # ~6 lookups per company on average
    used, found_now = 0, 0
    with ThreadPoolExecutor(max_workers=min(workers, 16)) as ex:
        for c, (boards, n) in zip(batch, ex.map(lambda c: yc_directory.probe_company(c, FETCHERS), batch)):
            used += n
            probe[c["s"]] = {"t": now.isoformat(), "boards": boards}
            for b in boards:
                if b not in state.meta["yc_boards"]:
                    found_now += 1
                state.meta["yc_boards"][b] = {"n": c["n"], "b": c["b"], "u": c["u"]}
    total_found = len(state.meta["yc_boards"])
    return {"ok": True, "note": f"{len(hiring)} hiring US YC startups; looked up {len(batch)} this scan "
            f"({used} requests), {found_now} new boards; {total_found} YC boards known; {len(queue) - len(batch)} still to look up"}


YC_PAGE_BUDGET = 150      # company pages per scan; ~1,400 hiring startups means each one about once a day
YC_PAGE_RECHECK_HOURS = 20
YC_PAGE_STOP_AFTER_429 = 8   # stop reading YC pages this scan after this many "too many requests" in a row


def check_yc_pages(state: State, take, workers: int) -> dict:
    """Read the public jobs pages of hiring US YC startups, startups with no board found first."""
    hiring_file = state.folder / "yc_hiring.json"
    hiring = json.loads(hiring_file.read_text()) if hiring_file.exists() else []
    seen = state.meta.setdefault("yc_pages", {})
    probe = state.meta.get("yc_probe", {})
    now = datetime.now(timezone.utc)
    due = [c for c in hiring if c.get("s") and (
        c["s"] not in seen or now - datetime.fromisoformat(seen[c["s"]]) > timedelta(hours=YC_PAGE_RECHECK_HOURS))]
    # no Ashby/Greenhouse/Lever board found = the radar can't see their jobs any other way
    due.sort(key=lambda c: (bool(probe.get(c["s"], {}).get("boards")), seen.get(c["s"], "")))
    batch = due[:YC_PAGE_BUDGET]
    ok, failed, found, skipped = 0, 0, 0, 0
    reasons: dict[str, int] = {}

    # YC answers "HTTP 429" to most pages once it starts throttling. Stop for this scan after a run
    # of them instead of working through the whole batch, or the scan runs past its time limit.
    throttled = {"streak": 0, "stopped": False}
    lock = threading.Lock()

    def one(c):
        if throttled["stopped"]:
            return None, None
        try:
            postings = yc.fetch_company_jobs(c["s"], c["n"])
            with lock:
                throttled["streak"] = 0
            return postings, None
        except Exception as e:
            if "429" in str(e):
                with lock:
                    throttled["streak"] += 1
                    if throttled["streak"] >= YC_PAGE_STOP_AFTER_429:
                        throttled["stopped"] = True
            return None, e

    # gentle: YC throttles busy clients, and failed pages are simply retried next scan
    with ThreadPoolExecutor(max_workers=min(workers, 4)) as ex:
        for c, (postings, err) in zip(batch, ex.map(one, batch)):
            if postings is None and err is None:
                skipped += 1
                continue
            if err is not None:
                failed += 1
                why = str(err)[:60]
                reasons[why] = reasons.get(why, 0) + 1
                continue
            found += take(postings, f"ycco:{c['s']}")
            seen[c["s"]] = now.isoformat()
            ok += 1
    note = f"{len(due) - len(batch) + skipped} more due"
    if throttled["stopped"]:
        note += f"; YC was throttling, so {skipped} pages wait for the next scan"
    return {"ok": ok > 0 or not batch or throttled["stopped"], "pages_read": ok, "failed": failed, "internships": found,
            "note": note, "errors": dict(sorted(reasons.items(), key=lambda kv: -kv[1])[:3])}


def fill_workday_locations(board: str, postings, state: State, matcher: Matcher, budget: dict):
    """Workday sometimes lists "2 Locations" instead of places. For postings you'd want, look them up once."""
    from .state import _vague
    from .sources.ats import workday_detail_locations
    for p in postings:
        if budget["left"] <= 0:
            return
        if not _vague(p.locations) or not matcher.title_ok(p.title, p.category):
            continue
        known = state.records.get(p.key)
        if known and known.get("locations") and not _vague(known["locations"]):
            p.locations = known["locations"]     # already looked up in an earlier scan
            continue
        budget["left"] -= 1
        budget["used"] += 1
        try:
            locs = workday_detail_locations(board.split(":", 1)[1], p.url)
            if locs:
                p.locations = locs
        except Exception:
            pass


def matches(matcher: Matcher, r: dict) -> bool:
    if not matcher.title_ok(r.get("title", ""), r.get("category")):
        return False
    if not matcher.season_ok(r.get("season"), r.get("title", "")):
        return False
    ok, label = matcher.location_ok(r.get("locations") or [], r.get("remote"))
    r["loc_label"] = label
    return ok


if __name__ == "__main__":
    main()
