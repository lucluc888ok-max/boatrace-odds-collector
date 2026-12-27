"""その日のレースの全券種のオッズを、締切の約5分前に1回ずつ取って保存する。

3連単を先に取り、続けて単勝複勝、3連複、拡連複、2連単2連複の順に取る（1ページごとに3秒以上空ける）。
締切の約2分前にも、単勝複勝と拡連複から順に全券種をもう1回取る。

GitHub の時刻指定の起動は遅れるので、1回の実行（最長約5時間40分）の終わりに次の実行へ引き継ぎ、
朝から最終レースまで途切れずに動く。ページそのものは保存せず、読み取った値だけを保存する。
ログには件数だけを出す。
"""
from __future__ import annotations

import argparse
import heapq
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import pages, parsers
from .storage import LocalStore, R2Store, StorageError

JST = timezone(timedelta(hours=9))
PARSER_VERSION = 4
KINDS = ("odds3t", "oddstf", "odds3f", "oddsk", "odds2tf")   # 取る順番
NAMES = {"odds3t": "3連単", "oddstf": "単勝複勝", "odds3f": "3連複", "oddsk": "拡連複", "odds2tf": "2連単2連複"}
ENOUGH = {"odds3t": 100, "oddstf": 4, "odds3f": 10, "oddsk": 6, "odds2tf": 12}  # これ以上読めたら「読めた」
LATE_KINDS = ("oddstf", "oddsk", "odds2tf", "odds3f", "odds3t")   # 締切2分前に取る順番
LATE_FIRST = ("oddstf", "oddsk")  # 締切2分前のうち、5分前の分より先に取るもの（残りは5分前の分の後）
LEAD_MINUTES = 5          # 締切の何分前に取るか
LATE_LEAD = 2             # 2回目は締切の何分前に取るか
GIVE_UP_AFTER = 10        # 締切からこの分数を過ぎたものは取りに行かない
MAX_RUN = timedelta(hours=5, minutes=40)
EARLIEST = "07:50"        # 前日分の取得（〜7:40）と重ならないよう、これより前は公式サイトに取りに行かない
PROBE = 10                # 最初のこの件数でオッズが1件も読めなければ止める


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


def race_key(day, venue, race, kind="odds3t", late=False):
    return f"{'realtime2min' if late else 'realtime'}/{kind}/{day:%Y/%m/%d}/{venue}/{race:02d}.json"


def read_odds(kind, html):
    """ページから倍率を読み、(保存する形, 読めた件数) を返す。"""
    if kind == "odds3t":
        odds = pages.parse_odds(html)
        return {f"{a}-{b}-{c}": value for (a, b, c), value in sorted(odds.items())}, len(odds)
    soup = parsers.soup_of(html)
    if kind == "oddstf":
        data = parsers.parse_win_place(soup)
        return data, len(data.get("win", {}))
    if kind == "odds2tf":
        data = parsers.parse_exacta_quinella(soup)
        return data, len(data.get("exacta", {})) if len(data.get("quinella", {})) >= 6 else 0
    data = parsers.parse_trio(soup) if kind == "odds3f" else parsers.parse_wide(soup)
    return data, len(data)


