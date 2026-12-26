"""過去レースのオッズ（3連単・3連複・単勝複勝）と直前情報を、1レースずつ取って保存する。

- ページそのものは保存しない。読み取った値と、表の文字（読み取りの予備）だけを保存する
- 1日分を1単位にし、取得済みのレースは飛ばすので、止まっても続きから再開できる
- ログには件数だけを出す
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date, datetime, timedelta, timezone

from . import pages, parsers
from .storage import LocalStore, R2Store, StorageError

JST = timezone(timedelta(hours=9))
PARSER_VERSION = 1
KINDS = ("odds3t", "odds3f", "oddstf", "beforeinfo")
RACES = range(1, 13)
PROBE = 5   # 最初のこの件数のレースで3連単が1件も読めなければ止める
MAX_CANCELLED_IN_ROW = 5
# 読み取りの出来を、中身を出さずに件数だけで確かめるための項目（各レースで条件を満たせば1）
QUALITY = ("3連単120通り", "3連複20通り", "単勝6艇", "複勝6艇", "締切時刻", "締切時オッズ表示",
           "直前6艇", "展示タイム6艇", "チルト6艇", "スタート展示6艇", "気象（風速・波高）")
# 動いてよい時間帯と、ページの間隔（秒）。日本時間。4:00〜4:30 は公式の休止時間なので動かない。
# レース開催中の昼は、間隔を20秒に広げて負担を減らす。
NIGHT, DAY = 3.0, 20.0
WINDOWS = (("21:30", "03:55", NIGHT), ("04:35", "07:55", NIGHT),
           ("08:00", "13:35", DAY), ("13:40", "19:15", DAY), ("19:20", "21:25", DAY))
MAX_RUN = timedelta(hours=5, minutes=40)   # 1回の実行の上限（6時間）より少し短く


def jst_now():
    return datetime.now(JST)


def race_key(day, venue, race):
    return f"races/{day:%Y/%m/%d}/{venue}/{race:02d}.json"


def day_key(day):
    return f"days/{day:%Y/%m/%d}.json"


def window_end(now):
    """今が動いてよい時間帯なら、(終わりの時刻, ページの間隔) を返す。外なら None。"""
    for first, last, interval in WINDOWS:
        start = datetime.combine(now.date(), datetime.strptime(first, "%H:%M").time(), JST)
        end = datetime.combine(now.date(), datetime.strptime(last, "%H:%M").time(), JST)
        if end <= start:   # 日付をまたぐ
            if now >= start:
                return end + timedelta(days=1), interval
            if now < end:
                return end, interval
        elif start <= now < end:
            return end, interval
    return None


def read_page(fetcher, kind, day, venue, race):
    """1ページ取って、読み取った値を返す。取れなければ None。"""
    url = pages.page_url(kind, day, venue, race)
    body = fetcher.get(url)
    if body is None:
        return None
    html = pages.text(body)
    soup = parsers.soup_of(html)
    entry = {"url": url, "fetched_at": jst_now().isoformat(),
             "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
    if parsers.cancelled(soup):
        return {**entry, "status": "cancelled", "data": {}, "tables": []}
    if kind == "odds3t":
        quotes = pages.parse_odds(html)
        data = {f"{a}-{b}-{c}": v for (a, b, c), v in sorted(quotes.items())}
        entry.update(pages.page_labels(html))
        deadline = pages.parse_deadlines(html).get(race)
        entry["deadline_on_page"] = deadline.strftime("%H:%M") if deadline else None
    elif kind == "odds3f":
        data = parsers.parse_trio(soup)
        entry.update(pages.page_labels(html))
    elif kind == "oddstf":
        data = parsers.parse_win_place(soup)
        entry.update(pages.page_labels(html))
    else:
        data = parsers.parse_beforeinfo(soup)
    entry.update({"status": "ok" if data else "empty", "data": data, "tables": parsers.tables_text(soup)})
    return entry


class Backfill:
    def __init__(self, store, fetcher, stop_at, now=jst_now, run_id="local", venues=None, max_races=None):
        self.store, self.fetcher, self.stop_at, self.now = store, fetcher, stop_at, now
        self.run_id, self.venues, self.max_races = run_id, venues, max_races
        self.counts = {"days_done": 0, "days_skipped": 0, "races_saved": 0, "races_skipped": 0,
                       "races_incomplete": 0, "cancelled": 0, "trifecta_empty": 0, "pages_empty": 0}
        self.quality = {name: 0 for name in QUALITY}
        self.cancelled_in_row = 0

    def time_left(self):
        return self.now() < self.stop_at - timedelta(minutes=1)

    def check_quality(self, pages_):
        for name, ok in quality_flags(pages_).items():
            self.quality[name] += int(ok)

    def run(self, days):
        for day in days:
            if not self.time_left():
                return "時間切れ"
            if self.store.exists(day_key(day)):
                self.counts["days_skipped"] += 1
                continue
            finished = self.run_day(day)
            if self.max_races and self.counts["races_saved"] >= self.max_races:
                return "試しの件数に達した"
            if not finished:
                return "時間切れ"
        return None

    def run_day(self, day):
        body = self.fetcher.get(pages.page_url("index", day))
        if body is None:
            return False
        venues = pages.parse_venues(pages.text(body), day)
        if self.venues:
            venues = [v for v in venues if v in self.venues]
        complete = True
        for venue in venues:
            for race in RACES:
                if not self.time_left() or (self.max_races and self.counts["races_saved"] >= self.max_races):
                    return False
                key = race_key(day, venue, race)
                if self.store.exists(key):
                    self.counts["races_skipped"] += 1
                    continue
                if not self.run_race(day, venue, race, key):
                    complete = False
        if complete and not self.venues:
            summary = {"race_date": day.isoformat(), "venues": venues, "run_id": self.run_id,
                       "finished_at": self.now().isoformat()}
            self.store.put(day_key(day), json.dumps(summary, ensure_ascii=False).encode(), "application/json")
            self.counts["days_done"] += 1
        return complete

    def run_race(self, day, venue, race, key):
        record = {"race_date": day.isoformat(), "venue_code": venue, "race_no": race,
                  "parser_version": PARSER_VERSION, "run_id": self.run_id,
                  "note": "過去ページの最終表示（締切時オッズ・最終の直前情報）。締切前に見えていた値とは限らない",
                  "pages": {}}
        for kind in KINDS:
            entry = read_page(self.fetcher, kind, day, venue, race)
            if entry is None:
                self.counts["races_incomplete"] += 1
                return False
            record["pages"][kind] = entry
            if entry["status"] == "cancelled":
                # 公式サイトが一時的に「中止」のページを返すことがあったため、中止はすぐ確定させない。
                # 保存せずに次回の起動で取り直す。続けて出たら、サイトの様子がおかしいとみなして止める。
                self.counts["cancelled"] += 1
                self.cancelled_in_row += 1
                if self.cancelled_in_row >= MAX_CANCELLED_IN_ROW:
                    raise pages.Stop(f"「中止」が{MAX_CANCELLED_IN_ROW}レース続いたので止めました")
                return False
            if entry["status"] == "empty":
                self.counts["pages_empty"] += 1
        else:
            self.cancelled_in_row = 0
            record["status"] = "ok"
            if record["pages"]["odds3t"]["status"] != "ok":
                self.counts["trifecta_empty"] += 1
            self.check_quality(record["pages"])
        tried = self.counts["races_saved"] + 1
        if tried >= PROBE and self.counts["trifecta_empty"] >= tried:
            raise pages.Stop(f"最初の{PROBE}レースで3連単オッズが読めませんでした")
        self.store.put(key, json.dumps(record, ensure_ascii=False).encode(), "application/json")
        self.counts["races_saved"] += 1
        return True


def quality_flags(pages_):
    t3, t3f, tf, bi = (pages_[k] for k in KINDS)
    tf_data, bi_data = tf.get("data") or {}, bi.get("data") or {}
    boats = bi_data.get("boats") or {}
    starts = bi_data.get("start_exhibition") or []
    weather = bi_data.get("weather") or {}
    return {
        "3連単120通り": len(t3.get("data") or {}) == 120,
        "3連複20通り": len(t3f.get("data") or {}) == 20,
        "単勝6艇": len(tf_data.get("win") or {}) == 6,
        "複勝6艇": len(tf_data.get("place") or {}) == 6,
        "締切時刻": bool(t3.get("deadline_on_page")),
        "締切時オッズ表示": bool(t3.get("closed_label")),
        "直前6艇": len(boats) == 6,
        "展示タイム6艇": len(boats) == 6 and all(b.get("exhibition_time") for b in boats.values()),
        "チルト6艇": len(boats) == 6 and all(b.get("tilt") for b in boats.values()),
        "スタート展示6艇": len(starts) == 6 and all(s.get("st") for s in starts),
        "気象（風速・波高）": bool(weather.get("風速") and weather.get("波高")),
    }


def date_range(first, last, skip_months=()):
    day = first
    while day <= last:
        if f"{day:%Y-%m}" not in skip_months:
            yield day
        day += timedelta(days=1)


def log_quality(quality, saved):
    if not saved:
        return ""
    return "読めたレース数: " + " / ".join(f"{name} {n}" for name, n in quality.items()) + f"（保存 {saved} 中）"


def log_counts(counts, fetcher_counts, stopped):
    lines = [f"日: 完了 {counts['days_done']} / 取得済みで飛ばした {counts['days_skipped']}",
             f"レース: 保存 {counts['races_saved']} / 取得済み {counts['races_skipped']} / "
             f"未完了 {counts['races_incomplete']} / 中止の表示（保存せず次回取り直し） {counts['cancelled']}",
             f"3連単が読めない {counts['trifecta_empty']} / 中身が空のページ {counts['pages_empty']}",
             f"アクセス {fetcher_counts['pages']} ページ（エラー {fetcher_counts['errors']}）"]
    if stopped:
        lines.append(f"終了の理由: {stopped}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="first", help="YYYY-MM-DD")
    parser.add_argument("--to", dest="last", help="YYYY-MM-DD")
    parser.add_argument("--recent-days", type=int, help="昨日までの直近この日数を取る（毎晩の取得用）")
    parser.add_argument("--skip-months", default="", help="除く月 YYYY-MM をカンマ区切りで")
    parser.add_argument("--venues", help="場コードをカンマ区切りで（試し用）")
    parser.add_argument("--max-races", type=int, help="保存するレース数の上限（試し用）")
    parser.add_argument("--any-time", action="store_true", help="時間帯の制限をかけない（試し用）")
    parser.add_argument("--run-id", default="local")
    parser.add_argument("--local-dir", help="R2 ではなく手元に保存する（試し用）")
    args = parser.parse_args(argv)

    now = jst_now()
    window = (now + MAX_RUN, NIGHT) if args.any_time else window_end(now)
    if window is None:
        print("動いてよい時間帯の外なので終わります")
        return 0
    end, interval = window
    stop_at = min(end, now + MAX_RUN)
    print(f"ページの間隔: {interval:.0f}秒以上")
    store = LocalStore(args.local_dir) if args.local_dir else R2Store.from_env()
    if args.recent_days:
        yesterday = now.date() - timedelta(days=1)
        first, last = yesterday - timedelta(days=args.recent_days - 1), yesterday
    elif args.first and args.last:
        first, last = date.fromisoformat(args.first), date.fromisoformat(args.last)
    else:
        parser.error("--from と --to、または --recent-days が必要です")
    days = list(date_range(first, last,
                           {m.strip() for m in args.skip_months.split(",") if m.strip()}))
    venues = [v.strip() for v in args.venues.split(",")] if args.venues else None
    fetcher = pages.Fetcher(interval=interval)
    job = Backfill(store, fetcher, stop_at, run_id=args.run_id, venues=venues, max_races=args.max_races)
    stopped = None
    code = 0
    try:
        stopped = job.run(days)
    except pages.Stop as stop:
        stopped, code = str(stop), 2
    except StorageError as error:
        stopped, code = f"保存エラー: {error}", 1
    remaining = sum(1 for day in days if not store.exists(day_key(day))) if code != 1 else None
    print(log_counts(job.counts, fetcher.counts, stopped))
    print(log_quality(job.quality, job.counts["races_saved"]))
    if remaining is not None:
        print(f"まだ終わっていない日: {remaining} / {len(days)}")
    return code


if __name__ == "__main__":
    sys.exit(main())
