"""Read pinned component reviews or run a bounded pass through the existing queue."""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sqlite3
import sys
import threading
from collections import Counter
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
from control_plane.contracts import utc_now_iso
from control_plane.db import ControlPlaneDB
from control_plane.github_scout import GitHubScoutEngine, parse_github_repo_full_name
from control_plane.resource_components import VERSION, valid_path
from control_plane.resource_governor import ResourceGovernor
from control_plane.resource_intelligence import ResourceIntelligence, ReviewPaused
from control_plane.storage_guard import StorageGuard


def review_progress(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute("""SELECT repo, sha, ai_json, retry_at FROM resource_reviews
                               WHERE decision='screened' ORDER BY json_extract(ai_json,'$.at') DESC""").fetchall()
        running = [r[0] for r in conn.execute("""SELECT repo FROM resource_reviews r JOIN factory_execution_leases l
                   ON l.lease_key='resource-review:' || lower(r.repo) WHERE julianday(l.expires_at)>julianday('now')""")]
    reviews, metadata, deferred = [], [], []
    for name, sha, raw, retry in rows:
        ai = json.loads(raw)
        if ai.get("version") != VERSION or ai.get("sha") != sha:
            if retry:
                deferred.append(name)
            continue
        if not ai.get("reviewed_lines"):
            metadata.append(name)
            continue
        counts = Counter(item["decision"] for item in ai["components"])
        reviews.append(dict(repo=name, sha=sha, files=len(ai["samples"]), eligible=ai["eligible_files"],
                            lines=ai["reviewed_lines"], calls=ai["calls"], adapt=counts["adapt"],
                            study=counts["study"], avoid=counts["avoid"]))
    return dict(screened=len(rows), reviewed=len(reviews), metadata=metadata, running=running,
                deferred=deferred, reviews=reviews)


def saved_review(path, repo):
    name, _ = parse_github_repo_full_name(repo)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("""SELECT repo,sha,decision,checked_at,retry_at,ai_json
                              FROM resource_reviews WHERE repo=? COLLATE NOCASE""", (name,)).fetchone()
    if not row:
        raise ValueError(f"Chưa có hồ sơ cho {name}")
    data = dict(row)
    ai = json.loads(data.pop("ai_json"))
    if data["decision"] != "screened" or ai.get("sha", data["sha"]) != data["sha"]:
        ai = {}
    for item in ai.get("components", []):
        for ref in (item, item.get("crosscheck", {})):
            p, line = ref.get("path"), ref.get("line")
            if valid_path(p) and p in ai.get("samples", []) and type(line) is int and line > 0:
                ref["url"] = f"https://github.com/{data['repo'].lower()}/blob/{data['sha']}/{quote(p)}#L{line}"
    return dict(data, ai=ai)


def display(data):
    ai = data["ai"]
    print(data["repo"], data["sha"], data["decision"], data["checked_at"])
    if data["retry_at"]:
        print("Thử lại từ", data["retry_at"])
    if not ai:
        print("Chưa có nhận xét AI cho phiên bản này.")
        return
    print(ai.get("adapter"), ai.get("model"), "· Phân tích tĩnh, chưa chạy kiểm thử.")
    if ai.get("reviewed_lines"):
        print(f"{len(ai['samples'])}/{ai['eligible_files']} tệp · {ai['reviewed_lines']} dòng · "
              f"{ai['calls']} lượt · giữ {len(ai['components'])}/{ai['proposed']} nhận xét")
    for key in ("purpose", "architecture", "risk", "proposed_test"):
        print(ai.get(key, ""))
    for kind, title in [("adapt","Đáng áp dụng"), ("study","Cần nghiên cứu"), ("avoid","Nên tránh")]:
        items = [item for item in ai.get("components", []) if item.get("decision") == kind and item.get("url")]
        if items:
            print(f"\n{title} ({len(items)})")
            for item in items:
                print(item["url"], item["mechanism"], item["reason"], item["application"],
                      "Phép thử · " + item["test"], sep="\n  ")
                if item.get("crosscheck", {}).get("url"):
                    print("  Đối chiếu ·", item["crosscheck"]["url"])


def admission(ri):
    ri.db.guard.assert_disk_headroom()
    slots, gov = ri.governor.available_slots("resource_review")
    return (slots > 0 and gov.get("background_admission_allowed") is not False
            and gov.get("ram_pressure_level") != "critical"
            and (gov.get("ram_available_mb") or 0) > gov.get("min_available_ram_mb", 4096),)


def backfill(ri, limit, stop):
    # Re-read priority for every repo so new user submissions need not wait for the entire pass.
    total = len(ri.pending_reviews(limit))
    print(utc_now_iso(), "pending", total, flush=True)
    counts = Counter()
    failures = pauses = completed = 0
    while completed < total:
        if stop.is_set():
            return 130
        if pauses >= 60:
            print(utc_now_iso(), "paused", "no progress for 30 minutes", flush=True)
            return 2
        raw, used, budget = ri._ai_budget()
        if "limit" in raw and used >= budget["limit"]:
            print(utc_now_iso(), "paused", "operator limit", flush=True)
            return 2
        if not admission(ri)[0] or not ri._available("agy_local"):
            pauses += 1
            stop.wait(30)
            continue
        pending = ri.pending_reviews(1)
        if not pending:
            break
        print(utc_now_iso(), pending[0], "start", flush=True)
        report = ri.deep_batch(1, stop, lambda: admission(ri))
        counts.update(report)
        print(utc_now_iso(), pending[0], report, "total", dict(counts), flush=True)
        if not report or report.get("paused"):
            pauses += 1
            stop.wait(30)
            continue
        completed += 1
        pauses = 0
        failures = failures + 1 if report.get("deferred") else 0
        if failures >= 3:
            # Back off on provider errors, keeping the pass finite even during an outage.
            stop.wait(300)
            failures = 0
    return int(bool(counts["deferred"] or counts["deferred_metadata"]))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="sf resources")
    subs = parser.add_subparsers(dest="command", required=True)
    find = subs.add_parser("find")
    find.add_argument("query", nargs="+")
    find.add_argument("--json", action="store_true")
    one = subs.add_parser("review")
    one.add_argument("repo", nargs="?", help="Bỏ trống để xem tiến độ toàn kho")
    one.add_argument("--json", action="store_true")
    one.add_argument("--refresh", action="store_true", help="Rà lại repo đã sàng lọc bằng AGY CLI")
    queue = subs.add_parser("backfill")
    queue.add_argument("--limit", type=int, default=1000, help="Số repo tối đa trong một đợt")
    args = parser.parse_args(argv)
    guard = StorageGuard()
    guard.assert_volume_identity(require_writable=False)
    try:
        if args.command == "find":
            db = ControlPlaneDB(guard)
            try:
                scout = GitHubScoutEngine(db, guard, sf_root=ROOT)
                matches = scout.find_components(" ".join(args.query))
            finally:
                db.close_all_connections()
            if args.json:
                print(json.dumps(matches, ensure_ascii=False, indent=2))
            elif not matches:
                print("Chưa có cơ chế đủ bằng chứng phù hợp với yêu cầu.")
            else:
                print("Tham khảo từ phân tích tĩnh, chưa kiểm thử trong Factory.")
                for item in matches:
                    print(item["url"], item["mechanism"], item["application"], "Phép thử · " + item["test"], sep="\n  ")
            return 0
        if args.command == "review":
            if not args.repo:
                if args.refresh:
                    parser.error("--refresh cần tên repo")
                progress = review_progress(guard.config.db_path)
                if args.json:
                    print(json.dumps(progress, ensure_ascii=False, indent=2))
                else:
                    print(f"Đã đọc mã nguồn {progress['reviewed']}/{progress['screened']} repo đã sàng lọc · "
                          f"{len(progress['metadata'])} chỉ có thông tin mô tả · {len(progress['deferred'])} chờ thử lại")
                    print("Đang xử lý ·", ", ".join(progress["running"]) or "—")
                    print("Repo · Tệp đã lấy mẫu · Lượt · Đáng áp dụng / Cần nghiên cứu / Nên tránh")
                    for row in progress["reviews"]:
                        print("{repo} · {files}/{eligible} · {calls} · {adapt} / {study} / {avoid}".format(**row))
                return 0
            result = saved_review(guard.config.db_path, args.repo)
            if args.refresh and result["decision"] != "screened":
                parser.error("Repo chưa qua sàng lọc")
        if args.command == "backfill" or args.refresh:
            guard.assert_disk_headroom()
            stop = threading.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: stop.set())
            db = ControlPlaneDB(guard)
            try:
                ri = ResourceIntelligence(GitHubScoutEngine(db, guard, sf_root=ROOT), ResourceGovernor(db, guard))
                if args.command == "backfill":
                    logging.getLogger("control_plane.resource_intelligence").setLevel(logging.INFO)
                    return backfill(ri, args.limit, stop)
                ri.review_repo(result["repo"], refresh=True, stop=stop, admission=lambda: admission(ri))
                result = saved_review(db.db_path, args.repo)
            finally:
                db.close_all_connections()
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            display(result)
        return 0
    except (ValueError, ReviewPaused) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
