"""締切前の3連単オッズを、決めた時間帯の分だけ取って保存する。

ログには件数だけを出し、オッズの中身や場・レースは出さない。
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from . import pages
from .storage import LocalStore, R2Store, StorageError

JST = timezone(timedelta(hours=9))
PARSER_VERSION = 1
LEAD_MINUTES = 5          # 締切の何分前に取るか
GIVE_UP_AFTER = 10        # 締切からこの分数を過ぎたものは取りに行かない
PROBE = 10                # 最初のこの件数でオッズが1件も読めなければ止める
WINDOWS = {               # 締切予定時刻で分けた時間帯（日本時間）
    "morning": ("08:00", "12:00"),
    "day": ("12:00", "16:30"),
    "evening": ("16:30", "21:00"),
    "night": ("21:00", "24:00"),
}


@dataclass(order=True)
class Target:
    fetch_at: datetime
    deadline: datetime
    venue: str
    race: int


def jst_now():
    return datetime.now(JST)


def at(day, hhmm):
    hour, minute = map(int, hhmm.split(":"))
    return datetime(day.year, day.month, day.day, tzinfo=JST) + timedelta(hours=hour, minutes=minute)


class Collector:
    def __init__(self, store, fetcher, day, start, end, venues=None, races=None,
                 now=jst_now, sleep=time.sleep, run_id="local", lead=LEAD_MINUTES, max_venues=None):
        self.store, self.fetcher, self.day = store, fetcher, day
        self.start, self.end = start, end
        self.venues, self.races = venues, races
        self.now, self.sleep, self.run_id, self.lead = now, sleep, run_id, lead
        self.max_venues = max_venues
        self.counts = {"venues": 0, "planned": 0, "fetched": 0, "parsed": 0, "before_deadline": 0,
                       "after_deadline": 0, "missed": 0, "unreadable": 0, "page_errors": 0}

    def plan(self):
        body = self.fetcher.get(pages.page_url("index", self.day))
        if body is None:
            raise pages.Stop("開催一覧が読めませんでした")
        venues = pages.parse_venues(pages.text(body), self.day)
        if self.venues:
            venues = [v for v in venues if v in self.venues]
        targets = []
        used = 0
        for venue in venues:
            if self.max_venues and used >= self.max_venues:
                break
            body = self.fetcher.get(pages.page_url("racelist", self.day, venue, 1))
            if body is None:
                self.counts["page_errors"] += 1
                continue
            found = []
            for race, deadline in pages.parse_deadlines(pages.text(body)).items():
                when = at(self.day, deadline.strftime("%H:%M"))
                if self.races and race not in self.races:
                    continue
                if self.start <= when < self.end:
                    found.append(Target(when - timedelta(minutes=self.lead), when, venue, race))
            if found:
                used += 1
                targets.extend(found)
        self.counts["venues"] = used
        targets.sort()
        self.counts["planned"] = len(targets)
        return targets

    def collect(self, targets):
        for target in targets:
            now = self.now()
            if now > target.deadline + timedelta(minutes=GIVE_UP_AFTER):
                self.counts["missed"] += 1
                continue
            if target.fetch_at > now:
                self.sleep((target.fetch_at - now).total_seconds())
            self.fetch_one(target)
            if self.counts["fetched"] >= PROBE and self.counts["parsed"] == 0:
                raise pages.Stop(f"最初の{PROBE}件でオッズが読めませんでした")

    def fetch_one(self, target):
        url = pages.page_url("odds3t", self.day, target.venue, target.race)
        body = self.fetcher.get(url)
        fetched_at = self.now()
        if body is None:
            self.counts["page_errors"] += 1
            return
        self.counts["fetched"] += 1
        html = pages.text(body)
        odds = pages.parse_odds(html)
        labels = pages.page_labels(html)
        on_page = pages.parse_deadlines(html).get(target.race)
        deadline_now = at(self.day, on_page.strftime("%H:%M")) if on_page else target.deadline
        before = fetched_at < deadline_now and not labels["closed_label"]
        self.counts["before_deadline" if before else "after_deadline"] += 1
        if len(odds) >= 100:
            self.counts["parsed"] += 1
        else:
            self.counts["unreadable"] += 1
        digest = hashlib.sha256(body).hexdigest()
        stamp = fetched_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        base = f"{self.day:%Y/%m/%d}/{target.venue}/{target.race:02d}/{stamp}"
        self.store.put(f"raw/odds3t/{base}.html.gz", gzip.compress(body), "application/gzip")
        record = {
            "race_date": self.day.isoformat(), "venue_code": target.venue, "race_no": target.race,
            "deadline_planned": target.deadline.isoformat(), "deadline_on_page": deadline_now.isoformat(),
            "fetched_at": fetched_at.isoformat(),
            "minutes_before_deadline": round((deadline_now - fetched_at).total_seconds() / 60, 2),
            "timing": "締切前" if before else "締切後",
            "closed_label": labels["closed_label"], "odds_updated": labels["odds_updated"],
            "odds": {f"{a}-{b}-{c}": value for (a, b, c), value in sorted(odds.items())},
            "odds_count": len(odds), "source_url": url, "raw_sha256": digest,
            "parser_version": PARSER_VERSION, "run_id": self.run_id,
        }
        self.store.put(f"parsed/odds3t/{base}.json",
                       json.dumps(record, ensure_ascii=False).encode(), "application/json")

    def summary(self, started, stopped_reason=None):
        summary = {"run_id": self.run_id, "race_date": self.day.isoformat(),
                   "window": [self.start.isoformat(), self.end.isoformat()],
                   "started_at": started.isoformat(), "finished_at": self.now().isoformat(),
                   "counts": self.counts, "fetcher": self.fetcher.counts, "stopped": stopped_reason}
        self.store.put(f"runs/{self.day:%Y/%m/%d}/{self.run_id}.json",
                       json.dumps(summary, ensure_ascii=False).encode(), "application/json")
        return summary


def log_counts(summary):
    """ログに出すのは件数と止まった理由だけ。"""
    c = summary["counts"]
    lines = [f"開催場 {c['venues']} / 予定 {c['planned']} / 取得 {c['fetched']}"
             f"（締切前 {c['before_deadline']}・締切後 {c['after_deadline']}）",
             f"読めた {c['parsed']} / 読めない {c['unreadable']} / 間に合わず {c['missed']}"
             f" / ページエラー {c['page_errors']}",
             f"アクセス {summary['fetcher']['pages']} ページ"]
    if summary["stopped"]:
        lines.append(f"停止: {summary['stopped']}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--window", choices=sorted(WINDOWS) + ["custom"], required=True)
    parser.add_argument("--start", help="custom のときの開始 HH:MM（締切予定時刻）")
    parser.add_argument("--end", help="custom のときの終了 HH:MM")
    parser.add_argument("--date", help="YYYY-MM-DD（省略時は日本時間の今日）")
    parser.add_argument("--venues", help="場コードをカンマ区切りで（試し用）")
    parser.add_argument("--races", help="レース番号をカンマ区切りで（試し用）")
    parser.add_argument("--max-venues", type=int, help="対象の残っている場を先頭からこの数だけ（試し用）")
    parser.add_argument("--run-id", default="local")
    parser.add_argument("--local-dir", help="R2 ではなく手元に保存する（試し用）")
    parser.add_argument("--skip-if-started", action="store_true",
                        help="同じ日・同じ時間帯がもう動いていれば何もしない（予備の起動用）")
    args = parser.parse_args(argv)

    day = date.fromisoformat(args.date) if args.date else jst_now().date()
    first, last = (args.start, args.end) if args.window == "custom" else WINDOWS[args.window]
    if not first or not last:
        parser.error("custom のときは --start と --end が必要です")
    venues = [v.strip() for v in args.venues.split(",")] if args.venues else None
    races = [int(r) for r in args.races.split(",")] if args.races else None
    store = LocalStore(args.local_dir) if args.local_dir else R2Store.from_env()

    marker = f"runs/{day:%Y/%m/%d}/started-{args.window}"
    if args.skip_if_started and store.exists(marker):
        print("この時間帯はもう動いているので終わります")
        return 0
    store.put(marker, args.run_id.encode(), "text/plain")

    collector = Collector(store, pages.Fetcher(), day, at(day, first), at(day, last),
                          venues, races, run_id=args.run_id, max_venues=args.max_venues)
    started = jst_now()
    reason = None
    try:
        collector.collect(collector.plan())
    except pages.Stop as stop:
        reason = str(stop)
    except StorageError as error:
        print(f"保存エラー: {error}")
        return 1
    summary = collector.summary(started, reason)
    print(log_counts(summary))
    return 2 if reason else 0


if __name__ == "__main__":
    sys.exit(main())