class Collector:
    def __init__(self, store, fetcher, day, stop_at, now=jst_now, sleep=time.sleep, run_id="local",
                 lead=LEAD_MINUTES, venues=None):
        self.store, self.fetcher, self.day, self.stop_at = store, fetcher, day, stop_at
        self.now, self.sleep, self.run_id, self.lead, self.venues = now, sleep, run_id, lead, venues
        self.counts = {"venues": 0, "planned_today": 0, "this_run": 0, "already_saved": 0, "fetched": 0,
                       "parsed": 0, "before_deadline": 0, "after_deadline": 0, "missed": 0,
                       "unreadable": 0, "page_errors": 0, "left_for_next_run": 0}
        self.saved = {kind: 0 for kind in KINDS}
        self.page_seconds = []     # 1ページにかかった秒数（待ち時間を含む）
        self.late = {"saved": 0, "before_deadline": 0, "after_deadline": 0, "unreadable": 0, "missed": 0}

    def plan(self):
        """その日の全レースの締切を読み、まだ締切前のものを取る順に並べる。"""
        body = self.fetcher.get(pages.page_url("index", self.day))
        if body is None:
            raise pages.Stop("開催一覧が読めませんでした")
        venues = pages.parse_venues(pages.text(body), self.day)
        if self.venues:
            venues = [v for v in venues if v in self.venues]
        self.counts["venues"] = len(venues)
        targets = []
        for venue in venues:
            body = self.fetcher.get(pages.page_url("racelist", self.day, venue, 1))
            if body is None:
                self.counts["page_errors"] += 1
                continue
            for race, deadline in pages.parse_deadlines(pages.text(body)).items():
                when = at(self.day, deadline.strftime("%H:%M"))
                targets.append(Target(when - timedelta(minutes=self.lead), when, venue, race))
        targets.sort()
        self.counts["planned_today"] = len(targets)
        return targets

    def collect(self, targets):
        """この実行の時間内に取る分を取り、残りの件数を返す。

        締切5分前（全種類）と締切2分前（全種類）を1ページずつ順に取る。
        同時に待っているときは、2分前の単勝複勝・拡連複、5分前の全種類、2分前の残りの順に取る。
        """
        gap = timedelta(minutes=self.lead - LATE_LEAD)
        left = [t for t in targets if t.fetch_at >= self.stop_at]
        mine = [t for t in targets if t.fetch_at < self.stop_at]
        late_left = [t for t in targets if t.fetch_at + gap >= self.stop_at]
        self.counts["left_for_next_run"] = len(left)
        self.counts["this_run"] = len(mine)
        jobs = []
        for order, target in enumerate(mine):
            jobs += [(target.fetch_at, 1, order, n, kind, target) for n, kind in enumerate(KINDS)]
            if target.fetch_at + gap < self.stop_at:
                jobs += [(target.fetch_at + gap, 0, order, n, kind, target) for n, kind in enumerate(LATE_KINDS)]
        jobs.sort(key=lambda job: job[:4])
        waiting, results = [], {}
        while jobs or waiting:
            now = self.now()
            if not waiting and jobs[0][0] > now:
                next_job = jobs[0]
                if self.needed(next_job, now, results):
                    self.sleep((next_job[0] - now).total_seconds())
                    now = self.now()
                else:
                    jobs.pop(0)
                    continue
            while jobs and jobs[0][0] <= now:
                job = jobs.pop(0)
                # 締切を過ぎたレースの確認は後回しにして、今から締切を迎えるレースを先に取る
                rank = 1 if job[1] == 1 else 0 if job[4] in LATE_FIRST else 2
                heapq.heappush(waiting, (now > job[5].deadline, rank, job[0], *job[2:4], job))
            if not waiting:
                continue
            job = heapq.heappop(waiting)[-1]
            if not self.needed(job, now, results):
                continue
            _, phase, order, _, kind, target = job
            self.fetch_one(target, self.key(target, kind, late=phase == 0), kind, late=phase == 0)
            results[order, phase] = "fetched"
            if self.counts["fetched"] >= PROBE and self.counts["parsed"] == 0:
                raise pages.Stop(f"最初の{PROBE}件でオッズが読めませんでした")
        for order in range(len(mine)):
            if (result := results.get((order, 1))) in ("already_saved", "missed"):
                self.counts[result] += 1
        self.late["missed"] = sum(1 for (_, phase), v in results.items() if phase == 0 and v == "missed")
        return max(len(left), len(late_left))

    def key(self, target, kind, late=False):
        return race_key(self.day, target.venue, target.race, kind, late)

    def needed(self, job, now, results):
        """まだ取る必要があるか。取得済みと、時間切れは取らない（2分前の分は締切を過ぎたら取らない）。"""
        _, phase, order, _, kind, target = job
        late = phase == 0
        if self.store.exists(self.key(target, kind, late)):
            results.setdefault((order, phase), "already_saved")
            return False
        limit = target.deadline if late else target.deadline + timedelta(minutes=GIVE_UP_AFTER)
        if now > limit:
            if results.get((order, phase)) != "fetched":
                results[order, phase] = "missed"
            return False
        return True

    def fetch_one(self, target, key, kind="odds3t", late=False):
        url = pages.page_url(kind, self.day, target.venue, target.race)
        asked_at = self.now()
        body = self.fetcher.get(url)
        fetched_at = self.now()
        self.page_seconds.append((fetched_at - asked_at).total_seconds())
        if body is None:
            self.counts["page_errors"] += 1
            return
        if not late:
            self.counts["fetched"] += 1
        html = pages.text(body)
        odds, count = read_odds(kind, html)
        labels = pages.page_labels(html)
        on_page = pages.parse_deadlines(html).get(target.race)
        deadline_now = at(self.day, on_page.strftime("%H:%M")) if on_page else target.deadline
        before = fetched_at < deadline_now and not labels["closed_label"]
        (self.late if late else self.counts)["before_deadline" if before else "after_deadline"] += 1
        if not late:
            self.counts["parsed" if count >= ENOUGH[kind] else "unreadable"] += 1
        elif count < ENOUGH[kind]:
            self.late["unreadable"] += 1
        record = {
            "race_date": self.day.isoformat(), "kind": kind, "venue_code": target.venue, "race_no": target.race,
            "deadline_planned": target.deadline.isoformat(), "deadline_on_page": deadline_now.isoformat(),
            "fetched_at": fetched_at.isoformat(),
            "minutes_before_deadline": round((deadline_now - fetched_at).total_seconds() / 60, 2),
            "timing": "締切前" if before else "締切後",
            "closed_label": labels["closed_label"], "odds_updated": labels["odds_updated"],
            "odds": odds, "odds_count": count, "source_url": url, "parser_version": PARSER_VERSION,
            "run_id": self.run_id, "lead_minutes": LATE_LEAD if late else self.lead,
        }
        if kind in ("oddsk", "odds2tf") and count < ENOUGH[kind]:
            # 読み取れなかったときに後から読み直せるよう、表の文字だけを残す
            record["tables"] = parsers.tables_text(parsers.soup_of(html))
        self.store.put(key, json.dumps(record, ensure_ascii=False).encode(), "application/json")
        if late:
            self.late["saved"] += 1
        else:
            self.saved[kind] += 1

    def wait_until_end(self):
        """次の実行に引き継ぐ直前まで待つ（引き継ぎの空白を短くするため）。"""
        remaining = (self.stop_at - timedelta(minutes=1) - self.now()).total_seconds()
        if remaining > 0:
            self.sleep(remaining)


def log_counts(counts, fetcher_counts, stopped, continue_next, saved=None, late=None, seconds=None):
    c = counts
    lines = [f"開催場 {c['venues']} / 今日の予定 {c['planned_today']} / この実行の担当 {c['this_run']}"
             f" / 次の実行へ {c['left_for_next_run']}",
             f"取得 {c['fetched']}（締切前 {c['before_deadline']}・締切後 {c['after_deadline']}）"
             f" / 読めた {c['parsed']} / 読めない {c['unreadable']}",
             f"取得済みで飛ばした {c['already_saved']} / 間に合わず {c['missed']} / ページエラー {c['page_errors']}",
             "保存 " + " / ".join(f"{NAMES[k]} {v}" for k, v in (saved or {}).items()),
             *([f"締切2分前 保存 {late['saved']}（締切前 {late['before_deadline']}・締切後 {late['after_deadline']}）"
                f" / 読めない {late['unreadable']} / 間に合わず {late['missed']} レース"] if late else []),
             *([f"1ページ平均 {sum(seconds) / len(seconds):.1f} 秒 / 最長 {max(seconds):.1f} 秒"] if seconds else []),
             f"アクセス {fetcher_counts['pages']} ページ / 次の実行に引き継ぐ: {'はい' if continue_next else 'いいえ'}"]
    if stopped:
        lines.append(f"停止: {stopped}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venues", help="場コードをカンマ区切りで（試し用）")
    parser.add_argument("--max-minutes", type=int, help="この実行の長さ（分、試し用）")
    parser.add_argument("--run-id", default="local")
    parser.add_argument("--local-dir")
    args = parser.parse_args(argv)

    now = jst_now()
    day = now.date()
    length = timedelta(minutes=args.max_minutes) if args.max_minutes else MAX_RUN
    stop_at = min(now + length, at(day, "24:00"))
    earliest = at(day, EARLIEST)
    if now < earliest:
        if stop_at <= earliest:
            print("朝の開始時刻より前なので終わります")
            return 0
        time.sleep((earliest - now).total_seconds())
    store = LocalStore(args.local_dir) if args.local_dir else R2Store.from_env()
    venues = [v.strip() for v in args.venues.split(",")] if args.venues else None
    fetcher = pages.Fetcher()
    collector = Collector(store, fetcher, day, stop_at, run_id=args.run_id, venues=venues)
    stopped, code, left = None, 0, 0
    try:
        left = collector.collect(collector.plan())
        if left and not args.max_minutes:
            collector.wait_until_end()
    except pages.Stop as stop:
        stopped, code = str(stop), 2
    except StorageError as error:
        stopped, code = f"保存エラー: {error}", 1
    continue_next = bool(left) and code == 0 and not args.max_minutes
    print(log_counts(collector.counts, fetcher.counts, stopped, continue_next, collector.saved, collector.late, collector.page_seconds))
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"continue={'yes' if continue_next else 'no'}\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
